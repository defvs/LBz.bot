"""A user's all-time top artists / albums / tracks, indexed for "how often did they listen to X".

ListenBrainz has no per-item listen count for a user. Its all-time stats serve the top 1,000 items of
each kind (one request each, ~0.1-0.5 MB, recomputed about twice a month), so the counts here are
"as of" the stats date, and an item missing from a full list means "not in their top 1,000".
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal

from stylus.http import _MISS, TTLCache
from stylus.lb.client import STATS_MAX_COUNT, ListenBrainzClient
from stylus.lb.models import StatArtist, StatRecording, StatReleaseGroup, StatsRange

Kind = Literal["artists", "release_groups", "recordings"]
NOUNS: dict[Kind, str] = {"artists": "artists", "release_groups": "albums", "recordings": "tracks"}
TTL = 600.0

_WORD = re.compile(r"\w+")


def words(text: str | None) -> list[str]:
    """Words of a name, case-, accent- and punctuation-insensitive."""
    folded = unicodedata.normalize("NFKD", (text or "").casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return [w for w in _WORD.findall(folded) if w != "_"]


def norm(text: str | None) -> str:
    """Comparable form of a name (see `words`)."""
    return " ".join(words(text))


@dataclass(frozen=True, slots=True)
class Entry:
    rank: int  # 1-based
    listen_count: int
    item: Any  # StatArtist | StatReleaseGroup | StatRecording


@dataclass(frozen=True, slots=True)
class Library:
    kind: Kind
    user_name: str
    items: tuple[Any, ...]
    total_count: int  # distinct items in the user's all-time stats
    as_of: int | None  # unix time the stats cover up to
    _by_mbid: dict[str, int] = field(default_factory=dict, repr=False)
    _by_name: dict[tuple[str, str], int] = field(default_factory=dict, repr=False)

    @property
    def complete(self) -> bool:
        """True when every item is in the list, so a missing item has 0 listens."""
        return self.total_count <= len(self.items)

    @property
    def noun(self) -> str:
        return NOUNS[self.kind]

    @staticmethod
    def keys(kind: Kind, item: Any) -> tuple[str | None, tuple[str, str]]:
        if kind == "artists":
            return item.mbid, ("", norm(item.name))
        if kind == "release_groups":
            return item.release_group_mbid, (norm(item.artist_name), norm(item.name))
        return item.recording_mbid, (norm(item.artist_name), norm(item.title))

    @classmethod
    def build(cls, kind: Kind, user_name: str, items: tuple[Any, ...], total_count: int,
              as_of: int | None) -> Library:
        by_mbid: dict[str, int] = {}
        by_name: dict[tuple[str, str], int] = {}
        for i, item in enumerate(items):
            mbid, name = cls.keys(kind, item)
            if mbid:
                by_mbid.setdefault(mbid, i)
            by_name.setdefault(name, i)
        return cls(kind, user_name, items, total_count, as_of, by_mbid, by_name)

    def find(self, mbid: str | None = None, artist: str | None = None, name: str | None = None) -> Entry | None:
        """The item by MBID, else by (artist, name) as written (case/punctuation-insensitive)."""
        i = self._by_mbid.get(mbid) if mbid else None
        if i is None and name:
            i = self._by_name.get(("" if self.kind == "artists" else norm(artist), norm(name)))
        if i is None:
            return None
        return Entry(i + 1, self.items[i].listen_count, self.items[i])


class LibraryCache:
    """Per-process cache of users' all-time libraries (10 minutes)."""

    def __init__(self, lb: ListenBrainzClient, *, ttl: float = TTL, max_size: int = 300) -> None:
        self.lb = lb
        self.ttl = ttl
        self._cache = TTLCache(max_size=max_size)
        self._inflight: dict[str, asyncio.Future[Library | None]] = {}

    def peek(self, user: str, kind: Kind) -> Library | None:
        hit = self._cache.get(f"{user.casefold()}:{kind}")
        return None if hit is _MISS else hit

    async def get(self, user: str, kind: Kind) -> Library | None:
        """The user's library, or None when LB has no all-time stats for them yet.
        Raises NotFound for an unknown user and HttpError when LB fails."""
        key = f"{user.casefold()}:{kind}"
        hit = self._cache.get(key)
        if hit is not _MISS:
            return hit
        pending = self._inflight.get(key)
        if pending is None:  # one fetch per library at a time (the raw page is not in the HTTP cache)
            pending = self._inflight[key] = asyncio.ensure_future(self._fetch(user, kind))
            pending.add_done_callback(lambda _: self._inflight.pop(key, None))
        lib = await asyncio.shield(pending)
        self._cache.set(key, lib, self.ttl)
        return lib

    async def _fetch(self, user: str, kind: Kind) -> Library | None:
        fetch = {"artists": self.lb.user_artists, "release_groups": self.lb.user_release_groups,
                 "recordings": self.lb.user_recordings}[kind]
        page = await fetch(user, StatsRange.ALL_TIME, count=STATS_MAX_COUNT)
        return None if page is None else Library.build(
            kind, page.user_name or user, page.items, page.total_count, page.to_ts or page.last_updated)


__all__ = ["Entry", "Kind", "Library", "LibraryCache", "StatArtist", "StatRecording", "StatReleaseGroup", "norm", "words"]
