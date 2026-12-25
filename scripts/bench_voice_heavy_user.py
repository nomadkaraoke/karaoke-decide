#!/usr/bin/env python
"""Benchmark a heavy user's voice session and "Analyse my music" against the Firestore emulator.

    FIRESTORE_EMULATOR_HOST=127.0.0.1:8080 GOOGLE_CLOUD_PROJECT=bench-heavy \\
      PYTHONPATH=. python scripts/bench_voice_heavy_user.py --rows 50000 --catalog-dir .local-stack/catalog \\
      --index-dir .local-stack/song-index

Seeds ``bench_heavy_user``'s synthetic user (and ``--artists`` ``user_artists``), then plays a session (next,
attempt, next, ...) on a pool of ``--pool`` songs, its result and the personal-pool status. Prints each call's
time, its slowest stages (they overlap: stages run concurrently and nest) and how many whole-collection
``user_songs`` reads it made.
Exits non-zero when a warm ``next`` is over budget. Refuses to run without the emulator: it writes.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import os
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_heavy_user import USER_ID, seed  # noqa: E402

BUDGET_NEXT_S = 2.0


STAGES: dict[str, float] = {}


def staged(owner: Any, name: str, label: str | None = None) -> None:
    """Add up the time spent in ``owner.name`` under ``label``."""
    fn = getattr(owner, name)
    label = label or name.strip("_")

    def add(started: float) -> None:
        STAGES[label] = STAGES.get(label, 0.0) + time.perf_counter() - started

    if asyncio.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def timed_async(*a: Any, **k: Any) -> Any:
            started = time.perf_counter()
            try:
                return await fn(*a, **k)
            finally:
                add(started)

        setattr(owner, name, timed_async)
        return

    @functools.wraps(fn)
    def timed(*a: Any, **k: Any) -> Any:
        started = time.perf_counter()
        try:
            return fn(*a, **k)
        finally:
            add(started)

    setattr(owner, name, timed)


def stage_all() -> None:
    from backend.services import user_songs_snapshot as uss
    from backend.services import voice_session_service as vss
    from backend.services.recs_v2 import context
    from backend.services.recs_v2 import service as recs

    staged(uss.UserSongsSnapshots, "_read_shards", "read+decode shards")
    for owner, name in (
        (uss, "decode_shards"), (uss, "derive_rows"), (uss, "summarize"), (uss.UserSongsSnapshots, "view"),
        (vss, "build_context"), (recs, "build_context"), (recs, "_rank"), (vss, "build_candidates"),
        (vss, "choose_next"), (vss, "rebuild_state"), (vss, "pool_index"), (vss, "_taste"),
        (vss.VoiceSessionService, "_offer"), (context, "_user_doc"),
    ):  # fmt: skip
        staged(owner, name)


def grow_pool(db: Path, songs: int) -> None:
    """Copy the fixture voice.db's songs (new keys, slightly different ranges) until it offers ``songs``."""
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    have = [r["song_key"] for r in con.execute("SELECT song_key FROM pool")]
    for i in range(len(have), songs):
        src = have[i % len(have)]
        for table in ("pool", "analysis", "versions"):
            for r in con.execute(f"SELECT * FROM {table} WHERE song_key = ?", (src,)).fetchall():
                row = {**dict(r), "song_key": f"{src} {i}"}
                if "video_id" in row:
                    row["video_id"] = f"{row['video_id']}x{i}"
                for f in ("low", "high", "p10", "p50", "p90"):
                    if row.get(f) is not None:
                        row[f] += (i % 50) / 50
                marks = ", ".join("?" * len(row))
                con.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))
    con.commit()
    con.close()


async def seed_artists(fs: Any, n: int) -> None:
    if await fs.count_documents("user_artists", filters=[("user_id", "==", USER_ID)]) == n:
        return
    docs = {
        f"{USER_ID}:lastfm:{i}": {
            "user_id": USER_ID, "source": "lastfm", "artist_name": f"Bench Artist {i:05d}", "rank": i + 1,
            "artist_id": f"bench-artist-{i}", "artist_mbid": f"00000000-0000-0000-0000-{i:012d}",
            "genres": ["invented pop", "invented rock", "invented soul"], "popularity": i % 100,
            "playcount": 1 + i % 900, "time_range": "overall", "created_at": "2026-12-25T00:00:00+00:00",
            "updated_at": "2026-12-25T00:00:00+00:00",
        }
        for i in range(n)
    }  # fmt: skip
    await fs.batch_set("user_artists", docs)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=50_000)
    parser.add_argument("--songs", type=int, default=4)
    parser.add_argument("--artists", type=int, default=5_400)
    parser.add_argument("--pool", type=int, default=820)
    parser.add_argument("--catalog-dir", required=True)
    parser.add_argument("--index-dir", required=True)
    args = parser.parse_args()
    if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
        print("FIRESTORE_EMULATOR_HOST is not set: refusing to seed anything but the emulator", file=sys.stderr)
        return 2

    from backend.config import BackendSettings
    from backend.models.voice_session import AttemptIn, SessionSetup
    from backend.services.firestore_service import FirestoreService
    from backend.services.recs_v2.service import RecommendationServiceV2
    from backend.services.song_feedback_service import SongFeedbackService
    from backend.services.voice_data_store import VoiceDataStore
    from backend.services.voice_pool_service import VoicePoolService
    from backend.services.voice_profile_service import VoiceProfileService
    from backend.services.voice_session_service import VoiceSessionService
    from karaoke_decide.catalog.reader import CatalogReader
    from karaoke_decide.core.models import User
    from karaoke_decide.voice_pool import fixtures

    class CountingFirestore(FirestoreService):
        full_reads = 0

        async def query_documents(self, collection: str, *a: Any, **k: Any) -> list[dict[str, Any]]:  # type: ignore[override]
            started = time.perf_counter()
            rows = await super().query_documents(collection, *a, **k)
            label = f"query {collection}"
            STAGES[label] = STAGES.get(label, 0.0) + time.perf_counter() - started
            if collection == "user_songs" and len(rows) >= args.rows:
                self.full_reads += 1
            return rows

    stage_all()

    settings = BackendSettings()
    fs = CountingFirestore(settings)
    await seed(fs, args.rows)
    await seed_artists(fs, args.artists)
    await fs.set_document("decide_users", USER_ID, {"user_id": USER_ID, "email": "bench@example.com"})
    reader = CatalogReader(Path(args.catalog_dir) / "catalog.db", Path(args.index_dir) / "availability.db")

    class Store:
        run = "bench"

        @property
        def reader(self) -> CatalogReader:
            return reader

        def require(self) -> CatalogReader:
            return reader

    voice = VoiceDataStore()
    voice_db = fixtures.build(Path(tempfile.mkdtemp()))
    grow_pool(voice_db, args.pool)
    voice.load(BackendSettings(voice_local_dir=str(voice_db.parent)))
    feedback = SongFeedbackService(fs, lambda _key: None)
    recs = RecommendationServiceV2(fs, Store(), feedback)
    sessions = VoiceSessionService(fs, voice, Store(), feedback, VoiceProfileService(fs), recs)  # type: ignore[arg-type]
    pool = VoicePoolService(fs, voice, Store(), feedback, settings)  # type: ignore[arg-type]
    user = User(id=USER_ID, email="bench@example.com")

    async def timed(name: str, work: Any) -> tuple[Any, float]:
        STAGES.clear()
        reads, started = fs.full_reads, time.perf_counter()
        out = await work
        took = time.perf_counter() - started
        print(f"{name:28s} {took:7.2f} s  {fs.full_reads - reads} full reads")
        for label, spent in sorted(STAGES.items(), key=lambda kv: -kv[1]):
            if spent >= 0.05:
                print(f"    {label:28s} {spent:6.2f} s")
        return out, took

    await timed("personal-pool status", pool.status(user))
    setup = SessionSetup(posture="standing", warmth="warm", record=False, headphones=True)
    sid = (await timed("create session", sessions.create(user, setup)))[0].session_id
    nexts: list[float] = []
    for n in range(args.songs):
        song, took = await timed(f"next {n + 1}", sessions.next_song(user, sid))
        nexts.append(took)
        at = datetime.now(UTC) + timedelta(minutes=5 * n)
        body = AttemptIn.model_validate(
            {
                "song_key": song.song_key,
                "video_id": song.version.video_id,
                "started_at": at,
                "ended_at": at + timedelta(minutes=3),
                "stopped_early": False,
                "quiz": {"feel": "loved", "position": "comfortable", "knew": "well"},
            }
        )
        await timed(f"attempt {n + 1}", sessions.add_attempt(user, sid, body))
    await timed("result", sessions.result(user, sid))
    await timed("personal-pool status again", pool.status(user))
    warm = max(nexts[1:] or nexts)
    print(f"slowest warm next {warm:.2f} s, budget {BUDGET_NEXT_S:.1f} s")
    return 0 if warm <= BUDGET_NEXT_S else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
