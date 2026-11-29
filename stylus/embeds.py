"""Shared embed helpers. Every user-facing reply is built with these."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

import discord

from stylus import links
from stylus.art import CoverArt
from stylus.errors import UserError
from stylus.http import HttpError, NotFound, RateLimited, Unauthorized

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
    over = len(embed) - TOTAL_MAX
    if over > 0 and embed.description:
        embed.description = truncate(embed.description, max(0, len(embed.description) - over))
    return embed


def numbered(lines: Iterable[str], start: int = 1) -> str:
    """`1. line` list (numbering continues across pages with `start`)."""
    return "\n".join(f"{i}. {line}" for i, line in enumerate(lines, start))


def error_for(exc: BaseException) -> discord.Embed:
    """Map an exception to the error embed shown to the user."""
    if isinstance(exc, UserError):
        return error(exc.message)
    if isinstance(exc, NotFound):
        return error("Not found on ListenBrainz.")
    if isinstance(exc, Unauthorized):
        return error("ListenBrainz refused the token. Run /login again.")
    if isinstance(exc, RateLimited):
        return error("ListenBrainz is rate limiting requests. Try again in a moment.")
    if isinstance(exc, HttpError):
        host = "MusicBrainz" if "musicbrainz.org" in exc.url else "ListenBrainz"
        return error(f"{host} did not respond. Try again in a moment.",
                     footer=f"Error {exc.status}" if exc.status else None)
    return error("Something went wrong.")
