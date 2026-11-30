"""Shared embed helpers. Every user-facing reply is built with these."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import discord

from lbzbot import links
from lbzbot.art import CoverArt
from lbzbot.errors import UserError
from lbzbot.http import HttpError, NotFound, RateLimited, SearchUnavailable, Unauthorized
from lbzbot.lb.models import (ArtistCredit, ArtistCreditMeta, ArtistMetadata, RecordingMetadata,
                              ReleaseGroupMetadata, StatArtist, StatReleaseGroup)
from lbzbot.mb.client import MBArtist, MBRecording, MBReleaseGroup

log = logging.getLogger(__name__)

COLOUR = discord.Colour(0x353070)  # ListenBrainz indigo
ERROR_COLOUR = discord.Colour(0xFFAE42)
SUCCESS_COLOUR = discord.Colour(0x32CD32)

TITLE_MAX = 256
DESCRIPTION_MAX = 4096
FIELD_NAME_MAX = 256
FIELD_VALUE_MAX = 1024
FOOTER_MAX = 2048
AUTHOR_MAX = 256
FIELDS_MAX = 25
TOTAL_MAX = 6000

SEP = " · "

# The one switch for how cover art goes into embeds:
#   "full"  -> thumbnail = the CAA original (Discord shows it small, a click opens the full image)
#   "large" -> thumbnail = the 1200 px CAA thumbnail (fallback if originals prove flaky)
COVER_MODE: Literal["full", "large"] = "full"


# --- text --------------------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r"([\\*_~`|>\[\]])")
_LINE_START = re.compile(r"^([#\-+]|\d+\.)(\s)", re.MULTILINE)


def sanitize(text: str) -> str:
    """Escape Discord markdown in names so they render literally."""
    text = _MD_SPECIAL.sub(r"\\\1", text or "")
    return _LINE_START.sub(r"\\\1\2", text)


def artist_title(artist: str | None, title: str | None) -> str:
    """`Artist - Title` (also used for albums: `Artist - Album`)."""
    artist = (artist or "").strip()
    title = (title or "").strip()
    if artist and title:
        return f"{artist} - {title}"
    return artist or title


def safe_url(url: str) -> str:
    """Percent-encode characters that would end a markdown link early."""
    return url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


def link(text: str, url: str | None) -> str:
    """Masked link `[text](url)` with the text escaped; plain escaped text when there is no url."""
    label = sanitize(text)
    return f"[{label}]({safe_url(url)})" if url else label


def truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def plural(n: int, word: str, plural_word: str | None = None) -> str:
    """`1 listen`, `12,345 listens`."""
    return f"{n:,} {word if n == 1 else (plural_word or word + 's')}"


def progress_bar(done: int, total: int, width: int = 20) -> str:
    """`█████░░░░░` filled in proportion (in a code span so it keeps its width)."""
    filled = 0 if total <= 0 else min(width, round(width * done / total))
    return "`" + "█" * filled + "░" * (width - filled) + "`"


def timestamp(dt: datetime | int, style: Literal["t", "T", "d", "D", "f", "F", "R"] = "R") -> str:
    """Discord timestamp markup (`<t:UNIX:R>` etc.)."""
    ts = int(dt.timestamp()) if isinstance(dt, datetime) else int(dt)
    return f"<t:{ts}:{style}>"


def footer_text(*parts: str | None) -> str:
    """Join non-empty footer parts with ` · `."""
    return truncate(SEP.join(p for p in parts if p), FOOTER_MAX)


# --- embeds ------------------------------------------------------------------------------------


def base(title: str | None = None, *, url: str | None = None, description: str | None = None,
         colour: discord.Colour = COLOUR) -> discord.Embed:
    return discord.Embed(
        title=truncate(title, TITLE_MAX) if title else None,
        url=url if title else None,
        description=truncate(description, DESCRIPTION_MAX) if description else None,
        colour=colour,
    )


def error(message: str, *, footer: str | None = None) -> discord.Embed:
    embed = discord.Embed(description=truncate(message, DESCRIPTION_MAX), colour=ERROR_COLOUR)
    if footer:
        embed.set_footer(text=truncate(footer, FOOTER_MAX))
    return embed


def success(message: str) -> discord.Embed:
    return discord.Embed(description=truncate(message, DESCRIPTION_MAX), colour=SUCCESS_COLOUR)


def set_lb_author(embed: discord.Embed, lb_username: str, *, icon_url: str | None = None) -> discord.Embed:
    """Author line: the LB username linked to the LB profile, with the Discord avatar as icon."""
    embed.set_author(name=truncate(lb_username, AUTHOR_MAX), url=links.lb_user(lb_username), icon_url=icon_url)
    return embed


def set_footer(embed: discord.Embed, *parts: str | None, icon_url: str | None = None) -> discord.Embed:
    text = footer_text(*parts)
    if text:
        embed.set_footer(text=text, icon_url=icon_url)
    return embed


def apply_cover(embed: discord.Embed, cover: CoverArt | None) -> discord.Embed:
    """The only place that decides how cover art goes into an embed (see COVER_MODE)."""
    if cover is None:
        return embed
    embed.set_thumbnail(url=cover.full_url if COVER_MODE == "full" else cover.large_url)
    return embed


def fit(embed: discord.Embed) -> discord.Embed:
    """Enforce Discord's embed limits in place (truncating the description last)."""
    if embed.title:
        embed.title = truncate(embed.title, TITLE_MAX)
    if embed.description:
        embed.description = truncate(embed.description, DESCRIPTION_MAX)
    if embed.author and embed.author.name:
        embed.set_author(name=truncate(embed.author.name, AUTHOR_MAX), url=embed.author.url,
                         icon_url=embed.author.icon_url)
    if embed.footer and embed.footer.text and len(embed.footer.text) > FOOTER_MAX:
        embed.set_footer(text=truncate(embed.footer.text, FOOTER_MAX), icon_url=embed.footer.icon_url)
    fields = embed.fields[:FIELDS_MAX]
    if len(embed.fields) > FIELDS_MAX or any(
        len(f.name or "") > FIELD_NAME_MAX or len(f.value or "") > FIELD_VALUE_MAX for f in fields
    ):
        embed.clear_fields()
        for f in fields:
            embed.add_field(name=truncate(f.name or "", FIELD_NAME_MAX), value=truncate(f.value or "", FIELD_VALUE_MAX),
                            inline=f.inline)
    while len(embed) > TOTAL_MAX and embed.fields:
        embed.remove_field(len(embed.fields) - 1)
    over = len(embed) - TOTAL_MAX
    if over > 0 and embed.description:
        embed.description = truncate(embed.description, max(0, len(embed.description) - over))
    return embed


# --- linked names ------------------------------------------------------------------------------
#
# Every `Artist - Title` / `Artist - Album` line is built with these: each credited artist links to
# its own artist page (join phrases kept as plain text), the title links to the track page and the
# album name to the album page. Without an MBID a part links to the LB search for it (links.py).
#
# Accepted objects:
#   artists: Track, StatRecording, StatReleaseGroup, StatArtist, MBRecording, MBReleaseGroup, MBArtist,
#            RecordingMetadata, ReleaseGroupMetadata, ArtistMetadata, ArtistCreditMeta, ArtistCredit
#   tracks:  Track, StatRecording, MBRecording, RecordingMetadata
#   albums:  Track, StatRecording (its release), StatReleaseGroup, MBReleaseGroup, ReleaseGroupMetadata,
#            RecordingMetadata (its release)


def _escape_inline(text: str) -> str:
    return _MD_SPECIAL.sub(r"\\\1", text or "")


def artist_credit_of(obj: Any) -> tuple[str, tuple[ArtistCredit, ...], tuple[str, ...]]:
    """(credit as one name, per-artist credits, artist MBIDs) of any supported object."""
    if isinstance(obj, ArtistCredit):
        return obj.name, (replace(obj, join_phrase=""),), (obj.mbid,) if obj.mbid else ()
    if isinstance(obj, ArtistCreditMeta):
        return obj.name, obj.artists, obj.mbids
    if isinstance(obj, RecordingMetadata | ReleaseGroupMetadata):
        return artist_credit_of(obj.artist)
    if isinstance(obj, StatArtist | MBArtist | ArtistMetadata):
        return obj.name, (), (obj.mbid,) if obj.mbid else ()
    if isinstance(obj, MBRecording | MBReleaseGroup):
        return obj.artist_credit, obj.artists, obj.artist_mbids
    return (getattr(obj, "artist_name", "") or "", tuple(getattr(obj, "artists", ()) or ()),
            tuple(getattr(obj, "artist_mbids", ()) or ()))


_FOLD_EXTRA = str.maketrans("øØłŁđĐıħ", "oollddih")


def _fold(text: str) -> str:
    """Case- and accent-insensitive form with the same length as `text` (one char per char)."""
    return "".join((unicodedata.normalize("NFKD", c)[:1] or c).lower() for c in text).translate(_FOLD_EXTRA)


def _find_word(haystack: str, needle: str, start: int) -> int:
    i = haystack.find(needle, start)
    while i >= 0:
        before = haystack[i - 1] if i > 0 else " "
        after = haystack[i + len(needle)] if i + len(needle) < len(haystack) else " "
        if not before.isalnum() and not after.isalnum():
            return i
        i = haystack.find(needle, i + 1)
    return -1


def _credit_segments(name: str, credits: tuple[ArtistCredit, ...]) -> str | None:
    """Link each credited artist where it appears in `name`, in order (text between stays as written).
    None when no credited artist can be placed."""
    folded, pos, out, placed = _fold(name), 0, [], 0
    for c in credits:
        needle = _fold(c.name.strip())
        i = _find_word(folded, needle, pos) if needle else -1
        if i < 0:
            continue
        placed += 1
        out.append(_escape_inline(name[pos:i]))
        out.append(link(name[i:i + len(needle)], links.artist_url(c.name, c.mbid)))
        pos = i + len(needle)
    out.append(_escape_inline(name[pos:]))
    return "".join(out) if placed else None


def linked_artists(obj: Any) -> str:
    """`[A](artist a) feat. [B](artist b)`: one link per credited artist, the rest of the name as text.

    The name is shown as credited/submitted (`artist_name` for listens and stats); per-artist links are
    placed where each credited artist appears in it. When they cannot be placed, the whole name is one
    link: to the artist page if exactly one artist is credited, else to the LB artist search."""
    name, credits, mbids = artist_credit_of(obj)
    name = name.strip()
    if not name and credits:
        name = "".join(c.name + c.join_phrase for c in credits).strip()
    if not name:
        return ""
    if credits:
        segmented = _credit_segments(name, credits)
        if segmented is not None:
            return segmented
    single = credits[0].mbid if len(credits) == 1 else (mbids[0] if len(mbids) == 1 and not credits else None)
    return link(name, links.artist_url(name, single))


def _track_parts(obj: Any) -> tuple[str, str | None]:
    if isinstance(obj, MBRecording | RecordingMetadata):
        return (obj.title if isinstance(obj, MBRecording) else obj.name), obj.mbid
    return getattr(obj, "title", "") or "", getattr(obj, "recording_mbid", None)


def _album_parts(obj: Any) -> tuple[str, str | None, str | None]:
    """(album name, release group MBID, release MBID)."""
    if isinstance(obj, MBReleaseGroup):
        return obj.title, obj.mbid, None
    if isinstance(obj, ReleaseGroupMetadata):
        return obj.name, obj.mbid, None
    if isinstance(obj, StatReleaseGroup):
        return obj.name, obj.release_group_mbid, None
    return (getattr(obj, "release_name", "") or "", getattr(obj, "release_group_mbid", None),
            getattr(obj, "release_mbid", None))


def _join(artists: str, title: str) -> str:
    return f"{artists} - {title}" if artists and title else artists or title


def linked_track_title(obj: Any) -> str:
    """The track title alone, linked to its track page."""
    title, mbid = _track_parts(obj)
    artist = artist_credit_of(obj)[0]
    return link(title.strip(), links.track_url(artist, title, mbid)) if title.strip() else ""


def linked_album_title(obj: Any) -> str:
    """The album name alone, linked to its album page ("" when the object has no album)."""
    name, rg, rel = _album_parts(obj)
    artist = artist_credit_of(obj)[0]
    return link(name.strip(), links.album_url(artist, name, rg, rel)) if name.strip() else ""


def linked_track(obj: Any, *, bold: bool = False) -> str:
    """`[Artist](artist page) - [Title](track page)`."""
    text = _join(linked_artists(obj), linked_track_title(obj))
    return f"**{text}**" if bold and text else text


def linked_album(obj: Any, *, bold: bool = False) -> str:
    """`[Artist](artist page) - [Album](album page)`; "" when the object has no album."""
    album = linked_album_title(obj)
    if not album:
        return ""
    text = _join(linked_artists(obj), album)
    return f"**{text}**" if bold else text


def numbered(lines: Iterable[str], start: int = 1) -> str:
    """`1. line` list (numbering continues across pages with `start`)."""
    return "\n".join(f"{i}. {line}" for i, line in enumerate(lines, start))


_HOSTS = (("musicbrainz.org", "MusicBrainz"), ("listenbrainz.org", "ListenBrainz"),
          ("coverartarchive.org", "Cover Art Archive"), ("wikidata.org", "Wikidata"), ("wikimedia.org", "Wikimedia"))


def service_name(url: str) -> str:
    """The service a request URL belongs to (ListenBrainz when unknown: most requests go there)."""
    host = urlsplit(url).hostname or ""
    return next((name for suffix, name in _HOSTS if host == suffix or host.endswith("." + suffix)), "ListenBrainz")


def error_for(exc: BaseException) -> discord.Embed:
    """Map an exception to the error embed shown to the user."""
    if isinstance(exc, UserError):
        return error(exc.message)
    if not isinstance(exc, HttpError):
        return error("Something went wrong.")
    host = service_name(exc.url)
    code = f"Error {exc.status}" if exc.status else None
    if isinstance(exc, NotFound):
        return error(f"Not found on {host}.")
    if isinstance(exc, Unauthorized):
        if host == "ListenBrainz":
            return error("ListenBrainz refused the token. Run /login again.")
        return error(f"{host} refused the request.", footer=code)
    if isinstance(exc, SearchUnavailable):
        return error("MusicBrainz search is not responding. Try again in a minute, or pick a suggestion while typing.")
    if isinstance(exc, RateLimited):
        return error(f"{host} is rate limiting requests. Try again in a moment.")
    if 400 <= exc.status < 500:  # our request was wrong: retrying will not help
        return error(f"{host} rejected the request.", footer=code)
    return error(f"{host} did not respond. Try again in a moment.", footer=code)
