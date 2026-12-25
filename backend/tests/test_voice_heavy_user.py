"""Voice sessions and "Analyse my music" for a user with thousands of ``user_songs`` rows.

They read the heavy-user snapshot instead of every row, and still see their own writes: the songs just sung
and labelled in the session, on any instance, and everything a bulk import wrote (the snapshot is then
``stale``, so the rows are read)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from backend.config import BackendSettings
from backend.models.voice_session import AttemptIn, SessionSetup
from backend.services import firestore_service as fss
from backend.services import voice_pool_service as vps
from backend.services.catalog_store import CatalogUnavailable
from backend.services.firestore_service import USER_SONGS_SNAPSHOT_META as META
from backend.services.firestore_service import FirestoreService
from backend.services.recs_v2 import context as ctx_mod
from backend.services.recs_v2 import weights as w
from backend.services.recs_v2.context import row_song_key
from backend.services.recs_v2.filters import RecFilters
from backend.services.recs_v2.service import RecommendationServiceV2
from backend.services.song_feedback_service import SongFeedbackService
from backend.services.user_songs_cache import HEAVY_ROWS, USER_SONGS, USER_SONGS_FIELDS
from backend.services.user_songs_snapshot import UserSongsSnapshots
from backend.services.voice_data_store import VoiceDataStore
from backend.services.voice_profile_service import VoiceProfileService
from backend.services.voice_session_service import VoiceSessionService
from backend.tests.test_user_songs_snapshot import USER, MemoryFs, Reader, Scheduled, row, seed
from karaoke_decide.core.models import User
from karaoke_decide.voice_pool import fixtures

EMAIL = "heavy@example.com"
T0 = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)


class VoiceFs(MemoryFs):
    """``MemoryFs`` whose transactions commit at the end and report ``user_songs`` writes, as the real one does."""

    async def run_transaction(self, fn: Callable[[Any], Awaitable[Any]]) -> Any:
        fs, writes = self, []

        class Tx:
            async def get(self, collection: str, doc_id: str) -> dict[str, Any] | None:
                return await fs.get_document(collection, doc_id)

            def set(self, collection: str, doc_id: str, data: dict[str, Any]) -> None:
                writes.append((collection, doc_id, data))

        out = await fn(Tx())
        for collection, doc_id, data in writes:
            fs._c(collection)[doc_id] = {k: v for k, v in data.items() if k != "id"}
        songs = [i for c, i, _ in writes if c == "user_songs"]
        if songs:
            await fs._committed("user_songs", songs)
        return out


class Store:
    run = "r1"

    def __init__(self, reader: Any = None) -> None:
        if reader is None:
            reader = Reader()
            reader.community_songs = lambda keys: {}
        self._reader = reader

    @property
    def reader(self) -> Any:
        return self._reader

    def require(self) -> Any:
        return self._reader


@pytest.fixture(scope="module")
def voice_store(tmp_path_factory: pytest.TempPathFactory) -> Iterator[VoiceDataStore]:
    store = VoiceDataStore()
    db: Path = fixtures.build(tmp_path_factory.mktemp("voice_heavy"))
    store.load(BackendSettings(voice_local_dir=str(db.parent)))
    yield store
    store.close()


@pytest.fixture
def fs() -> VoiceFs:
    fs = VoiceFs()
    fs._c("decide_users")["h"] = {"user_id": USER, "email": EMAIL}
    seed(fs)
    return fs


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> Scheduled:
    return _new_instance(monkeypatch)


def _new_instance(monkeypatch: pytest.MonkeyPatch) -> Scheduled:
    """Forget everything held in memory, as another Cloud Run instance would start."""
    scheduled = Scheduled()
    snaps = UserSongsSnapshots(schedule=scheduled)
    monkeypatch.setattr(ctx_mod, "SNAPSHOTS", snaps)
    monkeypatch.setattr(vps, "SNAPSHOTS", snaps, raising=False)
    USER_SONGS._entries.clear()
    return scheduled


def _sessions(fs: VoiceFs, voice_store: VoiceDataStore) -> VoiceSessionService:
    store, feedback = Store(), SongFeedbackService(fs, lambda _key: None)

    class NoRecs:
        async def recommend(self, *_: Any, **__: Any) -> Any:
            raise RuntimeError("not under test")

    return VoiceSessionService(fs, voice_store, store, feedback, VoiceProfileService(fs), NoRecs())


async def _sing(svc: VoiceSessionService, user: User, sid: str, n: int, **quiz: Any) -> str:
    song = await svc.next_song(user, sid)
    assert song.kind == "song"
    at = T0 + timedelta(minutes=5 * n)
    body = {
        "song_key": song.song_key,
        "video_id": song.version.video_id,
        "started_at": at,
        "ended_at": at + timedelta(minutes=3),
        "stopped_early": False,
        "quiz": {"feel": "fine", "position": "comfortable", "knew": "well", **quiz},
    }
    await svc.add_attempt(user, sid, AttemptIn.model_validate(body))
    return song.song_key


SETUP = SessionSetup(posture="standing", warmth="warm", record=False, headphones=True)


# ------------------------------------------------------------------ the session


async def test_a_session_reads_every_row_once_and_sees_the_songs_it_just_labelled(
    fs: VoiceFs, voice_store: VoiceDataStore, scheduled: Scheduled, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, user = _sessions(fs, voice_store), User(id=USER, email=EMAIL)
    sid = (await svc.create(user, SETUP)).session_id
    loved = await _sing(svc, user, sid, 0, feel="loved", would_sing="yes")
    assert fs.full_reads == 1  # the snapshot's first build
    ctx = await svc._context(USER)
    assert ctx.known_songs[loved] >= w.SONG_MANUAL

    refused = await _sing(svc, user, sid, 1, feel="not_for_me", would_sing="no")
    _new_instance(monkeypatch)  # the next request lands on another instance
    ctx = await svc._context(USER)
    assert refused in ctx.session_no and refused not in ctx.known_songs
    assert ctx.known_songs[loved] >= w.SONG_MANUAL
    third = await _sing(svc, user, sid, 2)
    assert third not in (loved, refused)
    assert fs.full_reads == 1
    assert scheduled == []  # the right catalog run is passed: no needless refresh


async def test_a_stale_snapshot_falls_back_to_the_rows(
    fs: VoiceFs, voice_store: VoiceDataStore, scheduled: Scheduled
) -> None:
    """An import mid-session (a bulk write) isn't in the snapshot: the session must not miss it, or its own labels."""
    svc, user = _sessions(fs, voice_store), User(id=USER, email=EMAIL)
    sid = (await svc.create(user, SETUP)).session_id
    loved = await _sing(svc, user, sid, 0, feel="loved")
    imported = {f"{USER}:bulk:{i}": row(80000 + i, loved=True) for i in range(60)}
    await fs.batch_set("user_songs", imported)
    assert fs.docs[META][USER]["stale"] is True
    refused = await _sing(svc, user, sid, 1, would_sing="no")

    reads = fs.full_reads
    ctx = await svc._context(USER)
    assert fs.full_reads == reads + 1  # read afresh, not served from the stale snapshot
    assert ctx.known_songs[loved] >= w.SONG_MANUAL and refused in ctx.session_no
    assert {row_song_key(r) for r in imported.values()} <= set(ctx.known_songs)
    assert scheduled == [USER]  # and a rebuild was asked for

    await ctx_mod.SNAPSHOTS.refresh(fs, Reader(), "r1", USER)
    reads = fs.full_reads
    after = await svc._context(USER)
    assert fs.full_reads == reads  # back on the snapshot
    assert after.known_songs == ctx.known_songs and after.session_no == ctx.session_no


async def test_a_first_build_joined_after_a_write_still_shows_the_write(fs: VoiceFs, scheduled: Scheduled) -> None:
    """The build another request started read the rows before this request's own write."""
    started, release = asyncio.Event(), asyncio.Event()
    real = fs.query_documents

    async def slow(collection: str, *a: Any, **k: Any) -> list[Any]:
        rows = await real(collection, *a, **k)
        if collection == "user_songs" and not started.is_set():
            started.set()
            await release.wait()
        return rows

    fs.query_documents = slow  # type: ignore[method-assign]
    feedback = SongFeedbackService(fs, lambda _key: None)
    reader = Reader()
    first = asyncio.create_task(ctx_mod.build_context(fs, reader, feedback, USER, shared=True, catalog_run="r1"))
    await started.wait()
    mine = row(90001, session_would_sing="no")
    await fs.set_document("user_songs", f"{USER}:mine", mine)
    second = asyncio.create_task(ctx_mod.build_context(fs, reader, feedback, USER, catalog_run="r1"))
    await asyncio.sleep(0.05)
    release.set()
    await first
    assert len((await second).session_no) == 1


async def test_the_result_of_an_unsaved_profile_uses_the_snapshot(fs: VoiceFs, scheduled: Scheduled) -> None:
    """``recommend(profile=...)`` (a session's "songs that suit you") asked for fresh rows, twice per result."""
    calls = 0
    real = ctx_mod.read_user_songs

    async def counted(*a: Any, **k: Any) -> Any:
        nonlocal calls
        calls += 1
        return await real(*a, **k)

    feedback = SongFeedbackService(fs, lambda _key: None)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ctx_mod, "read_user_songs", counted)
        mp.setattr("backend.services.recs_v2.service._rank", lambda *_: [])
        recs = RecommendationServiceV2(fs, Store(), feedback)
        from backend.services.voice_profile_service import VoiceProfileOut

        profile = VoiceProfileOut.model_validate(
            {"low_midi": 45, "high_midi": 69, "comfort_low": 50, "comfort_high": 62, "voice_type": "baritone",
             "voice_type_between": None, "register": None, "confidence": "low", "method": "session",
             "evidence_count": 3, "session_id": "s", "measured_at": T0, "updated_at": T0}
        )  # fmt: skip
        for sort in ("best", "fit"):
            await recs.recommend(User(id=USER), RecFilters(singable=True), sort, profile=profile)
    assert calls == 0 and fs.full_reads == 1


async def test_a_write_the_snapshot_never_heard_of_is_still_seen(
    fs: VoiceFs, scheduled: Scheduled, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row committed but reporting it to the snapshot failed: an exact read must not trust the snapshot."""
    monkeypatch.setattr(fss, "_unmarked", {})
    monkeypatch.setattr(fss, "MARKER_BACKOFF_S", 0)
    feedback, reader = SongFeedbackService(fs, lambda _key: None), Reader()

    async def context() -> Any:
        return await ctx_mod.build_context(fs, reader, feedback, USER, catalog_run="r1")

    await context()
    down = True

    async def update_meta(user_id: str, data: dict[str, Any]) -> None:
        if down:
            raise RuntimeError("unavailable")
        fs._c(META)[user_id].update({"rev": 99, "stale": data["stale"], "dirty_ids": []})

    monkeypatch.setattr(fs, "_update_snapshot_meta", update_meta)
    monkeypatch.setattr(
        fs, "_mark_user_songs_snapshot", lambda ids: FirestoreService._mark_user_songs_snapshot(fs, ids)
    )
    await fs.set_document("user_songs", f"{USER}:lost", row(90001, session_would_sing="no"))
    assert fs.docs[META][USER]["stale"] is False  # the snapshot looks current...
    assert len((await context()).session_no) == 1  # ...but isn't trusted

    down = False
    assert len((await context()).session_no) == 1
    assert fs.docs[META][USER]["stale"] is True and scheduled == [USER]  # now every instance knows
    assert fss._unmarked == {}


# ------------------------------------------------------------------ the personal pool


def _pool(fs: VoiceFs, voice_store: VoiceDataStore, store: Any = None) -> vps.VoicePoolService:
    feedback = SongFeedbackService(fs, lambda _key: None)
    settings = BackendSettings(environment="development", google_cloud_project="test-project")
    return vps.VoicePoolService(fs, voice_store, store or Store(), feedback, settings)


async def test_pool_status_and_request_do_not_read_every_row_each_time(
    fs: VoiceFs, voice_store: VoiceDataStore, scheduled: Scheduled
) -> None:
    pool, user = _pool(fs, voice_store), User(id=USER, email=EMAIL)
    want = sum(1 + i % 50 for i in range(HEAVY_ROWS))
    first = await pool.status(user)
    again = await pool.status(user)
    assert (first.listens, first.songs_with_plays) == (again.listens, again.songs_with_plays) == (want, HEAVY_ROWS)
    assert fs.full_reads == 1
    with pytest.raises(vps.NothingToAddError):  # the stand-in catalog has no community versions
        await pool.request(user)
    assert fs.full_reads == 1


async def test_pool_picks_are_the_same_from_the_snapshot_and_the_rows(fs: VoiceFs, scheduled: Scheduled) -> None:
    fs._c("user_songs")[f"{USER}:kept"] = row(5, song_key="stored|key", playcount=777)
    reader = Reader()
    rows = await fs.query_documents("user_songs", filters=[("user_id", "==", USER)])
    plain = vps.listening_history(reader, rows)
    view = await ctx_mod.SNAPSHOTS.view(fs, reader, "r1", USER)
    assert view is not None and view.history == plain
    assert plain.playcounts["stored|key"] == 777  # keyed as build_context keys known songs


async def test_a_small_users_pool_status_reads_only_the_fields_it_needs(voice_store: VoiceDataStore) -> None:
    fs, selects = VoiceFs(), []
    seed(fs, 3)
    real = fs.query_documents

    async def spy(collection: str, *a: Any, **k: Any) -> list[Any]:
        if collection == "user_songs":
            selects.append(k.get("select"))
        return await real(collection, *a, **k)

    fs.query_documents = spy  # type: ignore[method-assign]
    USER_SONGS._entries.clear()
    out = await _pool(fs, voice_store).status(User(id=USER, email=EMAIL))
    assert (out.listens, out.songs_with_plays, out.eligible) == (6, 3, False)
    assert selects == [USER_SONGS_FIELDS]


class Cold:
    """catalog.db isn't loaded; ``require`` may load it inside the request, which takes many seconds."""

    run = None
    reader = None
    required = 0

    def require(self) -> Any:
        self.required += 1
        raise CatalogUnavailable("warming_up")


async def test_pool_status_never_waits_for_the_catalog(voice_store: VoiceDataStore) -> None:
    fs, cold = VoiceFs(), Cold()
    seed(fs, 3)
    USER_SONGS._entries.clear()
    assert (await _pool(fs, voice_store, cold).status(User(id=USER, email=EMAIL))).listens == 6
    assert cold.required == 0


async def test_a_user_who_is_not_eligible_hears_so_even_while_the_catalog_warms_up(voice_store: VoiceDataStore) -> None:
    fs, cold = VoiceFs(), Cold()
    seed(fs, 3)
    USER_SONGS._entries.clear()
    pool = _pool(fs, voice_store, cold)
    with pytest.raises(vps.NotEligibleError):
        await pool.request(User(id=USER, email=EMAIL))
    assert cold.required == 0
    with pytest.raises(CatalogUnavailable):
        await pool.request(User(id=USER, email=EMAIL, is_admin=True))


async def test_the_queue_is_checked_in_chunks_until_enough_songs_are_found(
    fs: VoiceFs, voice_store: VoiceDataStore, scheduled: Scheduled
) -> None:
    """A big library has thousands of candidates; a request needs 20."""
    reader = Reader()
    reader.community_songs = lambda keys: {k: tuple(k.split("|")) for k in keys}
    asked: list[int] = []
    real = fs.get_many

    async def spy(collection: str, ids: list[str]) -> dict[str, dict[str, Any]]:
        if collection == vps.FETCH_COLLECTION:
            asked.append(len(ids))
        return await real(collection, ids)

    fs.get_many = spy  # type: ignore[method-assign]
    out = await _pool(fs, voice_store, Store(reader)).request(User(id=USER, email=EMAIL))
    assert len(out.songs) == 20
    assert sum(asked) <= vps.QUEUE_CHECK_CHUNK

    # the first chunk all queued: goes on to the next
    asked.clear()
    for d in list(fs._c(vps.FETCH_COLLECTION)):
        assert fs._c(vps.FETCH_COLLECTION)[d]["source"] == "personal"
    second = await _pool(fs, voice_store, Store(reader)).request(User(id=USER, email=EMAIL, is_admin=True))
    assert len(second.songs) == 20 and not set(second.songs) & set(out.songs)
