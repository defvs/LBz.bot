"""ListenBrainz API client. All methods return typed models from `lbzbot.lb.models`.

Token-gated endpoints (metadata lookup, popularity) take `token=`: the invoking user's own stored token.
Without one, LB's 401 is raised as `lbzbot.errors.TokenRequired` (a UserError asking them to /login).

Errors come from `lbzbot.http`: `NotFound` (unknown user / entity), `Unauthorized` (bad token),
`RateLimited`, `ServiceUnavailable`, or plain `HttpError`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from lbzbot.errors import TokenRequired
from lbzbot.http import _MISS, HttpClient, HttpError, TTLCache, Unauthorized
from lbzbot.lb.models import (
    ArtistMetadata,
    EntityListeners,
    Listen,
    ListensPage,
    MetadataLookup,
    Popularity,
    PopularRecording,
    PopularReleaseGroup,
    RecordingMetadata,
    ReleaseGroupMetadata,
    StatArtist,
    StatRecording,
    StatReleaseGroup,
    StatsPage,
    StatsRange,
)

API_ROOT = "https://api.listenbrainz.org/1"
LABS_ROOT = "https://labs.api.listenbrainz.org"

# Cache lifetimes (seconds)
TTL_PLAYING = 5
TTL_LISTENS = 15
TTL_COUNT = 60
TTL_STATS = 600
TTL_METADATA = 6 * 3600
TTL_LOOKUP = 6 * 3600
TTL_POPULARITY = 3600
TTL_LISTENERS = 3600
TOP_RECORDINGS_KEPT = 25
RAW_CACHE_MAX_COUNT = 100  # larger stats pages are not kept in the HTTP cache

STATS_MAX_COUNT = 1000  # LB returns at most this many stats items per call
HISTORY_PAGE = 1000  # listens per page (LB's maximum)


def _u(user: str) -> str:
    return quote(user, safe="")


class ListenBrainzClient:
    def __init__(self, http: HttpClient, *, root: str = API_ROOT) -> None:
        self.http = http
        self.root = root.rstrip("/")
        self._top = TTLCache(max_size=512)  # parsed artist top lists (the raw bodies run to megabytes)

    async def _get(self, path: str, *, params: dict[str, Any] | None = None, token: str | None = None,
                   ttl: float = 0) -> Any:
        try:
            return await self.http.get_json(self.root + path, params=params, token=token, cache_ttl=ttl)
        except Unauthorized:
            if not token:
                raise TokenRequired() from None
            raise

    async def _post(self, path: str, body: Any, *, token: str | None = None, ttl: float = 0) -> Any:
        try:
            return await self.http.post_json(self.root + path, json_body=body, token=token, cache_ttl=ttl)
        except Unauthorized:
            if not token:
                raise TokenRequired() from None
            raise

    # --- listens -------------------------------------------------------------------------------

    async def playing_now(self, user: str) -> Listen | None:
        """The user's playing-now listen, or None. Raises NotFound for an unknown user."""
        data = await self._get(f"/user/{_u(user)}/playing-now", ttl=TTL_PLAYING)
        listens = ((data or {}).get("payload") or {}).get("listens") or []
        return Listen.parse(listens[0], playing_now=True) if listens else None

    async def listens(self, user: str, *, count: int = 25, max_ts: int | None = None,
                      min_ts: int | None = None) -> ListensPage:
        """Most recent listens first. Page backwards with `max_ts` = oldest listened_at of the previous page."""
        params = {"count": max(1, min(count, 1000)), "max_ts": max_ts, "min_ts": min_ts}
        data = await self._get(f"/user/{_u(user)}/listens", params=params, ttl=TTL_LISTENS)
        return ListensPage.parse((data or {}).get("payload") or {})

    async def history_page(self, user: str, *, max_ts: int | None = None, min_ts: int | None = None,
                           count: int = HISTORY_PAGE) -> list[dict[str, Any]]:
        """One page of raw listens for the history sync (not cached: ~1 MB per 1,000 listens).
        `max_ts`: the newest listens before it, newest first. `min_ts`: the OLDEST listens after it (still
        listed newest first), so paging forward goes on from the page's newest listen."""
        params = {"count": max(1, min(count, HISTORY_PAGE)), "max_ts": max_ts, "min_ts": min_ts}
        data = await self._get(f"/user/{_u(user)}/listens", params=params)
        listens = ((data or {}).get("payload") or {}).get("listens") or []
        return [x for x in listens if isinstance(x, dict) and isinstance(x.get("listened_at"), int)]

    async def listen_count(self, user: str, *, cached: bool = True) -> int:
        data = await self._get(f"/user/{_u(user)}/listen-count", ttl=TTL_COUNT if cached else 0)
        return int(((data or {}).get("payload") or {}).get("count") or 0)

    async def validate_token(self, token: str) -> str | None:
        """The LB username the token belongs to, or None if the token is not valid."""
        try:
            data = await self.http.get_json(self.root + "/validate-token", token=token)
        except Unauthorized:
            return None
        except HttpError as exc:
            if exc.status == 400:
                return None
            raise
        if not data or not data.get("valid"):
            return None
        return data.get("user_name") or None

    # --- user statistics -----------------------------------------------------------------------

    async def _stats(self, user: str, kind: str, range_: StatsRange | str, count: int, offset: int) -> Any:
        params = {"range": str(StatsRange(range_)), "count": max(1, min(count, STATS_MAX_COUNT)),
                  "offset": max(0, offset)}
        # a full library page (1,000 items, ~0.5 MB) is kept parsed by LibraryCache, not as raw JSON here
        ttl = TTL_STATS if params["count"] <= RAW_CACHE_MAX_COUNT else 0
        data = await self._get(f"/stats/user/{_u(user)}/{kind}", params=params, ttl=ttl)
        return (data or {}).get("payload") if data else None

    @staticmethod
    def _page[T](payload: dict[str, Any], key: str, total_key: str, parser: Any, user: str,
                 range_: StatsRange | str) -> StatsPage[T]:
        items = tuple(parser(x) for x in payload.get(key) or [])
        return StatsPage(
            items=items,
            total_count=int(payload.get(total_key) or len(items)),
            offset=int(payload.get("offset") or 0),
            range=StatsRange(payload.get("range") or range_),
            user_name=payload.get("user_id") or user,
            from_ts=payload.get("from_ts"),
            to_ts=payload.get("to_ts"),
            last_updated=payload.get("last_updated"),
        )

    async def user_artists(self, user: str, range_: StatsRange | str = StatsRange.WEEK, *, count: int = 25,
                           offset: int = 0) -> StatsPage[StatArtist] | None:
        """Top artists. None means LB has not calculated this range for the user yet (HTTP 204)."""
        p = await self._stats(user, "artists", range_, count, offset)
        return None if p is None else self._page(p, "artists", "total_artist_count", StatArtist.parse, user, range_)

    async def user_release_groups(self, user: str, range_: StatsRange | str = StatsRange.WEEK, *, count: int = 25,
                                  offset: int = 0) -> StatsPage[StatReleaseGroup] | None:
        """Top albums (release groups). None = not calculated yet."""
        p = await self._stats(user, "release-groups", range_, count, offset)
        return None if p is None else self._page(
            p, "release_groups", "total_release_group_count", StatReleaseGroup.parse, user, range_)

    async def user_recordings(self, user: str, range_: StatsRange | str = StatsRange.WEEK, *, count: int = 25,
                              offset: int = 0) -> StatsPage[StatRecording] | None:
        """Top tracks (recordings). None = not calculated yet."""
        p = await self._stats(user, "recordings", range_, count, offset)
        return None if p is None else self._page(
            p, "recordings", "total_recording_count", StatRecording.parse, user, range_)

    async def sitewide_recordings(self, range_: StatsRange | str = StatsRange.ALL_TIME, *,
                                  count: int = STATS_MAX_COUNT) -> StatsPage[StatRecording] | None:
        """Most listened tracks on ListenBrainz (top 1,000 at most)."""
        data = await self._get("/stats/sitewide/recordings", params={"range": str(StatsRange(range_)),
                                                                     "count": count}, ttl=0)
        p = (data or {}).get("payload")
        return None if not p else self._page(p, "recordings", "total_recording_count", StatRecording.parse,
                                             "", range_)

    async def sitewide_release_groups(self, range_: StatsRange | str = StatsRange.ALL_TIME, *,
                                      count: int = STATS_MAX_COUNT) -> StatsPage[StatReleaseGroup] | None:
        """Most listened albums on ListenBrainz (top 1,000 at most)."""
        data = await self._get("/stats/sitewide/release-groups", params={"range": str(StatsRange(range_)),
                                                                         "count": count}, ttl=0)
        p = (data or {}).get("payload")
        return None if not p else self._page(p, "release_groups", "total_release_group_count",
                                             StatReleaseGroup.parse, "", range_)

    # --- metadata ------------------------------------------------------------------------------

    async def lookup_metadata(self, artist_name: str, recording_name: str, release_name: str | None = None, *,
                              token: str | None) -> MetadataLookup | None:
        """Map free text to MBIDs with LB's own mapper (for playing-now / unmapped listens).
        LB requires a token: raises TokenRequired without one. None when nothing matches."""
        if not token:
            raise TokenRequired()
        if not artist_name or not recording_name:
            return None
        params = {"artist_name": artist_name, "recording_name": recording_name, "release_name": release_name,
                  "metadata": "true", "inc": "release"}
        data = await self._get("/metadata/lookup/", params=params, token=token, ttl=TTL_LOOKUP)
        return MetadataLookup.parse(data or {})

    async def labs_lookup(self, artist_name: str, recording_name: str,
                          release_name: str | None = None) -> MetadataLookup | None:
        """Public labs mapper (no token; exact-ish matching). Not used by commands at the moment."""
        attempts: list[tuple[str, dict[str, str]]] = []
        if release_name:
            attempts.append(("acrr-lookup", {"artist_credit_name": artist_name, "recording_name": recording_name,
                                             "release_name": release_name}))
        attempts.append(("acr-lookup", {"artist_credit_name": artist_name, "recording_name": recording_name}))
        for dataset, params in attempts:
            data = await self.http.get_json(f"{LABS_ROOT}/{dataset}/json", params=params, cache_ttl=TTL_LOOKUP)
            if isinstance(data, list) and data and data[0].get("recording_mbid"):
                return MetadataLookup.parse(data[0])
        return None

    async def recording_metadata(self, mbids: Iterable[str]) -> dict[str, RecordingMetadata]:
        ids = sorted({m for m in mbids if m})
        if not ids:
            return {}
        data = await self._get("/metadata/recording/", params={"recording_mbids": ",".join(ids),
                                                               "inc": "artist release tag"}, ttl=TTL_METADATA)
        return {k: RecordingMetadata.parse(k, v) for k, v in (data or {}).items() if isinstance(v, dict)}

    async def release_group_metadata(self, mbids: Iterable[str], *,
                                     recordings: bool = False) -> dict[str, ReleaseGroupMetadata]:
        """`recordings=True` adds the tracklist LB shows on its album page (`raw["recording"]`:
        `{release_mbid, mediums: [{tracks: [{recording_mbid, name, length, artists, ...}]}]}`)."""
        ids = sorted({m for m in mbids if m})
        if not ids:
            return {}
        inc = "artist tag release recording" if recordings else "artist tag release"
        data = await self._get("/metadata/release_group/", params={"release_group_mbids": ",".join(ids),
                                                                   "inc": inc}, ttl=TTL_METADATA)
        return {k: ReleaseGroupMetadata.parse(k, v) for k, v in (data or {}).items() if isinstance(v, dict)}

    async def artist_metadata(self, mbids: Iterable[str]) -> dict[str, ArtistMetadata]:
        ids = sorted({m for m in mbids if m})
        if not ids:
            return {}
        data = await self._get("/metadata/artist/", params={"artist_mbids": ",".join(ids), "inc": "artist tag"},
                               ttl=TTL_METADATA)
        out = {}
        for item in data or []:
            if isinstance(item, dict):
                meta = ArtistMetadata.parse(item)
                out[meta.mbid] = meta
        return out

    # --- entity listeners / popularity ---------------------------------------------------------

    async def artist_listeners(self, artist_mbid: str,
                               range_: StatsRange | str = StatsRange.ALL_TIME) -> EntityListeners | None:
        data = await self._get(f"/stats/artist/{artist_mbid}/listeners", params={"range": str(StatsRange(range_))},
                               ttl=TTL_LISTENERS)
        return EntityListeners.parse(data["payload"]) if data and data.get("payload") else None

    async def release_group_listeners(self, release_group_mbid: str,
                                      range_: StatsRange | str = StatsRange.ALL_TIME) -> EntityListeners | None:
        data = await self._get(f"/stats/release-group/{release_group_mbid}/listeners",
                               params={"range": str(StatsRange(range_))}, ttl=TTL_LISTENERS)
        return EntityListeners.parse(data["payload"]) if data and data.get("payload") else None

    async def _popularity(self, entity: str, key: str, mbids: Iterable[str], token: str | None) -> dict[str, Popularity]:
        ids = sorted({m for m in mbids if m})
        if not ids:
            return {}
        data = await self._post(f"/popularity/{entity}", {f"{key}s": ids}, token=token,
                                ttl=TTL_POPULARITY)
        out = {}
        for item in data or []:
            if isinstance(item, dict) and item.get(key):
                pop = Popularity.parse(item, key)
                out[pop.mbid] = pop
        return out

    async def recording_popularity(self, mbids: Iterable[str], *, token: str | None = None) -> dict[str, Popularity]:
        return await self._popularity("recording", "recording_mbid", mbids, token)

    async def artist_popularity(self, mbids: Iterable[str], *, token: str | None = None) -> dict[str, Popularity]:
        return await self._popularity("artist", "artist_mbid", mbids, token)

    async def release_popularity(self, mbids: Iterable[str], *, token: str | None = None) -> dict[str, Popularity]:
        return await self._popularity("release", "release_mbid", mbids, token)

    async def release_group_popularity(self, mbids: Iterable[str], *, token: str | None = None) -> dict[str, Popularity]:
        return await self._popularity("release-group", "release_group_mbid", mbids, token)

    async def _top_for_artist(self, kind: str, artist_mbid: str, token: str | None, parser: Any,
                              keep: int | None) -> list[Any]:
        """An artist's top list (the same for every user; LB wants a token unless its edge has it cached).
        Kept parsed and cut to `keep` items: Radiohead's recordings are 1.5 MB of JSON."""
        key = f"{kind}:{artist_mbid}"
        hit = self._top.get(key)
        if hit is not _MISS:
            return hit
        data = await self._get(f"/popularity/top-{kind}-for-artist/{artist_mbid}", token=token)
        items = [parser(x) for x in (data or [])[:keep] if isinstance(x, dict)]
        self._top.set(key, items, TTL_POPULARITY)
        return items

    async def top_recordings_for_artist(self, artist_mbid: str, *, token: str | None = None,
                                        keep: int = TOP_RECORDINGS_KEPT) -> list[PopularRecording]:
        """Most listened recordings of an artist (all users), most listened first."""
        return await self._top_for_artist("recordings", artist_mbid, token, PopularRecording.parse, keep)

    async def top_release_groups_for_artist(self, artist_mbid: str, *,
                                            token: str | None = None) -> list[PopularReleaseGroup]:
        """Every album of an artist with its all-time listens and listeners."""
        return await self._top_for_artist("release-groups", artist_mbid, token, PopularReleaseGroup.parse, None)

    # --- feedback (love / hate) ----------------------------------------------------------------

    async def feedback_for_recordings(self, user: str, *, mbids: Iterable[str] = (),
                                      msids: Iterable[str] = ()) -> dict[str, int]:
        """Score (1 love, -1 hate, 0 none) keyed by recording MBID or MSID."""
        mbids = [m for m in mbids if m]
        msids = [m for m in msids if m]
        if not mbids and not msids:
            return {}
        params = {"recording_mbids": ",".join(mbids) or None, "recording_msids": ",".join(msids) or None}
        data = await self._get(f"/feedback/user/{_u(user)}/get-feedback-for-recordings", params=params)
        out: dict[str, int] = {}
        for fb in (data or {}).get("feedback") or []:
            key = fb.get("recording_mbid") or fb.get("recording_msid")
            if key:
                out[key] = int(fb.get("score") or 0)
        return out

    async def submit_feedback(self, token: str, score: int, *, recording_mbid: str | None = None,
                              recording_msid: str | None = None) -> None:
        """Set love (1), hate (-1) or clear (0) for a recording. Needs the user's own token."""
        if score not in (-1, 0, 1):
            raise ValueError("score must be -1, 0 or 1")
        if not recording_mbid and not recording_msid:
            raise ValueError("recording_mbid or recording_msid is required")
        body: dict[str, Any] = {"score": score}
        if recording_mbid:
            body["recording_mbid"] = recording_mbid
        else:
            body["recording_msid"] = recording_msid
        await self._post("/feedback/recording-feedback", body, token=token)
