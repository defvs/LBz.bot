"""Discord side of the history sync (sync.py): the import progress message of /login, /resync and a linked
user's first command, and the hooks every command runs (record the server visit, start an import, or a
catch-up)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord

from lbzbot import embeds
from lbzbot.sync import Job, SyncManager

if TYPE_CHECKING:
    from lbzbot.bot import LBzBot

log = logging.getLogger(__name__)

EDIT_INTERVAL = 5.0  # seconds between progress edits
RESPONSE_LIFETIME = 15 * 60  # Discord lets the bot edit an interaction's messages for 15 minutes
LAST_EDIT_MARGIN = 60.0  # the "still running" edit goes out this long before that
SKIP_COMMANDS = frozenset({"login", "logout", "resync"})  # they handle the import themselves
IMPORT_KEY = "lbzbot_import"


def progress_text(job: Job, *, expired: bool = False) -> str:
    total = max(job.total or 0, job.done)
    counted = f"{job.done:,} / {total:,}" if job.total is not None else f"{job.done:,}"
    if job.running:
        if expired:
            return f"Listen import still running: {counted}"
        if job.total is None:
            return f"Listen import\n{embeds.plural(job.done, 'listen')}"
        return f"Listen import\n{embeds.progress_bar(job.done, total)} {counted}"
    if job.failed:
        return f"Listen import paused at {counted}. It continues with your next command."
    return f"{embeds.plural(job.done, 'listen')} imported"


def progress_embed(job: Job, *, header: str | None = None, expired: bool = False) -> discord.Embed:
    text = progress_text(job, expired=expired)
    done = not job.running and not job.failed
    colour = embeds.SUCCESS_COLOUR if done or header else embeds.COLOUR
    return embeds.base(description="\n\n".join(p for p in (header, text) if p), colour=colour)


def deadline(created_at: datetime, *, now: datetime | None = None) -> float:
    """Monotonic time of the last edit for an interaction created at `created_at`."""
    now = now or datetime.now(UTC)
    left = RESPONSE_LIFETIME - LAST_EDIT_MARGIN - (now - created_at).total_seconds()
    return time.monotonic() + max(0.0, left)


async def report(job: Job, edit: Callable[[discord.Embed], Awaitable[object]], *, until: float,
                 header: str | None = None, interval: float = EDIT_INTERVAL) -> None:
    """Edit the progress message every `interval` seconds until the import ends (final count) or the
    interaction's edit window is about to close (a last "still running" edit; the import goes on)."""
    last = None
    while True:
        left = until - time.monotonic()
        if job.running and left > 0:
            try:
                await asyncio.wait_for(job.finished.wait(), min(interval, left))
            except TimeoutError:
                pass
        expired = job.running and time.monotonic() >= until
        embed = progress_embed(job, header=header, expired=expired)
        if embed.description != last:
            try:
                await edit(embed)
            except discord.HTTPException as exc:
                log.debug("progress edit failed: %s", exc)
                return
            last = embed.description
        if not job.running or expired:
            return


async def send_progress(sync: SyncManager, job: Job, interaction: discord.Interaction, *,
                        header: str | None = None) -> None:
    """Send the progress as an ephemeral followup and keep it updated in the background."""
    msg = await interaction.followup.send(embed=progress_embed(job, header=header), ephemeral=True, wait=True)
    if job.running:
        sync.spawn(report(job, lambda e: msg.edit(embed=e), until=deadline(interaction.created_at), header=header))


# --- command hooks ---------------------------------------------------------------------------------


def _command_name(interaction: discord.Interaction) -> str | None:
    data = interaction.data or {}
    return data.get("name") if isinstance(data, dict) else None


async def on_command(bot: LBzBot, interaction: discord.Interaction) -> None:
    """Before a command: a linked invoker's visit to the server is recorded (guilds.GuildVisits, in the
    background), and their first import starts (its progress follows the reply) or their catch-up starts
    (commands showing counts wait for it briefly)."""
    if interaction.type is not discord.InteractionType.application_command:
        return
    link = await bot.db.get_user(interaction.user.id)
    if link is None:
        return
    if interaction.guild_id is not None:
        user = interaction.user
        bot.visits.seen(interaction.guild_id, user.id, getattr(user, "display_name", None) or user.name)
    if _command_name(interaction) in SKIP_COMMANDS:
        return
    job = await bot.sync.on_use(link.lb_username)
    if job is not None:
        interaction.extras[IMPORT_KEY] = job


async def after_command(bot: LBzBot, interaction: discord.Interaction) -> None:
    """After a command (answered or failed): the progress of an import it started."""
    job = interaction.extras.pop(IMPORT_KEY, None)
    if job is None:
        return
    try:
        await send_progress(bot.sync, job, interaction)
    except discord.HTTPException as exc:
        log.debug("could not send the import progress: %s", exc)
