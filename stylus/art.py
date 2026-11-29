"""Cover art URLs from the Cover Art Archive.

`cover_for()` builds URLs without any request. Priority: LB's `caa_id` + `caa_release_mbid`
(the exact front image LB picked), then the release, then the release group.
`resolve_cover()` checks candidates against CAA (HEAD, no redirects, cached) when there is no
caa_id and returns the first that exists.
`artist_image()` / `artist_images()` find artist photos: LB/MB url-rels -> Wikidata P18 -> Commons.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from stylus.http import _MISS, HttpClient, HttpError, NotFound, TTLCache

CAA_ROOT = "https://coverartarchive.org"
TTL_EXISTS = 24 * 3600


@dataclass(frozen=True, slots=True)
class CoverArt:
    thumb_url: str  # 250 px thumbnail
    large_url: str  # 1200 px thumbnail
    full_url: str  # original upload (can be a large PNG)


def _from_caa_id(release_mbid: str, caa_id: int) -> CoverArt:
    base = f"{CAA_ROOT}/release/{release_mbid}/{caa_id}"
    # `{caa_id}` with no extension resolves to the original whatever its format (jpg or png)
    return CoverArt(thumb_url=f"{base}-250.jpg", large_url=f"{base}-1200.jpg", full_url=base)


def _from_entity(entity: str, mbid: str) -> CoverArt:
    base = f"{CAA_ROOT}/{entity}/{mbid}/front"
    return CoverArt(thumb_url=f"{base}-250", large_url=f"{base}-1200", full_url=base)


def candidates(
    *,
    caa_id: int | None = None,
    caa_release_mbid: str | None = None,
    release_mbid: str | None = None,
    release_group_mbid: str | None = None,
) -> list[CoverArt]:
    """Cover candidates, best first."""
    out: list[CoverArt] = []
    if caa_id and (caa_release_mbid or release_mbid):
        out.append(_from_caa_id(caa_release_mbid or release_mbid or "", caa_id))
    if release_mbid:
        out.append(_from_entity("release", release_mbid))
    if release_group_mbid:
        out.append(_from_entity("release-group", release_group_mbid))
    return out


def cover_for(
    *,
    caa_id: int | None = None,
    caa_release_mbid: str | None = None,
    release_mbid: str | None = None,
    release_group_mbid: str | None = None,
) -> CoverArt | None:
    """Best cover URLs without checking existence."""
    c = candidates(caa_id=caa_id, caa_release_mbid=caa_release_mbid, release_mbid=release_mbid,
                   release_group_mbid=release_group_mbid)
    return c[0] if c else None


def cover_of(obj: Any) -> CoverArt | None:
    """`cover_for` reading `caa_id`, `caa_release_mbid`, `release_mbid`, `release_group_mbid` attributes."""
    return cover_for(**_fields(obj))


def _fields(obj: Any) -> dict[str, Any]:
    return {k: getattr(obj, k, None) for k in ("caa_id", "caa_release_mbid", "release_mbid", "release_group_mbid")}


async def resolve_cover(
    http: HttpClient,
    *,
    caa_id: int | None = None,
    caa_release_mbid: str | None = None,
    release_mbid: str | None = None,
    release_group_mbid: str | None = None,
) -> CoverArt | None:
    """First candidate that exists. A caa_id from LB is trusted without a request."""
    if caa_id and (caa_release_mbid or release_mbid):
        return _from_caa_id(caa_release_mbid or release_mbid or "", caa_id)
    for cand in candidates(release_mbid=release_mbid, release_group_mbid=release_group_mbid):
        status = await http.head_status(cand.full_url, cache_ttl=TTL_EXISTS)
        if status in (200, 301, 302, 303, 307, 308):
            return cand
    return None


async def resolve_cover_of(http: HttpClient, obj: Any) -> CoverArt | None:
    return await resolve_cover(http, **_fields(obj))


# --- artist images (Wikidata P18 -> Wikimedia Commons) ----------------------------------------------

LB_ARTIST_METADATA = "https://api.listenbrainz.org/1/metadata/artist/"
MB_ARTIST = "https://musicbrainz.org/ws/2/artist/"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
TTL_ARTIST_IMAGE = 3 * 24 * 3600  # hits and misses
TTL_LOOKUP = 6 * 3600
THUMB_WIDTH = 250  # Commons only renders standard widths: 250, 330, 500, 960, 1280, 1920 ...
LARGE_WIDTH = 1280
FULL_FALLBACK_WIDTH = 1920
FULL_MAX_BYTES = 20_000_000  # bigger originals (and non-web formats) are replaced by the 1920 px rendering
WEB_MIMES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
MB_FALLBACK_MAX = 2  # artists missing from LB metadata looked up on MusicBrainz (1 req/s) per call

_QID = re.compile(r"(Q\d+)")
_artist_images = TTLCache(max_size=4096)


def _strip_query(url: str) -> str:
    return url.split("?", 1)[0]


def _commons_image(info: dict[str, Any]) -> CoverArt | None:
    """CoverArt from one Commons `imageinfo` entry (requested with iiurlwidth=THUMB_WIDTH)."""
    original = _strip_query(info.get("url") or "")
    if not original:
        return None
    width = int(info.get("width") or 0)
    thumb = _strip_query(info.get("thumburl") or "") or original
    marker = f"/{THUMB_WIDTH}px-"

    def rendering(w: int) -> str:
        return thumb.replace(marker, f"/{w}px-") if marker in thumb else thumb

    web_ok = info.get("mime") in WEB_MIMES
    large = rendering(LARGE_WIDTH) if (width > LARGE_WIDTH or not web_ok) else original
    if web_ok and int(info.get("size") or 0) <= FULL_MAX_BYTES:
        full = original
    else:
        full = rendering(FULL_FALLBACK_WIDTH) if width > FULL_FALLBACK_WIDTH or not web_ok else large
    return CoverArt(thumb_url=thumb if width > THUMB_WIDTH or not web_ok else original, large_url=large,
                    full_url=full)


async def _wikidata_ids(http: HttpClient, mbids: list[str]) -> tuple[dict[str, str | None], set[str]]:
    """(artist MBID -> Wikidata QID or None, MBIDs whose lookup failed). LB metadata first (same request
    and cache key as ListenBrainzClient.artist_metadata), MusicBrainz url-rels for artists LB does not know."""
    out: dict[str, str | None] = {}
    failed: set[str] = set()
    try:
        data = await http.get_json(LB_ARTIST_METADATA, params={"artist_mbids": ",".join(sorted(mbids)),
                                                               "inc": "artist tag"}, cache_ttl=TTL_LOOKUP)
    except HttpError:
        data = None
        failed.update(mbids)
    for item in data or []:
        if not isinstance(item, dict):
            continue
        mbid = item.get("artist_mbid") or item.get("mbid")
        rels = item.get("rels") if isinstance(item.get("rels"), dict) else {}
        m = _QID.search(str(rels.get("wikidata") or ""))
        if mbid in mbids:
            out[mbid] = m.group(1) if m else None
    missing = [m for m in mbids if m not in out and m not in failed]
    for mbid in missing[:MB_FALLBACK_MAX]:
        try:
            d = await http.get_json(MB_ARTIST + mbid, params={"inc": "url-rels", "fmt": "json"}, cache_ttl=TTL_LOOKUP)
        except NotFound:
            out[mbid] = None
            continue
        except HttpError:
            failed.add(mbid)
            continue
        qid = None
        for rel in (d or {}).get("relations") or []:
            if rel.get("type") == "wikidata":
                m = _QID.search(str((rel.get("url") or {}).get("resource") or ""))
                qid = m.group(1) if m else None
                break
        out[mbid] = qid
    failed.update(m for m in missing[MB_FALLBACK_MAX:])
    return out, failed


async def _p18(http: HttpClient, qid: str) -> str | None:
    """Commons file name of the entity's image (P18): the preferred statement, else the first normal one."""
    data = await http.get_json(WIKIDATA_API, params={"action": "wbgetclaims", "entity": qid, "property": "P18",
                                                     "format": "json"}, cache_ttl=TTL_LOOKUP)
    claims = [c for c in ((data or {}).get("claims") or {}).get("P18") or [] if c.get("rank") != "deprecated"]
    claims.sort(key=lambda c: c.get("rank") != "preferred")
    for c in claims:
        value = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if isinstance(value, str) and value:
            return value
    return None


async def _commons(http: HttpClient, files: list[str]) -> dict[str, CoverArt | None]:
    """Commons file name -> CoverArt (None when the file does not exist). One request per 50 files."""
    out: dict[str, CoverArt | None] = {}
    for i in range(0, len(files), 50):
        chunk = files[i:i + 50]
        data = await http.get_json(COMMONS_API, params={
            "action": "query", "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": THUMB_WIDTH,
            "titles": "|".join(f"File:{f}" for f in chunk), "format": "json", "formatversion": "2",
        }, cache_ttl=TTL_LOOKUP)
        query = (data or {}).get("query") or {}
        # Commons normalises titles (underscores -> spaces, first letter upper case)
        names = {n.get("to"): n.get("from") for n in query.get("normalized") or []}
        for page in query.get("pages") or []:
            title = page.get("title") or ""
            name = (names.get(title) or title).removeprefix("File:")
            infos = page.get("imageinfo") or []
            out[name] = _commons_image(infos[0]) if infos and not page.get("missing") else None
        for f in chunk:
            out.setdefault(f, None)
    return out


async def artist_images(http: HttpClient, artist_mbids: Iterable[str]) -> dict[str, CoverArt | None]:
    """Artist photos for several artists: LB metadata (one call) -> Wikidata P18 -> Commons (one call).
    Results, including "no image", are cached for days; failed requests are not cached."""
    wanted = list(dict.fromkeys(m for m in artist_mbids if m))
    out: dict[str, CoverArt | None] = {}
    todo = []
    for mbid in wanted:
        hit = _artist_images.get(mbid)
        if hit is _MISS:
            todo.append(mbid)
        else:
            out[mbid] = hit
    if not todo:
        return out
    qids, failed = await _wikidata_ids(http, todo)

    async def p18(qid: str) -> str | None | BaseException:
        try:
            return await _p18(http, qid)
        except HttpError as exc:
            return exc

    with_qid = [m for m in todo if qids.get(m)]
    files = await asyncio.gather(*(p18(qids[m] or "") for m in with_qid))
    file_of: dict[str, str | None] = {}
    for mbid, f in zip(with_qid, files, strict=True):
        if isinstance(f, BaseException):
            failed.add(mbid)
        else:
            file_of[mbid] = f
    names = sorted({f for f in file_of.values() if f})
    try:
        images = await _commons(http, names) if names else {}
    except HttpError:
        images = None
    for mbid in todo:
        if mbid in failed:
            out[mbid] = None
            continue
        if mbid in qids and not qids[mbid]:
            image = None
        elif mbid in file_of and not file_of[mbid]:
            image = None
        elif images is None:
            out[mbid] = None
            continue
        else:
            image = images.get(file_of.get(mbid) or "")
        out[mbid] = image
        _artist_images.set(mbid, image, TTL_ARTIST_IMAGE)
    return out


async def artist_image(http: HttpClient, artist_mbid: str) -> CoverArt | None:
    """Photo of one artist (thumbnail / 1280 px / original Commons file), or None."""
    if not artist_mbid:
        return None
    return (await artist_images(http, [artist_mbid])).get(artist_mbid)
