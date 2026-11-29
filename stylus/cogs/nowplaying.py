"""/lb: what a user is playing now (or their last listen)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from stylus import accounts, art, embeds, links
from stylus.art import CoverArt
from stylus.errors import UserError
from stylus.http import HttpError, NotFound
from stylus.lb.models import Feedback, Listen, Track
from stylus.services import Services
from stylus.views import OwnerView

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from stylus.bot import StylusBot

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class NowPlaying:
    """Everything the /lb embed shows."""

    username: str
    current: Listen
    previous: Listen | None = None
    total_listens: int | None = None
    feedback: int = Feedback.NEUTRAL
    cover: CoverArt | None = None

    @property
    def playing(self) -> bool:
        return self.current.playing_now


# --- data --------------------------------------------------------------------------------------


async def _quiet[T](coro: Any, default: T) -> T:
    """Await an optional request; a failure only drops that detail from the embed."""
    try:
        return await coro
    except (HttpError, asyncio.TimeoutError) as exc:
        log.debug("optional request failed: %s", exc)
        return default


async def map_track(services: Services, track: Track, *, token: str | None = None) -> Track:
    """Fill missing MBIDs (playing-now and unmapped listens) so links and cover art work."""
    if not track.recording_mbid:
        found = await _quiet(services.lb.lookup_metadata(track.artist_name, track.title, track.release_name,
                                                         token=token), None)
        if found is not None:
            artist_mbids = track.artist_mbids or found.artist_mbids
            track = track.merged(recording_mbid=found.recording_mbid, release_mbid=found.release_mbid,
                                 release_group_mbid=found.release_group_mbid, caa_id=found.caa_id,
                                 caa_release_mbid=found.caa_release_mbid)
            if artist_mbids and not track.artist_mbids:
                track = replace(track, artist_mbids=tuple(artist_mbids))
    if track.recording_mbid and not (track.release_group_mbid and track.caa_id):
        meta = (await _quiet(services.lb.recording_metadata([track.recording_mbid]), {})).get(track.recording_mbid)
        if meta is not None:
            same_release = (not track.release_mbid or track.release_mbid == meta.release_mbid
                            or (track.release_group_mbid is not None
                                and track.release_group_mbid == meta.release_group_mbid))
            if same_release:
                track = track.merged(release_mbid=meta.release_mbid, release_group_mbid=meta.release_group_mbid,
                                     caa_id=meta.caa_id, caa_release_mbid=meta.caa_release_mbid,
                                     release_name=meta.release_name)
            if not track.artist_mbids and meta.artist.mbids:
                track = replace(track, artist_mbids=meta.artist.mbids, artists=meta.artist.artists)
    return track


async def fetch_now_playing(services: Services, username: str, *, token: str | None = None) -> NowPlaying:
    """Gather the data for /lb. `token` (any user's) lets LB's own mapper match playing-now tracks."""
    lb = services.lb
    try:
        playing, recent, total = await asyncio.gather(
            lb.playing_now(username),
            lb.listens(username, count=2),
            _quiet(lb.listen_count(username), None),
        )
    except NotFound:
        raise UserError(f"ListenBrainz user {embeds.sanitize(username)} was not found.") from None

    history = list(recent.listens)
    if playing is not None:
        current, previous = playing, (history[0] if history else None)
    elif history:
        current, previous = history[0], (history[1] if len(history) > 1 else None)
    else:
        raise UserError(f"{embeds.sanitize(username)} has no listens yet.")
    if current.user_name and current.user_name.lower() == username.lower():
        username = current.user_name  # LB's spelling of the name

    cur_track, prev_track = await asyncio.gather(
        map_track(services, current.track, token=token),
        map_track(services, previous.track, token=token) if previous else asyncio.sleep(0, None),
    )
    feedback_ids = {"mbids": [cur_track.recording_mbid] if cur_track.recording_mbid else [],
                    "msids": [cur_track.recording_msid] if cur_track.recording_msid else []}
    scores, cover = await asyncio.gather(
        _quiet(lb.feedback_for_recordings(username, **feedback_ids), {}),
        _quiet(art.resolve_cover_of(services.http, cur_track), None),
    )
    score = scores.get(cur_track.recording_mbid or "") or scores.get(cur_track.recording_msid or "") or 0
    return NowPlaying(
        username=username,
        current=replace(current, track=cur_track),
        previous=replace(previous, track=prev_track) if previous and prev_track else None,
        total_listens=total,
        feedback=score,
        cover=cover,
    )


# --- embed -------------------------------------------------------------------------------------


def track_link(track: Track) -> str:
    return embeds.link(embeds.artist_title(track.artist_name, track.title),
                       links.track_url(track.artist_name, track.title, track.recording_mbid))


def album_link(track: Track) -> str | None:
    if not track.release_name:
        return None
    return embeds.link(embeds.artist_title(track.artist_name, track.release_name),
                       links.album_url(track.artist_name, track.release_name, track.release_group_mbid,
                                       track.release_mbid))


FEEDBACK_LABEL = {Feedback.LOVE: "Loved", Feedback.HATE: "Hated"}


def build_now_playing_embed(data: NowPlaying, *, avatar_url: str | None = None) -> discord.Embed:
    track = data.current.track
    embed = embeds.base(
        embeds.artist_title(track.artist_name, track.title),
        url=links.track_url(track.artist_name, track.title, track.recording_mbid),
    )
    lines: list[str] = []
    album = album_link(track)
    if album:
        lines.append(album)
    if data.previous is not None:
        if lines:
            lines.append("")
        lines.append(f"Previous: {track_link(data.previous.track)}")
    embed.description = "\n".join(lines) or None
    embeds.set_lb_author(embed, data.username, icon_url=avatar_url)
    embeds.apply_cover(embed, data.cover)
    embeds.set_footer(
        embed,
        "Now playing" if data.playing else "Last listen",
        embeds.plural(data.total_listens, "listen") if data.total_listens is not None else None,
        FEEDBACK_LABEL.get(data.feedback),
    )
    if not data.playing and data.current.listened_at:
        embed.timestamp = data.current.listened_at
    return embeds.fit(embed)


class FeedbackView(OwnerView):
    """Love / Hate buttons for the account owner. Clicking the active one clears it."""

    def __init__(self, services: Services, data: NowPlaying, owner_id: int, token: str, *,
                 avatar_url: str | None = None, timeout: float = 600.0) -> None:
        super().__init__(owner_id, timeout=timeout)
        self.services = services
        self.data = data
        self._token = token
        self.avatar_url = avatar_url
        self._sync()

    def _sync(self) -> None:
        self.love.style = discord.ButtonStyle.success if self.data.feedback == Feedback.LOVE else discord.ButtonStyle.secondary
        self.hate.style = discord.ButtonStyle.danger if self.data.feedback == Feedback.HATE else discord.ButtonStyle.secondary

    async def _set(self, interaction: discord.Interaction, score: int) -> None:
        new = Feedback.NEUTRAL if self.data.feedback == score else score
        track = self.data.current.track
        await interaction.response.defer()
        await self.services.lb.submit_feedback(self._token, new, recording_mbid=track.recording_mbid,
                                               recording_msid=None if track.recording_mbid else track.recording_msid)
        self.data = replace(self.data, feedback=new)
        self._sync()
        await interaction.edit_original_response(
            embed=build_now_playing_embed(self.data, avatar_url=self.avatar_url), view=self)

    @discord.ui.button(label="Love", style=discord.ButtonStyle.secondary)
    async def love(self, interaction: discord.Interaction, button: discord.ui.Button[FeedbackView]) -> None:
        await self._set(interaction, Feedback.LOVE)

    @discord.ui.button(label="Hate", style=discord.ButtonStyle.secondary)
    async def hate(self, interaction: discord.Interaction, button: discord.ui.Button[FeedbackView]) -> None:
        await self._set(interaction, Feedback.HATE)


async def render_lb(services: Services, username: str, *, avatar_url: str | None = None,
                    lookup_token: str | None = None, owner_id: int | None = None,
                    owner_token: str | None = None) -> tuple[discord.Embed, discord.ui.View | None]:
    """Build the /lb reply. Love/Hate buttons are added when the owner's Discord id and token are given."""
    data = await fetch_now_playing(services, username, token=lookup_token or owner_token)
    embed = build_now_playing_embed(data, avatar_url=avatar_url)
    track = data.current.track
    view = None
    if owner_id is not None and owner_token and (track.recording_mbid or track.recording_msid):
        view = FeedbackView(services, data, owner_id, owner_token, avatar_url=avatar_url)
    return embed, view


# --- cog ---------------------------------------------------------------------------------------


class NowPlayingCog(commands.Cog):
    def __init__(self, bot: StylusBot) -> None:
        self.bot = bot

    @app_commands.command(name="lb", description="Show what a ListenBrainz user is playing now")
    @app_commands.describe(user="Discord user with a linked account", username="ListenBrainz username")
    async def lb(self, interaction: discord.Interaction, user: discord.User | None = None,
                 username: str | None = None) -> None:
        await interaction.response.defer(thinking=True)
        target = await accounts.resolve_target(self.bot.db, interaction.user, user, username)
        owner_id = target.link.discord_id if target.link and target.link.has_token else None
        embed, view = await render_lb(
            self.bot.services, target.username, avatar_url=target.avatar_url, lookup_token=target.any_token,
            owner_id=owner_id, owner_token=target.token,
        )
        if view is not None:
            await interaction.followup.send(embed=embed, view=view)
            view.interaction = interaction
        else:
            await interaction.followup.send(embed=embed)


async def setup(bot: StylusBot) -> None:
    await bot.add_cog(NowPlayingCog(bot))


# --- dev render tool hook ------------------------------------------------------------------------


def register_renders(register: Any) -> None:
    def add_args(parser: ArgumentParser) -> None:
        parser.add_argument("--username", required=True, help="ListenBrainz username")
        parser.add_argument("--buttons", action="store_true", help="include the Love/Hate buttons (owner id 0)")

    async def run(services: Services, args: Namespace) -> tuple[discord.Embed, discord.ui.View | None]:
        token = services.lb.token
        return await render_lb(services, args.username, lookup_token=token,
                               owner_id=0 if args.buttons else None, owner_token="dummy" if args.buttons else None)

    register("lb", "Now playing / last listen (/lb)", add_args, run)
