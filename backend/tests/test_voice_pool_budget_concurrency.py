"""The personal pool's monthly budget with many users asking at once.

``ContendedFirestore`` commits as Firestore does: a transaction whose reads changed before its commit is
aborted and run again, at most five times, after which the client library raises. The emulator test at the end
runs the same crowd on real Firestore semantics (skipped without ``FIRESTORE_EMULATOR_HOST``)."""

from __future__ import annotations

import asyncio
import copy
import itertools
import os
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from google.api_core.exceptions import Aborted

from backend.config import BackendSettings
from backend.services import voice_pool_service as vps
from backend.services.firestore_service import FirestoreService
from backend.services.voice_data_store import VoiceDataUnavailable
from backend.tests.test_fakes import MemoryFirestore
from karaoke_decide.core.models import User
from karaoke_decide.voice_pool.queue import FETCH_COLLECTION

PER_SONG = 0.027


class ContendedFirestore(MemoryFirestore):
    MAX_ATTEMPTS = 5

    def __init__(self) -> None:
        super().__init__()
        self.aborts = 0

    async def run_transaction(self, fn: Any) -> Any:
        cause: Exception | None = None
        for _ in range(self.MAX_ATTEMPTS):
            reads: dict[tuple[str, str], Any] = {}
            writes: dict[tuple[str, str], dict[str, Any]] = {}
            store = self

            class Txn:
                async def get(self, collection: str, doc_id: str) -> dict[str, Any] | None:
                    await asyncio.sleep(0)  # a round trip: other requests run meanwhile
                    doc = copy.deepcopy(store.col(collection).get(doc_id))
                    reads[(collection, doc_id)] = doc
                    return copy.deepcopy(doc)

                def set(self, collection: str, doc_id: str, data: dict[str, Any]) -> None:
                    writes[(collection, doc_id)] = copy.deepcopy(data)

            out = await fn(Txn())
            await asyncio.sleep(0)
            if all(self.col(c).get(i) == seen for (c, i), seen in reads.items()):
                for (c, i), data in writes.items():
                    self.col(c)[i] = data
                return out
            self.aborts += 1
            cause = Aborted("contention")
        raise ValueError("Failed to commit transaction in 5 attempts.") from cause


class NoVoice:
    def require(self) -> Any:
        raise VoiceDataUnavailable("none")


class Catalog:
    run = "r1"
    reader: Any = object()

    def require(self) -> Any:
        return object()


class NoneHidden:
    async def hidden_keys(self, user_id: str) -> set[str]:
        return set()


@pytest.fixture(autouse=True)
def _fast_and_personal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every user is eligible and has 20 songs of their own."""

    async def history(self: Any, reader: Any, user_id: str) -> vps.ListeningHistory:
        return vps.ListeningHistory(5000, 500, {})

    async def context(_fs: Any, _reader: Any, _feedback: Any, user_id: str, **_: Any) -> Any:
        return user_id

    monkeypatch.setattr(vps.VoicePoolService, "_snapshot_history", history)
    monkeypatch.setattr(vps, "build_context", context)
    monkeypatch.setattr(
        vps, "personal_candidates", lambda ctx, *_: [(f"{ctx}|song {i}", ctx, f"Song {i}") for i in range(20)]
    )
    monkeypatch.setattr(vps, "COMMIT_BACKOFF_S", 0.001, raising=False)


def _pool(fs: Any, budget: float = 20.0) -> vps.VoicePoolService:
    settings = BackendSettings(
        environment="development", google_cloud_project="test-project", voice_monthly_budget_usd=budget
    )
    return vps.VoicePoolService(fs, NoVoice(), Catalog(), NoneHidden(), settings)


def _user(i: int, prefix: str = "crowd") -> User:
    return User(id=f"{prefix}{i}", email=f"{prefix}{i}@example.com")


async def _crowd(pool: vps.VoicePoolService, users: list[User]) -> tuple[Counter[str], int]:
    results = await asyncio.gather(*(pool.request(u) for u in users), return_exceptions=True)
    unexpected = [r for r in results if isinstance(r, BaseException) and not isinstance(r, vps.PersonalPoolError)]
    assert not unexpected, unexpected[:3]
    songs = sum(len(r.songs) for r in results if not isinstance(r, BaseException))
    kinds = Counter(r.reason if isinstance(r, vps.PersonalPoolError) else "ok" for r in results)
    return kinds, songs


async def test_a_crowd_never_overspends_and_nobody_gets_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vps, "_commit_lock", asyncio.Lock)  # as if every request were on its own instance
    fs = ContendedFirestore()
    kinds, songs = await _crowd(_pool(fs, budget=5.4), [_user(i) for i in range(40)])  # room for 200 songs
    assert fs.aborts > 0  # they really did collide
    month = fs.col(vps.BUDGET_COLLECTION)[vps.month_key(datetime.now(UTC))]
    assert month["songs"] == songs == len(fs.col(FETCH_COLLECTION)) == sum(
        len(b["song_keys"]) for b in fs.col(vps.BATCHES_COLLECTION).values()
    )  # fmt: skip
    assert month["est_cost_usd"] == pytest.approx(songs * PER_SONG) and month["est_cost_usd"] <= 5.4 + 1e-6
    assert songs == 200 and kinds["ok"] == 10
    assert set(kinds) <= {"ok", "budget_paused", "busy"}


async def test_a_double_tap_stays_within_the_users_cap() -> None:
    fs = ContendedFirestore()
    kinds, songs = await _crowd(_pool(fs), [_user(1)] * 6)
    assert songs == 20 and kinds["ok"] == 1
    # "nothing_to_add": a tap that read the cap before the first batch committed and the queue after it.
    assert set(kinds) <= {"ok", "cap", "concurrent_request", "busy", "nothing_to_add"}


@pytest.mark.parametrize(
    "error",
    [Aborted("too much contention"), ValueError("Failed to commit transaction in 5 attempts.")],
)
async def test_contention_that_never_ends_is_a_refusal_not_a_500(error: Exception) -> None:
    class Jammed(MemoryFirestore):
        tries = 0

        async def run_transaction(self, fn: Any) -> Any:
            self.tries += 1
            raise error from Aborted("contention")

    fs = Jammed()
    with pytest.raises(vps.PoolBusyError) as exc:
        await _pool(fs).request(_user(1))
    assert exc.value.status_code == 503 and exc.value.detail() == {"reason": "busy"}
    assert fs.tries == vps.COMMIT_RETRIES


async def test_other_failures_are_not_retried_or_hidden() -> None:
    class Broken(MemoryFirestore):
        tries = 0

        async def run_transaction(self, fn: Any) -> Any:
            self.tries += 1
            raise ValueError("a bug")

    fs = Broken()
    with pytest.raises(ValueError, match="a bug"):
        await _pool(fs).request(_user(1))
    assert fs.tries == 1


# ------------------------------------------------------------------ month rollover, what the user is told


async def test_the_budget_starts_again_on_the_first_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    fs = MemoryFirestore()
    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(vps, "_now", lambda: now)
    fs.col(vps.BUDGET_COLLECTION)["2026-12"] = {"month": "2026-12", "est_cost_usd": 20.0, "songs": 740, "batches": 37}
    pool = _pool(fs)
    before = await pool.status(_user(1))
    reset = datetime(2027, 1, 1, tzinfo=UTC)
    assert (before.budget_paused, before.budget_resets_at) == (True, reset)
    with pytest.raises(vps.BudgetPausedError) as exc:
        await pool.request(_user(1))
    assert exc.value.detail() == {"reason": "budget_paused", "resets_at": reset.isoformat()}

    now += timedelta(seconds=1)
    after = await pool.status(_user(1))
    assert (after.budget_paused, after.budget_resets_at) == (False, None)
    assert len((await pool.request(_user(1))).songs) == 20
    assert fs.col(vps.BUDGET_COLLECTION)["2027-01"]["songs"] == 20
    assert fs.col(vps.BUDGET_COLLECTION)["2026-12"]["songs"] == 740


async def test_failed_songs_stay_counted() -> None:
    """The budget is an estimate made on request: a song that fails may still have used the GPU, so it isn't refunded."""
    fs = MemoryFirestore()
    pool = _pool(fs)
    await pool.request(_user(1))
    for doc in fs.col(FETCH_COLLECTION).values():
        doc["status"] = "failed"
    await pool.status(_user(1))
    assert fs.col(vps.BUDGET_COLLECTION)[vps.month_key(datetime.now(UTC))]["songs"] == 20


# ------------------------------------------------------------------ real Firestore semantics


@pytest.mark.skipif(not os.environ.get("FIRESTORE_EMULATOR_HOST"), reason="needs the Firestore emulator")
async def test_a_crowd_on_the_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vps, "COMMIT_BACKOFF_S", 0.25)
    locks = [asyncio.Lock() for _ in range(3)]  # three instances
    taken = itertools.count()
    monkeypatch.setattr(vps, "_commit_lock", lambda: locks[next(taken) % 3])
    fs = FirestoreService(BackendSettings(google_cloud_project=f"budget-{uuid.uuid4().hex[:8]}"))
    kinds, songs = await _crowd(_pool(fs, budget=5.4), [_user(i) for i in range(25)])
    month = await fs.get_document(vps.BUDGET_COLLECTION, vps.month_key(datetime.now(UTC)))
    assert month is not None and month["songs"] == songs == await fs.count_documents(FETCH_COLLECTION)
    assert month["est_cost_usd"] <= 5.4 + 1e-6
    print("emulator crowd:", dict(kinds), songs, "songs")
    assert set(kinds) <= {"ok", "budget_paused", "busy"} and kinds["ok"] > 0
