"""/track, /album, /artist: info cards for an item (searched, or the target user's current / last track)."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from stylus import accounts, art, embeds, links, replies
from stylus.art import CoverArt
from stylus.cogs.nowplaying import map_track
from stylus.errors import TokenRequired, UserError
from stylus.http import _MISS, HttpError, NotFound, TTLCache
from stylus.lb.models import ArtistCredit, EntityListeners, Feedback, Popularity, Track
from stylus.library import Kind, Library, LibraryCache, norm, words
from stylus.mb.client import MBArtist, MBRecording, MBReleaseGroup, lucene_escape
from stylus.services import Services
from stylus.views import OwnerView

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from stylus.bot import StylusBot

log = logging.getLogger(__name__)

CardKind = Literal["track", "album", "artist"]
SEARCH_LIMIT = 25  # MB results fetched per search (one request)
TRACK_SEARCH_LIMIT = 50  # recordings: covers, remixes and DJ edits crowd out the original otherwise
MENU_SIZE = 10  # matches offered in the select menu
TOP_N = 5  # top tracks / top listeners per card
TAGS_N = 5
CARD_TTL = 120.0
REF_PREFIX = "mbid:"  # autocomplete values that point at an exact item

NEEDS_LOGIN = {"track": "Global listens need /login", "album": "Popular tracks need /login",
               "artist": "Popular tracks need /login"}


async def _quiet[T](coro: Awaitable[T], default: T) -> T:
    """Await an optional request; a failure only drops that detail from the card."""
    try:
        return await coro
    except (HttpError, asyncio.TimeoutError) as exc:
        log.debug("optional request failed: %s", exc)
        return default


async def _gated[T](coro: Awaitable[T], default: T) -> tuple[T, bool]:
    """Await a request LB may refuse without a token: (result, refused for want of a token).
    Popularity is served without a token today; the invoker's own token is sent when they have one."""
    try:
        return await _quiet(coro, default), False
    except TokenRequired:
        return default, True


async def _none() -> None:
    return None


# --- query parsing -------------------------------------------------------------------------------

_SPLIT = re.compile(r"\s+[-–—|]\s+|\s*\|\s*")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def clean_query(query: str | None) -> str:
    return " ".join((query or "").split())


def split_query(query: str) -> tuple[str | None, str]:
    """`Artist - Title` (also `–`, `—`, `|`) -> (artist, title); otherwise (None, query)."""
    query = clean_query(query)
    parts = _SPLIT.split(query, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    return None, query


def parse_ref(query: str) -> str | None:
    """MBID of an autocomplete pick (`mbid:<uuid>`), or a pasted bare MBID / MB or LB URL."""
    q = clean_query(query).lower()
    if q.startswith(REF_PREFIX):
        q = q[len(REF_PREFIX):]
    m = re.search(r"(?:musicbrainz\.org|listenbrainz\.org)/[a-z-]+/([0-9a-f-]{36})", q)
    if m:
        q = m.group(1)
    return q if _UUID.match(q) else None


def cross_field_query(fields: tuple[str, str], text: str, max_words: int = 12) -> str | None:
    """Lucene query requiring every word in either field: `(recording:"a" OR artist:"a") AND ...`."""
    ws = list(dict.fromkeys(words(text)))[:max_words]
    if not ws:
        return None
    f1, f2 = fields
    return " AND ".join(f'({f1}:"{lucene_escape(w)}" OR {f2}:"{lucene_escape(w)}")' for w in ws)


def match_rank(query_words: set[str], artist: str, title: str) -> tuple[int, int]:
    """Sort key part: (tier, -artist word hits). Tier 0: the title is fully typed and the other words
    are in the artist name; 1: every word appears somewhere; 2: partial."""
    a, t = set(words(artist)), set(words(title))
    if t and t <= query_words and (query_words - t) <= a:
        tier = 0
    elif query_words <= (a | t):
        tier = 1
    else:
        tier = 2
    return tier, -len(query_words & a)


# --- candidates ------------------------------------------------------------------------------------


@dataclass(slots=True)
class Candidate:
    """One search match (a distinct track / album / artist)."""

    kind: CardKind
    mbid: str | None
    artist: str  # credited artist text (the artist's name for /artist)
    title: str  # track / album title ("" for /artist)
    credits: tuple[ArtistCredit, ...] = ()
    hint: str | None = None  # second line in the select menu
    mb: Any = None  # MBRecording | MBReleaseGroup | MBArtist the match came from
    members: list[Any] = field(default_factory=list)  # MB recordings grouped into this track
    resolved: bool = False  # mbid is final (recordings get LB's canonical one on demand)

    @property
    def label(self) -> str:
        return self.artist if self.kind == "artist" else embeds.artist_title(self.artist, self.title)


def mb_credits(raw: dict[str, Any]) -> tuple[ArtistCredit, ...]:
    out = []
    for part in raw.get("artist-credit") or []:
        name = part.get("name") or (part.get("artist") or {}).get("name")
        if name:
            out.append(ArtistCredit(name, (part.get("artist") or {}).get("id"), part.get("joinphrase") or ""))
    return tuple(out)


def credit_text(credits: Sequence[ArtistCredit]) -> str:
    return "".join(c.name + c.join_phrase for c in credits)


def _year(date: str | None) -> str | None:
    return date[:4] if date and date[:4].isdigit() else None


_VERSION_WORDS = ("live", "remix", "demo", "instrumental", "acoustic", "edit", "karaoke", "version", "mix")


def _recording_quality(rec: MBRecording) -> tuple[int, int, str]:
    """Lower is better: a plain studio recording on an official album or single, released earliest."""
    dis = (rec.disambiguation or "").casefold()
    versioned = int(any(w in dis for w in _VERSION_WORDS))
    official = 1
    for r in rec.raw.get("releases") or []:
        ptype = (r.get("release-group") or {}).get("primary-type")
        if r.get("status") == "Official" and ptype in ("Album", "Single", "EP"):
            official = 0
            break
    return versioned, official, rec.first_release_date or "9999"


def _recording_hint(rec: MBRecording) -> str | None:
    album = None
    for r in rec.raw.get("releases") or []:
        if r.get("status") == "Official" and (r.get("release-group") or {}).get("primary-type") == "Album":
            album = r.get("title")
            break
    if album is None and rec.releases:
        album = rec.releases[0].title
    return embeds.footer_text(_year(rec.first_release_date), album, rec.disambiguation) or None


def group_recordings(recs: Sequence[MBRecording], query: str, lib: Library | None) -> list[Candidate]:
    """Distinct (artist, title) tracks, best match first. Live versions etc. fold into their track."""
    groups: dict[tuple[str, str], Candidate] = {}
    order: dict[tuple[str, str], int] = {}
    for i, rec in enumerate(recs):
        if rec.raw.get("video"):
            continue
        key = (norm(rec.artist_credit), norm(rec.title))
        cand = groups.get(key)
        if cand is None:
            groups[key] = Candidate("track", rec.mbid, rec.artist_credit, rec.title, mb_credits(rec.raw),
                                    mb=rec, members=[rec])
            order[key] = i
        else:
            cand.members.append(rec)
    for cand in groups.values():
        best = min(cand.members, key=_recording_quality)
        cand.mb, cand.mbid, cand.hint = best, best.mbid, _recording_hint(best)
    qw = set(words(query))

    def key(item: tuple[tuple[str, str], Candidate]) -> tuple[Any, ...]:
        k, cand = item
        entry = lib.find(cand.mbid, cand.artist, cand.title) if lib else None
        # releases the track is on: the well-known song is on many, a mis-credited cover on one
        releases = sum(len(m.raw.get("releases") or ()) for m in cand.members)
        return (*match_rank(qw, cand.artist, cand.title), -(entry.listen_count if entry else 0), -releases,
                order[k])

    return [c for _, c in sorted(groups.items(), key=key)]


_TYPE_ORDER = {"Album": 0, "EP": 1, "Single": 2}


def rank_release_groups(rgs: Sequence[MBReleaseGroup], query: str, lib: Library | None) -> list[Candidate]:
    qw = set(words(query))
    out = []
    for i, rg in enumerate(rgs):
        entry = lib.find(rg.mbid, rg.artist_credit, rg.title) if lib else None
        kinds = " + ".join(t for t in (rg.primary_type, *rg.secondary_types) if t) or None
        cand = Candidate("album", rg.mbid, rg.artist_credit, rg.title, mb_credits(rg.raw),
                         hint=embeds.footer_text(_year(rg.first_release_date), kinds) or None, mb=rg, resolved=True)
        sort = (*match_rank(qw, rg.artist_credit, rg.title), -(entry.listen_count if entry else 0),
                int(bool(rg.secondary_types)), _TYPE_ORDER.get(rg.primary_type or "", 3), i)
        out.append((sort, cand))
    return [c for _, c in sorted(out, key=lambda x: x[0])]


def rank_artists(artists: Sequence[MBArtist], lib: Library | None) -> list[Candidate]:
    out = []
    for i, a in enumerate(artists):
        entry = lib.find(a.mbid, None, a.name) if lib else None
        cand = Candidate("artist", a.mbid, a.name, "", (ArtistCredit(a.name, a.mbid),),
                         hint=embeds.footer_text(a.type, a.area or a.country, a.disambiguation) or None,
                         mb=a, resolved=True)
        # MB's own ranking (aliases, sort names) first; the user's library breaks near-ties
        out.append(((-(a.score or 0) // 10, -(entry.listen_count if entry else 0), i), cand))
    return [c for _, c in sorted(out, key=lambda x: x[0])]


async def search(services: Services, kind: CardKind, query: str, lib: Library | None = None) -> list[Candidate]:
    """MusicBrainz search (one request, a second only when the first finds nothing)."""
    mb = services.mb
    query = clean_query(query)
    if kind == "artist":
        found = await mb.search_raw("artist", lucene_escape(query), limit=SEARCH_LIMIT)
        if not found:
            artist, _title = split_query(query)
            if artist:
                found = await mb.search_raw("artist", lucene_escape(artist), limit=SEARCH_LIMIT)
        return rank_artists(found, lib)

    entity, field_ = ("recording", "recording") if kind == "track" else ("release-group", "releasegroup")
    limit = TRACK_SEARCH_LIMIT if kind == "track" else SEARCH_LIMIT
    artist, title = split_query(query)
    found: list[Any] = []
    if artist:
        found = await mb.search_raw(
            entity, f'{field_}:"{lucene_escape(title)}" AND artist:"{lucene_escape(artist)}"', limit=limit)
        if not found and kind == "track":
            hit = await _quiet(services.lb.labs_lookup(artist, title), None)
            if hit is not None and hit.recording_mbid:
                return [Candidate("track", hit.recording_mbid, hit.artist_credit_name, hit.recording_name,
                                  resolved=True)]
    if not found:
        q = cross_field_query((field_, "artist"), query)
        found = await mb.search_raw(entity, q, limit=limit) if q else []
    if kind == "track":
        return group_recordings(found, query, lib)
    return rank_release_groups(found, query, lib)


async def resolve_recording(services: Services, cand: Candidate) -> Candidate:
    """Use LB's canonical recording of a track (the one listens map to) when its mapper knows it."""
    if cand.kind != "track" or cand.resolved:
        return cand
    hit = await _quiet(services.lb.labs_lookup(cand.artist, cand.title), None)
    if hit is not None and hit.recording_mbid and norm(hit.recording_name) == norm(cand.title) \
            and norm(hit.artist_credit_name) == norm(cand.artist):
        cand.mbid = hit.recording_mbid
    cand.resolved = True
    return cand


# --- card data ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UserCount:
    """The target user's all-time listens of the item, from their top-1,000 stats."""

    user_name: str
    listens: int | None  # None: not in the list
    rank: int | None
    total: int  # distinct items in their stats
    listed: int  # items in the list LB serves (top 1,000)
    complete: bool  # the list holds every item (so missing = no listens)
    as_of: int | None
    noun: str  # tracks / albums / artists

    @classmethod
    def of(cls, lib: Library, mbid: str | None, artist: str | None, name: str | None) -> UserCount:
        entry = lib.find(mbid, artist, name)
        return cls(lib.user_name, entry.listen_count if entry else None, entry.rank if entry else None,
                   lib.total_count, len(lib.items), lib.complete, lib.as_of, lib.noun)


@dataclass(frozen=True, slots=True)
class TopTrack:
    """One line of a top-tracks list (field names are the ones `embeds.linked_track` reads)."""

    artists: tuple[ArtistCredit, ...]
    artist_name: str
    title: str
    recording_mbid: str | None
    listens: int
    artist_mbids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TrackCard:
    mbid: str
    title: str
    artist: str
    credits: tuple[ArtistCredit, ...] = ()
    album: str | None = None
    album_artist: str | None = None
    release_group_mbid: str | None = None
    release_mbid: str | None = None
    length_ms: int | None = None
    released: str | None = None
    tags: tuple[str, ...] = ()
    cover: CoverArt | None = None
    popularity: Popularity | None = None
    user: UserCount | None = None
    feedback: int = Feedback.NEUTRAL
    needs_token: bool = False


@dataclass(frozen=True, slots=True)
class AlbumCard:
    mbid: str
    title: str
    artist: str
    credits: tuple[ArtistCredit, ...] = ()
    types: tuple[str, ...] = ()
    released: str | None = None
    track_count: int | None = None
    length_ms: int | None = None
    tags: tuple[str, ...] = ()
    cover: CoverArt | None = None
    listeners: EntityListeners | None = None
    user: UserCount | None = None
    top_tracks: tuple[TopTrack, ...] = ()
    top_tracks_global: bool = False
    needs_token: bool = False


@dataclass(frozen=True, slots=True)
class ArtistCard:
    mbid: str
    name: str
    type: str | None = None
    area: str | None = None
    begin_year: int | None = None
    end_year: int | None = None
    disambiguation: str | None = None
    tags: tuple[str, ...] = ()
    image: CoverArt | None = None
    listeners: EntityListeners | None = None
    user: UserCount | None = None
    top_tracks: tuple[TopTrack, ...] = ()
    top_tracks_global: bool = False
    needs_token: bool = False


Card = TrackCard | AlbumCard | ArtistCard


def genres(raw_tags: Any, limit: int = TAGS_N) -> tuple[str, ...]:
    """Tag names from an LB metadata tag list: MusicBrainz genres first, most votes first."""
    best: dict[str, tuple[int, int]] = {}
    for t in raw_tags or []:
        if not isinstance(t, dict) or not t.get("tag"):
            continue
        rank = (1 if t.get("genre_mbid") else 0, int(t.get("count") or 0))
        best[t["tag"]] = max(best.get(t["tag"], (0, 0)), rank)
    return tuple(sorted(best, key=lambda n: (-best[n][0], -best[n][1])))[:limit]


class Cards:
    """Fetches card data. One instance per bot (shares the library and card caches)."""

    def __init__(self, services: Services) -> None:
        self.services = services
        self.libraries = LibraryCache(services.lb)
        self._cards = TTLCache(max_size=256)

    async def library(self, user: str | None, kind: Kind) -> Library | None:
        if not user:
            return None
        try:
            return await self.libraries.get(user, kind)
        except NotFound:
            raise UserError(f"ListenBrainz user {embeds.sanitize(user)} was not found.") from None
        except HttpError as exc:
            log.debug("library %s/%s unavailable: %s", user, kind, exc)
            return None

    async def card(self, cand: Candidate, *, username: str | None, token: str | None) -> Card:
        cand = await resolve_recording(self.services, cand)
        if not cand.mbid:
            raise UserError(f"No MusicBrainz match for {embeds.sanitize(cand.label)}.")
        key = f"{cand.kind}:{cand.mbid}:{(username or '').casefold()}:{bool(token)}"
        hit = self._cards.get(key)
        if hit is not _MISS:
            return hit
        fetch = {"track": self.track, "album": self.album, "artist": self.artist}[cand.kind]
        card = await fetch(cand.mbid, username=username, token=token, cand=cand)
        self._cards.set(key, card, CARD_TTL)
        return card

    # --- track ---

    async def track(self, mbid: str, *, username: str | None, token: str | None,
                    cand: Candidate | None = None) -> TrackCard:
        lb = self.services.lb
        metas, lib, scores, (pops, needs_token) = await asyncio.gather(
            _quiet(lb.recording_metadata([mbid]), {}),
            self.library(username, "recordings"),
            _quiet(lb.feedback_for_recordings(username, mbids=[mbid]), {}) if username else _none(),
            _gated(lb.recording_popularity([mbid], token=token), {}),
        )
        meta = metas.get(mbid)
        rec: MBRecording | None = cand.mb if cand and isinstance(cand.mb, MBRecording) and cand.mb.mbid == mbid \
            else None
        if meta is None and rec is None:
            rec = await self.services.mb.recording(mbid)
        if meta is not None:
            tag = meta.raw.get("tag") or {}
            credits = meta.artist.artists
            title, artist = meta.name, meta.artist.name or credit_text(credits)
            album, album_artist = meta.release_name, (meta.raw.get("release") or {}).get("album_artist_name")
            rg, release, length = meta.release_group_mbid, meta.release_mbid, meta.length_ms
            released = meta.first_release_date
            tags = genres(tag.get("recording")) or genres(tag.get("release_group")) or genres(tag.get("artist"))
            cover = await _quiet(art.resolve_cover(self.services.http, caa_id=meta.caa_id,
                                                   caa_release_mbid=meta.caa_release_mbid, release_mbid=release,
                                                   release_group_mbid=rg), None)
        else:
            assert rec is not None
            credits, title, artist = mb_credits(rec.raw), rec.title, rec.artist_credit
            first = min(rec.releases, key=lambda r: (r.status != "Official", r.date or "9999"), default=None)
            album, album_artist = (first.title, None) if first else (None, None)
            rg, release = (first.release_group_mbid, first.mbid) if first else (None, None)
            length, released, tags = rec.length_ms, rec.first_release_date, rec.tags[:TAGS_N]
            cover = await _quiet(art.resolve_cover(self.services.http, release_mbid=release,
                                                   release_group_mbid=rg), None)
        return TrackCard(
            mbid=mbid, title=title, artist=artist, credits=credits, album=album,
            album_artist=album_artist or artist, release_group_mbid=rg, release_mbid=release, length_ms=length,
            released=released, tags=tags, cover=cover, popularity=(pops or {}).get(mbid),
            user=UserCount.of(lib, mbid, artist, title) if lib else None,
            feedback=(scores or {}).get(mbid, Feedback.NEUTRAL), needs_token=needs_token,
        )

    # --- album ---

    async def _tracklist(self, release_mbid: str) -> list[TopTrack]:
        data = await self.services.mb.release(release_mbid, inc="recordings+artist-credits")
        out = []
        for medium in (data or {}).get("media") or []:
            for t in medium.get("tracks") or []:
                rec = t.get("recording") or {}
                credits = mb_credits(rec) or mb_credits(t)
                out.append(TopTrack(credits, credit_text(credits), rec.get("title") or t.get("title") or "",
                                    rec.get("id"), int(t.get("length") or rec.get("length") or 0),
                                    tuple(c.mbid for c in credits if c.mbid)))
        return out

    async def _release_for(self, rg_mbid: str, cand: Candidate | None) -> str | None:
        """A release of the group to read the tracklist from: the official one released first."""
        rg = cand.mb if cand and isinstance(cand.mb, MBReleaseGroup) and cand.mb.releases else None
        if rg is None:
            rg = await _quiet(self.services.mb.release_group(rg_mbid, inc="releases"), None)
        if rg is None or not rg.releases:
            return None
        best = min(rg.releases, key=lambda r: (r.status != "Official", r.date or "9999"))
        return best.mbid

    async def album(self, mbid: str, *, username: str | None, token: str | None,
                    cand: Candidate | None = None) -> AlbumCard:
        lb = self.services.lb
        metas, listeners, lib, recs = await asyncio.gather(
            _quiet(lb.release_group_metadata([mbid]), {}),
            _quiet(lb.release_group_listeners(mbid), None),
            self.library(username, "release_groups"),
            self.library(username, "recordings"),
        )
        meta = metas.get(mbid)
        mbrg: MBReleaseGroup | None = cand.mb if cand and isinstance(cand.mb, MBReleaseGroup) else None
        if meta is None and mbrg is None:
            mbrg = await self.services.mb.release_group(mbid, inc="artist-credits+releases+genres")
        if meta is not None:
            tag = meta.raw.get("tag") or {}
            credits, title = meta.artist.artists, meta.name
            artist = meta.artist.name or credit_text(credits)
            types = tuple(t for t in (meta.type, *(mbrg.secondary_types if mbrg else ())) if t)
            released = meta.date
            tags = genres(tag.get("release_group")) or genres(tag.get("artist"))
            caa_id, caa_release = meta.caa_id, meta.caa_release_mbid
        else:
            assert mbrg is not None
            credits, title, artist = mb_credits(mbrg.raw), mbrg.title, mbrg.artist_credit
            types = tuple(t for t in (mbrg.primary_type, *mbrg.secondary_types) if t)
            released, tags = mbrg.first_release_date, mbrg.tags[:TAGS_N]
            caa_id = listeners.caa_id if listeners else None
            caa_release = listeners.caa_release_mbid if listeners else None
        release = caa_release or await self._release_for(mbid, cand)
        tracklist, cover = await asyncio.gather(
            _quiet(self._tracklist(release), []) if release else asyncio.sleep(0, []),
            _quiet(art.resolve_cover(self.services.http, caa_id=caa_id, caa_release_mbid=caa_release,
                                     release_group_mbid=mbid), None),
        )
        top: tuple[TopTrack, ...] = ()
        top_global = needs_token = False
        if recs is not None and tracklist:
            ids = {t.recording_mbid for t in tracklist if t.recording_mbid}
            titles = {norm(t.title) for t in tracklist}
            album_name = norm(title)
            mine = [r for r in recs.items
                    if (r.recording_mbid and r.recording_mbid in ids)
                    or (norm(r.title) in titles and norm(r.release_name) == album_name)]
            top = tuple(TopTrack(r.artists, r.artist_name, r.title, r.recording_mbid, r.listen_count,
                                 r.artist_mbids) for r in mine[:TOP_N])
        if not top and tracklist:
            ids_ = [t.recording_mbid for t in tracklist if t.recording_mbid]
            pops, needs_token = await _gated(lb.recording_popularity(ids_, token=token), {})

            def listens(t: TopTrack) -> int:
                return (pops.get(t.recording_mbid or "") or _NOPOP).total_listen_count or 0

            ranked = sorted((t for t in tracklist if listens(t)), key=lambda t: -listens(t))
            top = tuple(replace(t, listens=listens(t)) for t in ranked[:TOP_N])
            top_global = bool(top)
        lengths = [t.listens for t in tracklist]  # TopTrack.listens holds the length in a tracklist
        return AlbumCard(
            mbid=mbid, title=title, artist=artist, credits=credits, types=types, released=released,
            track_count=len(tracklist) or None,
            length_ms=sum(lengths) if tracklist and all(lengths) else None, tags=tags, cover=cover,
            listeners=listeners, user=UserCount.of(lib, mbid, artist, title) if lib else None,
            top_tracks=top, top_tracks_global=top_global, needs_token=needs_token,
        )

    # --- artist ---

    async def artist(self, mbid: str, *, username: str | None, token: str | None,
                     cand: Candidate | None = None) -> ArtistCard:
        lb = self.services.lb
        metas, listeners, lib, recs, image = await asyncio.gather(
            _quiet(lb.artist_metadata([mbid]), {}),
            _quiet(lb.artist_listeners(mbid), None),
            self.library(username, "artists"),
            self.library(username, "recordings"),
            _quiet(art.artist_image(self.services.http, mbid), None),
        )
        meta = metas.get(mbid)
        mba: MBArtist | None = cand.mb if cand and isinstance(cand.mb, MBArtist) else None
        if meta is None and mba is None:
            mba = await self.services.mb.artist(mbid, inc="genres")
        if meta is not None:
            name, type_, area = meta.name, meta.type, meta.area
            begin, end = meta.begin_year, meta.end_year
            tags = genres((meta.raw.get("tag") or {}).get("artist"))
        else:
            assert mba is not None
            name, type_, area = mba.name, mba.type, mba.area or mba.country
            begin = int(mba.begin[:4]) if _year(mba.begin) else None
            end = int(mba.end[:4]) if _year(mba.end) else None
            tags = mba.tags[:TAGS_N]
        top: tuple[TopTrack, ...] = ()
        top_global = needs_token = False
        if recs is not None:
            mine = [r for r in recs.items if mbid in r.artist_mbids
                    or (not r.artist_mbids and norm(r.artist_name) == norm(name))]
            top = tuple(TopTrack(r.artists, r.artist_name, r.title, r.recording_mbid, r.listen_count,
                                 r.artist_mbids) for r in mine[:TOP_N])
        if not top:
            popular, needs_token = await _gated(lb.top_recordings_for_artist(mbid, token=token), [])
            top = tuple(TopTrack(p.artists, p.artist_name, p.title, p.recording_mbid, p.total_listen_count,
                                 p.artist_mbids) for p in popular[:TOP_N])
            top_global = bool(top)
        return ArtistCard(
            mbid=mbid, name=name, type=type_, area=area, begin_year=begin, end_year=end,
            disambiguation=mba.disambiguation if mba else None, tags=tags, image=image, listeners=listeners,
            user=UserCount.of(lib, mbid, None, name) if lib else None,
            top_tracks=top, top_tracks_global=top_global, needs_token=needs_token,
        )


_NOPOP = Popularity("", None, None)


# --- current / last listen -----------------------------------------------------------------------


async def current_track(services: Services, username: str, *, token: str | None) -> Track:
    """The target's playing-now track (else last listen) with every MBID we can find without a token."""
    lb = services.lb
    try:
        playing, recent = await asyncio.gather(lb.playing_now(username), lb.listens(username, count=1))
    except NotFound:
        raise UserError(f"ListenBrainz user {embeds.sanitize(username)} was not found.") from None
    last = recent.listens[0] if recent.listens else None
    listen = playing or last
    if listen is None:
        raise UserError(f"{embeds.sanitize(username)} has no listens yet.")
    mapped = await map_track(services, listen.track, token=token, hint=last.track if playing and last else None)
    track = mapped.track
    if not track.recording_mbid:
        hit = await _quiet(lb.labs_lookup(track.artist_name, track.title, track.release_name), None)
        if hit is not None:
            track = track.merged(recording_mbid=hit.recording_mbid, release_mbid=hit.release_mbid,
                                 release_group_mbid=hit.release_group_mbid)
            if not track.artist_mbids and hit.artist_mbids:
                track = replace(track, artist_mbids=tuple(hit.artist_mbids))
    return track


async def candidate_for_listen(services: Services, kind: CardKind, track: Track) -> Candidate:
    """What /track, /album or /artist shows for a listen; MB search only when the listen has no MBID."""
    mb = services.mb
    label = embeds.artist_title(track.artist_name, track.title)
    if kind == "track":
        if track.recording_mbid:
            return Candidate("track", track.recording_mbid, track.artist_name, track.title, resolved=True)
        found = group_recordings(await mb.search_recordings(track.title, artist=track.artist_name,
                                                            limit=TRACK_SEARCH_LIMIT), label, None)
        if found:
            return found[0]
        raise UserError(f"No MusicBrainz match for {embeds.sanitize(label)}.")
    if kind == "album":
        rg = track.release_group_mbid
        if not rg and track.recording_mbid:
            meta = (await _quiet(services.lb.recording_metadata([track.recording_mbid]), {})).get(track.recording_mbid)
            if meta is not None and (not track.release_mbid or meta.release_mbid == track.release_mbid):
                rg = meta.release_group_mbid
        if not rg and track.release_mbid:
            raw = await mb.release(track.release_mbid)
            rg = ((raw or {}).get("release-group") or {}).get("id")
        if rg:
            return Candidate("album", rg, track.artist_name, track.release_name or "", resolved=True)
        if not track.release_name:
            raise UserError(f"{embeds.sanitize(label)} has no album information.")
        found = rank_release_groups(await mb.search_release_groups(
            track.release_name, artist=track.artist_name, limit=SEARCH_LIMIT),
            f"{track.artist_name} {track.release_name}", None)
        if found:
            return found[0]
        raise UserError(f"No MusicBrainz match for {embeds.sanitize(embeds.artist_title(track.artist_name, track.release_name))}.")
    if track.artist_mbid:
        return Candidate("artist", track.artist_mbid, track.artists[0].name if track.artists else track.artist_name,
                         "", resolved=True)
    found = await mb.search_raw("artist", lucene_escape(track.artist_name), limit=5)
    exact = [a for a in found if norm(a.name) == norm(track.artist_name)]
    ranked = rank_artists(exact or found, None)
    if ranked:
        return ranked[0]
    raise UserError(f"No MusicBrainz match for {embeds.sanitize(track.artist_name)}.")


# --- embeds ---------------------------------------------------------------------------------------


def duration(ms: int | None) -> str | None:
    if not ms or ms <= 0:
        return None
    s = round(ms / 1000)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def _date(ts: int | None) -> str | None:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d") if ts else None


def _ref(artist: str, credits: tuple[ArtistCredit, ...], **fields: Any) -> SimpleNamespace:
    """An object for the `embeds.linked_*` helpers (they read these attribute names)."""
    return SimpleNamespace(artist_name=artist, artists=credits, artist_mbids=tuple(c.mbid for c in credits if c.mbid),
                           **fields)


def track_heading(card: TrackCard) -> str:
    """`**[Artist](artist) - [Title](track)**`."""
    return embeds.linked_track(_ref(card.artist, card.credits, title=card.title, recording_mbid=card.mbid), bold=True)


def track_album_line(card: TrackCard) -> str:
    """`[Album artist](artist) - [Album](album)`, linking the track's credited artists named in the album artist."""
    album_artist = card.album_artist or card.artist
    within = f" {norm(album_artist)} "
    credits = tuple(c for c in card.credits if norm(c.name) and f" {norm(c.name)} " in within)
    return embeds.linked_album(_ref(album_artist, credits,
                                    release_name=card.album, release_group_mbid=card.release_group_mbid,
                                    release_mbid=card.release_mbid))


def album_heading(card: AlbumCard) -> str:
    return embeds.linked_album(_ref(card.artist, card.credits, release_name=card.title,
                                    release_group_mbid=card.mbid, release_mbid=None), bold=True)


def track_line(t: TopTrack) -> str:
    return embeds.linked_track(t)


def global_line(listens: int | None, users: int | None) -> str | None:
    if not listens:
        return None
    line = f"**{listens:,}** {'listen' if listens == 1 else 'listens'}"
    if users:
        line += f"{embeds.SEP}**{users:,}** {'listener' if users == 1 else 'listeners'}"
    return line


def user_line(u: UserCount, extra: str | None = None) -> str:
    who = f"**{embeds.sanitize(u.user_name)}**"
    if u.listens is not None:
        line = f"**{u.listens:,}** {'listen' if u.listens == 1 else 'listens'} by {who}"
        if u.rank:
            line += f"{embeds.SEP}#{u.rank:,} of {u.total:,} {u.noun}"
    elif u.complete:
        line = f"No listens by {who}"
    else:
        line = f"Not in {who}'s top {u.listed:,} {u.noun}"
    return line + (f"{embeds.SEP}{extra}" if extra else "")


def top_tracks_field(embed: discord.Embed, tracks: Sequence[TopTrack], global_: bool, user: str | None) -> None:
    if not tracks:
        return
    name = "Top tracks" if global_ or not user else f"Top tracks for {user}"
    lines = [f"{track_line(t)} - *{embeds.plural(t.listens, 'listen')}*" for t in tracks]
    embed.add_field(name=embeds.truncate(name, embeds.FIELD_NAME_MAX),
                    value=_fit_lines(lines, embeds.FIELD_VALUE_MAX, numbered=True), inline=False)


def top_listeners_field(embed: discord.Embed, listeners: EntityListeners | None) -> None:
    if listeners is None or not listeners.listeners:
        return
    lines = [f"{embeds.link(x.user_name, links.lb_user(x.user_name))} - *{embeds.plural(x.listen_count, 'listen')}*"
             for x in listeners.listeners[:TOP_N]]
    embed.add_field(name="Top listeners", value=_fit_lines(lines, embeds.FIELD_VALUE_MAX, numbered=True),
                    inline=False)


def _fit_lines(lines: Sequence[str], limit: int, *, numbered: bool = False) -> str:
    out: list[str] = []
    for i, line in enumerate(lines, 1):
        line = f"{i}. {line}" if numbered else line
        if len("\n".join([*out, line])) > limit:
            break
        out.append(line)
    return "\n".join(out)


def _footer(embed: discord.Embed, card: Card, kind: CardKind) -> None:
    parts = []
    if card.user is not None and card.user.as_of:
        parts.append(f"Stats for {card.user.user_name} as of {_date(card.user.as_of)}")
    if card.needs_token:
        parts.append(NEEDS_LOGIN[kind])
    embeds.set_footer(embed, *parts)


def _author(embed: discord.Embed, card: Card, avatar_url: str | None) -> None:
    if card.user is not None:
        embeds.set_lb_author(embed, card.user.user_name, icon_url=avatar_url)


FEEDBACK_LABEL = {Feedback.LOVE: "Loved", Feedback.HATE: "Hated"}


def build_track_embed(card: TrackCard, *, avatar_url: str | None = None) -> discord.Embed:
    head = [track_heading(card)]
    if card.album:
        head.append(track_album_line(card))
    facts = embeds.footer_text(duration(card.length_ms), f"Released {card.released}" if card.released else None)
    if facts:
        head.append(facts)
    stats = [line for line in (
        global_line(card.popularity.total_listen_count, card.popularity.total_user_count) if card.popularity else None,
        user_line(card.user, FEEDBACK_LABEL.get(card.feedback)) if card.user else None,
    ) if line]
    blocks = ["\n".join(head), "\n".join(stats), embeds.sanitize(embeds.SEP.join(card.tags))]
    embed = embeds.base(description="\n\n".join(b for b in blocks if b))
    _author(embed, card, avatar_url)
    embeds.apply_cover(embed, card.cover)
    _footer(embed, card, "track")
    return embeds.fit(embed)


def build_album_embed(card: AlbumCard, *, avatar_url: str | None = None) -> discord.Embed:
    head = [album_heading(card)]
    tracks = embeds.plural(card.track_count, "track") if card.track_count else None
    facts = embeds.footer_text(" + ".join(card.types) or None,
                               f"Released {card.released}" if card.released else None, tracks,
                               duration(card.length_ms))
    if facts:
        head.append(facts)
    stats = [line for line in (
        global_line(card.listeners.total_listen_count, card.listeners.total_user_count) if card.listeners else None,
        user_line(card.user) if card.user else None,
    ) if line]
    blocks = ["\n".join(head), "\n".join(stats), embeds.sanitize(embeds.SEP.join(card.tags))]
    embed = embeds.base(description="\n\n".join(b for b in blocks if b))
    _author(embed, card, avatar_url)
    top_tracks_field(embed, card.top_tracks, card.top_tracks_global, card.user.user_name if card.user else None)
    top_listeners_field(embed, card.listeners)
    embeds.apply_cover(embed, card.cover)
    _footer(embed, card, "album")
    return embeds.fit(embed)


def active_years(type_: str | None, begin: int | None, end: int | None) -> str | None:
    if type_ == "Person":
        return embeds.footer_text(f"Born {begin}" if begin else None, f"Died {end}" if end else None) or None
    if begin and end:
        return f"{begin}–{end}"
    if begin:
        return f"{begin}–present"
    return f"Until {end}" if end else None


def build_artist_embed(card: ArtistCard, *, avatar_url: str | None = None) -> discord.Embed:
    facts = embeds.footer_text(card.type, card.area, active_years(card.type, card.begin_year, card.end_year),
                               card.disambiguation)
    stats = [line for line in (
        global_line(card.listeners.total_listen_count, card.listeners.total_user_count) if card.listeners else None,
        user_line(card.user) if card.user else None,
    ) if line]
    blocks = [embeds.sanitize(facts), "\n".join(stats), embeds.sanitize(embeds.SEP.join(card.tags))]
    embed = embeds.base(card.name, url=links.lb_artist(card.mbid),
                        description="\n\n".join(b for b in blocks if b) or None)
    _author(embed, card, avatar_url)
    top_tracks_field(embed, card.top_tracks, card.top_tracks_global, card.user.user_name if card.user else None)
    top_listeners_field(embed, card.listeners)
    embeds.apply_cover(embed, card.image)
    _footer(embed, card, "artist")
    return embeds.fit(embed)


def build_embed(card: Card, *, avatar_url: str | None = None) -> discord.Embed:
    if isinstance(card, TrackCard):
        return build_track_embed(card, avatar_url=avatar_url)
    if isinstance(card, AlbumCard):
        return build_album_embed(card, avatar_url=avatar_url)
    return build_artist_embed(card, avatar_url=avatar_url)


def card_links(card: Card) -> list[tuple[str, str]]:
    if isinstance(card, TrackCard):
        return [("ListenBrainz", links.lb_track(card.mbid)), ("MusicBrainz", links.mb_recording(card.mbid))]
    if isinstance(card, AlbumCard):
        return [("ListenBrainz", links.lb_album(card.mbid)), ("MusicBrainz", links.mb_release_group(card.mbid))]
    return [("ListenBrainz", links.lb_artist(card.mbid)), ("MusicBrainz", links.mb_artist(card.mbid))]


# --- view -----------------------------------------------------------------------------------------


def menu_options(candidates: Sequence[Candidate], selected: int) -> list[discord.SelectOption]:
    return [discord.SelectOption(label=embeds.truncate(c.label, 100) or "?", value=str(i),
                                 description=embeds.truncate(c.hint, 100) if c.hint else None,
                                 default=i == selected)
            for i, c in enumerate(candidates[:MENU_SIZE])]


class CardView(OwnerView):
    """Link buttons for the shown item, plus (for searches) a menu of the other matches that swaps the
    card in place. Only the invoker can use the menu."""

    def __init__(self, cards: Cards, card: Card, owner_id: int, *, candidates: Sequence[Candidate] = (),
                 username: str | None = None, token: str | None = None, avatar_url: str | None = None,
                 timeout: float = 300.0) -> None:
        super().__init__(owner_id, timeout=timeout)
        self.cards = cards
        self.candidates = list(candidates[:MENU_SIZE])
        self.username = username
        self._token = token
        self.avatar_url = avatar_url
        self.menu: discord.ui.Select[CardView] | None = None
        if len(self.candidates) > 1:
            self.menu = discord.ui.Select(placeholder="Other matches", options=menu_options(self.candidates, 0),
                                          row=0)
            self.menu.callback = self._chosen
            self.add_item(self.menu)
        self._links: list[discord.ui.Button[CardView]] = []
        self.show(card)

    @property
    def interactive(self) -> bool:
        return self.menu is not None

    def show(self, card: Card) -> None:
        for b in self._links:
            self.remove_item(b)
        self._links = [discord.ui.Button(label=label, url=url, row=1) for label, url in card_links(card)]
        for b in self._links:
            self.add_item(b)

    async def select(self, index: int) -> discord.Embed:
        cand = self.candidates[index]
        card = await self.cards.card(cand, username=self.username, token=self._token)
        if self.menu is not None:
            self.menu.options = menu_options(self.candidates, index)
        self.show(card)
        return build_embed(card, avatar_url=self.avatar_url)

    async def _chosen(self, interaction: discord.Interaction) -> None:
        assert self.menu is not None
        await interaction.response.defer()
        embed = await self.select(int(self.menu.values[0]))
        await interaction.edit_original_response(embed=embed, view=self)


# --- command flow ----------------------------------------------------------------------------------

LIBRARY_KIND: dict[CardKind, Kind] = {"track": "recordings", "album": "release_groups", "artist": "artists"}


@dataclass(slots=True)
class Reply:
    embed: discord.Embed
    view: CardView
    card: Card


async def render(cards: Cards, kind: CardKind, query: str | None, *, username: str | None,
                 invoker_token: str | None, owner_id: int = 0, avatar_url: str | None = None) -> Reply:
    """Build a /track, /album or /artist reply. `username` is the target (None: no user rows)."""
    services = cards.services
    query = clean_query(query)
    candidates: list[Candidate]
    if not query:
        if not username:
            raise UserError(accounts.NOT_LINKED)
        track = await current_track(services, username, token=invoker_token)
        candidates = [await candidate_for_listen(services, kind, track)]
    elif ref := parse_ref(query):
        candidates = [Candidate(kind, ref, "", "", resolved=True)]
    else:
        lib, found = await asyncio.gather(cards.library(username, LIBRARY_KIND[kind]),
                                          search(services, kind, query))
        if lib is not None:  # re-rank with the user's library (no new request: search results are cached)
            found = await search(services, kind, query, lib)
        if not found:
            raise UserError(f'No {kind} found for "{embeds.sanitize(embeds.truncate(query, 200))}".')
        candidates = found
    card = await cards.card(candidates[0], username=username, token=invoker_token)
    view = CardView(cards, card, owner_id, candidates=candidates, username=username, token=invoker_token,
                    avatar_url=avatar_url)
    return Reply(build_embed(card, avatar_url=avatar_url), view, card)


# --- autocomplete ---------------------------------------------------------------------------------

AUTOCOMPLETE_WAIT = 2.0


def suggestions(lib: Library | None, current: str, limit: int = 25) -> list[app_commands.Choice[str]]:
    """Items of the user's all-time library whose name contains every typed word."""
    if lib is None:
        return []
    typed = words(current)
    out: list[app_commands.Choice[str]] = []
    for item in lib.items:
        if lib.kind == "artists":
            label, mbid = item.name, item.mbid
        elif lib.kind == "release_groups":
            label, mbid = embeds.artist_title(item.artist_name, item.name), item.release_group_mbid
        else:
            label, mbid = embeds.artist_title(item.artist_name, item.title), item.recording_mbid
        hay = norm(label)
        if all(w in hay for w in typed):
            label = embeds.truncate(label, 100)
            out.append(app_commands.Choice(name=label, value=f"{REF_PREFIX}{mbid}" if mbid else label))
            if len(out) >= limit:
                break
    return out


# --- cog --------------------------------------------------------------------------------------------


class SearchCog(commands.Cog):
    def __init__(self, bot: StylusBot) -> None:
        self.bot = bot
        self._cards: Cards | None = None
        self._warming: dict[str, asyncio.Task[Any]] = {}

    @property
    def cards(self) -> Cards:
        if self._cards is None:  # created on first use (the cog also loads into bare bots for /help)
            self._cards = Cards(self.bot.services)
        return self._cards

    async def _run(self, interaction: discord.Interaction, kind: CardKind, query: str | None,
                   user: discord.User | None, username: str | None) -> None:
        await interaction.response.defer(thinking=True)
        try:
            target = await accounts.resolve_target(self.bot.db, interaction.user, user, username)
            target_name, token, avatar = target.username, target.invoker_token, target.avatar_url
        except UserError:
            if clean_query(query) and user is None and not username:
                target_name, token, avatar = None, None, None  # unlinked invoker searching: no user rows
            else:
                raise
        reply = await render(self.cards, kind, query, username=target_name, invoker_token=token,
                             owner_id=interaction.user.id, avatar_url=avatar)
        await replies.send(interaction, embed=reply.embed, view=reply.view)
        reply.view.interaction = interaction
        if not reply.view.interactive:
            reply.view.stop()

    async def _complete(self, interaction: discord.Interaction, current: str, kind: Kind
                        ) -> list[app_commands.Choice[str]]:
        try:
            link = await self.bot.db.get_user(interaction.user.id)
        except Exception:  # noqa: BLE001 - autocomplete must answer
            return []
        if link is None:
            return []
        lib = self.cards.libraries.peek(link.lb_username, kind)
        if lib is None:
            key = f"{link.lb_username.casefold()}:{kind}"
            task = self._warming.get(key)
            if task is None or task.done():
                task = self._warming[key] = asyncio.create_task(self.cards.library(link.lb_username, kind))
            try:
                lib = await asyncio.wait_for(asyncio.shield(task), AUTOCOMPLETE_WAIT)
            except (asyncio.TimeoutError, UserError, HttpError):
                return []
        return suggestions(lib, current)

    @app_commands.command(name="track", description="Show a track: listens, your listens, album, tags")
    @app_commands.describe(query="Artist - Title (empty: what the user is playing now)",
                           user="Discord user with a linked account", username="ListenBrainz username")
    async def track(self, interaction: discord.Interaction, query: str | None = None,
                    user: discord.User | None = None, username: str | None = None) -> None:
        await self._run(interaction, "track", query, user, username)

    @track.autocomplete("query")
    async def _track_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._complete(interaction, current, "recordings")

    @app_commands.command(name="album", description="Show an album: listens, your listens, top tracks")
    @app_commands.describe(query="Artist - Album (empty: what the user is playing now)",
                           user="Discord user with a linked account", username="ListenBrainz username")
    async def album(self, interaction: discord.Interaction, query: str | None = None,
                    user: discord.User | None = None, username: str | None = None) -> None:
        await self._run(interaction, "album", query, user, username)

    @album.autocomplete("query")
    async def _album_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._complete(interaction, current, "release_groups")

    @app_commands.command(name="artist", description="Show an artist: listens, your listens, top tracks")
    @app_commands.describe(query="Artist name (empty: what the user is playing now)",
                           user="Discord user with a linked account", username="ListenBrainz username")
    async def artist(self, interaction: discord.Interaction, query: str | None = None,
                     user: discord.User | None = None, username: str | None = None) -> None:
        await self._run(interaction, "artist", query, user, username)

    @artist.autocomplete("query")
    async def _artist_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._complete(interaction, current, "artists")


async def setup(bot: StylusBot) -> None:
    await bot.add_cog(SearchCog(bot))


# --- dev render tool hook ------------------------------------------------------------------------


def register_renders(register: Callable[..., None]) -> None:
    def add_args(parser: ArgumentParser) -> None:
        parser.add_argument("query", nargs="?", default=None, help="search text (empty: the user's current track)")
        parser.add_argument("--username", help="target ListenBrainz username (empty: no user rows)")
        parser.add_argument("--pick", type=int, default=0, help="show menu option N (0-based) instead of the best")
        parser.add_argument("--menu", action="store_true", help="print the select menu options to stderr")

    def runner(kind: CardKind) -> Callable[[Services, Namespace], Awaitable[tuple[discord.Embed, Any]]]:
        async def run(services: Services, args: Namespace) -> tuple[discord.Embed, Any]:
            cards = Cards(services)
            reply = await render(cards, kind, args.query, username=args.username, invoker_token=args.invoker_token)
            embed = reply.embed
            if args.pick:
                embed = await reply.view.select(args.pick)
            if args.menu:
                for c in reply.view.candidates:
                    print(f"# option: {c.label} | {c.hint or ''}", file=sys.stderr)
            return embed, reply.view
        return run

    register("track", "Track card (/track)", add_args, runner("track"))
    register("album", "Album card (/album)", add_args, runner("album"))
    register("artist", "Artist card (/artist)", add_args, runner("artist"))
