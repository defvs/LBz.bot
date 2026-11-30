"""MusicBrainz ws/2 client: search + lookups. Rate limited to 1 req/s by the shared HttpClient."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from lbzbot.http import HttpClient, RateLimited, SearchUnavailable, ServiceUnavailable
from lbzbot.lb.models import ArtistCredit

MB_ROOT = "https://musicbrainz.org/ws/2"
TTL_SEARCH = 600
SEARCH_TIMEOUT = 6.0  # seconds per attempt
SEARCH_RETRIES = 1
TTL_LOOKUP = 6 * 3600


def _credit(ac: Any) -> tuple[str, tuple[str, ...]]:
    """(display name, artist MBIDs) from an MB artist-credit list."""
    name = ""
    mbids: list[str] = []
    for part in ac or []:
        name += (part.get("name") or (part.get("artist") or {}).get("name") or "") + (part.get("joinphrase") or "")
        mbid = (part.get("artist") or {}).get("id")
        if mbid:
            mbids.append(mbid)
    return name, tuple(mbids)


def _credits(ac: Any) -> tuple[ArtistCredit, ...]:
    """Per-artist credits (name as credited, MBID, join phrase) from an MB artist-credit list."""
    out = []
    for part in ac or []:
        name = part.get("name") or (part.get("artist") or {}).get("name") or ""
        if name:
            out.append(ArtistCredit(name, (part.get("artist") or {}).get("id"), part.get("joinphrase") or ""))
    return tuple(out)


def _tags(d: dict[str, Any]) -> tuple[str, ...]:
    items = d.get("genres") or d.get("tags") or []
    items = sorted(items, key=lambda t: -(t.get("count") or 0))
    return tuple(t["name"] for t in items if t.get("name"))


@dataclass(frozen=True, slots=True)
class MBRelease:
    mbid: str
    title: str
    release_group_mbid: str | None = None
    date: str | None = None
    status: str | None = None


def _releases(items: Any) -> tuple[MBRelease, ...]:
    return tuple(
        MBRelease(r["id"], r.get("title") or "", (r.get("release-group") or {}).get("id"), r.get("date"),
                  r.get("status"))
        for r in items or [] if r.get("id")
    )


@dataclass(frozen=True, slots=True)
class MBArtist:
    mbid: str
    name: str
    sort_name: str | None = None
    type: str | None = None
    country: str | None = None
    area: str | None = None
    disambiguation: str | None = None
    begin: str | None = None
    end: str | None = None
    ended: bool = False
    score: int | None = None
    tags: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def parse(cls, d: dict[str, Any]) -> MBArtist:
        life = d.get("life-span") or {}
        return cls(
            mbid=d["id"], name=d.get("name") or "", sort_name=d.get("sort-name"), type=d.get("type"),
            country=d.get("country"), area=(d.get("area") or {}).get("name"),
            disambiguation=d.get("disambiguation") or None, begin=life.get("begin"), end=life.get("end"),
            ended=bool(life.get("ended")), score=d.get("score"), tags=_tags(d), raw=d,
        )


@dataclass(frozen=True, slots=True)
class MBReleaseGroup:
    mbid: str
    title: str
    artist_credit: str
    artist_mbids: tuple[str, ...] = ()
    primary_type: str | None = None
    secondary_types: tuple[str, ...] = ()
    first_release_date: str | None = None
    releases: tuple[MBRelease, ...] = ()
    score: int | None = None
    tags: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    artists: tuple[ArtistCredit, ...] = ()  # per-artist credits with join phrases

    @property
    def artist_mbid(self) -> str | None:
        return self.artist_mbids[0] if self.artist_mbids else None

    @classmethod
    def parse(cls, d: dict[str, Any]) -> MBReleaseGroup:
        name, mbids = _credit(d.get("artist-credit"))
        return cls(
            mbid=d["id"], title=d.get("title") or "", artist_credit=name, artist_mbids=mbids,
            primary_type=d.get("primary-type"), secondary_types=tuple(d.get("secondary-types") or ()),
            first_release_date=d.get("first-release-date") or None, releases=_releases(d.get("releases")),
            score=d.get("score"), tags=_tags(d), raw=d, artists=_credits(d.get("artist-credit")),
        )


@dataclass(frozen=True, slots=True)
class MBRecording:
    mbid: str
    title: str
    artist_credit: str
    artist_mbids: tuple[str, ...] = ()
    length_ms: int | None = None
    first_release_date: str | None = None
    disambiguation: str | None = None
    releases: tuple[MBRelease, ...] = ()
    score: int | None = None
    tags: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    artists: tuple[ArtistCredit, ...] = ()  # per-artist credits with join phrases

    @property
    def artist_mbid(self) -> str | None:
        return self.artist_mbids[0] if self.artist_mbids else None

    @classmethod
    def parse(cls, d: dict[str, Any]) -> MBRecording:
        name, mbids = _credit(d.get("artist-credit"))
        return cls(
            mbid=d["id"], title=d.get("title") or "", artist_credit=name, artist_mbids=mbids,
            length_ms=d.get("length"), first_release_date=d.get("first-release-date") or None,
            disambiguation=d.get("disambiguation") or None, releases=_releases(d.get("releases")),
            score=d.get("score"), tags=_tags(d), raw=d, artists=_credits(d.get("artist-credit")),
        )


def lucene_escape(text: str) -> str:
    """Escape Lucene special characters for MB search queries."""
    special = '+-&|!(){}[]^"~*?:\\/'
    return "".join("\\" + c if c in special else c for c in text)


class MusicBrainzClient:
    def __init__(self, http: HttpClient, *, root: str = MB_ROOT) -> None:
        self.http = http
        self.root = root.rstrip("/")

    async def _get(self, path: str, params: dict[str, Any], ttl: float) -> Any:
        return await self.http.get_json(self.root + path, params={**params, "fmt": "json"}, cache_ttl=ttl)

    async def _search(self, path: str, params: dict[str, Any]) -> Any:
        """MB search fails fast: SEARCH_TIMEOUT per attempt and one retry, then SearchUnavailable (search can
        hang while lookups still answer)."""
        try:
            return await self.http.get_json(self.root + path, params={**params, "fmt": "json"}, cache_ttl=TTL_SEARCH,
                                            timeout=SEARCH_TIMEOUT, retries=SEARCH_RETRIES)
        except (ServiceUnavailable, RateLimited) as exc:
            raise SearchUnavailable(exc.status, exc.message, exc.url) from exc

    # --- search: `query` is free text; pass `artist` to narrow release-group/recording searches ---

    async def search_artists(self, query: str, *, limit: int = 5) -> list[MBArtist]:
        data = await self._search("/artist", {"query": query, "limit": limit})
        return [MBArtist.parse(a) for a in (data or {}).get("artists") or []]

    async def search_release_groups(self, query: str, *, artist: str | None = None,
                                    limit: int = 5) -> list[MBReleaseGroup]:
        q = f'releasegroup:"{lucene_escape(query)}"'
        if artist:
            q += f' AND artist:"{lucene_escape(artist)}"'
        data = await self._search("/release-group", {"query": q, "limit": limit})
        return [MBReleaseGroup.parse(r) for r in (data or {}).get("release-groups") or []]

    async def search_recordings(self, query: str, *, artist: str | None = None,
                                limit: int = 5) -> list[MBRecording]:
        q = f'recording:"{lucene_escape(query)}"'
        if artist:
            q += f' AND artist:"{lucene_escape(artist)}"'
        data = await self._search("/recording", {"query": q, "limit": limit})
        return [MBRecording.parse(r) for r in (data or {}).get("recordings") or []]

    async def search_raw(self, entity: str, query: str, *, limit: int = 25) -> list[Any]:
        """Search with a ready-made Lucene `query`; `entity` is artist, release-group or recording."""
        return (await self.search_counted(entity, query, limit=limit))[0]

    async def search_counted(self, entity: str, query: str, *, limit: int = 25) -> tuple[list[Any], int]:
        """`search_raw` plus the total number of matches MB has (more than returned when cut by `limit`)."""
        parsers: dict[str, tuple[str, Any]] = {"artist": ("artists", MBArtist.parse),
                                               "release-group": ("release-groups", MBReleaseGroup.parse),
                                               "recording": ("recordings", MBRecording.parse)}
        key, parse = parsers[entity]
        data = await self._search(f"/{entity}", {"query": query, "limit": limit})
        items = [parse(x) for x in (data or {}).get(key) or [] if x.get("id")]
        return items, int((data or {}).get("count") or len(items))

    # --- lookups ---

    async def artist(self, mbid: str, *, inc: str = "genres") -> MBArtist:
        return MBArtist.parse(await self._get(f"/artist/{mbid}", {"inc": inc}, TTL_LOOKUP))

    async def release_group(self, mbid: str, *, inc: str = "artist-credits+genres+releases") -> MBReleaseGroup:
        return MBReleaseGroup.parse(await self._get(f"/release-group/{mbid}", {"inc": inc}, TTL_LOOKUP))

    async def recording(self, mbid: str, *, inc: str = "artist-credits+releases+genres") -> MBRecording:
        return MBRecording.parse(await self._get(f"/recording/{mbid}", {"inc": inc}, TTL_LOOKUP))

    async def release_group_releases(self, rg_mbid: str, *, limit: int = 100) -> list[MBRelease]:
        """Releases of a release group (browse, one request: the first `limit`)."""
        data = await self._get("/release", {"release-group": rg_mbid, "limit": limit}, TTL_LOOKUP)
        return list(_releases((data or {}).get("releases")))

    async def release(self, mbid: str, *, inc: str = "release-groups+artist-credits") -> dict[str, Any]:
        """Raw release JSON (includes `release-group.id` and `cover-art-archive` flags)."""
        return await self._get(f"/release/{mbid}", {"inc": inc}, TTL_LOOKUP)
