"""/track, /album, /artist: info cards for an item (searched, or the target user's current / last track).
/glartist and /glalbum: the same cards with ListenBrainz's own top listeners wherever they run.

A linked target's own listens come from their synced history (sync.py), else from their LB all-time stats.
In a server channel where the bot is a member, the cards list the server's top listeners (linked members
who can see the channel, by their synced listens) instead of ListenBrainz's."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from lbzbot import accounts, art, embeds, guilds, history, links, replies
from lbzbot.accounts import TokenSource
from lbzbot.art import CoverArt
from lbzbot.cogs.nowplaying import map_track
from lbzbot.db import Database
from lbzbot.errors import TokenRequired, UserError
from lbzbot.http import _MISS, HttpError, NotFound, SearchUnavailable, TTLCache
from lbzbot.lb.models import (
    ArtistCredit,
    EntityListeners,
    Feedback,
    Popularity,
    ReleaseGroupMetadata,
    StatRecording,
    StatReleaseGroup,
    Track,
)
from lbzbot.library import NOUNS, Kind, Library, LibraryCache, norm, words
from lbzbot.mb.client import MBArtist, MBRecording, MBRelease, MBReleaseGroup, lucene_escape
from lbzbot.services import Services
from lbzbot.views import OwnerView

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from lbzbot.bot import LBzBot

log = logging.getLogger(__name__)

CardKind = Literal["track", "album", "artist"]
SEARCH_LIMIT = 25  # MB artists fetched per search (one request), ranked by LB popularity
ALBUM_SEARCH_LIMIT = 100  # release groups
TRACK_SEARCH_LIMIT = 100  # recordings: one title can have hundreds (covers, remixes, DJ edits)
SITEWIDE_MATCHES = 20  # entries of LB's sitewide top 1,000 added to a search's candidates
MENU_SIZE = 10  # matches offered in the select menu
TOP_N = 5  # top tracks / top listeners per card
TAGS_N = 5
CARD_TTL = 120.0
SITEWIDE_TTL = 6 * 3600.0
REF_PREFIX = "mbid:"  # autocomplete values that point at an exact item
STALE_SYNC = 24 * 3600  # a synced count older than this shows its age

NEEDS_LOGIN = {"track": "Global listens need /login", "album": "Album listeners need /login",
               "artist": "Popular tracks need /login"}


async def _quiet[T](coro: Awaitable[T], default: T) -> T:
    """Await an optional request; a failure only drops that detail from the card."""
    try:
        return await coro
    except (TimeoutError, HttpError) as exc:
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


# entity of a pasted MB / LB URL path -> what it is ("release" is an album edition; anything else is unsupported)
_URL_ENTITIES: dict[str, str] = {
    "artist": "artist", "release-group": "album", "album": "album", "release": "release",
    "recording": "track", "track": "track",
}


@dataclass(frozen=True, slots=True)
class Ref:
    """An exact item: an autocomplete pick or pasted MBID (`entity` None: the command's kind), or a URL."""

    mbid: str
    entity: str | None = None  # "artist" | "album" | "release" | "track", or the URL's own word if unsupported


def parse_ref(query: str) -> Ref | None:
    """An autocomplete pick (`mbid:<uuid>`), a pasted bare MBID, or an MB / LB URL with its entity type."""
    q = clean_query(query).lower()
    q = q.removeprefix(REF_PREFIX)
    m = re.search(r"(?:musicbrainz\.org|listenbrainz\.org)/([a-z-]+)/([0-9a-f-]{36})", q)
    if m:
        return Ref(m.group(2), _URL_ENTITIES.get(m.group(1), m.group(1))) if _UUID.match(m.group(2)) else None
    return Ref(q) if _UUID.match(q) else None


_COMMAND_FOR = {"artist": "artist", "album": "album", "release": "album", "track": "track"}


async def resolve_ref(services: Services, kind: CardKind, ref: Ref) -> str:
    """The MBID to show for `kind`: a release link opens its album; a link to another type is refused."""
    if ref.entity is None or ref.entity == kind:
        return ref.mbid
    if kind == "album" and ref.entity == "release":
        data = await services.mb.release(ref.mbid, inc="release-groups")
        rg = ((data or {}).get("release-group") or {}).get("id")
        if not rg:
            raise UserError("No album found for that release.")
        return rg
    command = _COMMAND_FOR.get(ref.entity)
    if command is None:
        raise UserError("That link is not to an artist, album or track.")
    what = "an album" if ref.entity in ("album", "release") else f"a {ref.entity}"
    raise UserError(f"That link is to {what}. Use /{command} for it.")


def cross_field_query(fields: Sequence[str], text: str, max_words: int = 12) -> str | None:
    """Lucene query requiring every word in any of the fields: `(recording:"a" OR artist:"a") AND ...`."""
    ws = list(dict.fromkeys(words(text)))[:max_words]
    if not ws:
        return None
    return " AND ".join("(" + " OR ".join(f'{f}:"{lucene_escape(w)}"' for f in fields) + ")" for w in ws)


def match_rank(query_words: set[str], artist: str, title: str) -> tuple[int, int]:
    """(tier, -artist word hits). Tier 0: the title is fully typed and the other words are in the artist
    name; 1: every word appears somewhere; 2: partial. Rankings sort by tier, then listens, then hits."""
    a, t = set(words(artist)), set(words(title))
    if not t:  # a title of symbols (Bowie's "★"): MB matched it by an alias, so it holds the other words
        t = query_words - a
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
    resolved: bool = False  # mbid is final (a track's most listened recording is found on demand)
    listens: int = 0  # LB popularity (all time) of the match: the best member for a track
    total_listens: int = 0  # a track: all its recordings' listens (the ranking key); else = listens
    complete: bool = True  # members hold every recording of this track (else `resolve_recording` searches)

    @property
    def label(self) -> str:
        return self.artist if self.kind == "artist" else embeds.artist_title(self.artist, self.title)

    @property
    def artist_mbid(self) -> str | None:
        return next((c.mbid for c in self.credits if c.mbid), None)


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


def _mb_credit_list(credits: Sequence[ArtistCredit], fallback: str, mbids: Sequence[str] = ()) -> list[dict[str, Any]]:
    """MB-style artist credit; LB's sitewide lists give only the credit text and the artists' MBIDs, which
    become one credit for the main artist (enough to group it with MB's recordings of the track)."""
    if not credits:
        return [{"name": fallback, **({"artist": {"id": mbids[0]}} if mbids else {})}]
    return [{"name": c.name, "joinphrase": c.join_phrase, **({"artist": {"id": c.mbid}} if c.mbid else {})}
            for c in credits]


def sitewide_recording(r: StatRecording) -> MBRecording:
    """A sitewide top-tracks entry in the shape of an MB search hit (`raw["sitewide"]` marks it)."""
    release = [{"id": r.release_mbid, "title": r.release_name}] if r.release_mbid and r.release_name else []
    return MBRecording.parse({"id": r.recording_mbid, "title": r.title, "releases": release, "sitewide": True,
                              "artist-credit": _mb_credit_list(r.artists, r.artist_name, r.artist_mbids)})


def sitewide_release_group(r: StatReleaseGroup, meta: ReleaseGroupMetadata | None) -> MBReleaseGroup:
    raw: dict[str, Any] = {"id": r.release_group_mbid, "title": r.name, "sitewide": True,
                           "artist-credit": _mb_credit_list(r.artists, r.artist_name, r.artist_mbids)}
    if meta is not None:
        raw.update({"primary-type": meta.type, "first-release-date": meta.date})
    return MBReleaseGroup.parse(raw)


def sitewide_matches[T](items: Sequence[T], query: str, artist_of: Callable[[T], str], title_of: Callable[[T], str],
                        limit: int = SITEWIDE_MATCHES) -> list[T]:
    """Entries of a sitewide top list holding every word of the query (most listened first)."""
    qw = set(words(query))
    if not qw:
        return []
    out = []
    for item in items:
        if qw <= set(words(artist_of(item))) | set(words(title_of(item))):
            out.append(item)
            if len(out) >= limit:
                break
    return out


def _listens(pops: Mapping[str, Popularity], mbid: str | None) -> int:
    pop = pops.get(mbid or "")
    return (pop.total_listen_count or 0) if pop else 0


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


def track_key(rec: MBRecording) -> tuple[str, str]:
    """Recordings of one track: same main artist (MBID, else name) and same title."""
    return (rec.artist_mbids[0] if rec.artist_mbids else norm(rec.artist_credit)), norm(rec.title)


def best_recording(members: Sequence[MBRecording], pops: Mapping[str, Popularity]) -> MBRecording:
    """The most listened recording; without listens, the plain studio one."""
    return min(members, key=lambda m: (-_listens(pops, m.mbid), _recording_quality(m)))


def group_recordings(recs: Sequence[MBRecording], query: str, lib: Library | None,
                     pops: Mapping[str, Popularity] | None = None, *, complete: bool = True) -> list[Candidate]:
    """Distinct tracks, best match first: name match, then all-time listens on LB (summed over the track's
    recordings), then the user's library. Each track shows its most listened recording. `complete`: `recs` hold every match MB has."""
    pops = pops or {}
    groups: dict[tuple[str, str], Candidate] = {}
    order: dict[tuple[str, str], int] = {}
    seen: set[str] = set()
    for i, rec in enumerate(recs):
        if rec.raw.get("video") or rec.mbid in seen:
            continue
        seen.add(rec.mbid)
        key = track_key(rec)
        cand = groups.get(key)
        if cand is None:
            groups[key] = Candidate("track", rec.mbid, rec.artist_credit, rec.title, mb_credits(rec.raw),
                                    mb=rec, members=[rec])
            order[key] = i
        else:
            cand.members.append(rec)
    for cand in groups.values():
        best = best_recording(cand.members, pops)
        cand.mb, cand.mbid, cand.hint = best, best.mbid, _recording_hint(best)
        cand.artist, cand.title, cand.credits = best.artist_credit, best.title, mb_credits(best.raw)
        cand.listens = _listens(pops, best.mbid)
        cand.total_listens = sum(_listens(pops, m.mbid) for m in cand.members)
        # a sitewide top entry is the recording most listens map to: no need to look for others
        cand.complete = complete or any(m.raw.get("sitewide") for m in cand.members)
    qw = set(words(query))

    def mine(cand: Candidate) -> int:
        if lib is None:
            return 0
        return max((e.listen_count for m in cand.members if (e := lib.find(m.mbid, m.artist_credit, m.title))),
                   default=0)

    def key(item: tuple[tuple[str, str], Candidate]) -> tuple[Any, ...]:
        k, cand = item
        # releases the track is on: the well-known song is on many, a mis-credited cover on one
        releases = sum(len(m.raw.get("releases") or ()) for m in cand.members)
        tier, hits = match_rank(qw, cand.artist, cand.title)
        return (tier, -cand.total_listens, -mine(cand), hits, -releases, order[k])

    return [c for _, c in sorted(groups.items(), key=key)]


_TYPE_ORDER = {"Album": 0, "EP": 1, "Single": 2}


def rank_release_groups(rgs: Sequence[MBReleaseGroup], query: str, lib: Library | None,
                        pops: Mapping[str, Popularity] | None = None) -> list[Candidate]:
    """Name match, then all-time listens on LB, then the user's library, then albums before EPs and singles."""
    pops = pops or {}
    qw = set(words(query))
    out = []
    seen: set[str] = set()
    for i, rg in enumerate(rgs):
        if rg.mbid in seen:
            continue
        seen.add(rg.mbid)
        entry = lib.find(rg.mbid, rg.artist_credit, rg.title) if lib else None
        kinds = " + ".join(t for t in (rg.primary_type, *rg.secondary_types) if t) or None
        cand = Candidate("album", rg.mbid, rg.artist_credit, rg.title, mb_credits(rg.raw),
                         hint=embeds.footer_text(_year(rg.first_release_date), kinds) or None, mb=rg, resolved=True,
                         listens=_listens(pops, rg.mbid))
        # an album is also known by its releases' titles (Bowie's "★" has releases called "Blackstar")
        titles = dict.fromkeys([rg.title, *(r.get("title") or "" for r in rg.raw.get("releases") or ())])
        tier, hits = min(match_rank(qw, rg.artist_credit, t) for t in titles if t)
        sort = (tier, -cand.listens, -(entry.listen_count if entry else 0), hits,
                int(bool(rg.secondary_types)), _TYPE_ORDER.get(rg.primary_type or "", 3), i)
        out.append((sort, cand))
    return [c for _, c in sorted(out, key=lambda x: x[0])]


def artist_names(a: MBArtist) -> set[str]:
    """Comparable forms of an artist's name, sort name and aliases."""
    names = {norm(a.name), norm(a.sort_name)}
    names.update(norm(x.get("name")) for x in a.raw.get("aliases") or [] if isinstance(x, dict))
    names.update(norm(x.get("sort-name")) for x in a.raw.get("aliases") or [] if isinstance(x, dict))
    names.discard("")
    return names


def rank_artists(artists: Sequence[MBArtist], lib: Library | None, query: str = "",
                 pops: Mapping[str, Popularity] | None = None) -> list[Candidate]:
    """Artists whose name (or an alias) is exactly the query first, most listened on LB first; the rest by
    MB's own relevance, then listens."""
    pops = pops or {}
    q = norm(query)
    out = []
    for i, a in enumerate(artists):
        entry = lib.find(a.mbid, None, a.name) if lib else None
        cand = Candidate("artist", a.mbid, a.name, "", (ArtistCredit(a.name, a.mbid),),
                         hint=embeds.footer_text(a.type, a.area or a.country, a.disambiguation) or None,
                         mb=a, resolved=True, listens=_listens(pops, a.mbid))
        exact = bool(q) and q in artist_names(a)
        relevance = 0 if exact else -(a.score or 0) // 10
        out.append(((int(not exact), relevance, -cand.listens, -(entry.listen_count if entry else 0), i), cand))
    return [c for _, c in sorted(out, key=lambda x: x[0])]


async def _search_tracks(cards: Cards, query: str, lib: Library | None) -> list[Candidate]:
    services = cards.services
    mb, lb = services.mb, services.lb
    artist, title = split_query(query)
    sitewide = asyncio.ensure_future(cards.sitewide("recordings"))
    found: list[MBRecording] = []
    total = 0
    failed: Exception | None = None
    if artist:
        try:
            found, total = await mb.search_counted(
                "recording", f'recording:"{lucene_escape(title)}" AND artist:"{lucene_escape(artist)}"',
                limit=TRACK_SEARCH_LIMIT)
        except SearchUnavailable as exc:  # search is down: no second search
            failed = exc
        except (TimeoutError, HttpError) as exc:
            log.debug("optional request failed: %s", exc)
    if not found and failed is None:
        q = cross_field_query(("recording", "artist"), query)
        if q:
            try:
                found, total = await mb.search_counted("recording", q, limit=TRACK_SEARCH_LIMIT)
            except (TimeoutError, HttpError) as exc:
                failed = exc
    top = await sitewide
    extra = [sitewide_recording(r) for r in sitewide_matches(top, query, lambda r: r.artist_name, lambda r: r.title)
             if r.recording_mbid]
    if failed is not None and not extra:
        raise failed
    if not found and not extra and artist:
        hit = await _quiet(lb.labs_lookup(artist, title), None)
        if hit is not None and hit.recording_mbid:
            return [Candidate("track", hit.recording_mbid, hit.artist_credit_name, hit.recording_name,
                              resolved=True)]
    recs = [*found, *extra]
    pops = await _quiet(lb.recording_popularity([r.mbid for r in recs]), {})
    return group_recordings(recs, query, lib, pops, complete=total <= len(found))


async def _search_albums(cards: Cards, query: str, lib: Library | None) -> list[Candidate]:
    services = cards.services
    mb, lb = services.mb, services.lb
    artist, title = split_query(query)
    sitewide = asyncio.ensure_future(cards.sitewide("release_groups"))
    found: list[MBReleaseGroup] = []
    failed: Exception | None = None
    if artist:
        try:
            found = await mb.search_raw(
                "release-group", f'releasegroup:"{lucene_escape(title)}" AND artist:"{lucene_escape(artist)}"',
                limit=ALBUM_SEARCH_LIMIT)
        except SearchUnavailable as exc:  # search is down: no second search
            failed = exc
        except (TimeoutError, HttpError) as exc:
            log.debug("optional request failed: %s", exc)
    if not found and failed is None:
        q = cross_field_query(("releasegroup", "alias", "release", "artist"), query)
        try:
            found = await mb.search_raw("release-group", q, limit=ALBUM_SEARCH_LIMIT) if q else []
        except (TimeoutError, HttpError) as exc:
            failed = exc
    top = await sitewide
    ids = {rg.mbid for rg in found}
    extra = [r for r in sitewide_matches(top, query, lambda r: r.artist_name, lambda r: r.name)
             if r.release_group_mbid and r.release_group_mbid not in ids]
    if failed is not None and not extra:
        raise failed
    pops, metas = await asyncio.gather(
        _quiet(lb.release_group_popularity([*ids, *(r.release_group_mbid or "" for r in extra)]), {}),
        _quiet(lb.release_group_metadata(r.release_group_mbid or "" for r in extra), {}))
    rgs = [*found, *(sitewide_release_group(r, metas.get(r.release_group_mbid or "")) for r in extra)]
    return rank_release_groups(rgs, query, lib, pops)


async def _search_artists(cards: Cards, query: str, lib: Library | None) -> list[Candidate]:
    mb, lb = cards.services.mb, cards.services.lb
    found = await mb.search_raw("artist", lucene_escape(query), limit=SEARCH_LIMIT)
    name = query
    if not found:
        artist, _title = split_query(query)
        if artist:
            found, name = await mb.search_raw("artist", lucene_escape(artist), limit=SEARCH_LIMIT), artist
    pops = await _quiet(lb.artist_popularity([a.mbid for a in found]), {})
    return rank_artists(found, lib, name, pops)


async def search(cards: Cards, kind: CardKind, query: str, lib: Library | None = None) -> list[Candidate]:
    """MusicBrainz search (one request, a second only when the first finds nothing), plus LB's sitewide top
    lists for tracks and albums, ranked with LB's all-time popularity (one request)."""
    query = clean_query(query)
    fetch = {"track": _search_tracks, "album": _search_albums, "artist": _search_artists}[kind]
    return await fetch(cards, query, lib)


async def resolve_recording(services: Services, cand: Candidate) -> Candidate:
    """Show a track's most listened recording. When the search only held some of the track's recordings,
    fetch them all (one MB search by artist MBID and title) and compare their listens."""
    if cand.kind != "track" or cand.resolved:
        return cand
    members: list[MBRecording] = list(cand.members)
    pops: dict[str, Popularity] = {}
    mbid = cand.artist_mbid
    if not cand.complete and mbid:
        more = await _quiet(services.mb.search_raw(
            "recording", f'recording:"{lucene_escape(cand.title)}" AND arid:"{mbid}"', limit=TRACK_SEARCH_LIMIT), [])
        have = {m.mbid for m in members}
        members += [r for r in more if r.mbid not in have and track_key(r) == (mbid, norm(cand.title))
                    and not r.raw.get("video")]
        pops = await _quiet(services.lb.recording_popularity([m.mbid for m in members]), {})
    if members and (pops or cand.listens):
        if pops:
            best = best_recording(members, pops)
            if _listens(pops, best.mbid) > cand.listens:
                cand.mb, cand.mbid, cand.listens = best, best.mbid, _listens(pops, best.mbid)
                cand.artist, cand.title, cand.credits = best.artist_credit, best.title, mb_credits(best.raw)
        cand.members, cand.resolved = members, True
        return cand
    # no listens known for any recording: use LB's canonical one (the one listens map to), if its mapper knows it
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

    @classmethod
    def synced(cls, c: history.SyncedCount, kind: Kind, *, now: float | None = None) -> UserCount:
        """From the user's synced history: every item is counted; dated only when the sync is old."""
        now = time.time() if now is None else now
        stale = c.synced_at is not None and now - c.synced_at > STALE_SYNC
        return cls(c.user_name, c.listens or None, c.rank, c.total, c.total, True,
                   c.synced_at if stale else None, NOUNS[kind])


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
class AlbumTrack:
    """One track of an album's tracklist."""

    title: str
    recording_mbid: str | None
    credits: tuple[ArtistCredit, ...] = ()
    length_ms: int | None = None

    def top(self, listens: int) -> TopTrack:
        return TopTrack(self.credits, credit_text(self.credits), self.title, self.recording_mbid, listens,
                        tuple(c.mbid for c in self.credits if c.mbid))


def lb_tracklist(raw: Any) -> list[AlbumTrack]:
    """The tracklist in LB release-group metadata (`inc=recording`): LB's album page shows the same one."""
    out = []
    for medium in (raw or {}).get("mediums") or [] if isinstance(raw, dict) else []:
        for t in medium.get("tracks") or []:
            if isinstance(t, dict) and t.get("name"):
                out.append(AlbumTrack(t["name"], t.get("recording_mbid"), ArtistCredit.parse_list(t.get("artists")),
                                      t.get("length")))
    return out


def album_global_tracks(tracklist: Sequence[AlbumTrack], pops: Mapping[str, Popularity]) -> list[TopTrack]:
    """Tracks by all-time listens; a song on the album twice (e.g. a bonus mix) counts once, its best."""
    best: dict[str, TopTrack] = {}
    for t in tracklist:
        n = _listens(pops, t.recording_mbid)
        k = norm(t.title)
        if n and (k not in best or n > best[k].listens):
            best[k] = t.top(n)
    return sorted(best.values(), key=lambda t: -t.listens)


def album_user_tracks(lib: Library, tracklist: Sequence[AlbumTrack], album_title: str) -> list[TopTrack]:
    """The user's listens of each song on the album, summed over every recording of it they listened to:
    the tracklist's own recordings, and same-titled ones they listened to on a release of this album's name
    (other editions often have their own recording MBIDs)."""
    by_id = {t.recording_mbid: t for t in tracklist if t.recording_mbid}
    by_title: dict[str, AlbumTrack] = {}
    for t in tracklist:
        by_title.setdefault(norm(t.title), t)
    album = norm(album_title)
    totals: dict[str, int] = {}
    for r in lib.items:
        t = by_id.get(r.recording_mbid or "")
        if t is None and norm(r.release_name) == album:
            t = by_title.get(norm(r.title))
        if t is not None:
            k = norm(t.title)
            totals[k] = totals.get(k, 0) + r.listen_count
    ranked = sorted(totals.items(), key=lambda kv: -kv[1])
    return [by_title[k].top(n) for k, n in ranked]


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
    popularity: Popularity | None = None  # all-time listens / listeners (LB popularity, same source as tracks)
    listeners: EntityListeners | None = None  # top ListenBrainz listeners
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
    popularity: Popularity | None = None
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

    def __init__(self, services: Services, db: Database | None = None) -> None:
        self.services = services
        self.db = db  # synced listen counts (None: stats only)
        self.libraries = LibraryCache(services.lb)
        self._cards = TTLCache(max_size=256)
        self._sitewide = TTLCache(max_size=4)
        self._sitewide_inflight: dict[str, asyncio.Future[tuple[Any, ...]]] = {}

    async def sitewide(self, kind: Literal["recordings", "release_groups"]) -> tuple[Any, ...]:
        """LB's sitewide all-time top 1,000 tracks or albums (parsed once, kept for hours; empty on failure)."""
        hit = self._sitewide.get(kind)
        if hit is not _MISS:
            return hit
        pending = self._sitewide_inflight.get(kind)
        if pending is None:
            pending = self._sitewide_inflight[kind] = asyncio.ensure_future(self._fetch_sitewide(kind))
            pending.add_done_callback(lambda _: self._sitewide_inflight.pop(kind, None))
        return await asyncio.shield(pending)

    async def _fetch_sitewide(self, kind: Literal["recordings", "release_groups"]) -> tuple[Any, ...]:
        lb = self.services.lb
        fetch = lb.sitewide_recordings if kind == "recordings" else lb.sitewide_release_groups
        page = await _quiet(fetch(), None)
        items = page.items if page else ()
        self._sitewide.set(kind, items, SITEWIDE_TTL if items else 60.0)
        return items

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

    async def synced(self, username: str | None) -> bool:
        """The user has synced counts (a linked account whose import has finished)."""
        if self.db is None or not username:
            return False
        st = await self.db.get_sync(username)
        return st is not None and st.ready

    async def card(self, cand: Candidate, *, username: str | None, token: str | None) -> Card:
        cand = await resolve_recording(self.services, cand)
        if not cand.mbid:
            raise UserError(f"No MusicBrainz match for {embeds.sanitize(cand.label)}.")
        synced = await self.synced(username)
        key = f"{cand.kind}:{cand.mbid}:{(username or '').casefold()}:{bool(token)}:{synced}"
        hit = self._cards.get(key)
        if hit is _MISS:
            fetch = {"track": self.track, "album": self.album, "artist": self.artist}[cand.kind]
            # synced users' own count is read below, fresh each time: no stats list for it
            hit = await fetch(cand.mbid, username=username, token=token, cand=cand, stats_count=not synced)
            self._cards.set(key, hit, CARD_TTL)
        return await self.with_synced_count(hit, username) if synced else hit

    async def with_synced_count(self, card: Card, username: str | None) -> Card:
        """The card with the user's listens from their synced history."""
        if self.db is None or not username:
            return card
        kind: Kind = "recordings" if isinstance(card, TrackCard) else (
            "release_groups" if isinstance(card, AlbumCard) else "artists")
        found = await history.user_count(self.db, username, synced_item(card))
        return card if found is None else replace(card, user=UserCount.synced(found, kind))

    # --- track ---

    async def track(self, mbid: str, *, username: str | None, token: str | None,
                    cand: Candidate | None = None, stats_count: bool = True) -> TrackCard:
        lb = self.services.lb
        metas, lib, scores, (pops, needs_token) = await asyncio.gather(
            _quiet(lb.recording_metadata([mbid]), {}),
            self.library(username if stats_count else None, "recordings"),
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

    async def _tracklist(self, release_mbid: str) -> list[AlbumTrack]:
        """Tracklist of one release from MusicBrainz (when LB has none for the album)."""
        data = await self.services.mb.release(release_mbid, inc="recordings+artist-credits")
        out = []
        for medium in (data or {}).get("media") or []:
            for t in medium.get("tracks") or []:
                rec = t.get("recording") or {}
                credits = mb_credits(rec) or mb_credits(t)
                out.append(AlbumTrack(rec.get("title") or t.get("title") or "", rec.get("id"), credits,
                                      t.get("length") or rec.get("length")))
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

    async def _album_totals(self, mbid: str, artist_mbid: str | None, release_ids: Callable[[], Awaitable[list[str] | None]],
                            token: str | None) -> tuple[Popularity | None, bool]:
        """All-time listens and listeners of an album from LB popularity, the source of the track counts.
        LB serves an album's listeners in the artist's top albums (token only); without a token the listens
        are summed over the album's releases (one MB request; no total when MB fails, rather than a partial
        sum) and the listener count is left out. Returns (totals, listeners refused for want of a token)."""
        lb = self.services.lb
        if token and artist_mbid:
            top = await _quiet(lb.top_release_groups_for_artist(artist_mbid, token=token), [])
            hit = next((p for p in top if p.release_group_mbid == mbid), None)
            if hit is not None:
                return Popularity(mbid, hit.total_listen_count, hit.total_user_count), False
        ids = await release_ids()
        if not ids:
            return None, not token
        pops = await _quiet(lb.release_popularity(ids), {})
        listens = sum(_listens(pops, i) for i in ids)
        return (Popularity(mbid, listens, None) if listens else None), not token

    async def album(self, mbid: str, *, username: str | None, token: str | None,
                    cand: Candidate | None = None, stats_count: bool = True) -> AlbumCard:
        lb, mb = self.services.lb, self.services.mb
        mbrg: MBReleaseGroup | None = cand.mb if cand and isinstance(cand.mb, MBReleaseGroup) else None
        # MB's release list is only needed without a token: start it now (it waits for MB's 1 req/s slot)
        browse: asyncio.Future[list[MBRelease] | None] | None = None if token else asyncio.ensure_future(
            _quiet(mb.release_group_releases(mbid), None))
        try:
            metas, listeners, lib, recs = await asyncio.gather(
                _quiet(lb.release_group_metadata([mbid], recordings=True), {}),
                _quiet(lb.release_group_listeners(mbid), None),
                self.library(username if stats_count else None, "release_groups"),
                self.library(username, "recordings"),
            )
            meta = metas.get(mbid)
            if meta is None and mbrg is None:
                mbrg = await mb.release_group(mbid, inc="artist-credits+releases+genres")
            tracklist: list[AlbumTrack] = []
            if meta is not None:
                tag = meta.raw.get("tag") or {}
                credits, title = meta.artist.artists, meta.name
                artist = meta.artist.name or credit_text(credits)
                types = tuple(t for t in (meta.type, *(mbrg.secondary_types if mbrg else ())) if t)
                released = meta.date
                tags = genres(tag.get("release_group")) or genres(tag.get("artist"))
                caa_id, caa_release = meta.caa_id, meta.caa_release_mbid
                tracklist = lb_tracklist(meta.raw.get("recording"))
                lb_release = (meta.raw.get("recording") or {}).get("release_mbid")
            else:
                assert mbrg is not None
                credits, title, artist = mb_credits(mbrg.raw), mbrg.title, mbrg.artist_credit
                types = tuple(t for t in (mbrg.primary_type, *mbrg.secondary_types) if t)
                released, tags = mbrg.first_release_date, mbrg.tags[:TAGS_N]
                caa_id = listeners.caa_id if listeners else None
                caa_release = listeners.caa_release_mbid if listeners else None
                lb_release = None
            if not tracklist:
                release = caa_release or await self._release_for(mbid, cand)
                tracklist = await _quiet(self._tracklist(release), []) if release else []

            async def release_ids() -> list[str] | None:
                nonlocal browse
                if browse is None:
                    browse = asyncio.ensure_future(_quiet(mb.release_group_releases(mbid), None))
                found = await browse
                if found is None:
                    return None
                return list(dict.fromkeys(x for x in (lb_release, caa_release, *(r.mbid for r in found)) if x))

            artist_mbid = next((c.mbid for c in credits if c.mbid), None)
            (totals, needs_token), pops, cover = await asyncio.gather(
                self._album_totals(mbid, artist_mbid, release_ids, token),
                _quiet(lb.recording_popularity([t.recording_mbid for t in tracklist if t.recording_mbid]), {}),
                _quiet(art.resolve_cover(self.services.http, caa_id=caa_id, caa_release_mbid=caa_release,
                                         release_group_mbid=mbid), None),
            )
        finally:
            if browse is not None:
                browse.cancel()
        top: tuple[TopTrack, ...] = ()
        top_global = False
        if recs is not None and tracklist:
            top = tuple(album_user_tracks(recs, tracklist, title)[:TOP_N])
        if not top and tracklist:
            top = tuple(album_global_tracks(tracklist, pops)[:TOP_N])
            top_global = bool(top)
        lengths = [t.length_ms for t in tracklist]
        return AlbumCard(
            mbid=mbid, title=title, artist=artist, credits=credits, types=types, released=released,
            track_count=len(tracklist) or None,
            length_ms=sum(x or 0 for x in lengths) if tracklist and all(lengths) else None, tags=tags,
            cover=cover, popularity=totals, listeners=listeners,
            user=UserCount.of(lib, mbid, artist, title) if lib else None,
            top_tracks=top, top_tracks_global=top_global, needs_token=needs_token,
        )

    # --- artist ---

    async def artist(self, mbid: str, *, username: str | None, token: str | None,
                     cand: Candidate | None = None, stats_count: bool = True) -> ArtistCard:
        lb = self.services.lb
        metas, pops, listeners, lib, recs, image = await asyncio.gather(
            _quiet(lb.artist_metadata([mbid]), {}),
            _quiet(lb.artist_popularity([mbid], token=token), {}),
            _quiet(lb.artist_listeners(mbid), None),
            self.library(username if stats_count else None, "artists"),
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
            disambiguation=mba.disambiguation if mba else None, tags=tags, image=image, popularity=pops.get(mbid),
            listeners=listeners,
            user=UserCount.of(lib, mbid, None, name) if lib else None,
            top_tracks=top, top_tracks_global=top_global, needs_token=needs_token,
        )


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
    """`[Album](album)`: the album name only (owner: no album artist under a track)."""
    album_artist = card.album_artist or card.artist
    within = f" {norm(album_artist)} "
    credits = tuple(c for c in card.credits if norm(c.name) and f" {norm(c.name)} " in within)
    return embeds.linked_album_title(_ref(album_artist, credits,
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


def track_line_variants(t: TopTrack) -> list[str]:
    """A top-track line from richest to plainest: both links, the title's only, none. Links to search pages
    of a long non-Latin name can make a line longer than a whole field."""
    plain_artist = embeds.sanitize(t.artist_name)
    title = embeds.linked_track_title(t)
    return [track_line(t), f"{plain_artist} - {title}" if plain_artist and title else title,
            embeds.sanitize(embeds.artist_title(t.artist_name, t.title))]


def top_tracks_field(embed: discord.Embed, tracks: Sequence[TopTrack], global_: bool, user: str | None) -> None:
    name = "Top tracks" if global_ or not user else f"Top tracks for {user}"
    items = [[f"{v} - *{embeds.plural(t.listens, 'listen')}*" for v in track_line_variants(t)] for t in tracks]
    value = _fit_lines(items, embeds.FIELD_VALUE_MAX, numbered=True)
    if value:
        embed.add_field(name=embeds.truncate(name, embeds.FIELD_NAME_MAX), value=value, inline=False)


# The listener list is LB's own users; the totals (LB popularity) also count the MLHD listening histories
TOP_LISTENERS = "Top listeners on ListenBrainz"


def top_listeners_field(embed: discord.Embed, listeners: EntityListeners | None) -> None:
    """ListenBrainz's own top listeners of an artist or album (all its users)."""
    if listeners is None:
        return
    items = [[f"{name} - *{embeds.plural(x.listen_count, 'listen')}*"
              for name in (embeds.link(x.user_name, links.lb_user(x.user_name)), embeds.sanitize(x.user_name))]
             for x in listeners.listeners[:TOP_N]]
    value = _fit_lines(items, embeds.FIELD_VALUE_MAX, numbered=True)
    if value:
        embed.add_field(name=TOP_LISTENERS, value=value, inline=False)


@dataclass(frozen=True, slots=True)
class ServerTop:
    """A server's top listeners of the card's item (with the bot: linked members who can see the channel;
    without it: linked users who ran a command there recently)."""

    server: str | None  # the server's name (None: unknown)
    rows: tuple[history.MemberCount, ...]


def server_listener_line(m: history.MemberCount, now: float) -> list[str]:
    """`[Display name](LB profile) - *12 listens*`, with the sync's age when it is over a day old."""
    count = f" - *{embeds.plural(m.listens, 'listen')}*"
    age = f"{embeds.SEP}{embeds.timestamp(m.synced_at)}" if m.synced_at and now - m.synced_at > STALE_SYNC else ""
    return [embeds.link(m.display_name, links.lb_user(m.lb_username)) + count + age,
            embeds.sanitize(m.display_name) + count + age]


def server_listeners_title(server: str | None) -> str:
    return f"Top listeners in {server}" if server else "Top listeners in this server"


def server_listeners_field(embed: discord.Embed, top: ServerTop | None, *, now: float | None = None) -> None:
    if top is None or not top.rows:
        return
    now = time.time() if now is None else now
    value = _fit_lines([server_listener_line(m, now) for m in top.rows[:TOP_N]], embeds.FIELD_VALUE_MAX,
                       numbered=True)
    if value:
        embed.add_field(name=embeds.truncate(server_listeners_title(top.server), embeds.FIELD_NAME_MAX), value=value,
                        inline=False)


def listeners_section(embed: discord.Embed, card: Card, server: ServerTop | None) -> None:
    """The server's top listeners when the card is shown in a server (`server` given, even with no rows),
    else ListenBrainz's (artists and albums only: LB has no listener list for a track)."""
    if server is not None:
        server_listeners_field(embed, server)
    elif not isinstance(card, TrackCard):
        top_listeners_field(embed, card.listeners)


def _fit_lines(items: Sequence[Sequence[str]], limit: int, *, numbered: bool = False) -> str:
    """Join one line per item, each in its richest variant that still fits under `limit`. Stops at the
    first item that fits in no variant; a first item too long even plain is truncated (never "")."""
    out: list[str] = []
    for i, variants in enumerate(items, 1):
        prefix = f"{i}. " if numbered else ""
        used = len("\n".join(out)) + (1 if out else 0)
        line = next((prefix + v for v in variants if v and used + len(prefix + v) <= limit), None)
        if line is None:
            if not out and variants:
                out.append(embeds.truncate(prefix + variants[-1], limit))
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


def build_track_embed(card: TrackCard, *, avatar_url: str | None = None,
                      server: ServerTop | None = None) -> discord.Embed:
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
    listeners_section(embed, card, server)
    embeds.apply_cover(embed, card.cover)
    _footer(embed, card, "track")
    return embeds.fit(embed)


def build_album_embed(card: AlbumCard, *, avatar_url: str | None = None,
                      server: ServerTop | None = None) -> discord.Embed:
    head = [album_heading(card)]
    tracks = embeds.plural(card.track_count, "track") if card.track_count else None
    facts = embeds.footer_text(" + ".join(card.types) or None,
                               f"Released {card.released}" if card.released else None, tracks,
                               duration(card.length_ms))
    if facts:
        head.append(facts)
    stats = [line for line in (
        global_line(card.popularity.total_listen_count, card.popularity.total_user_count) if card.popularity else None,
        user_line(card.user) if card.user else None,
    ) if line]
    blocks = ["\n".join(head), "\n".join(stats), embeds.sanitize(embeds.SEP.join(card.tags))]
    embed = embeds.base(description="\n\n".join(b for b in blocks if b))
    _author(embed, card, avatar_url)
    top_tracks_field(embed, card.top_tracks, card.top_tracks_global, card.user.user_name if card.user else None)
    listeners_section(embed, card, server)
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


def build_artist_embed(card: ArtistCard, *, avatar_url: str | None = None,
                       server: ServerTop | None = None) -> discord.Embed:
    facts = embeds.footer_text(card.type, card.area, active_years(card.type, card.begin_year, card.end_year),
                               card.disambiguation)
    stats = [line for line in (
        global_line(card.popularity.total_listen_count, card.popularity.total_user_count) if card.popularity else None,
        user_line(card.user) if card.user else None,
    ) if line]
    blocks = [embeds.sanitize(facts), "\n".join(stats), embeds.sanitize(embeds.SEP.join(card.tags))]
    embed = embeds.base(card.name, url=links.lb_artist(card.mbid),
                        description="\n\n".join(b for b in blocks if b) or None)
    _author(embed, card, avatar_url)
    top_tracks_field(embed, card.top_tracks, card.top_tracks_global, card.user.user_name if card.user else None)
    listeners_section(embed, card, server)
    embeds.apply_cover(embed, card.image)
    _footer(embed, card, "artist")
    return embeds.fit(embed)


def build_embed(card: Card, *, avatar_url: str | None = None, server: ServerTop | None = None) -> discord.Embed:
    if isinstance(card, TrackCard):
        return build_track_embed(card, avatar_url=avatar_url, server=server)
    if isinstance(card, AlbumCard):
        return build_album_embed(card, avatar_url=avatar_url, server=server)
    return build_artist_embed(card, avatar_url=avatar_url, server=server)


class ServerScope:
    """The server a card is shown in: its linked members who can see the channel (with the bot), or the linked
    users seen there (without it)."""

    def __init__(self, db: Database, server: str | None,
                 members: Sequence[tuple[str, str]] | Awaitable[Sequence[tuple[str, str]]]) -> None:
        self.db = db
        self.server = server
        self._members = members  # (display name, LB username), or still being looked up

    async def members(self) -> list[tuple[str, str]]:
        if not isinstance(self._members, Sequence):
            self._members = list(await self._members)
        return list(self._members)

    async def top(self, card: Card) -> ServerTop:
        rows = await history.top_listeners(self.db, await self.members(), synced_item(card), TOP_N)
        return ServerTop(self.server, tuple(rows))


def synced_item(card: Card) -> history.Item:
    """What a card counts in the synced histories."""
    if isinstance(card, ArtistCard):
        return history.Item(history.ARTIST, card.mbid, None, card.name)
    kind = history.TRACK if isinstance(card, TrackCard) else history.ALBUM
    return history.Item(kind, card.mbid, card.artist, card.title, tuple(a.name for a in card.credits if a.name))


async def _server_top(server: ServerScope | None, card: Card) -> ServerTop | None:
    return await server.top(card) if server is not None else None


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
                 username: str | None = None, token: TokenSource | None = None, avatar_url: str | None = None,
                 server: ServerScope | None = None, timeout: float = 300.0) -> None:
        super().__init__(owner_id, timeout=timeout)
        self.cards = cards
        self.server = server
        self.candidates = list(candidates[:MENU_SIZE])
        self.username = username
        self._token = token  # the invoker's token, read at each pick (they may have logged out since)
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
        token = await self._token() if self._token else None
        card = await self.cards.card(cand, username=self.username, token=token)
        if self.menu is not None:
            self.menu.options = menu_options(self.candidates, index)
        self.show(card)
        return build_embed(card, avatar_url=self.avatar_url, server=await _server_top(self.server, card))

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
                 invoker_token: str | None, owner_id: int = 0, avatar_url: str | None = None,
                 token_source: TokenSource | None = None, server: ServerScope | None = None) -> Reply:
    """Build a /track, /album or /artist reply. `username` is the target (None: no user rows).
    `token_source` gives the menu the invoker's token at pick time. `server`: list that server's top
    listeners (else ListenBrainz's)."""
    services = cards.services
    query = clean_query(query)
    candidates: list[Candidate]
    if not query:
        if not username:
            raise UserError(accounts.NOT_LINKED)
        track = await current_track(services, username, token=invoker_token)
        candidates = [await candidate_for_listen(services, kind, track)]
    elif ref := parse_ref(query):
        candidates = [Candidate(kind, await resolve_ref(services, kind, ref), "", "", resolved=True)]
    else:
        lib, found = await asyncio.gather(cards.library(username, LIBRARY_KIND[kind]),
                                          search(cards, kind, query))
        if lib is not None:  # re-rank with the user's library (no new request: search results are cached)
            found = await search(cards, kind, query, lib)
        if not found:
            raise UserError(f'No {kind} found for "{embeds.sanitize(embeds.truncate(query, 200))}".')
        candidates = found
    card = await cards.card(candidates[0], username=username, token=invoker_token)
    view = CardView(cards, card, owner_id, candidates=candidates, username=username, token=token_source,
                    avatar_url=avatar_url, server=server)
    return Reply(build_embed(card, avatar_url=avatar_url, server=await _server_top(server, card)), view, card)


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
    def __init__(self, bot: LBzBot) -> None:
        self.bot = bot
        self._cards: Cards | None = None
        self._warming: dict[str, asyncio.Task[Any]] = {}
        self.members = guilds.MemberDirectory()

    @property
    def cards(self) -> Cards:
        if self._cards is None:  # created on first use (the cog also loads into bare bots for /help)
            self._cards = Cards(self.bot.services, getattr(self.bot, "db", None))
        return self._cards

    async def server_scope(self, interaction: discord.Interaction) -> ServerScope | None:
        """With the bot in the server: its linked members who can see the channel. Without it: the linked users
        seen in the server (`visitor_scope`). None outside servers."""
        if (guild_id := guilds.visitor_guild(interaction)) is not None:
            return self.visitor_scope(interaction, guild_id)
        where = guilds.bot_guild(interaction)
        if where is None:
            return None
        guild, channel = where

        async def members() -> list[tuple[str, str]]:
            try:
                return await guilds.channel_members(self.members, guild, channel,
                                                    await self.bot.db.linked_accounts())
            except Exception:  # noqa: BLE001 - the card still shows without the list
                log.warning("server member lookup failed in guild %s", guild.id, exc_info=True)
                return []

        # looked up while the card loads
        return ServerScope(self.bot.db, guild.name, asyncio.ensure_future(members()))

    def visitor_scope(self, interaction: discord.Interaction, guild_id: int) -> ServerScope:
        """A server without the bot: the linked users who ran a command there in the last 90 days, the invoker
        included (their visit may still be on its way to the database)."""
        invoker = interaction.user

        async def members() -> list[tuple[str, str]]:
            try:
                seen = await self.bot.visits.visitors(guild_id)
                if all(d != invoker.id for d, _n, _lb in seen) and (link := await self.bot.db.get_user(invoker.id)):
                    seen.append((invoker.id, getattr(invoker, "display_name", None) or invoker.name,
                                 link.lb_username))
                return [(name, lb) for _d, name, lb in seen]
            except Exception:  # noqa: BLE001 - the card still shows without the list
                log.warning("server visitors lookup failed in guild %s", guild_id, exc_info=True)
                return []

        return ServerScope(self.bot.db, guilds.guild_name(interaction), asyncio.ensure_future(members()))

    async def _run(self, interaction: discord.Interaction, kind: CardKind, query: str | None,
                   user: discord.User | None, username: str | None, *, lb_listeners: bool = False) -> None:
        """`lb_listeners`: ListenBrainz's top listeners even in a server (/glartist, /glalbum)."""
        await interaction.response.defer(thinking=True)
        try:
            target = await accounts.resolve_target(self.bot.db, interaction.user, user, username)
            target_name, token, avatar = target.username, target.invoker_token, target.avatar_url
            source = accounts.token_source(self.bot.db, target.invoker_link)
            if target.link is not None:  # a linked target: their listens since the last sync first (briefly)
                await self.bot.sync.fresh(target.username)
        except UserError:
            if clean_query(query) and user is None and not username:
                target_name, token, avatar, source = None, None, None, None  # unlinked invoker: no user rows
            else:
                raise
        server = None if lb_listeners else await self.server_scope(interaction)
        reply = await render(self.cards, kind, query, username=target_name, invoker_token=token,
                             owner_id=interaction.user.id, avatar_url=avatar, token_source=source, server=server)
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
            except (TimeoutError, UserError, HttpError):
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

    @app_commands.command(name="glartist", description="Show an artist with its top listeners on ListenBrainz")
    @app_commands.describe(query="Artist name (empty: what the user is playing now)",
                           user="Discord user with a linked account", username="ListenBrainz username")
    async def glartist(self, interaction: discord.Interaction, query: str | None = None,
                       user: discord.User | None = None, username: str | None = None) -> None:
        await self._run(interaction, "artist", query, user, username, lb_listeners=True)

    @glartist.autocomplete("query")
    async def _glartist_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._complete(interaction, current, "artists")

    @app_commands.command(name="glalbum", description="Show an album with its top listeners on ListenBrainz")
    @app_commands.describe(query="Artist - Album (empty: what the user is playing now)",
                           user="Discord user with a linked account", username="ListenBrainz username")
    async def glalbum(self, interaction: discord.Interaction, query: str | None = None,
                      user: discord.User | None = None, username: str | None = None) -> None:
        await self._run(interaction, "album", query, user, username, lb_listeners=True)

    @glalbum.autocomplete("query")
    async def _glalbum_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await self._complete(interaction, current, "release_groups")


async def setup(bot: LBzBot) -> None:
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
