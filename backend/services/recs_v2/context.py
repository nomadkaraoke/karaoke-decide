"""v2 user context: everything we know about a user, keyed for the catalog.

Artists come from every source (synced top artists, manual adds, quiz affinities and
manual quiz artists, plus the artists of known songs); the max weight across sources
wins and ``excluded_artists`` are removed. Songs map to the search service's
``song_key``: numeric ``song_id`` through catalog.db ``kn_song_map``, anything else
(Spotify / Last.fm / ... ids) by ``song_key(artist, title)``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from backend.services.firestore_service import FirestoreService
from backend.services.recs_v2 import weights as w
from backend.services.user_artists_cache import read_user_artists
from backend.services.user_songs_cache import read_user_songs
from backend.services.user_songs_snapshot import SNAPSHOTS
from karaoke_decide.catalog.keys import artist_key
from karaoke_decide.catalog.reader import CatalogReader
from karaoke_decide.song_search.text_normalize import song_key

logger = logging.getLogger(__name__)
# Ranked top artists: synced services, plus the imports (import_ingest_service) ranked by plays.
# Also the listening sources that make a ``user_songs`` row "imported" (Get this made).
_TOP_SOURCES = {
    "spotify",
    "lastfm",
    "listenbrainz",
    "apple_music",
    "spotify_export",
    "apple_export",
    "screenshot",
    "spotify_playlist",
    "youtube_music",
}


LISTENING_SOURCES = frozenset(_TOP_SOURCES)


class HiddenKeysProvider(Protocol):
    """The slice of ``SongFeedbackService`` (Task B10) the context needs."""

    async def hidden_keys(self, user_id: str) -> set[str]: ...


@dataclass
class ArtistSignal:
    weight: float
    source: str
    name: str


@dataclass
class UserContextV2:
    user_id: str
    artists: dict[str, ArtistSignal] = field(default_factory=dict)
    known_songs: dict[str, float] = field(default_factory=dict)
    known_without_karaoke: list[tuple[str, str, str]] = field(default_factory=list)
    hidden: set[str] = field(default_factory=set)
    # Songs the singer said they would not sing in a voice session: penalised, never "known".
    session_no: set[str] = field(default_factory=set)
    # Songs whose latest post-song feel is "bad": penalised, never "known", no artist affinity.
    survey_no: set[str] = field(default_factory=set)
    # Go-tos (sung twice or rated great, latest feel not "bad", not hidden): their own first shelf.
    go_tos: set[str] = field(default_factory=set)
    # song_key -> semitones to shift the key by, from the latest "key" survey answer.
    key_hints: dict[str, int] = field(default_factory=dict)
    # Songs with any latest "key" answer (right included): a crowd key hint never overrides these.
    own_key_answered: set[str] = field(default_factory=set)
    genres: set[str] = field(default_factory=set)
    decades: set[str] = field(default_factory=set)
    energy_pref: Literal["chill", "medium", "high"] | None = None
    crowd_pref: Literal["hits", "deep_cuts", "any"] | None = None

    @property
    def has_profile(self) -> bool:
        return bool(self.artists or self.known_songs or self.genres or self.decades)

    @property
    def is_cold(self) -> bool:
        return not self.artists and not self.known_songs


def _add_artist(artists: dict[str, ArtistSignal], name: str, weight: float, source: str) -> None:
    key = artist_key(name)
    if not key:
        return
    cur = artists.get(key)
    if cur is None or weight > cur.weight:
        artists[key] = ArtistSignal(weight=weight, source=source, name=name)


async def _user_doc(firestore: FirestoreService, user_id: str) -> dict[str, Any]:
    """Guest docs are keyed by user_id; verified users' docs by email hash (query on ``user_id``)."""
    if user_id.startswith("guest_"):
        return await firestore.get_document("decide_users", user_id) or {}
    docs = await firestore.query_documents("decide_users", filters=[("user_id", "==", user_id)], limit=1)
    return docs[0] if docs else {}


def _kn_id(song_id: object) -> int | None:
    s = str(song_id or "")
    return int(s) if s.isdigit() else None


def _row_sources(d: dict[str, Any]) -> list[str]:
    """The row's ``sources``; rows written before the field existed have just their ``source``."""
    sources = d.get("sources")
    if isinstance(sources, list):
        return [str(s) for s in sources]
    return [str(d["source"])] if d.get("source") else []


def _base_weight(d: dict[str, Any]) -> float:
    """``song_weight`` of the row's best source: imports keep the first ``source`` and only add to
    ``sources`` (a row a voice session created can later carry real listens). Loved/manual rules hold."""
    return max([w.song_weight(d), *(w.song_weight({**d, "source": s}) for s in _row_sources(d))])


# The singer's latest key answer, as the shift to sing it in (semitones): "too high" means go down.
KEY_HINT_SEMITONES: dict[str, int] = {"too_high": -2, "too_low": 2}


@dataclass
class _SongMap:
    known: dict[str, float]
    no_karaoke: list[tuple[str, str, str]]
    songs_per_artist: dict[str, int]
    session_no: set[str]
    survey_no: set[str]
    go_tos: set[str]  # before hidden songs are removed (build_context)
    key_hints: dict[str, int]
    own_key_answered: set[str]


def _is_go_to(d: dict[str, Any]) -> bool:
    """The go-to rule (core ``isGoTo``), less the hidden check: latest feel isn't ``bad`` and either
    it is ``great`` or the song was sung twice or more."""
    feel = d.get("sung_feel_latest")
    return feel != "bad" and (feel == "great" or (w.to_int(d.get("times_sung")) or 0) >= 2)


def row_kn_keys(reader: CatalogReader, docs: list[dict[str, Any]]) -> dict[int, str]:
    """catalog.db ``kn_song_map`` keys of the rows' numeric (KaraokeNerds) ``song_id``s, for ``row_key``."""
    ids = (_kn_id(d.get("song_id")) for d in docs if "_k" not in d)
    return reader.kn_song_keys([i for i in ids if i is not None])


def row_key(reader: CatalogReader, d: dict[str, Any], kn_keys: dict[int, str]) -> tuple[str, bool] | None:
    """``(key, has_karaoke)`` of one ``user_songs`` row, or None when it has no key.

    The key is the row's KaraokeNerds mapping (``kn_keys`` from ``row_kn_keys``; always a karaoke
    song), else its stored ``song_key``, else ``song_key(artist, title)``; those have a karaoke
    version when ``has_karaoke_key`` or ``match_kn`` finds one. A snapshot row carries the answer
    (``user_songs_snapshot.derive_rows``)."""
    if "_k" in d:
        return (d["_k"], bool(d["_hk"])) if d["_k"] is not None else None
    kn_id = _kn_id(d.get("song_id"))
    if kn_id is not None and kn_id in kn_keys:
        return kn_keys[kn_id], True
    key = row_song_map_key(d, kn_keys)
    if key is None:
        return None
    artist, title = d.get("artist") or "", d.get("title") or ""
    return key, reader.has_karaoke_key(key) or reader.match_kn(artist, title) is not None


def row_song_map_key(d: dict[str, Any], kn_keys: dict[int, str]) -> str | None:
    """``row_key``'s key alone, without looking up whether the song has a karaoke version."""
    if "_k" in d:
        key: str | None = d["_k"]
        return key
    kn_id = _kn_id(d.get("song_id"))
    if kn_id is not None and kn_id in kn_keys:
        return kn_keys[kn_id]
    stored = d.get("song_key")
    if isinstance(stored, str) and stored:
        return stored
    artist, title = d.get("artist") or "", d.get("title") or ""
    return song_key(artist, title) if artist and title else None


def row_artist_key(d: dict[str, Any]) -> str:
    """``artist_key`` of the row's artist (a snapshot row carries it: 50k normalisations add up)."""
    return d["_a"] if "_a" in d else artist_key(d.get("artist") or "")


def row_song_key(d: dict[str, Any]) -> str:
    """``song_key(artist, title)`` of the row (a snapshot row carries it)."""
    return d["_n"] if "_n" in d else song_key(d.get("artist") or "", d.get("title") or "")


def row_carried_song_key(d: dict[str, Any]) -> str | None:
    """``song_key(artist, title)`` if the row already carries it, without computing it."""
    return d["_n"] if "_n" in d else None


def row_weight(d: dict[str, Any]) -> float:
    """The row's recs weight: the max of its best source, its voice-session label and its karaoke history."""
    return max(_base_weight(d), w.session_song_weight(d) or 0.0, w.sung_song_weight(d) or 0.0)


def row_sources(d: dict[str, Any]) -> list[str]:
    """The row's ``sources`` (``source`` alone on rows written before the field existed)."""
    return _row_sources(d)


def _map_songs(reader: CatalogReader, docs: list[dict[str, Any]]) -> _SongMap:
    """Map the user's songs to catalog keys: weights, songs with no karaoke version, songs per
    artist key, voice-session "would not sing" and survey "bad" keys, go-tos and key hints.

    A row's key is its catalog.db KaraokeNerds mapping, else its stored ``song_key`` (the resolved
    catalog key a karaoke-log or "Love it" row carries), else ``song_key(artist, title)``.

    The weight is the max of the row's best source, its voice-session label and its karaoke history
    (``times_sung`` / ``sung_feel_latest``). Voice-session labels come from the ``session_*`` fields
    whatever the row's ``source``: "yes" / "yes in another key" and a "fine" feel raise the weight;
    "no" puts the song in ``session_no`` and out of the known songs. A latest sung feel of "bad" puts
    it in ``survey_no``, out of the known songs (loved or not) and out of its artist's count. A row
    whose only source is ``voice_session`` has no base weight (known only through a label) and counts
    toward its artist only once loved ("Love it", as a manual love does)."""
    kn_keys = row_kn_keys(reader, docs)
    known: dict[str, float] = {}
    no_karaoke: dict[str, tuple[str, str, str]] = {}
    artist_songs: dict[str, set[str]] = {}
    session_no: set[str] = set()
    survey_no: set[str] = set()
    go_tos: set[str] = set()
    key_hints: dict[str, int] = {}
    own_key_answered: set[str] = set()
    for d in docs:
        artist, title = d.get("artist") or "", d.get("title") or ""
        keyed = row_key(reader, d, kn_keys)
        if keyed is None:
            continue
        key, has_karaoke = keyed
        if d.get("session_would_sing") == "no":
            session_no.add(key)
        if d.get("sung_feel_latest") == "bad":
            survey_no.add(key)
        elif _is_go_to(d):
            go_tos.add(key)
        if d.get("sung_key_latest"):
            own_key_answered.add(key)
        hint = KEY_HINT_SEMITONES.get(str(d.get("sung_key_latest")))
        if hint is not None:
            key_hints[key] = hint
        weight = row_weight(d)
        if weight > 0:  # a voice_session-only row is known only through a session label
            known[key] = max(known.get(key, 0.0), weight)
            if not has_karaoke:
                no_karaoke.setdefault(key, (key, artist, title))
        # quiz seeds 5 songs per liked artist (affinity already covers it); voice-session pool songs probe range
        session_only = _row_sources(d) == [w.SESSION_SOURCE] and d.get("loved") is not True
        if artist and d.get("source") != "quiz" and not session_only:
            artist_songs.setdefault(row_artist_key(d), set()).add(key)
    for key in session_no | survey_no:
        known.pop(key, None)
        no_karaoke.pop(key, None)
    go_tos -= survey_no
    counts = {k: n for k, v in artist_songs.items() if (n := len(v - survey_no))}
    return _SongMap(
        known, list(no_karaoke.values()), counts, session_no, survey_no, go_tos, key_hints, own_key_answered
    )


def _artist_names(docs: list[dict[str, Any]]) -> dict[str, str]:
    """``artist_key -> artist`` as first spelled in the rows. Runs over every row: keep it off the event loop."""
    names: dict[str, str] = {}
    for d in docs:
        if d.get("artist"):
            names.setdefault(row_artist_key(d), d["artist"])
    return names


async def hidden_keys_or_none(feedback: HiddenKeysProvider, user_id: str) -> set[str]:
    """The user's hidden keys; a failed read degrades to none hidden."""
    try:
        return set(await feedback.hidden_keys(user_id))
    except Exception:
        logger.warning("hidden_keys failed for %s; continuing with none hidden", user_id, exc_info=True)
        return set()


async def build_context(
    firestore: FirestoreService,
    reader: CatalogReader,
    feedback: HiddenKeysProvider,
    user_id: str,
    *,
    shared: bool = False,
    catalog_run: str | None = None,
) -> UserContextV2:
    """``shared`` accepts a heavy user's snapshot, even while a bulk write is waiting for its rebuild, or
    else the instance's shared ``user_songs`` read, up to its TTL old when another instance wrote. The
    default is for a flow reading back its own writes (voice sessions, the voice pool): the snapshot only
    while it is exact, else the rows read afresh. It may take a long artist list from this instance's cache
    (``user_artists_cache``): such a flow writes no artists. Pass ``catalog_run``, or a heavy user's snapshot looks
    out of date and is refreshed for nothing."""

    async def songs_and_names() -> tuple[_SongMap, dict[str, str]]:
        view = await SNAPSHOTS.view(firestore, reader, catalog_run, user_id, exact=not shared, songs_only=not shared)
        if view is not None:
            return view.song_map, view.names
        rows = await read_user_songs(firestore, user_id, fresh=not shared)
        # catalog.db reads are synchronous SQLite; keep them off the event loop.
        return await asyncio.to_thread(_map_songs, reader, rows), await asyncio.to_thread(_artist_names, rows)

    user, (songs, names), artist_docs, hidden = await asyncio.gather(
        _user_doc(firestore, user_id),
        songs_and_names(),
        read_user_artists(firestore, user_id, cached=not shared),
        hidden_keys_or_none(feedback, user_id),
    )
    ctx = UserContextV2(user_id=user_id, hidden=set(hidden))

    ctx.known_songs, ctx.known_without_karaoke = songs.known, songs.no_karaoke
    ctx.session_no, ctx.survey_no, ctx.key_hints = songs.session_no, songs.survey_no, songs.key_hints
    ctx.go_tos = songs.go_tos - ctx.hidden
    ctx.own_key_answered = songs.own_key_answered
    songs_per_artist = songs.songs_per_artist

    artists = ctx.artists
    for key, n in songs_per_artist.items():  # quiz-seeded songs are excluded from the count
        if key:
            _add_artist(artists, names.get(key, key), w.artist_from_songs(n), "songs")

    for d in artist_docs:
        name, source = d.get("artist_name") or "", d.get("source") or ""
        if source in _TOP_SOURCES:
            _add_artist(artists, name, w.artist_top(w.to_int(d.get("rank"))), source)
        elif source == "manual":
            _add_artist(artists, name, w.ARTIST_MANUAL, "manual")

    for a in user.get("quiz_artist_affinities") or []:
        weight = w.QUIZ_AFFINITY.get(a.get("affinity", ""))
        if weight is not None:
            _add_artist(artists, a.get("artist_name") or "", weight, "quiz")
    for a in user.get("quiz_manual_artists") or []:
        name = a.get("artist_name") if isinstance(a, dict) else a
        _add_artist(artists, name or "", w.ARTIST_MANUAL, "quiz_manual")

    for name in user.get("excluded_artists") or []:
        artists.pop(artist_key(name), None)

    ctx.genres = {str(g).lower() for g in user.get("quiz_genres") or []}
    decades = user.get("quiz_decades") or ([user["quiz_decade_pref"]] if user.get("quiz_decade_pref") else [])
    ctx.decades = {str(d) for d in decades}
    ctx.energy_pref = user.get("quiz_energy_pref") or None
    ctx.crowd_pref = user.get("quiz_crowd_pleaser_pref") or None
    return ctx
