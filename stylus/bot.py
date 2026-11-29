"""The Discord bot: shared services + db, loads every cog in stylus/cogs, syncs commands."""

from __future__ import annotations

import hashlib
import json
import logging
import pkgutil

import discord
from discord import app_commands
from discord.ext import commands

import stylus.cogs
from stylus import embeds
from stylus.config import Config
from stylus.db import Database
from stylus.errors import UserError
from stylus.http import HttpError
from stylus.services import Services

log = logging.getLogger(__name__)


class StylusTree(app_commands.CommandTree):
    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        err: BaseException = getattr(error, "original", error)
        if isinstance(err, discord.NotFound) and err.code == 10062:
            log.warning("interaction expired before the first response (%s)", _command_name(interaction))
            return
        if isinstance(err, UserError):
            embed = embeds.error_for(err)
        elif isinstance(err, HttpError):
            log.warning("upstream error in %s: %s %s", _command_name(interaction), err.status, err.url)
            embed = embeds.error_for(err)
        elif isinstance(err, app_commands.CommandSignatureMismatch | app_commands.CommandNotFound):
            embed = embeds.error("This command is out of date. Try again in a few minutes.")
        elif isinstance(err, app_commands.CheckFailure):
            embed = embeds.error(str(err) or "You cannot use this command here.")
        else:
            log.exception("command %s failed", _command_name(interaction), exc_info=err)
            embed = embeds.error_for(err)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            log.debug("could not send the error embed", exc_info=True)


def _command_name(interaction: discord.Interaction) -> str:
    return interaction.command.qualified_name if interaction.command else "?"


def cog_modules() -> list[str]:
    return sorted(f"stylus.cogs.{m.name}" for m in pkgutil.iter_modules(stylus.cogs.__path__) if not m.name.startswith("_"))


class StylusBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents(guilds=True),
            help_command=None,
            tree_cls=StylusTree,
            allowed_mentions=discord.AllowedMentions.none(),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        self.config = config
        self.services = Services.create(contact=config.contact, lb_token=config.lb_token,
                                        force_ipv4=config.force_ipv4)
        self.db = Database(config.db_path, config.secret_key)

    @property
    def lb(self):  # noqa: ANN201 - convenience accessors for cogs
        return self.services.lb

    @property
    def mb(self):  # noqa: ANN201
        return self.services.mb

    @property
    def http_client(self):  # noqa: ANN201 - `http` is taken by discord.py
        return self.services.http

    async def setup_hook(self) -> None:
        await self.db.connect()
        for module in cog_modules():
            await self.load_extension(module)
            log.info("loaded %s", module)
        await self.sync_commands()

    async def sync_commands(self, *, force: bool = False) -> None:
        """Sync only when the command definitions changed (Discord limits command creates per day)."""
        payload = [c.to_dict(self.tree) for c in self.tree.get_commands()]
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        guild_id = self.config.dev_guild_id
        key = f"commands_hash:{guild_id or 'global'}"
        if not force and await self.db.get_meta(key) == digest:
            log.info("commands unchanged, not syncing")
            return
        synced = await self.tree.sync()
        log.info("synced %d global commands", len(synced))
        if guild_id:
            guild = discord.Object(id=guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("synced %d commands to dev guild %s", len(synced), guild_id)
        await self.db.set_meta(key, digest)

    async def on_ready(self) -> None:
        log.info("ready as %s (%s)", self.user, self.user.id if self.user else "?")

    async def close(self) -> None:
        await super().close()
        await self.services.close()
        await self.db.close()


def run(config: Config) -> None:
    bot = StylusBot(config)
    bot.run(config.discord_token, log_handler=None)
