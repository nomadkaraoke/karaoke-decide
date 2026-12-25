"""/api/test/* local-stack support routes: mounted only with DECIDE_TEST_API, never in production."""

from __future__ import annotations

import hashlib
import io
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.api.deps import get_catalog_store_dep, get_current_user, get_firestore, get_voice_store
from backend.api.routes.admin_voice import get_recordings_bucket
from backend.config import BackendSettings
from backend.services.voice_data_store import VoiceDataUnavailable
from backend.services.voice_pool_service import HISTORY_LISTENS
from backend.services.voice_recording_service import LocalBucket, user_prefix
from backend.tests.recs_v2.conftest import catalog_dir, reader  # noqa: F401  (fixtures)
from backend.tests.recs_v2.test_personas import _rock_artists
from karaoke_decide.catalog import fixtures as catalog_fixtures
from karaoke_decide.catalog.reader import CatalogReader
from karaoke_decide.core.models import User
from karaoke_decide.voice_pool import fixtures as voice_fixtures

EMAIL = "Maestro@Example.com"
EMAIL_HASH = hashlib.sha256(EMAIL.lower().encode()).hexdigest()


class FakeFirestore:
    """In-memory Firestore covering the calls the test API and recs v2 make."""

    def __init__(self) -> None:
        self.cols: dict[str, dict[str, dict[str, Any]]] = {}

    async def get_document(self, col: str, doc_id: str) -> dict[str, Any] | None:
        d = self.cols.get(col, {}).get(doc_id)
        return None if d is None else {"id": doc_id, **d}

    async def set_document(self, col: str, doc_id: str, data: dict[str, Any], merge: bool = False) -> None:
        if merge:
            self.cols.setdefault(col, {}).setdefault(doc_id, {}).update(data)
        else:
            self.cols.setdefault(col, {})[doc_id] = dict(data)

    async def create_document(self, col: str, doc_id: str, data: dict[str, Any]) -> bool:
        if doc_id in self.cols.get(col, {}):
            return False
        self.cols.setdefault(col, {})[doc_id] = dict(data)
        return True

    async def update_document(self, col: str, doc_id: str, data: dict[str, Any]) -> None:
        self.cols[col][doc_id].update(data)

    async def delete_document(self, col: str, doc_id: str) -> None:
        self.cols.get(col, {}).pop(doc_id, None)

    async def batch_set(self, col: str, docs: dict[str, dict[str, Any]], merge: bool = False) -> None:
        for doc_id, data in docs.items():
            await self.set_document(col, doc_id, data, merge=merge)

    async def run_transaction(self, fn: Any) -> Any:
        writes: list[tuple[str, str, dict[str, Any] | None]] = []
        cols = self.cols

        class Txn:
            async def get(self, col: str, doc_id: str) -> dict[str, Any] | None:
                d = cols.get(col, {}).get(doc_id)
                return None if d is None else dict(d)

            def set(self, col: str, doc_id: str, data: dict[str, Any]) -> None:
                writes.append((col, doc_id, dict(data)))

            def delete(self, col: str, doc_id: str) -> None:
                writes.append((col, doc_id, None))

        result = await fn(Txn())
        for col, doc_id, data in writes:
            if data is None:
                cols.get(col, {}).pop(doc_id, None)
            else:
                cols.setdefault(col, {})[doc_id] = data
        return result

    async def batch_delete(self, col: str, doc_ids: list[str]) -> None:
        for doc_id in doc_ids:
            await self.delete_document(col, doc_id)

    async def query_documents(
        self,
        col: str,
        filters: list[tuple[str, str, Any]] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        rows = [
            {"id": i, **d}
            for i, d in self.cols.get(col, {}).items()
            if all(_matches(d, f, op, v) for f, op, v in filters or [])
        ]
        rows = rows[offset or 0 :]
        return rows[:limit] if limit else rows

    async def count_documents(self, col: str, filters: list[tuple[str, str, Any]] | None = None) -> int:
        return len(await self.query_documents(col, filters=filters))


def _matches(doc: dict[str, Any], field: str, op: str, value: Any) -> bool:
    if op == "array_contains":
        return value in (doc.get(field) or [])
    return bool(doc.get(field) == value)


def _app_with(monkeypatch: pytest.MonkeyPatch, *, flag: bool, environment: str) -> TestClient:
    settings = BackendSettings(environment=environment, decide_test_api=flag, google_cloud_project="test-project")  # type: ignore[arg-type]
    monkeypatch.setattr(main, "get_backend_settings", lambda: settings)
    return TestClient(main.create_app())


@pytest.fixture
def fs() -> FakeFirestore:
    return FakeFirestore()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, fs: FakeFirestore) -> Iterator[TestClient]:
    c = _app_with(monkeypatch, flag=True, environment="development")
    c.app.dependency_overrides[get_firestore] = lambda: fs  # type: ignore[attr-defined]
    yield c
    c.app.dependency_overrides.clear()  # type: ignore[attr-defined]


def test_not_mounted_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _app_with(monkeypatch, flag=False, environment="development")
    assert c.post("/api/test/profile/reset", json={"email": EMAIL}).status_code == 404
    assert c.get("/api/test/profile", params={"email": EMAIL}).status_code == 404


def test_not_mounted_in_production_even_with_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _app_with(monkeypatch, flag=True, environment="production")
    assert c.post("/api/test/profile/seed", json={"email": EMAIL}).status_code == 404
    assert c.post("/api/test/profile/reset", json={"email": EMAIL}).status_code == 404
    assert c.get("/api/test/profile", params={"email": EMAIL}).status_code == 404


def test_flag_parses_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECIDE_TEST_API", "1")
    assert BackendSettings().decide_test_api is True


SEED = {
    "email": EMAIL,
    "genres": ["rock", "pop"],
    "decades": ["1990s"],
    "energy": "high",
    "artists": [{"name": "Invented Band", "affinity": "love"}, {"name": "Other Act", "affinity": "like"}],
    "loved": ["invented band|first song"],
    "hidden": ["other act|second song"],
}


def test_seed_then_read(client: TestClient, fs: FakeFirestore) -> None:
    r = client.post("/api/test/profile/seed", json=SEED)
    assert r.status_code == 200
    user_id = r.json()["user_id"]
    assert user_id.startswith("user_")
    assert fs.cols["decide_users"][EMAIL_HASH]["user_id"] == user_id

    body = client.get("/api/test/profile", params={"email": EMAIL}).json()
    assert body == {
        "user_id": user_id,
        "quiz_completed": True,
        "genres": ["rock", "pop"],
        "decades": ["1990s"],
        "energy": "high",
        "artists": [{"name": "Invented Band", "affinity": "love"}, {"name": "Other Act", "affinity": "like"}],
        "loved": ["invented band|first song"],
        "hidden": ["other act|second song"],
        "voice_profile": None,
    }


def test_seed_is_idempotent_and_replaces(client: TestClient) -> None:
    first = client.post("/api/test/profile/seed", json=SEED).json()["user_id"]
    second = client.post("/api/test/profile/seed", json={"email": EMAIL, "quiz_completed": False}).json()["user_id"]
    assert first == second
    body = client.get("/api/test/profile", params={"email": EMAIL}).json()
    assert body["quiz_completed"] is False
    assert (body["genres"], body["artists"], body["loved"], body["hidden"], body["energy"]) == ([], [], [], [], None)


def test_read_unknown_email_is_empty_profile(client: TestClient) -> None:
    body = client.get("/api/test/profile", params={"email": "nobody@example.com"}).json()
    assert body["user_id"] is None
    assert body["quiz_completed"] is False
    assert body["artists"] == []


def test_reset_clears(client: TestClient, fs: FakeFirestore) -> None:
    user_id = client.post("/api/test/profile/seed", json=SEED).json()["user_id"]
    fs.cols.setdefault("user_artists", {})[f"{user_id}:x"] = {"user_id": user_id, "artist_name": "X"}
    fs.cols.setdefault("user_songs", {})[f"{user_id}:s1"] = {"user_id": user_id, "source": "quiz"}
    fs.cols.setdefault("quiz_progress", {})[user_id] = {"user_id": user_id}
    fs.cols["user_songs"]["someone_else:s1"] = {"user_id": "someone_else"}

    assert client.post("/api/test/profile/reset", json={"email": EMAIL}).status_code == 204

    assert EMAIL_HASH not in fs.cols["decide_users"]
    assert not fs.cols.get("user_artists")
    assert not fs.cols.get("user_hidden_songs")
    assert not fs.cols.get("quiz_progress")
    assert list(fs.cols["user_songs"]) == ["someone_else:s1"]
    body = client.get("/api/test/profile", params={"email": EMAIL}).json()
    assert body["user_id"] is None


def test_reset_unknown_email_is_noop(client: TestClient) -> None:
    assert client.post("/api/test/profile/reset", json={"email": "nobody@example.com"}).status_code == 204


def test_seeded_profile_drives_v2(client: TestClient, fs: FakeFirestore, reader: CatalogReader) -> None:  # noqa: F811
    class Store:
        run = "fixture-run"

        def require(self) -> CatalogReader:
            return reader

    artists = _rock_artists(reader, 2)
    seed = {
        "email": EMAIL,
        "genres": ["rock"],
        "decades": ["1990s"],
        "energy": "high",
        "artists": [{"name": a.name, "affinity": "love"} for a in artists.values()],
    }
    user_id = client.post("/api/test/profile/seed", json=seed).json()["user_id"]
    app = client.app
    app.dependency_overrides[get_current_user] = lambda: User(id=user_id)  # type: ignore[attr-defined]
    app.dependency_overrides[get_catalog_store_dep] = lambda: Store()  # type: ignore[attr-defined]

    r = client.get("/api/my/recommendations/v2")
    assert r.status_code == 200
    body = r.json()
    assert body["has_profile"] is True
    assert "artists_you_love" in [s["id"] for s in body["sections"]]


def test_read_karaoke_log(client: TestClient, fs: FakeFirestore) -> None:
    user_id = client.post("/api/test/profile/seed", json={"email": EMAIL}).json()["user_id"]
    log = fs.cols.setdefault("karaoke_log", {})
    log[f"{user_id}:kj_1"] = {
        "id": "kj_1",
        "user_id": user_id,
        "email_hash": EMAIL_HASH,
        "source": "kjbox",
        "state": "sung",
        "artist": "Invented Band",
        "title": "First Song",
        "song_key": "invented band|first song",
        "song_key_status": "resolved",
        "updated_at": "2026-10-21T21:00:00+00:00",
        "survey": {"feel": "great"},
        "counted": {"collection": "user_songs", "doc_id": "x"},
    }
    log[f"{user_id}:app_2"] = {
        "id": "app_2",
        "user_id": user_id,
        "source": "app",
        "state": "sung",
        "artist": "Other Act",
        "title": "Second Song",
        "song_key_status": "unresolved",
        "deleted": True,
        "updated_at": "2026-10-21T22:00:00+00:00",
    }
    log["someone_else:kj_1"] = {"id": "kj_1", "user_id": "someone_else", "source": "kjbox", "state": "sung"}
    fs.cols.setdefault("user_songs", {})[f"{user_id}:sk:1"] = {
        "user_id": user_id,
        "song_key": "invented band|first song",
        "artist": "Invented Band",
        "title": "First Song",
        "source": "karaoke_log",
        "times_sung": 1,
        "last_sung_at": "2026-10-21T21:00:00+00:00",
    }
    fs.cols.setdefault("user_karaoke_unresolved", {})[f"{user_id}:u1"] = {
        "user_id": user_id,
        "artist": "Other Act",
        "title": "Second Song",
        "times_sung": 1,
    }

    body = client.get("/api/test/karaoke-log", params={"email": EMAIL.upper()}).json()
    assert body["user_id"] == user_id
    assert [(e["id"], e["deleted"]) for e in body["entries"]] == [("app_2", True), ("kj_1", False)]
    assert body["entries"][1]["survey"]["feel"] == "great"
    assert body["sung"] == [
        {
            "song_key": "invented band|first song",
            "artist": "Invented Band",
            "title": "First Song",
            "times_sung": 1,
            "last_sung_at": "2026-10-21T21:00:00+00:00",
            "source": "karaoke_log",
        }
    ]
    assert body["unresolved"] == [{"artist": "Other Act", "title": "Second Song", "times_sung": 1}]

    empty = client.get("/api/test/karaoke-log", params={"email": "nobody@example.com"}).json()
    assert empty == {"user_id": None, "entries": [], "sung": [], "unresolved": []}

    assert client.post("/api/test/profile/reset", json={"email": EMAIL}).status_code == 204
    assert list(fs.cols["karaoke_log"]) == ["someone_else:kj_1"]
    assert not fs.cols["user_karaoke_unresolved"]


# ---------------------------------------------------------------------------------------------
# Voice session: /api/test/voice/{sessions,recordings,reset}
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def voice_client(
    monkeypatch: pytest.MonkeyPatch, fs: FakeFirestore, tmp_path: Path
) -> Iterator[tuple[TestClient, LocalBucket]]:
    bucket = LocalBucket(tmp_path / "recordings")
    c = _app_with(monkeypatch, flag=True, environment="development")
    c.app.dependency_overrides[get_firestore] = lambda: fs  # type: ignore[attr-defined]
    c.app.dependency_overrides[get_recordings_bucket] = lambda: bucket  # type: ignore[attr-defined]
    yield c, bucket
    c.app.dependency_overrides.clear()  # type: ignore[attr-defined]


def _seed_voice_user(c: TestClient, fs: FakeFirestore, bucket: LocalBucket) -> str:
    user_id = c.post("/api/test/profile/seed", json=SEED).json()["user_id"]
    other = "someone_else"
    fs.cols["voice_sessions"] = {
        "s1": {"user_id": user_id, "state": "done", "done_reason": "enough"},
        "s2": {"user_id": user_id, "state": "active"},
        "sx": {"user_id": other, "state": "active"},
    }
    fs.cols["voice_attempts"] = {
        "s1:1": {"user_id": user_id, "session_id": "s1", "n": 1},
        "s1:2": {"user_id": user_id, "session_id": "s1", "n": 2, "recording_id": "r1"},
        "sx:1": {"user_id": other, "session_id": "sx", "n": 1},
    }
    name = f"{user_prefix(user_id)}s1/2.webm"
    bucket.blob(name).upload_from_file(io.BytesIO(b"synthetic"))
    fs.cols["voice_recordings"] = {
        "r1": {"user_id": user_id, "gcs_path": name},
        "rx": {"user_id": other, "gcs_path": f"{user_prefix(other)}sx/1.webm"},
    }
    fs.cols["voice_labels"] = {"l1": {"user_id": user_id, "song_key": "a|b"}, "lx": {"user_id": other}}
    fs.cols["voice_recording_purges"] = {user_id: {"purged_at": "2026-10-01T00:00:00+00:00"}}
    fs.cols.setdefault("user_songs", {}).update(
        {
            f"{user_id}:only": {"user_id": user_id, "source": "voice_session", "sources": ["voice_session"]},
            f"{user_id}:mixed": {
                "user_id": user_id,
                "source": "spotify_export",
                "sources": ["spotify_export", "voice_session"],
                "times_sung": 1,
                "session_feel": "loved",
                "session_would_sing": True,
                "session_key_hint": "down",
                "session_tags": ["fun"],
                "vocal_comfort": "easy",
            },
            f"{user_id}:plain": {"user_id": user_id, "source": "quiz", "sources": ["quiz"]},
            f"{other}:only": {"user_id": other, "source": "voice_session", "sources": ["voice_session"]},
        }
    )
    return str(user_id)


def test_voice_test_api_not_mounted_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for flag, env in ((False, "development"), (True, "production")):
        c = _app_with(monkeypatch, flag=flag, environment=env)
        assert c.get("/api/test/voice/sessions", params={"email": EMAIL}).status_code == 404
        assert c.get("/api/test/voice/recordings", params={"email": EMAIL}).status_code == 404
        assert c.post("/api/test/voice/reset", json={"email": EMAIL}).status_code == 404


def test_voice_sessions_and_recordings_read(voice_client: tuple[TestClient, LocalBucket], fs: FakeFirestore) -> None:
    c, bucket = voice_client
    _seed_voice_user(c, fs, bucket)
    rows = {r["session_id"]: r for r in c.get("/api/test/voice/sessions", params={"email": EMAIL}).json()}
    assert rows == {
        "s1": {"session_id": "s1", "state": "done", "attempts": 2, "done_reason": "enough"},
        "s2": {"session_id": "s2", "state": "active", "attempts": 0, "done_reason": None},
    }
    assert c.get("/api/test/voice/recordings", params={"email": EMAIL}).json() == {"count": 1}


def test_voice_reads_for_unknown_email_are_empty(voice_client: tuple[TestClient, LocalBucket]) -> None:
    c, _ = voice_client
    assert c.get("/api/test/voice/sessions", params={"email": "nobody@example.com"}).json() == []
    assert c.get("/api/test/voice/recordings", params={"email": "nobody@example.com"}).json() == {"count": 0}
    assert c.post("/api/test/voice/reset", json={"email": "nobody@example.com"}).status_code == 204


def test_voice_reset_clears_everything(voice_client: tuple[TestClient, LocalBucket], fs: FakeFirestore) -> None:
    c, bucket = voice_client
    user_id = _seed_voice_user(c, fs, bucket)

    assert c.post("/api/test/voice/reset", json={"email": EMAIL}).status_code == 204

    assert list(fs.cols["voice_sessions"]) == ["sx"]
    assert list(fs.cols["voice_attempts"]) == ["sx:1"]
    assert list(fs.cols["voice_recordings"]) == ["rx"]
    assert list(fs.cols["voice_labels"]) == ["lx"]
    assert not fs.cols["voice_recording_purges"]  # a fresh run may upload again
    assert [b.name for b in bucket.list_blobs()] == []
    assert c.get("/api/test/voice/sessions", params={"email": EMAIL}).json() == []
    assert c.get("/api/test/voice/recordings", params={"email": EMAIL}).json() == {"count": 0}

    songs = fs.cols["user_songs"]
    assert f"{user_id}:only" not in songs  # only source was voice_session: row deleted
    assert "someone_else:only" in songs  # another user's row is untouched
    assert songs[f"{user_id}:plain"] == {"user_id": user_id, "source": "quiz", "sources": ["quiz"]}
    mixed = songs[f"{user_id}:mixed"]  # imported row survives: session fields and the source label go
    assert mixed["source"] == "spotify_export"
    assert mixed["sources"] == ["spotify_export"]
    assert not [k for k in mixed if k.startswith("session_")]
    assert mixed["times_sung"] == 1


def test_voice_reset_mixed_row_whose_source_is_voice_session(
    voice_client: tuple[TestClient, LocalBucket], fs: FakeFirestore
) -> None:
    c, bucket = voice_client
    user_id = _seed_voice_user(c, fs, bucket)
    fs.cols["user_songs"][f"{user_id}:mixed"]["source"] = "voice_session"
    c.post("/api/test/voice/reset", json={"email": EMAIL})
    mixed = fs.cols["user_songs"][f"{user_id}:mixed"]
    assert mixed["source"] == "spotify_export" and mixed["sources"] == ["spotify_export"]


def test_reset_clears_playlists(client: TestClient, fs: FakeFirestore) -> None:
    user_id = client.post("/api/test/profile/seed", json=SEED).json()["user_id"]
    fs.cols.setdefault("playlists", {})["pl_mine12345"] = {"id": "pl_mine12345", "user_id": user_id, "items": []}
    fs.cols["playlists"]["pl_other1234"] = {"id": "pl_other1234", "user_id": "someone_else"}

    assert client.post("/api/test/profile/reset", json={"email": EMAIL}).status_code == 204

    assert list(fs.cols["playlists"]) == ["pl_other1234"]


def test_seed_karaoke_log(client: TestClient) -> None:
    entries = [
        {
            "id": "app_seed0001",
            "state": "sung",
            "artist": "Invented Band",
            "title": "First Song",
            "song_key": "invented band|first song",
            "times": 2,
            "origin": "backfill",
            "survey": {"feel": "great", "vibes": ["party"]},
        },
        {
            "id": "app_seed0002",
            "state": "sung",
            "artist": "Other Act",
            "title": "Second Song",
            "survey": {"feel": "bad", "reasons": ["too_hard"]},
        },
    ]
    resp = client.post("/api/test/karaoke-log/seed", json={"email": EMAIL, "entries": entries})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 2 and body["user_id"]

    got = client.get("/api/test/karaoke-log", params={"email": EMAIL}).json()
    assert got["user_id"] == body["user_id"]
    assert sorted(e["id"] for e in got["entries"]) == ["app_seed0001", "app_seed0002"]
    assert any(s["artist"] == "Invented Band" and s["times_sung"] == 2 for s in got["sung"])


def test_seed_karaoke_log_rejects_non_app_ids(client: TestClient) -> None:
    resp = client.post(
        "/api/test/karaoke-log/seed",
        json={"email": EMAIL, "entries": [{"id": "kj_1", "state": "sung", "artist": "A", "title": "B"}]},
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/test/karaoke-log/seed",
        json={"email": EMAIL, "entries": [{"id": "app_seed0003", "state": "sung", "artist": "A"}]},
    )
    assert resp.status_code == 400


def test_seed_history_creates_playable_recording(
    voice_client: tuple[TestClient, LocalBucket], fs: FakeFirestore
) -> None:
    c, bucket = voice_client
    quiz = {"feel": "loved", "position": "too_high", "knew": "well"}
    body = {
        "email": EMAIL,
        "sessions": [
            {"state": "done", "attempts": [{"song_key": "artist a|song a", "artist": "Artist A", "title": "Song A",
                                            "quiz": quiz, "recording": False}]},
            {
                "state": "done",
                "result_summary": {"voice_type": "baritone", "between": None, "confidence_label": "low", "top_p": 0.4,
                                   "low": 45, "high": 69, "comfort_low": 50, "comfort_high": 61, "attempts": 2,
                                   "evidence_attempts": 2, "profile_saved": False},
                "attempts": [
                    {"song_key": "artist b|song b", "artist": "Artist B", "title": "Song B", "quiz": quiz,
                     "pitch": {"voiced_s": 30, "held_count": 3, "held_low": 50, "held_high": 66, "p10": 52, "p50": 57,
                               "p90": 63}, "recording": True},
                    {"song_key": "artist c|song c", "artist": "Artist C", "title": "Song C", "quiz": quiz,
                     "recording": False, "excluded": True,
                     "note_labels": [{"t_start": 31, "t_end": 31.8, "midi": 69, "label": "falsetto", "source": "live"}]},
                ],
            },
        ],
    }  # fmt: skip
    r = c.post("/api/test/voice/seed-history", json=body)
    assert r.status_code == 200, r.text
    seeded = r.json()
    user_id = seeded["user_id"]
    first, second = seeded["sessions"]
    assert second["attempt_ids"] == [f"{second['session_id']}:1", f"{second['session_id']}:2"]
    (rid,) = second["recording_ids"]
    assert first["recording_ids"] == []
    assert [b.name for b in bucket.list_blobs()] == [f"{user_prefix(user_id)}{second['session_id']}/1.wav"]

    c.app.dependency_overrides[get_current_user] = lambda: User(id=user_id, email=EMAIL)  # type: ignore[attr-defined]
    history = c.get("/api/voice/history")
    assert history.status_code == 200, history.text
    sessions = history.json()["sessions"]
    assert [s["session_id"] for s in sessions] == [second["session_id"], first["session_id"]]  # newest first
    assert sessions[0]["result"]["voice_type"] == "baritone" and sessions[0]["result"]["session_id"] == rid[:-2]
    a1, a2 = sessions[0]["attempts"]
    assert a1["recording"]["recording_id"] == rid and a1["recording"]["content_type"] == "audio/wav"
    assert a2["excluded"] is True and a2["recording"] is None and a2["feel"] == "loved"
    assert (a1["falsetto_notes"], a2["falsetto_notes"]) == (0, 1)
    audio = c.get(f"/api/voice/recordings/{rid}/audio")
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    assert audio.content[:4] == b"RIFF" and len(audio.content) == a1["recording"]["bytes"]

    # seeding again replaces the user's voice history
    assert c.post("/api/test/voice/seed-history", json={"email": EMAIL, "sessions": []}).status_code == 200
    assert c.get("/api/voice/history").json() == {"sessions": []}
    assert list(bucket.list_blobs()) == []


# ---------------------------------------------------------------------------------------------
# Personal pool: /api/test/voice/reset clears it, /api/test/voice/personal-seed
# ---------------------------------------------------------------------------------------------


def test_voice_reset_clears_the_personal_pool(voice_client: tuple[TestClient, LocalBucket], fs: FakeFirestore) -> None:
    c, _ = voice_client
    user_id = c.post("/api/test/profile/seed", json=SEED).json()["user_id"]
    month = datetime.now(UTC).strftime("%Y-%m")
    fs.cols["voice_personal_batches"] = {"b1": {"user_id": user_id}, "bx": {"user_id": "someone_else"}}
    fs.cols["voice_personal_users"] = {user_id: {"last_batch_id": "b1"}, "someone_else": {"last_batch_id": "bx"}}
    fs.cols["voice_pool_fetch"] = {
        "p1": {"source": "personal", "batch_ids": ["b1"]},
        "p2": {"source": "personal", "batch_ids": ["bx"]},  # another run's: it would block this run's picks
        "s1": {"source": "shared"},
    }
    fs.cols["voice_personal_budget"] = {month: {"est_cost_usd": 0.5}, "2020-01": {"est_cost_usd": 1.0}}

    assert c.post("/api/test/voice/reset", json={"email": EMAIL}).status_code == 204

    assert list(fs.cols["voice_personal_batches"]) == ["bx"]
    assert list(fs.cols["voice_personal_users"]) == ["someone_else"]
    assert list(fs.cols["voice_pool_fetch"]) == ["s1"]
    assert list(fs.cols["voice_personal_budget"]) == ["2020-01"]


class _CommunityReader:
    """A catalog reader whose community songs are ``keys`` (the pool's rule, faked)."""

    def __init__(self, keys: set[str]) -> None:
        self.keys = keys

    def community_songs(self, song_keys: list[str]) -> dict[str, tuple[str, str]]:
        return {k: (k.split("|")[0].title(), k.split("|")[1].title()) for k in song_keys if k in self.keys}


class _Store:
    def __init__(self, catalog: Any) -> None:
        self._reader = catalog

    def require(self) -> Any:
        return self._reader


class _NoVoice:
    def require(self) -> Any:
        raise VoiceDataUnavailable("not loaded")


def _personal_seed_client(c: TestClient, community: set[str]) -> None:
    c.app.dependency_overrides[get_catalog_store_dep] = lambda: _Store(_CommunityReader(community))  # type: ignore[attr-defined]
    c.app.dependency_overrides[get_voice_store] = lambda: _NoVoice()  # type: ignore[attr-defined]


def test_personal_seed_writes_eligible_history(voice_client: tuple[TestClient, LocalBucket], fs: FakeFirestore) -> None:
    c, _ = voice_client
    free = sorted({s.song_key for s in catalog_fixtures._rows().songs} - voice_fixtures.pooled_song_keys())
    community = set(free[:3]) | set(voice_fixtures.pooled_song_keys())  # pooled songs never come back
    _personal_seed_client(c, community)
    user_id = c.post("/api/test/profile/seed", json=SEED).json()["user_id"]
    fs.cols["user_songs"][f"{user_id}:mine"] = {"user_id": user_id, "source": "quiz"}

    body = c.post("/api/test/voice/personal-seed", json={"email": EMAIL}).json()
    assert body["user_id"] == user_id
    assert body["songs"] == free[:3]
    assert body["listens"] >= HISTORY_LISTENS
    rows = [d for d in fs.cols["user_songs"].values() if d.get("source") == "lastfm"]
    assert sorted(r["song_key"] for r in rows) == free[:3]
    assert sum(r["playcount"] for r in rows) == body["listens"]

    # Again: the seed rows are replaced, not doubled; the user's other rows stay.
    c.post("/api/test/voice/personal-seed", json={"email": EMAIL})
    assert len([d for d in fs.cols["user_songs"].values() if d.get("source") == "lastfm"]) == 3
    assert f"{user_id}:mine" in fs.cols["user_songs"]


def test_personal_seed_409_without_candidates(voice_client: tuple[TestClient, LocalBucket]) -> None:
    c, _ = voice_client
    _personal_seed_client(c, set())
    r = c.post("/api/test/voice/personal-seed", json={"email": EMAIL})
    assert r.status_code == 409
    assert r.json()["detail"] == "no_personal_candidates"


def test_personal_seed_not_mounted_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for flag, env in ((False, "development"), (True, "production")):
        c = _app_with(monkeypatch, flag=flag, environment=env)
        assert c.post("/api/test/voice/personal-seed", json={"email": EMAIL}).status_code == 404


def test_seed_get_made_lists_fixture_songs_and_reset_clears_dismissals(
    client: TestClient,
    fs: FakeFirestore,
    reader: CatalogReader,  # noqa: F811
) -> None:
    class Store:
        run = "fixture-run"

        def require(self) -> CatalogReader:
            return reader

    songs = [
        {"artist": "Fixture Artist 01", "title": "Fixture Song 01-01", "loved": True},
        {"artist": "Fixture Artist 01", "title": "Fixture Song 01-02", "times_sung": 1},
    ]
    r = client.post("/api/test/get-made/seed", json={"email": EMAIL, "songs": songs})
    assert r.status_code == 200, r.text
    user_id, keys = r.json()["user_id"], r.json()["keys"]
    assert keys == ["fixture artist 01|fixture song 01 01", "fixture artist 01|fixture song 01 02"]
    assert not any(reader.has_karaoke_key(k) for k in keys)

    app = client.app
    app.dependency_overrides[get_current_user] = lambda: User(id=user_id)  # type: ignore[attr-defined]
    app.dependency_overrides[get_catalog_store_dep] = lambda: Store()  # type: ignore[attr-defined]
    got = client.get("/api/my/get-made").json()["items"]
    assert [(i["key"], i["why"]) for i in got[:2]] == [(keys[0], "saved"), (keys[1], "sung")]

    assert client.post(f"/api/my/get-made/{keys[0]}/dismiss").status_code == 204
    assert fs.cols["user_make_dismissed"]
    assert client.post("/api/test/profile/reset", json={"email": EMAIL}).status_code == 204
    assert not fs.cols["user_make_dismissed"]


CROWD_KEY = "fixture artist 02|fixture song 02/01"  # a '/' key: stored under its hashed doc id (R23)


def _crowd_url(key: str) -> str:
    from urllib.parse import quote

    return f"/api/songs/{quote(key, safe='')}/crowd"


def _baritone_viewer(client: TestClient) -> None:
    user_id = client.post("/api/test/profile/seed", json={"email": EMAIL}).json()["user_id"]
    profile = {
        "low_midi": 43,
        "high_midi": 67,
        "comfort_low": 45,
        "comfort_high": 64,
        "voice_type": "baritone",
        "register": None,
        "confidence": "high",
        "method": "mic",
        "measured_at": "2026-10-01T00:00:00Z",
    }
    r = client.post("/api/test/voice/seed", json={"email": EMAIL, "profile": profile})
    assert r.status_code == 204, r.text
    client.app.dependency_overrides[get_current_user] = lambda: User(id=user_id)  # type: ignore[attr-defined]


def test_crowd_seed_then_route_shows_figure(client: TestClient, fs: FakeFirestore) -> None:
    from backend.services.crowd_stats import CROWD_COLLECTION, crowd_doc_id

    _baritone_viewer(client)
    body = {
        "song_key": CROWD_KEY,
        "total": {"right": 5, "too_high": 1},
        "by_bucket": {"baritone": {"right": 5}},
        "crowd_pleaser_yes": 4,
    }
    r = client.post("/api/test/crowd/seed", json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {"song_key": CROWD_KEY, "doc_id": crowd_doc_id(CROWD_KEY)}
    doc = fs.cols[CROWD_COLLECTION][crowd_doc_id(CROWD_KEY)]
    assert doc["song_key"] == CROWD_KEY
    assert doc["total"] == {"too_low": 0, "right": 5, "too_high": 1}
    assert doc["by_bucket"] == {"baritone": {"too_low": 0, "right": 5, "too_high": 0}}
    assert (doc["crowd_pleaser_yes"], doc["crowd_pleaser_answered"]) == (4, 4)  # answered defaults to yes

    got = client.get(_crowd_url(CROWD_KEY)).json()
    assert got == {
        "singers": None,  # one singer outside the bucket: the overall figure would expose them
        "comfortable_share": None,
        "too_high_share": None,
        "too_low_share": None,
        "bucket": "baritone",
        "bucket_singers": 5,
        "bucket_comfortable_share": 1.0,
        "crowd_pleaser_share": None,  # 4 answered < 5
    }


def test_crowd_seed_below_threshold_is_hidden_and_explicit_answered(client: TestClient) -> None:
    _baritone_viewer(client)
    body = {
        "song_key": CROWD_KEY,
        "total": {"right": 3, "too_low": 1},
        "by_bucket": {"baritone": {"right": 3}},
        "crowd_pleaser_yes": 3,
        "crowd_pleaser_answered": 6,
    }
    assert client.post("/api/test/crowd/seed", json=body).status_code == 200
    got = client.get(_crowd_url(CROWD_KEY)).json()
    assert got == {**dict.fromkeys(got, None), "crowd_pleaser_share": 0.5}


def test_crowd_reset_deletes_the_doc_and_seed_replaces(client: TestClient, fs: FakeFirestore) -> None:
    from backend.services.crowd_stats import CROWD_COLLECTION, crowd_doc_id

    _baritone_viewer(client)
    other = "fixture artist 02|fixture song 02 02"
    for key in (CROWD_KEY, other):
        assert client.post("/api/test/crowd/seed", json={"song_key": key, "total": {"right": 9}}).status_code == 200
    assert client.post("/api/test/crowd/seed", json={"song_key": CROWD_KEY, "total": {"right": 5}}).status_code == 200
    assert fs.cols[CROWD_COLLECTION][crowd_doc_id(CROWD_KEY)]["total"]["right"] == 5  # a re-seed replaces
    assert client.get(_crowd_url(CROWD_KEY)).json()["singers"] == 5

    assert client.post("/api/test/crowd/reset", json={"song_key": CROWD_KEY}).status_code == 204
    assert crowd_doc_id(CROWD_KEY) not in fs.cols[CROWD_COLLECTION]
    assert crowd_doc_id(other) in fs.cols[CROWD_COLLECTION]  # only that one doc
    assert set(client.get(_crowd_url(CROWD_KEY)).json().values()) == {None}
    assert client.post("/api/test/crowd/reset", json={"song_key": CROWD_KEY}).status_code == 204  # idempotent


@pytest.mark.parametrize(
    "body",
    [
        {"song_key": "", "total": {"right": 5}},
        {"song_key": CROWD_KEY, "total": {"right": -1}},
        {"song_key": CROWD_KEY, "total": {"rightish": 5}},
        {"song_key": CROWD_KEY, "total": {"right": 5}, "by_bucket": {"countertenor": {"right": 5}}},
        {"song_key": CROWD_KEY, "total": {"right": 5}, "crowd_pleaser_yes": 3, "crowd_pleaser_answered": 2},
    ],
)
def test_crowd_seed_rejects_bad_bodies(client: TestClient, body: dict[str, Any]) -> None:
    assert client.post("/api/test/crowd/seed", json=body).status_code == 422


def test_crowd_test_api_not_mounted_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    for c in (
        _app_with(monkeypatch, flag=True, environment="production"),
        _app_with(monkeypatch, flag=False, environment="development"),
    ):
        assert c.post("/api/test/crowd/seed", json={"song_key": CROWD_KEY, "total": {"right": 5}}).status_code == 404
        assert c.post("/api/test/crowd/reset", json={"song_key": CROWD_KEY}).status_code == 404


@pytest.mark.parametrize(
    "total, by_bucket",
    [
        ({"right": 4}, {"baritone": {"right": 5}}),  # one bucket over total
        ({"right": 5, "too_high": 1}, {"baritone": {"too_high": 2}}),  # over on another answer key
        ({"right": 5}, {"baritone": {"right": 3}, "tenor": {"right": 3}}),  # each fits, the sum doesn't
        ({}, {"alto": {"too_low": 1}}),  # buckets with no total at all
    ],
)
def test_crowd_seed_rejects_buckets_above_total(
    client: TestClient, total: dict[str, int], by_bucket: dict[str, dict[str, int]]
) -> None:
    r = client.post("/api/test/crowd/seed", json={"song_key": CROWD_KEY, "total": total, "by_bucket": by_bucket})
    assert r.status_code == 422
    assert "include bucket votes in total" in r.text


def test_crowd_seed_accepts_buckets_equal_to_total(client: TestClient) -> None:
    body = {
        "song_key": CROWD_KEY,
        "total": {"right": 6},
        "by_bucket": {"baritone": {"right": 3}, "tenor": {"right": 3}},
    }
    assert client.post("/api/test/crowd/seed", json=body).status_code == 200


def test_voice_bucket_literal_matches_crowd_stats() -> None:
    from typing import get_args

    from backend.api.routes.test_support import VoiceBucket
    from backend.services.crowd_stats import VOICE_BUCKETS

    assert set(get_args(VoiceBucket)) == set(VOICE_BUCKETS)
