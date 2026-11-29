"""URL builders for ListenBrainz and MusicBrainz pages.

`*_url()` helpers return the LB page when an MBID is known, else a search page, so a link is never dead.
"""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote, urlencode

LB = "https://listenbrainz.org"
MB = "https://musicbrainz.org"
LB_SETTINGS = f"{LB}/settings/"

SearchKind = Literal["artist", "album", "track"]
_MB_SEARCH_TYPES = {"artist": "artist", "album": "release_group", "track": "recording"}


def _q(text: str) -> str:
    return quote(text, safe="")


# --- ListenBrainz ---


def lb_user(name: str) -> str:
    return f"{LB}/user/{_q(name)}/"


# ranges the LB stats pages accept in ?range= (quarter / half_yearly are rewritten to week by the site)
LB_PAGE_RANGES = frozenset({"this_week", "this_month", "this_year", "week", "month", "year", "all_time"})


def lb_user_stats(name: str, range_: str | None = None,
                  chart: Literal["top-artists", "top-albums", "top-tracks"] | None = None) -> str:
    """User stats page, optionally a top chart; the range is dropped where the site does not support it."""
    url = f"{LB}/user/{_q(name)}/stats/" + (f"{chart}/" if chart else "")
    return f"{url}?{urlencode({'range': str(range_)})}" if range_ and str(range_) in LB_PAGE_RANGES else url


def lb_artist(mbid: str) -> str:
    return f"{LB}/artist/{mbid}/"


def lb_album(release_group_mbid: str) -> str:
    return f"{LB}/album/{release_group_mbid}/"


def lb_release(release_mbid: str) -> str:
    return f"{LB}/release/{release_mbid}/"


def lb_track(recording_mbid: str) -> str:
    return f"{LB}/track/{recording_mbid}/"


def lb_search(query: str, kind: SearchKind = "track") -> str:
    return f"{LB}/search/?{urlencode({'search_term': query, 'search_type': kind}, quote_via=quote)}"


# --- MusicBrainz ---


def mb_artist(mbid: str) -> str:
    return f"{MB}/artist/{mbid}"


def mb_release_group(mbid: str) -> str:
    return f"{MB}/release-group/{mbid}"


def mb_release(mbid: str) -> str:
    return f"{MB}/release/{mbid}"


def mb_recording(mbid: str) -> str:
    return f"{MB}/recording/{mbid}"


def mb_search(query: str, kind: SearchKind = "track") -> str:
    return f"{MB}/search?{urlencode({'query': query, 'type': _MB_SEARCH_TYPES[kind]}, quote_via=quote)}"


# --- best page for an entity ---


def artist_url(name: str, mbid: str | None = None) -> str:
    return lb_artist(mbid) if mbid else lb_search(name, "artist")


def album_url(artist: str, name: str, release_group_mbid: str | None = None,
              release_mbid: str | None = None) -> str:
    if release_group_mbid:
        return lb_album(release_group_mbid)
    if release_mbid:
        return lb_release(release_mbid)
    return lb_search(f"{artist} {name}".strip(), "album")


def track_url(artist: str, title: str, recording_mbid: str | None = None) -> str:
    return lb_track(recording_mbid) if recording_mbid else lb_search(f"{artist} {title}".strip(), "track")
