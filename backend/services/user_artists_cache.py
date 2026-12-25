"""A heavy listener's ``user_artists`` for a voice session, without re-reading thousands of docs per song.

Reading 5,400 docs takes about 2.4 s on Cloud Run, and every ``next`` needs the list. A session never writes it,
so a long list is kept on the instance and reused while it still looks current: no write to it through this
instance, the same number of docs (a cheap count query, so an import or a new artist elsewhere is seen at once),
and no older than ``TTL_S``. What another instance's write can hide for up to ``TTL_S`` is a changed rank, or as
many artists swapped in as out: that only shifts how likely a song is to be offered.

Recommendations read the list every time (``build_context(shared=True)``). The rows are shared: read-only.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from backend.services.firestore_service import FirestoreService, add_write_listener

COLLECTION = "user_artists"
FIELDS = ["artist_name", "rank", "source"]  # what build_context reads
MIN_CACHED = 500  # a shorter list is quick to read
TTL_S = 3600.0  # longer than a session, so one session reads the list once
MAX_ROWS = 50_000  # per instance, about 20 MB


@dataclass
class _Entry:
    rows: list[dict[str, Any]]
    read_at: float


class UserArtistsCache:
    def __init__(self, max_rows: int = MAX_ROWS, clock: Callable[[], float] = time.monotonic) -> None:
        self._max_rows = max_rows
        self._clock = clock
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._writes = 0

    @property
    def cached_rows(self) -> int:
        return sum(len(e.rows) for e in self._entries.values())

    def on_write(self, collection: str, doc_ids: Sequence[str]) -> None:
        """Doc ids are ``{user_id}:...``."""
        if collection == COLLECTION:
            self._writes += 1
            for user_id in {doc_id.split(":", 1)[0] for doc_id in doc_ids}:
                self._entries.pop(user_id, None)

    async def rows(self, firestore: FirestoreService, user_id: str) -> list[dict[str, Any]]:
        filters = [("user_id", "==", user_id)]
        entry = self._entries.get(user_id)
        if entry is not None and self._clock() - entry.read_at < TTL_S:
            count = await firestore.count_documents(COLLECTION, filters=filters)
            if count == len(entry.rows) and self._entries.get(user_id) is entry:
                self._entries.move_to_end(user_id)
                return entry.rows
        started, writes = self._clock(), self._writes
        rows = await firestore.query_documents(COLLECTION, filters=filters, select=FIELDS)
        self._entries.pop(user_id, None)
        if len(rows) >= MIN_CACHED and self._writes == writes:  # else a write may have landed mid-read
            self._entries[user_id] = _Entry(rows, started)
            while self._entries and self.cached_rows > self._max_rows:
                self._entries.popitem(last=False)
        return rows


USER_ARTISTS = UserArtistsCache()
add_write_listener(lambda collection, doc_ids: USER_ARTISTS.on_write(collection, doc_ids))


async def read_user_artists(firestore: Any, user_id: str, *, cached: bool) -> list[dict[str, Any]]:
    """The user's ``user_artists`` docs. ``cached``: a long list may be up to ``TTL_S`` old (see the module doc)."""
    if cached and isinstance(firestore, FirestoreService):  # its write hook keeps the cache current
        return await USER_ARTISTS.rows(firestore, user_id)
    rows: list[dict[str, Any]] = await firestore.query_documents(COLLECTION, filters=[("user_id", "==", user_id)])
    return rows
