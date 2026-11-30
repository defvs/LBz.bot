"""/login, /logout and /resync."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from lbzbot import embeds, links, progress
from lbzbot.errors import UserError
from lbzbot.http import HttpError

if TYPE_CHECKING:
    from lbzbot.bot import LBzBot

log = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

INVALID_TOKEN = "The token is not valid. Copy the full user token from your ListenBrainz settings."


class TokenModal(discord.ui.Modal, title="Connect ListenBrainz"):
    info = discord.ui.TextDisplay(f"Your user token is on [listenbrainz.org/settings]({links.LB_SETTINGS}).")
    token = discord.ui.Label(
        text="User token",
        component=discord.ui.TextInput(min_length=36, max_length=40, required=True,
                                       placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"),
    )

    def __init__(self, bot: LBzBot) -> None:
        super().__init__(timeout=600)
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        assert isinstance(self.token.component, discord.ui.TextInput)
        value = self.token.component.value.strip()
        if not TOKEN_RE.match(value):
            await interaction.followup.send(embed=embeds.error(INVALID_TOKEN), ephemeral=True)
            return
        try:
            username = await self.bot.lb.validate_token(value)
        except HttpError as exc:
            log.warning("token validation failed upstream: %s", exc.status)
            await interaction.followup.send(embed=embeds.error_for(exc), ephemeral=True)
            return
        if not username:
            await interaction.followup.send(embed=embeds.error(INVALID_TOKEN), ephemeral=True)
            return
        previous = await self.bot.db.get_user(interaction.user.id)
        await self.bot.db.set_user(interaction.user.id, username, value)
        log.info("discord user %s linked LB user %s", interaction.user.id, username)
        if previous is not None and previous.lb_username.casefold() != username.casefold():
            await self.bot.visits.forget(interaction.user.id)
            await forget_unlinked(self.bot, previous.lb_username)
        header = f"Connected as {embeds.link(username, links.lb_user(username))}."
        job = await self.bot.sync.ensure_import(username)
        if job is None:
            await interaction.followup.send(embed=embeds.success(header), ephemeral=True)
        else:
            await progress.send_progress(self.bot.sync, job, interaction, header=header)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        # never pass the exception text through: it could contain the submitted token
        log.error("login modal failed: %s", type(error).__name__)
        embed = embeds.error("Something went wrong.")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            pass


async def forget_unlinked(bot: LBzBot, lb_username: str) -> bool:
    """Delete the synced counts of an LB account no Discord user links any more."""
    if await bot.db.is_linked(lb_username):
        return False
    return await bot.sync.forget(lb_username)


class Account(commands.Cog):
    def __init__(self, bot: LBzBot) -> None:
        self.bot = bot

    @app_commands.command(name="login", description="Connect your ListenBrainz account with your user token")
    async def login(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TokenModal(self.bot))

    @app_commands.command(name="logout", description="Disconnect your ListenBrainz account and delete the stored token")
    async def logout(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        removed = await self.bot.db.delete_user(interaction.user.id)
        await self.bot.visits.forget(interaction.user.id)
        if removed is None:
            embed = embeds.error("No ListenBrainz account is linked.")
        else:
            counts = await forget_unlinked(self.bot, removed.lb_username)
            deleted = "The stored token and listen counts were deleted." if counts else "The stored token was deleted."
            embed = embeds.success(f"Disconnected {embeds.sanitize(removed.lb_username)}. {deleted}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="resync", description="Count your listens again from your full ListenBrainz history")
    async def resync(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        link = await self.bot.db.get_user(interaction.user.id)
        if link is None:
            raise UserError("No ListenBrainz account is linked. Use /login.")
        job = await self.bot.sync.resync(link.lb_username)
        await progress.send_progress(self.bot.sync, job, interaction)


async def setup(bot: LBzBot) -> None:
    await bot.add_cog(Account(bot))
