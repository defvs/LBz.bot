"""The Discord bot: shared services + db, loads every cog in lbzbot/cogs, syncs commands."""

from __future__ import annotations

import asyncio
import logging
import pkgutil
import signal
from collections.abc import Iterable
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

import lbzbot.cogs
from lbzbot import embeds, guilds, progress, replies
from lbzbot.config import Config
from lbzbot.db import Database
from lbzbot.errors import UserError
from lbzbot.http import HttpError
from lbzbot.services import Services
from lbzbot.sync import SyncManager

log = logging.getLogger(__name__)


class LBzTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        """Every command first records the invoker's server visit and starts their history sync
        (progress.on_command); never blocks it."""
        client = self.client
        if isinstance(client, LBzBot):
            try:
                await progress.on_command(client, interaction)
            except Exception:  # noqa: BLE001 - a sync problem must not stop the command
                log.warning("sync hook failed", exc_info=True)
        return True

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
            await replies.send_error(interaction, embed)
        except discord.HTTPException:
            log.debug("could not send the error embed", exc_info=True)
        if isinstance(self.client, LBzBot):
            await progress.after_command(self.client, interaction)


def _command_name(interaction: discord.Interaction) -> str:
    return interaction.command.qualified_name if interaction.command else "?"


DEV_GUILD_KEY = "dev_guild_id"  # the guild the commands were last copied to


def _option_signature(o: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": o.get("name"), "type": o.get("type"), "description": o.get("description") or "",
        "required": bool(o.get("required")), "autocomplete": bool(o.get("autocomplete")),
        "choices": [(c.get("name"), c.get("value")) for c in o.get("choices") or []],
        "channel_types": sorted(o.get("channel_types") or []),
        **{k: o.get(k) for k in ("min_value", "max_value", "min_length", "max_length")},
        "name_localizations": o.get("name_localizations") or {},
        "description_localizations": o.get("description_localizations") or {},
        "options": [_option_signature(x) for x in o.get("options") or []],
    }


def command_signature(d: dict[str, Any]) -> dict[str, Any]:
    """The parts of a command payload Discord stores, with its defaults filled in, comparable between
    our tree's payload and a command fetched from Discord."""
    perms = d.get("default_member_permissions")
    return {
        **_option_signature(d),
        "type": d.get("type") or 1,
        "nsfw": bool(d.get("nsfw")),
        "default_member_permissions": str(perms) if perms is not None else None,
        "contexts": sorted(d.get("contexts") or []),
        "integration_types": sorted(d.get("integration_types") or []),
    }


def same_commands(local: Iterable[Any], remote: Iterable[dict[str, Any]], tree: app_commands.CommandTree) -> bool:
    """Our tree's commands against the raw payloads Discord has registered."""
    want = sorted((command_signature(c.to_dict(tree)) for c in local), key=lambda x: (x["type"], x["name"]))
    have = sorted((command_signature(c) for c in remote), key=lambda x: (x["type"], x["name"]))
    return want == have


def cog_modules() -> list[str]:
    return sorted(f"lbzbot.cogs.{m.name}" for m in pkgutil.iter_modules(lbzbot.cogs.__path__) if not m.name.startswith("_"))


class LBzBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents(guilds=True),
            help_command=None,
            tree_cls=LBzTree,
            allowed_mentions=discord.AllowedMentions.none(),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        self.config = config
        self.services = Services.create(contact=config.contact, force_ipv4=config.force_ipv4)
        self.db = Database(config.db_path, config.secret_key)
        self.sync = SyncManager(self.db, self.services.lb)
        self.visits = guilds.GuildVisits(self.db)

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
        await self.sync.resume()
        for module in cog_modules():
            await self.load_extension(module)
            log.info("loaded %s", module)
        await self.sync_commands()

    async def registered_commands(self, guild: discord.abc.Snowflake | None = None) -> list[dict[str, Any]]:
        """The commands Discord has for us, as raw payloads (what `tree.fetch_commands` parses: its parsed
        `contexts` lose the private-channel value, so the raw form is compared)."""
        assert self.application_id is not None
        if guild is None:
            return list(await self.http.get_global_commands(self.application_id))
        return list(await self.http.get_guild_commands(self.application_id, guild.id))

    async def sync_commands(self, *, force: bool = False) -> None:
        """Sync only when Discord's registered commands differ from ours (Discord limits command creates per
        day). Compares against what Discord has, not a local note, so a failed or foreign sync is repaired."""
        if force or not same_commands(self.tree.get_commands(), await self.registered_commands(), self.tree):
            synced = await self.tree.sync()
            log.info("synced %d global commands", len(synced))
        else:
            log.info("global commands unchanged, not syncing")
        guild_id = self.config.dev_guild_id
        previous = await self.db.get_meta(DEV_GUILD_KEY)
        if previous and previous != str(guild_id or ""):
            # the dev guild was unset or changed: remove the copies left in the old one
            old = discord.Object(id=int(previous))
            self.tree.clear_commands(guild=old)
            try:
                await self.tree.sync(guild=old)
                log.info("cleared commands from former dev guild %s", previous)
            except discord.HTTPException as exc:
                log.warning("could not clear commands from former dev guild %s: %s", previous, exc)
            await self.db.set_meta(DEV_GUILD_KEY, "")
        if guild_id:
            guild = discord.Object(id=guild_id)
            self.tree.copy_global_to(guild=guild)
            remote = await self.registered_commands(guild)
            if force or not same_commands(self.tree.get_commands(guild=guild), remote, self.tree):
                synced = await self.tree.sync(guild=guild)
                log.info("synced %d commands to dev guild %s", len(synced), guild_id)
            await self.db.set_meta(DEV_GUILD_KEY, str(guild_id))

    async def on_ready(self) -> None:
        log.info("ready as %s (%s)", self.user, self.user.id if self.user else "?")

    async def on_app_command_completion(self, interaction: discord.Interaction, command: Any) -> None:
        await progress.after_command(self, interaction)

    async def close(self) -> None:
        await super().close()
        await self.sync.close()
        await self.visits.close()
        await self.services.close()
        await self.db.close()


def run(config: Config) -> None:
    asyncio.run(serve(config))


async def serve(config: Config) -> None:
    """Run until the gateway closes; SIGTERM / SIGINT close the bot cleanly (sessions, database)."""
    bot = LBzBot(config)
    install_stop_signals(bot)
    async with bot:
        await bot.start(config.discord_token)


def install_stop_signals(bot: commands.Bot, signals: tuple[int, ...] = (signal.SIGTERM, signal.SIGINT)) -> None:
    loop = asyncio.get_running_loop()
    closing: list[asyncio.Task[None]] = []  # keep a reference so the task is not collected

    def stop(signum: int) -> None:
        if closing:
            return
        log.info("received %s, shutting down", signal.Signals(signum).name)
        closing.append(loop.create_task(bot.close()))

    for sig in signals:
        try:
            loop.add_signal_handler(sig, stop, sig)
        except (NotImplementedError, RuntimeError):  # not on this platform / not the main thread
            log.debug("cannot handle signal %s", sig)
