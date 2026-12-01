"""/lb: what a user is playing now (or their last listen)."""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from lbzbot import accounts, art, embeds, replies
from lbzbot.accounts import TokenSource
from lbzbot.art import CoverArt
from lbzbot.errors import UserError
from lbzbot.http import HttpError, NotFound
from lbzbot.lb.models import Feedback, Listen, RecordingMetadata, Track
from lbzbot.services import Services
from lbzbot.views import OwnerView

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from lbzbot.bot import LBzBot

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
    genres: tuple[str, ...] = ()
    needs_token: bool = False  # the current track could only be mapped with the invoker's LB token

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


def same_track(a: Track, b: Track) -> bool:
    return (a.artist_name.casefold(), a.title.casefold()) == (b.artist_name.casefold(), b.title.casefold())


@dataclass(frozen=True, slots=True)
class Mapped:
    track: Track
    needs_token: bool = False


async def map_track(services: Services, track: Track, *, token: str | None = None,
                    hint: Track | None = None) -> Mapped:
    """Fill missing MBIDs (playing-now and unmapped listens) so links and cover art work.

    Order: MBIDs already on the listen; a mapped `hint` listen of the same track; LB's metadata lookup
    (needs the invoker's token; without one `needs_token` is set); then /metadata/recording for the
    release group and cover ids.
    """
    needs_token = False
    if not track.recording_mbid and hint is not None and hint.recording_mbid and same_track(track, hint):
        track = track.merged(recording_mbid=hint.recording_mbid, release_mbid=hint.release_mbid,
                             release_group_mbid=hint.release_group_mbid, caa_id=hint.caa_id,
                             caa_release_mbid=hint.caa_release_mbid, release_name=hint.release_name)
        if not track.artist_mbids and hint.artist_mbids:
            track = replace(track, artist_mbids=hint.artist_mbids, artists=hint.artists)
    if not track.recording_mbid:
        if token:
            found = await _quiet(services.lb.lookup_metadata(track.artist_name, track.title, track.release_name,
                                                             token=token), None)
            if found is not None:
                track = track.merged(recording_mbid=found.recording_mbid, release_mbid=found.release_mbid,
                                     release_group_mbid=found.release_group_mbid, caa_id=found.caa_id,
                                     caa_release_mbid=found.caa_release_mbid)
                if found.artist_mbids and not track.artist_mbids:
                    track = replace(track, artist_mbids=tuple(found.artist_mbids))
        else:
            needs_token = True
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
    return Mapped(track, needs_token)


GENRES_N = 3


def _genre_names(items: Any) -> list[str]:
    """MusicBrainz genres (tags with a genre MBID; free tags such as "seen live" are left out), most votes first."""
    votes: dict[str, int] = {}
    for t in items or []:
        if isinstance(t, dict) and t.get("tag") and t.get("genre_mbid"):
            votes[t["tag"]] = max(votes.get(t["tag"], 0), int(t.get("count") or 0))
    return sorted(votes, key=lambda n: -votes[n])


def track_genres(meta: RecordingMetadata | None, limit: int = GENRES_N) -> tuple[str, ...]:
    """The recording's genres, then its album's; the artist's when neither has any."""
    if meta is None:
        return ()
    tag = meta.raw.get("tag") or {}
    names = dict.fromkeys(_genre_names(tag.get("recording")) + _genre_names(tag.get("release_group")))
    return tuple(names or _genre_names(tag.get("artist")))[:limit]


def _is_current_play(playing: Listen, listen: Listen, now: datetime) -> bool:
    """True when `listen` is the submitted listen of the track still playing (scrobblers submit mid-track)."""
    if not same_track(playing.track, listen.track) or listen.listened_at is None:
        return False
    window = (playing.track.duration_ms or 600_000) / 1000 + 60
    return (now - listen.listened_at).total_seconds() <= window


async def fetch_now_playing(services: Services, username: str, *, token: str | None = None) -> NowPlaying:
    """Gather the data for /lb. `token` is the invoker's own LB token (lets LB map playing-now tracks)."""
    lb = services.lb
    try:
        playing, recent, total = await asyncio.gather(
            lb.playing_now(username),
            lb.listens(username, count=3),
            _quiet(lb.listen_count(username), None),
        )
    except NotFound:
        raise UserError(f"ListenBrainz user {embeds.sanitize(username)} was not found.") from None

    history = list(recent.listens)
    hint: Track | None = None
    if playing is not None:
        if history and _is_current_play(playing, history[0], datetime.now(UTC)):
            hint = history.pop(0).track
        current, previous = playing, (history[0] if history else None)
    elif history:
        current, previous = history[0], (history[1] if len(history) > 1 else None)
    else:
        raise UserError(f"{embeds.sanitize(username)} has no listens yet.")
    if current.user_name and current.user_name.lower() == username.lower():
        username = current.user_name  # LB's spelling of the name
    if hint is None and previous is not None and same_track(current.track, previous.track):
        hint = previous.track

    cur, prev = await asyncio.gather(
        map_track(services, current.track, token=token, hint=hint),
        map_track(services, previous.track, token=token) if previous else asyncio.sleep(0, None),
    )
    cur_track = cur.track
    feedback_ids = {"mbids": [cur_track.recording_mbid] if cur_track.recording_mbid else [],
                    "msids": [cur_track.recording_msid] if cur_track.recording_msid else []}
    rec_mbid = cur_track.recording_mbid
    scores, cover, metas = await asyncio.gather(
        _quiet(lb.feedback_for_recordings(username, **feedback_ids), {}),
        _quiet(art.resolve_cover_of(services.http, cur_track), None),
        _quiet(lb.recording_metadata([rec_mbid]), {}) if rec_mbid else asyncio.sleep(0, {}),
    )
    score = scores.get(cur_track.recording_mbid or "") or scores.get(cur_track.recording_msid or "") or 0
    return NowPlaying(
        username=username,
        current=replace(current, track=cur_track),
        previous=replace(previous, track=prev.track) if previous and prev else None,
        total_listens=total,
        feedback=score,
        cover=cover,
        genres=track_genres(metas.get(rec_mbid or "")),
        needs_token=cur.needs_token,
    )


# --- embed -------------------------------------------------------------------------------------


def track_link(track: Track) -> str:
    return embeds.linked_track(track)


FEEDBACK_LABEL = {Feedback.LOVE: "Loved", Feedback.HATE: "Hated"}


def build_now_playing_embed(data: NowPlaying, *, avatar_url: str | None = None) -> discord.Embed:
    track = data.current.track
    embed = embeds.base()
    title = embeds.linked_track_title(track)
    lines = [f"### {title}"] if title else []
    byline = embeds.SEP.join(part for part in (
        f"**{embeds.sanitize(track.artist_name.strip())}**" if track.artist_name.strip() else "",
        f"*{embeds.sanitize(track.release_name.strip())}*" if (track.release_name or "").strip() else "",
    ) if part)
    if byline:
        lines.append(byline)
    if data.genres:
        lines.append(embeds.sanitize(embeds.SEP.join(data.genres)))
    if data.previous is not None:
        lines += ["", f"-# Previous: {track_link(data.previous.track)}"]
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


RELINK = "Your ListenBrainz account was disconnected or changed since this message. Run /lb again."


class FeedbackView(OwnerView):
    """Love / Hate buttons for the account owner. Clicking the active one clears it."""

    def __init__(self, services: Services, data: NowPlaying, owner_id: int, token: TokenSource, *,
                 avatar_url: str | None = None, timeout: float = 600.0) -> None:
        super().__init__(owner_id, timeout=timeout)
        self.services = services
        self.data = data
        self._token = token  # read at each click: the owner may have logged out or re-linked since
        self.avatar_url = avatar_url
        self._sync()

    def _sync(self) -> None:
        self.love.style = discord.ButtonStyle.success if self.data.feedback == Feedback.LOVE else discord.ButtonStyle.secondary
        self.hate.style = discord.ButtonStyle.danger if self.data.feedback == Feedback.HATE else discord.ButtonStyle.secondary

    async def _set(self, interaction: discord.Interaction, score: int) -> None:
        new = Feedback.NEUTRAL if self.data.feedback == score else score
        track = self.data.current.track
        await interaction.response.defer()
        token = await self._token()
        if token is None:
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
            self.stop()
            await interaction.edit_original_response(view=self)
            await interaction.followup.send(embed=embeds.error(RELINK), ephemeral=True)
            return
        await self.services.lb.submit_feedback(token, new, recording_mbid=track.recording_mbid,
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
                    invoker_token: str | None = None, owner_id: int | None = None,
                    owner_token: TokenSource | None = None
                    ) -> tuple[discord.Embed, discord.ui.View | None, NowPlaying]:
    """Build the /lb reply. Love/Hate buttons are added when the account owner's Discord id and a source of
    their token are given."""
    data = await fetch_now_playing(services, username, token=invoker_token)
    embed = build_now_playing_embed(data, avatar_url=avatar_url)
    track = data.current.track
    view = None
    if owner_id is not None and owner_token and (track.recording_mbid or track.recording_msid):
        view = FeedbackView(services, data, owner_id, owner_token, avatar_url=avatar_url)
    return embed, view, data


MAPPING_NEEDS_LOGIN = "Connect your ListenBrainz account with /login to link this track and show its cover art."


# --- cog ---------------------------------------------------------------------------------------


class NowPlayingCog(commands.Cog):
    def __init__(self, bot: LBzBot) -> None:
        self.bot = bot

    @app_commands.command(name="lb", description="Show what a ListenBrainz user is playing now")
    @app_commands.describe(user="Discord user with a linked account", username="ListenBrainz username")
    async def lb(self, interaction: discord.Interaction, user: discord.User | None = None,
                 username: str | None = None) -> None:
        await interaction.response.defer(thinking=True)
        target = await accounts.resolve_target(self.bot.db, interaction.user, user, username)
        owner_id = target.link.discord_id if target.link and target.link.has_token else None
        embed, view, data = await render_lb(
            self.bot.services, target.username, avatar_url=target.avatar_url, invoker_token=target.invoker_token,
            owner_id=owner_id, owner_token=accounts.token_source(self.bot.db, target.link),
        )
        await replies.send(interaction, embed=embed, view=view)
        if isinstance(view, OwnerView):
            view.interaction = interaction
        if data.needs_token:
            await interaction.followup.send(embed=embeds.error(MAPPING_NEEDS_LOGIN), ephemeral=True)


async def setup(bot: LBzBot) -> None:
    await bot.add_cog(NowPlayingCog(bot))


# --- dev render tool hook ------------------------------------------------------------------------


async def _dummy_token() -> str:
    return "dummy"


def register_renders(register: Any) -> None:
    def add_args(parser: ArgumentParser) -> None:
        parser.add_argument("--username", required=True, help="ListenBrainz username")
        parser.add_argument("--buttons", action="store_true", help="include the Love/Hate buttons (owner id 0)")

    async def run(services: Services, args: Namespace) -> tuple[discord.Embed, discord.ui.View | None]:
        embed, view, data = await render_lb(services, args.username, invoker_token=args.invoker_token,
                                            owner_id=0 if args.buttons else None,
                                            owner_token=_dummy_token if args.buttons else None)
        if data.needs_token:
            print(f"# ephemeral followup: {MAPPING_NEEDS_LOGIN}", file=sys.stderr)
        return embed, view

    register("lb", "Now playing / last listen (/lb)", add_args, run)
