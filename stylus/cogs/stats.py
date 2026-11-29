"""/topartists, /topalbums, /toptracks and /recent."""

from __future__ import annotations

import asyncio
import calendar
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from stylus import accounts, art, embeds, links, views
from stylus.art import CoverArt
from stylus.cogs.nowplaying import _is_current_play, map_track
from stylus.errors import UserError
from stylus.http import HttpError, NotFound
from stylus.lb.models import Listen, StatArtist, StatRecording, StatReleaseGroup, StatsPage, StatsRange

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from stylus.bot import StylusBot
    from stylus.services import Services

log = logging.getLogger(__name__)

# --- ranges ------------------------------------------------------------------------------------

DEFAULT_RANGE = StatsRange.WEEK

# Order shown in the Discord option picker.
RANGE_ORDER: tuple[StatsRange, ...] = (
    StatsRange.THIS_WEEK, StatsRange.THIS_MONTH, StatsRange.THIS_YEAR,
    StatsRange.WEEK, StatsRange.MONTH, StatsRange.QUARTER, StatsRange.HALF_YEARLY, StatsRange.YEAR,
    StatsRange.ALL_TIME,
)

RANGE_CHOICES = [app_commands.Choice(name=r.label.capitalize(), value=r.value) for r in RANGE_ORDER]


def parse_range(value: str | app_commands.Choice[str] | None) -> StatsRange:
    if isinstance(value, app_commands.Choice):
        value = value.value
    if not value:
        return DEFAULT_RANGE
    try:
        return StatsRange(value)
    except ValueError:
        raise UserError(f"Unknown range {embeds.sanitize(str(value))}.") from None


def range_phrase(range_: StatsRange) -> str:
    """Words after `Top artists` / `No listens for x`: `last week`, `of all time`."""
    return "of all time" if range_ is StatsRange.ALL_TIME else range_.label


def _add_months(d: datetime, months: int) -> datetime:
    total = d.year * 12 + (d.month - 1) + months
    return d.replace(year=total // 12, month=total % 12 + 1, day=1)


def range_bounds(range_: StatsRange, now: datetime) -> tuple[datetime | None, datetime | None]:
    """[start, end) of a range as LB computes it: UTC, calendar-aligned, weeks start on Monday.
    `all_time` has no bounds."""
    now = now.astimezone(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    month = day.replace(day=1)
    year = month.replace(month=1)
    quarter = _add_months(year, (now.month - 1) // 3 * 3)
    half = _add_months(year, (now.month - 1) // 6 * 6)
    match range_:
        case StatsRange.THIS_WEEK:
            return week, week + timedelta(days=7)
        case StatsRange.WEEK:
            return week - timedelta(days=7), week
        case StatsRange.THIS_MONTH:
            return month, _add_months(month, 1)
        case StatsRange.MONTH:
            return _add_months(month, -1), month
        case StatsRange.QUARTER:
            return _add_months(quarter, -3), quarter
        case StatsRange.HALF_YEARLY:
            return _add_months(half, -6), half
        case StatsRange.THIS_YEAR:
            return year, _add_months(year, 12)
        case StatsRange.YEAR:
            return _add_months(year, -12), year
    return None, None


def _day(d: datetime, *, month: bool = True, year: bool = True) -> str:
    out = str(d.day)
    if month:
        out += " " + calendar.month_abbr[d.month]
    if year:
        out += f" {d.year}"
    return out


def format_span(from_ts: int, to_ts: int) -> str:
    """`16-22 Nov 2026`, `30 Nov - 6 Dec 2026`, `1 Jan - 31 Dec 2026`. `to_ts` is exclusive."""
    start = datetime.fromtimestamp(from_ts, UTC)
    end = datetime.fromtimestamp(max(from_ts, to_ts - 1), UTC)
    if start.date() == end.date():
        return _day(start)
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day}-{_day(end)}"
    if start.year == end.year:
        return f"{_day(start, year=False)} - {_day(end)}"
    return f"{_day(start)} - {_day(end)}"


def format_updated(ts: int, now: datetime) -> str:
    d = datetime.fromtimestamp(ts, UTC)
    return "Updated " + _day(d, year=d.year != now.year)


# --- list lines --------------------------------------------------------------------------------

NAME_MAX = 100  # characters of a name shown (and searched for) in one list line


@dataclass(frozen=True, slots=True)
class Line:
    """A list line with links, and the same line without them (used when the page would be too long)."""

    linked: str
    plain: str


def _cut(text: str | None) -> str | None:
    return embeds.truncate(text, NAME_MAX) if text else text


def short(obj: Any) -> Any:
    """Copy of a stats item / track with its names cut to NAME_MAX (MBIDs kept), so one line stays short."""
    names = {k: _cut(getattr(obj, k)) for k in ("name", "artist_name", "title", "release_name") if hasattr(obj, k)}
    return replace(obj, **names)


def _bold(text: str) -> str:
    return f"**{text}**" if text else ""


def _plain(artist: str | None, title: str | None) -> str:
    return embeds.sanitize(embeds.artist_title(artist, title))


def listens_text(n: int) -> str:
    return f"*{embeds.plural(n, 'listen')}*"


def artist_line(item: StatArtist) -> Line:
    item = short(item)
    tail = f" - {listens_text(item.listen_count)}"
    return Line(_bold(embeds.linked_artists(item)) + tail, _bold(embeds.sanitize(item.name)) + tail)


def album_line(item: StatReleaseGroup) -> Line:
    item = short(item)
    tail = f" - {listens_text(item.listen_count)}"
    return Line(embeds.linked_album(item, bold=True) + tail, _bold(_plain(item.artist_name, item.name)) + tail)


def track_line(item: StatRecording) -> Line:
    item = short(item)
    tail = f" - {listens_text(item.listen_count)}"
    return Line(embeds.linked_track(item, bold=True) + tail, _bold(_plain(item.artist_name, item.title)) + tail)


def fit_lines(lines: Sequence[Line], *, start: int | None = None, sep: str = "\n",
              limit: int = embeds.DESCRIPTION_MAX) -> str:
    """Join lines (numbered from `start` when given), dropping links from the longest lines first
    until the text fits `limit`; then truncates as a last resort."""
    chosen = [ln.linked for ln in lines]

    def text() -> str:
        return embeds.numbered(chosen, start) if start is not None else sep.join(chosen)

    order = sorted(range(len(lines)), key=lambda i: len(lines[i].linked) - len(lines[i].plain), reverse=True)
    for i in order:
        if len(text()) <= limit:
            break
        chosen[i] = lines[i].plain
    return embeds.truncate(text(), limit)


# --- top lists ---------------------------------------------------------------------------------

PAGE_SIZE = 10
FETCH_CHUNK = 100  # entries per LB request; pages are cut from these
MAX_ITEMS = 1000  # LB only serves the top 1000 entries of each statistic

Kind = Literal["artists", "albums", "tracks"]


@dataclass(frozen=True, slots=True)
class TopKind:
    kind: Kind
    title: str  # `Top artists`
    noun: str  # `artist` (footer count)
    chart: Literal["top-artists", "top-albums", "top-tracks"]
    line: Callable[[Any], Line]
    fetch: Callable[[Services, str, StatsRange, int, int], Awaitable[StatsPage[Any] | None]]
    cover: Callable[[Services, Any], Awaitable[CoverArt | None]]  # thumbnail for the #1 entry


def _release_cover(s: Services, item: Any) -> Awaitable[CoverArt | None]:
    return art.resolve_cover_of(s.http, item)


async def _artist_photo(s: Services, item: StatArtist) -> CoverArt | None:
    return await art.artist_image(s.http, item.mbid) if item.mbid else None


def _fetch_artists(s: Services, user: str, r: StatsRange, count: int, offset: int) -> Awaitable[Any]:
    return s.lb.user_artists(user, r, count=count, offset=offset)


def _fetch_albums(s: Services, user: str, r: StatsRange, count: int, offset: int) -> Awaitable[Any]:
    return s.lb.user_release_groups(user, r, count=count, offset=offset)


def _fetch_tracks(s: Services, user: str, r: StatsRange, count: int, offset: int) -> Awaitable[Any]:
    return s.lb.user_recordings(user, r, count=count, offset=offset)


KINDS: dict[Kind, TopKind] = {
    "artists": TopKind("artists", "Top artists", "artist", "top-artists", artist_line, _fetch_artists, _artist_photo),
    "albums": TopKind("albums", "Top albums", "album", "top-albums", album_line, _fetch_albums, _release_cover),
    "tracks": TopKind("tracks", "Top tracks", "track", "top-tracks", track_line, _fetch_tracks, _release_cover),
}


def top_page_count(total: int, per_page: int = PAGE_SIZE) -> int:
    return views.page_count(min(total, MAX_ITEMS), per_page)


def not_found(username: str) -> UserError:
    return UserError(f"ListenBrainz user {embeds.sanitize(username)} was not found.")


async def explain_no_stats(services: Services, username: str, range_: StatsRange,
                           now: datetime | None = None) -> UserError:
    """Why LB answered 204 for a range: no listens at all, none in the range, or not calculated yet."""
    now = now or datetime.now(UTC)
    name = embeds.sanitize(username)
    start, end = range_bounds(range_, now)
    try:
        page = await services.lb.listens(username, count=1,
                                         max_ts=int(end.timestamp()) if end and end <= now else None)
    except NotFound:
        return not_found(username)
    except HttpError:
        page = None
    if page is not None:
        newest = page.listens[0].listened_at if page.listens else None
        if newest is None and not page.latest_listen_ts:
            return UserError(f"{name} has no listens yet.")
        if newest is None or (start is not None and newest < start):
            return UserError(f"No listens for {name} {range_.label}." if range_ is not StatsRange.ALL_TIME
                             else f"{name} has no listens yet.")
    return UserError(f"ListenBrainz has not calculated statistics for {name} yet ({range_.label}).")


@dataclass(slots=True)
class TopList:
    """One user's top list for one range. Fetches FETCH_CHUNK entries at a time, as pages are viewed."""

    services: Services
    kind: TopKind
    username: str
    range: StatsRange
    avatar_url: str | None = None
    first: StatsPage[Any] | None = None
    cover: CoverArt | None = None
    chunks: dict[int, tuple[Any, ...]] = field(default_factory=dict)
    fetches: int = 0

    async def _fetch(self, chunk: int) -> StatsPage[Any] | None:
        self.fetches += 1
        try:
            return await self.kind.fetch(self.services, self.username, self.range, FETCH_CHUNK, chunk * FETCH_CHUNK)
        except NotFound:
            raise not_found(self.username) from None

    async def load(self) -> None:
        """Fetch the first chunk. Raises UserError for an unknown user, missing stats or an empty range."""
        page = await self._fetch(0)
        if page is None:
            raise await explain_no_stats(self.services, self.username, self.range)
        if page.empty:
            raise UserError(f"No listens for {embeds.sanitize(page.user_name or self.username)} "
                            f"{self.range.label}.")
        self.first = page
        self.chunks[0] = page.items
        if page.user_name:
            self.username = page.user_name
        try:
            self.cover = await self.kind.cover(self.services, page.items[0])
        except (HttpError, asyncio.TimeoutError):
            self.cover = None

    @property
    def total(self) -> int:
        return self.first.total_count if self.first else 0

    @property
    def page_count(self) -> int:
        return top_page_count(self.total)

    async def items(self, index: int) -> tuple[Any, ...]:
        """Entries of page `index` (0-based), fetching the chunks they live in if needed."""
        lo, hi = index * PAGE_SIZE, min((index + 1) * PAGE_SIZE, MAX_ITEMS)
        out: list[Any] = []
        for chunk in range(lo // FETCH_CHUNK, (hi - 1) // FETCH_CHUNK + 1):
            if chunk not in self.chunks:
                page = await self._fetch(chunk)
                self.chunks[chunk] = page.items if page else ()
            base = chunk * FETCH_CHUNK
            out.extend(self.chunks[chunk][max(0, lo - base):max(0, hi - base)])
        return tuple(out)

    async def render(self, index: int) -> discord.Embed:
        assert self.first is not None, "load() first"
        return build_top_embed(self.kind, self.first, await self.items(index), index=index,
                               page_count=self.page_count, username=self.username, avatar_url=self.avatar_url,
                               cover=self.cover)


def build_top_embed(kind: TopKind, meta: StatsPage[Any], items: Sequence[Any], *, index: int, page_count: int,
                    username: str, avatar_url: str | None = None, cover: CoverArt | None = None,
                    now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(UTC)
    range_ = meta.range
    embed = embeds.base(f"{kind.title} {range_phrase(range_)}",
                        url=links.lb_user_stats(username, range_, chart=kind.chart))
    embed.description = fit_lines([kind.line(x) for x in items], start=index * PAGE_SIZE + 1) or None
    embeds.set_lb_author(embed, username, icon_url=avatar_url)
    embeds.apply_cover(embed, cover)
    span = (format_span(meta.from_ts, meta.to_ts)
            if range_ is not StatsRange.ALL_TIME and meta.from_ts and meta.to_ts else None)
    embeds.set_footer(
        embed,
        f"Page {index + 1}/{page_count}",
        embeds.plural(meta.total_count, kind.noun),
        span,
        format_updated(meta.last_updated, now) if meta.last_updated else None,
    )
    return embeds.fit(embed)


async def render_top(services: Services, kind: Kind, username: str, range_: StatsRange, *,
                     avatar_url: str | None = None) -> TopList:
    top = TopList(services, KINDS[kind], username, range_, avatar_url=avatar_url)
    await top.load()
    return top


# --- recent listens ----------------------------------------------------------------------------

RECENT_PAGE_SIZE = 6
RECENT_CHUNK = 100
RECENT_MAX = 500  # listens reachable by paging back (5 requests at most)


def recent_line(listen: Listen) -> Line:
    """`**[Artist](..) - [Title](..)**` then a subtext line `-# <time> · [Artist](..) - [Album](..)`."""
    track = short(listen.track)
    when = "Now playing" if listen.playing_now or listen.listened_at is None else embeds.timestamp(listen.listened_at)
    album = embeds.linked_album(track)
    linked = f"{embeds.linked_track(track, bold=True)}\n-# {when}" + (embeds.SEP + album if album else "")
    plain = (f"{_bold(_plain(track.artist_name, track.title))}\n-# {when}"
             + (embeds.SEP + _plain(track.artist_name, track.release_name) if track.release_name else ""))
    return Line(linked, plain)


def build_recent_embed(entries: Sequence[Listen], *, index: int, page_count: int, username: str,
                       total_listens: int | None, avatar_url: str | None = None,
                       cover: CoverArt | None = None) -> discord.Embed:
    embed = embeds.base("Recent listens", url=links.lb_user(username))
    embed.description = fit_lines([recent_line(x) for x in entries]) or None
    embeds.set_lb_author(embed, username, icon_url=avatar_url)
    embeds.apply_cover(embed, cover)
    embeds.set_footer(embed, f"Page {index + 1}/{page_count}",
                      embeds.plural(total_listens, "listen") if total_listens is not None else None)
    return embeds.fit(embed)


@dataclass(slots=True)
class RecentList:
    """A user's recent listens; older listens are fetched with `max_ts` as pages are viewed."""

    services: Services
    username: str
    playing: Listen | None = None
    history: list[Listen] = field(default_factory=list)
    total_listens: int | None = None
    exhausted: bool = False
    avatar_url: str | None = None
    cover: CoverArt | None = None
    fetches: int = 0

    @property
    def available(self) -> int:
        """Entries the pages may show: playing-now plus at most RECENT_MAX listens."""
        known = self.total_listens if self.total_listens is not None else len(self.history)
        if self.exhausted:
            known = len(self.history)
        return (1 if self.playing else 0) + min(max(known, len(self.history)), RECENT_MAX)

    @property
    def page_count(self) -> int:
        return views.page_count(self.available, RECENT_PAGE_SIZE)

    async def _fetch_more(self) -> None:
        max_ts = None
        if self.history and self.history[-1].listened_at:
            max_ts = int(self.history[-1].listened_at.timestamp())
        self.fetches += 1
        page = await self.services.lb.listens(self.username, count=RECENT_CHUNK, max_ts=max_ts)
        self.history.extend(page.listens)
        if len(page.listens) < RECENT_CHUNK:
            self.exhausted = True

    async def load(self, *, invoker_token: str | None = None) -> None:
        lb = self.services.lb
        try:
            playing, _, total = await asyncio.gather(
                lb.playing_now(self.username),
                self._fetch_more(),
                _quiet(lb.listen_count(self.username), None),
            )
        except NotFound:
            raise not_found(self.username) from None
        self.total_listens = total
        if playing is not None and self.history and _is_current_play(playing, self.history[0], datetime.now(UTC)):
            hint = self.history.pop(0).track
        else:
            hint = self.history[0].track if self.history else None
        if playing is None and not self.history:
            raise UserError(f"{embeds.sanitize(self.username)} has no listens yet.")
        newest = self.history[0] if self.history else None
        if newest and newest.user_name and newest.user_name.lower() == self.username.lower():
            self.username = newest.user_name
        if playing is not None:
            mapped = await _quiet(map_track(self.services, playing.track, token=invoker_token, hint=hint), None)
            self.playing = replace(playing, track=mapped.track) if mapped else playing
        # cover of the top entry; an unmapped playing-now track falls back to the newest submitted listen
        for listen in (self.playing, newest):
            if listen is not None and self.cover is None:
                self.cover = await _quiet(art.resolve_cover_of(self.services.http, listen.track), None)

    async def entries(self, index: int) -> list[Listen]:
        lo, hi = index * RECENT_PAGE_SIZE, (index + 1) * RECENT_PAGE_SIZE
        head = [self.playing] if self.playing else []
        need = min(hi - len(head), RECENT_MAX)
        while len(self.history) < need and not self.exhausted:
            await self._fetch_more()
        return (head + self.history[:RECENT_MAX])[lo:hi]

    async def render(self, index: int) -> discord.Embed:
        entries = await self.entries(index)
        return build_recent_embed(entries, index=index, page_count=self.page_count, username=self.username,
                                  total_listens=self.total_listens, avatar_url=self.avatar_url, cover=self.cover)


async def _quiet[T](coro: Any, default: T) -> T:
    try:
        return await coro
    except (HttpError, asyncio.TimeoutError) as exc:
        log.debug("optional request failed: %s", exc)
        return default


async def render_recent(services: Services, username: str, *, avatar_url: str | None = None,
                        invoker_token: str | None = None) -> RecentList:
    recent = RecentList(services, username, avatar_url=avatar_url)
    await recent.load(invoker_token=invoker_token)
    return recent


# --- cog ---------------------------------------------------------------------------------------

USER_HELP = "Discord user with a linked account"
USERNAME_HELP = "ListenBrainz username"
RANGE_HELP = f"Time range (default: {DEFAULT_RANGE.label})"


class Stats(commands.Cog):
    def __init__(self, bot: StylusBot) -> None:
        self.bot = bot

    async def _top(self, interaction: discord.Interaction, kind: Kind, range_: app_commands.Choice[str] | None,
                   user: discord.User | None, username: str | None) -> None:
        await interaction.response.defer(thinking=True)
        target = await accounts.resolve_target(self.bot.db, interaction.user, user, username)
        top = await render_top(self.bot.services, kind, target.username, parse_range(range_),
                               avatar_url=target.avatar_url)
        await views.Paginator(interaction.user.id, top.page_count, top.render).send(interaction)

    @app_commands.command(name="topartists", description="Top artists of a ListenBrainz user over a time range")
    @app_commands.describe(range=RANGE_HELP, user=USER_HELP, username=USERNAME_HELP)
    @app_commands.choices(range=RANGE_CHOICES)
    async def topartists(self, interaction: discord.Interaction, range: app_commands.Choice[str] | None = None,
                         user: discord.User | None = None, username: str | None = None) -> None:
        await self._top(interaction, "artists", range, user, username)

    @app_commands.command(name="topalbums", description="Top albums of a ListenBrainz user over a time range")
    @app_commands.describe(range=RANGE_HELP, user=USER_HELP, username=USERNAME_HELP)
    @app_commands.choices(range=RANGE_CHOICES)
    async def topalbums(self, interaction: discord.Interaction, range: app_commands.Choice[str] | None = None,
                        user: discord.User | None = None, username: str | None = None) -> None:
        await self._top(interaction, "albums", range, user, username)

    @app_commands.command(name="toptracks", description="Top tracks of a ListenBrainz user over a time range")
    @app_commands.describe(range=RANGE_HELP, user=USER_HELP, username=USERNAME_HELP)
    @app_commands.choices(range=RANGE_CHOICES)
    async def toptracks(self, interaction: discord.Interaction, range: app_commands.Choice[str] | None = None,
                        user: discord.User | None = None, username: str | None = None) -> None:
        await self._top(interaction, "tracks", range, user, username)

    @app_commands.command(name="recent", description="Recent listens of a ListenBrainz user")
    @app_commands.describe(user=USER_HELP, username=USERNAME_HELP)
    async def recent(self, interaction: discord.Interaction, user: discord.User | None = None,
                     username: str | None = None) -> None:
        await interaction.response.defer(thinking=True)
        target = await accounts.resolve_target(self.bot.db, interaction.user, user, username)
        recent = await render_recent(self.bot.services, target.username, avatar_url=target.avatar_url,
                                     invoker_token=target.invoker_token)
        # the page count grows or shrinks as older listens are fetched: the paginator re-reads it
        await views.Paginator(interaction.user.id, lambda: recent.page_count, recent.render).send(interaction)


async def setup(bot: StylusBot) -> None:
    await bot.add_cog(Stats(bot))


# --- dev render tool hook ------------------------------------------------------------------------


def register_renders(register: Any) -> None:
    def top_args(parser: ArgumentParser) -> None:
        parser.add_argument("--username", required=True, help="ListenBrainz username")
        parser.add_argument("--range", default=DEFAULT_RANGE.value, choices=[r.value for r in RANGE_ORDER])
        parser.add_argument("--page", type=int, default=1, help="1-based page to render")

    def recent_args(parser: ArgumentParser) -> None:
        parser.add_argument("--username", required=True, help="ListenBrainz username")
        parser.add_argument("--page", type=int, default=1, help="1-based page to render")

    def top_runner(kind: Kind) -> Any:
        async def run(services: Services, args: Namespace) -> tuple[discord.Embed, discord.ui.View | None]:
            top = await render_top(services, kind, args.username, StatsRange(args.range))
            index = min(max(0, args.page - 1), top.page_count - 1)
            view = views.Paginator(0, top.page_count, top.render, start=index)
            return await view.render(index), view if view.has_pages else None
        return run

    async def run_recent(services: Services, args: Namespace) -> tuple[discord.Embed, discord.ui.View | None]:
        recent = await render_recent(services, args.username, invoker_token=args.invoker_token)
        index = min(max(0, args.page - 1), recent.page_count - 1)
        view = views.Paginator(0, lambda: recent.page_count, recent.render, start=index)
        return await view.render(index), view if view.has_pages else None

    register("topartists", "Top artists (/topartists)", top_args, top_runner("artists"))
    register("topalbums", "Top albums (/topalbums)", top_args, top_runner("albums"))
    register("toptracks", "Top tracks (/toptracks)", top_args, top_runner("tracks"))
    register("recent", "Recent listens (/recent)", recent_args, run_recent)
