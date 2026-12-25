"""What a heavy user's next song may cost after an attempt: no artist re-read, no shard re-read, no unused summary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from backend.services import user_artists_cache as uac
from backend.services import user_songs_snapshot as uss
from backend.services.recs_v2 import context as ctx_mod
from backend.services.song_feedback_service import SongFeedbackService
from backend.services.user_songs_snapshot import UserSongsSnapshots
from backend.tests.test_user_songs_snapshot import USER, MemoryFs, Reader, Scheduled, row, seed
from karaoke_decide.voice_session.model import HYPOTHESES, SongDemand, likelihood_position
from karaoke_decide.voice_session.select import _POSITIONS, _answer_table

N = uac.MIN_CACHED


class Fs(MemoryFs):
    def __init__(self) -> None:
        super().__init__()
        self.artist_reads = 0

    async def query_documents(self, collection: str, *a: Any, **k: Any) -> list[Any]:
        self.artist_reads += collection == "user_artists"
        return await super().query_documents(collection, *a, **k)


def _artist(i: int, **over: Any) -> dict[str, Any]:
    return {"user_id": USER, "artist_name": f"Invented Singer {i}", "source": "lastfm", "rank": i + 1, **over}


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [1000.0]
    monkeypatch.setattr(uac, "USER_ARTISTS", uac.UserArtistsCache(clock=lambda: clock[0]))
    monkeypatch.setattr(ctx_mod, "SNAPSHOTS", UserSongsSnapshots(schedule=Scheduled()))
    return clock


@pytest.fixture
def fs(now: list[float]) -> Fs:
    fs = Fs()
    fs._c("user_artists").update({f"{USER}:lastfm:{i}": _artist(i) for i in range(N)})
    return fs


Context = Callable[..., Awaitable[Any]]


@pytest.fixture
def context(fs: Fs) -> Context:
    feedback, reader = SongFeedbackService(fs, lambda _key: None), Reader()

    async def build(**k: Any) -> Any:
        return await ctx_mod.build_context(fs, reader, feedback, USER, catalog_run="r1", **k)

    return build


def _weight(ctx: Any, i: int) -> float | None:
    signal = ctx.artists.get(ctx_mod.artist_key(f"Invented Singer {i}"))
    return signal.weight if signal else None


# ------------------------------------------------------------------ artists


async def test_a_session_reads_a_long_artist_list_once(fs: Fs, context: Context) -> None:
    first, second = await context(), await context()
    assert fs.artist_reads == 1
    assert first.artists == second.artists and len(first.artists) == N


async def test_a_write_on_this_instance_is_seen_at_once(fs: Fs, context: Context) -> None:
    await context()
    await fs.set_document("user_artists", f"{USER}:lastfm:{N - 1}", _artist(N - 1, rank=1))
    assert _weight(await context(), N - 1) == ctx_mod.w.artist_top(1)


async def test_artists_added_or_removed_elsewhere_are_seen_at_once(fs: Fs, context: Context) -> None:
    await context()
    fs._c("user_artists")[f"{USER}:manual:new"] = _artist(9999, source="manual")  # no write hook: another instance
    assert _weight(await context(), 9999) == ctx_mod.w.ARTIST_MANUAL
    del fs._c("user_artists")[f"{USER}:manual:new"]
    assert _weight(await context(), 9999) is None


async def test_a_rank_changed_elsewhere_is_seen_after_the_ttl(fs: Fs, context: Context, now: list[float]) -> None:
    await context()
    fs._c("user_artists")[f"{USER}:lastfm:{N - 1}"]["rank"] = 1
    now[0] += uac.TTL_S + 1
    assert _weight(await context(), N - 1) == ctx_mod.w.artist_top(1)


async def test_a_write_during_the_read_is_not_cached_over(fs: Fs, context: Context) -> None:
    real, wrote = fs._rows, False

    def rows(collection: str, filters: Any) -> list[dict[str, Any]]:
        nonlocal wrote
        out = real(collection, filters)
        if collection == "user_artists" and not wrote:
            wrote = True
            fs._c("user_artists")[f"{USER}:lastfm:{N - 1}"]["rank"] = 1
            uac.USER_ARTISTS.on_write("user_artists", [f"{USER}:lastfm:{N - 1}"])
        return out

    fs._rows = rows  # type: ignore[method-assign]
    await context()
    assert _weight(await context(), N - 1) == ctx_mod.w.artist_top(1)


async def test_short_lists_and_recommendations_always_read(fs: Fs, context: Context) -> None:
    await context(shared=True)
    await context(shared=True)
    assert fs.artist_reads == 2
    del fs._c("user_artists")[f"{USER}:lastfm:0"]  # one under the threshold
    await context()
    await context()
    assert fs.artist_reads == 4


async def test_the_cache_is_bounded(fs: Fs) -> None:
    cache = uac.UserArtistsCache(max_rows=N * 2)
    for u in range(4):
        fs._c("user_artists").update({f"u{u}:lastfm:{i}": _artist(i, user_id=f"u{u}") for i in range(N)})
        await cache.rows(fs, f"u{u}")
    assert cache.cached_rows == N * 2


# ------------------------------------------------------------------ the snapshot


async def test_after_a_write_only_the_changed_rows_are_read(fs: Fs, context: Context) -> None:
    seed(fs)
    await context()
    await fs.set_document("user_songs", f"{USER}:a", row(90001, session_would_sing="no"))
    await context()
    shards = fs.shard_reads
    await fs.set_document("user_songs", f"{USER}:b", row(90002, session_would_sing="no"))
    assert len((await context()).session_no) == 2
    assert fs.shard_reads == shards and fs.full_reads == 1


async def test_a_session_does_not_compute_what_only_other_screens_show(
    fs: Fs, context: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(fs)
    await context()
    await fs.set_document("user_songs", f"{USER}:a", row(90001, playcount=500, loved=True))

    def unused(*_: Any) -> Any:
        raise AssertionError("a voice session doesn't need this")

    with monkeypatch.context() as mp:
        mp.setattr("backend.services.get_made_service.own_rows", unused)
        mp.setattr("backend.services.voice_pool_service.listening_history", unused)
        mp.setattr("backend.services.music_service_service.known_song_count", unused)
        mine = await context()

    full = await ctx_mod.SNAPSHOTS.view(fs, Reader(), "r1", USER)  # another screen: everything, up to date
    rows = [d for d in fs._rows("user_songs", None)]
    want = uss.summarize(Reader(), rows)
    assert full is not None and not full.songs_only
    assert full.history == want.history and full.known_songs == want.known_songs
    assert full.source_counts == want.source_counts and full.own_rows.cands.keys() == want.own_rows.cands.keys()
    assert mine.known_songs == want.song_map.known == full.song_map.known
    again = await context()  # and a full view serves the session as well
    assert again.known_songs is full.song_map.known


async def test_held_shards_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    snaps = UserSongsSnapshots(schedule=Scheduled())
    monkeypatch.setattr(uss, "MAX_HELD_SHARD_BYTES", 250)
    for u in range(5):
        snaps._hold_shards(f"u{u}", "s", [b"x" * 100])
    assert list(snaps._shards) == ["u3", "u4"]


# ------------------------------------------------------------------ picking


def test_the_answer_table_is_the_likelihood_itself() -> None:
    for p10 in (41.0, 52.5, 66.0):
        song = SongDemand(low=p10 - 3, high=p10 + 17, p10=p10, p50=p10 + 6, p90=p10 + 13)
        assert _answer_table(song) == tuple(
            tuple(likelihood_position(h, song, a, None) for h in HYPOTHESES) for a in _POSITIONS
        )
