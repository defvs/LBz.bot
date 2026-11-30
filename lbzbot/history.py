"""Keys of the synced listen counts: which artists, album and track one listen counts for.

A listen counts for the MBIDs of LB's `mbid_mapping` when it has one and always for its names, normalised
like `library.norm`. A credit of several artists counts for each of them.

A row's `own` is the part of its listens that are the item itself: all of an MBID key's, and the listens of a
name key that had no MBID of that kind. An item counts its MBID's listens plus the listens without an MBID
under its names (see `Item.count`): LB maps those for its stats on its side, out of reach of the listens API.
A mapping holding only a recording MBID is the player's own MBID, not LB's: such a listen counts as one
without MBIDs (LB's stats file it under the recording LB maps it to, often another one).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from lbzbot.db import Database, user_key
from lbzbot.library import Kind, norm

ARTIST, ALBUM, TRACK = 0, 1, 2
KIND_CODE: dict[Kind, int] = {"artists": ARTIST, "release_groups": ALBUM, "recordings": TRACK}
SEP = "\x1f"

Counts = dict[tuple[int, str], list[int]]  # (kind, key) -> [listens, own]


def name_part(text: str | None) -> str:
    """A name as compared: `norm`, or the bare casefolded text for names of symbols only (Bowie's ★)."""
    return norm(text) or (text or "").strip().casefold()


def mbid_key(mbid: str) -> str:
    return "m:" + mbid.strip().lower()


def name_key(kind: int, artist: str | None, name: str | None) -> str | None:
    """`n:artist` for artists, `n:artist<SEP>title` for albums and tracks (None without a name)."""
    if kind == ARTIST:
        part = name_part(name)
        return "n:" + part if part else None
    title = name_part(name)
    return "n:" + name_part(artist) + SEP + title if title else None


@dataclass(frozen=True, slots=True)
class Item:
    """What to count: an artist (`name`), or an album or track (`artist` credit text, `name` title, and the
    credited artists' names in `credits`)."""

    kind: int
    mbid: str | None
    artist: str | None
    name: str | None
    credits: tuple[str, ...] = ()

    def name_keys(self) -> list[str]:
        """Its name key, then the keys of its title under each credited artist alone (a listen sent as
        "The Chainsmokers - Closer" is one of "The Chainsmokers & Halsey - Closer")."""
        keys = [name_key(self.kind, self.artist, self.name)]
        if self.kind != ARTIST:
            keys += [name_key(self.kind, a, self.name) for a in self.credits]
        return [k for k in dict.fromkeys(keys) if k]

    def keys(self) -> list[str]:
        return ([mbid_key(self.mbid)] if self.mbid else []) + self.name_keys()

    def count(self, rows: Mapping[str, tuple[int, int]]) -> int:
        """Its listens from its rows `{key: (listens, own)}`: the MBID's listens plus the listens without an
        MBID under its names; with no listen of its MBID, all listens of its name instead (the name fallback
        of `Library.find`), plus those without an MBID under each credited artist."""
        names = self.name_keys()
        bare = sum(rows[k][1] for k in names[1:] if k in rows)
        by_mbid = rows.get(mbid_key(self.mbid)) if self.mbid else None
        if by_mbid is not None:
            return by_mbid[0] + bare + (rows[names[0]][1] if names and names[0] in rows else 0)
        return bare + (rows[names[0]][0] if names and names[0] in rows else 0)


def _s(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def listen_keys(listen: Mapping[str, Any]) -> set[tuple[int, str, int]]:
    """(kind, key, own) for one raw listen from /1/user/{u}/listens. `own` is 1 when the key is the item
    itself: the MBID key when there is one, else the name key."""
    tm = listen.get("track_metadata") or {}
    mp = tm.get("mbid_mapping") or {}
    out: set[tuple[int, str, int]] = set()

    credits = [a for a in mp.get("artists") or [] if isinstance(a, dict)]
    if credits:
        artist_text = "".join(_s(a.get("artist_credit_name")) + (a.get("join_phrase") or "") for a in credits)
    else:
        artist_text = _s(tm.get("artist_name"))
    title = _s(mp.get("recording_name")) or _s(tm.get("track_name"))
    if credits:  # LB's mapping (a mapping without artists is the player's own recording MBID: names only)
        artist_mbids = [_s(m) for m in mp.get("artist_mbids") or [] if _s(m)]
        artist_mbids += [_s(a.get("artist_mbid")) for a in credits if _s(a.get("artist_mbid"))]
        recording = _s(mp.get("recording_mbid"))
        release_group = _s(mp.get("release_group_mbid"))
    else:
        artist_mbids, recording, release_group = [], "", ""

    # artists: every credited artist
    for m in dict.fromkeys(m.lower() for m in artist_mbids):
        out.add((ARTIST, mbid_key(m), 1))
    names = [_s(a.get("artist_credit_name")) for a in credits] or [_s(tm.get("artist_name"))]
    for n in names:
        k = name_key(ARTIST, None, n)
        if k:
            out.add((ARTIST, k, 0 if artist_mbids else 1))

    # album (release group)
    if release_group:
        out.add((ALBUM, mbid_key(release_group), 1))
    album_name = _s(tm.get("release_name"))
    k = name_key(ALBUM, artist_text, album_name) if album_name else None
    if k:
        out.add((ALBUM, k, 0 if release_group else 1))

    # track (recording)
    if recording:
        out.add((TRACK, mbid_key(recording), 1))
    k = name_key(TRACK, artist_text, title)
    if k:
        out.add((TRACK, k, 0 if recording else 1))
    return _dedupe_names(out)


def _dedupe_names(keys: set[tuple[int, str, int]]) -> set[tuple[int, str, int]]:
    """One entry per (kind, key): a name key listed as both own and not keeps own."""
    best: dict[tuple[int, str], int] = {}
    for kind, key, own in keys:
        best[(kind, key)] = max(best.get((kind, key), 0), own)
    return {(kind, key, own) for (kind, key), own in best.items()}


def aggregate(listens: Iterable[Mapping[str, Any]]) -> Counts:
    """Summed (listens, own) per (kind, key) for a batch of raw listens."""
    counts: Counts = {}
    for listen in listens:
        for kind, key, own in listen_keys(listen):
            c = counts.get((kind, key))
            if c is None:
                counts[(kind, key)] = [1, own]
            else:
                c[0] += 1
                c[1] += own
    return counts


# --- reading -----------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SyncedCount:
    """A user's listens of one item from their synced history."""

    user_name: str
    listens: int  # 0: never listened
    rank: int | None  # among their items of this kind (None when 0 listens)
    total: int  # distinct items of this kind they listened to
    synced_at: int | None


async def user_count(db: Database, username: str, item: Item) -> SyncedCount | None:
    """The user's listens of the item (`Item.count`). None when the user has no finished import."""
    st = await db.get_sync(username)
    if st is None or not st.ready:
        return None
    listens = item.count(await db.count_rows(username, st.gen, item.kind, item.keys()))
    rank, total = await db.rank_of(username, st.gen, item.kind, listens)
    return SyncedCount(st.lb_username, listens, rank, total, st.synced_at)


@dataclass(frozen=True, slots=True)
class MemberCount:
    """One server member's listens of an item."""

    display_name: str
    lb_username: str
    listens: int
    synced_at: int | None


async def top_listeners(db: Database, members: Sequence[tuple[str, str]], item: Item,
                        limit: int) -> list[MemberCount]:
    """`members` (display name, LB username) ranked by their synced listens of the item (`Item.count`).
    Members without a finished import or without listens are left out; an LB account linked by several
    members is listed once."""
    rows = await db.counts_for_users((lb for _n, lb in members), item.kind, item.keys())
    out: dict[str, MemberCount] = {}
    for display, lb in members:
        k = user_key(lb)
        found = rows.get(k)
        if not found or k in out:
            continue
        listens = item.count({key: (r.listens, r.own) for key, r in found.items()})
        if listens <= 0:
            continue
        row = next(iter(found.values()))
        out[k] = MemberCount(display, row.lb_username, listens, row.synced_at)
    return sorted(out.values(), key=lambda m: (-m.listens, m.display_name.casefold()))[:limit]
