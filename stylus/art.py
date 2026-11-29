"""Cover art URLs from the Cover Art Archive.

`cover_for()` builds URLs without any request. Priority: LB's `caa_id` + `caa_release_mbid`
(the exact front image LB picked), then the release, then the release group.
`resolve_cover()` checks candidates against CAA (HEAD, no redirects, cached) when there is no
caa_id and returns the first that exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from stylus.http import HttpClient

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
