"""/help: every slash command, read from the command tree."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from lbzbot import embeds, links, replies

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from lbzbot.bot import LBzBot
    from lbzbot.services import Services

log = logging.getLogger(__name__)

# Commands listed first, in this order; anything else follows alphabetically.
ORDER = ("lb", "recent", "topartists", "topalbums", "toptracks", "artist", "album", "track", "glartist", "glalbum",
         "login", "logout", "resync", "help")


@dataclass(frozen=True, slots=True)
class CommandInfo:
    name: str  # qualified name, `lb` or `group sub`
    description: str
    command_id: int | None = None  # Discord id of the top-level command (makes the name clickable)

    @property
    def mention(self) -> str:
        return f"</{self.name}:{self.command_id}>" if self.command_id else f"**/{self.name}**"


def walk(cmds: Iterable[app_commands.Command[Any, ..., Any] | app_commands.Group],
         ids: dict[str, int] | None = None) -> list[CommandInfo]:
    """Slash commands (groups expanded into their subcommands), in ORDER then alphabetically."""
    ids = ids or {}
    out: list[CommandInfo] = []

    def visit(cmd: app_commands.Command[Any, ..., Any] | app_commands.Group, root: str) -> None:
        if isinstance(cmd, app_commands.Group):
            for sub in cmd.commands:
                visit(sub, root)
        else:
            out.append(CommandInfo(cmd.qualified_name, cmd.description, ids.get(root)))

    for cmd in cmds:
        if isinstance(cmd, app_commands.Command | app_commands.Group):
            visit(cmd, cmd.name)

    def key(info: CommandInfo) -> tuple[int, str]:
        root = info.name.split()[0]
        return (ORDER.index(root) if root in ORDER else len(ORDER), info.name)

    return sorted(out, key=key)


def build_help_embed(commands_: Sequence[CommandInfo]) -> discord.Embed:
    lines = [f"{c.mention} - {embeds.sanitize(c.description)}" for c in commands_]
    lines += [
        "",
        f"Connect your ListenBrainz account with /login and your user token from "
        f"[listenbrainz.org/settings]({links.LB_SETTINGS}). Commands about a user take `user` (a Discord user "
        f"with a linked account) or `username` (a ListenBrainz name); without them they use your account.",
    ]
    return embeds.fit(embeds.base("LBz.bot commands", description="\n".join(lines)))


class Help(commands.Cog):
    def __init__(self, bot: LBzBot) -> None:
        self.bot = bot
        self._ids: dict[str, int] | None = None

    async def _command_ids(self) -> dict[str, int]:
        """Ids of the synced global commands (fetched once) so names render as clickable mentions."""
        if self._ids is None:
            try:
                self._ids = {c.name: c.id for c in await self.bot.tree.fetch_commands()}
            except discord.HTTPException as exc:
                log.debug("could not fetch command ids: %s", exc)
                return {}
        return self._ids

    @app_commands.command(name="help", description="List the LBz.bot commands")
    async def help(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        infos = walk(self.bot.tree.get_commands(), await self._command_ids())
        await replies.send(interaction, embed=build_help_embed(infos), ephemeral=True)


async def setup(bot: LBzBot) -> None:
    await bot.add_cog(Help(bot))


# --- dev render tool hook ------------------------------------------------------------------------


async def load_tree() -> app_commands.CommandTree:
    """Load every cog into a bare bot (no login) and return its command tree."""
    from lbzbot.bot import cog_modules

    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents(guilds=True),
                       help_command=None)
    for module in cog_modules():
        await bot.load_extension(module)
    return bot.tree


async def tree_commands() -> list[app_commands.Command[Any, ..., Any] | app_commands.Group]:
    return list((await load_tree()).get_commands())


def register_renders(register: Any) -> None:
    def add_args(parser: ArgumentParser) -> None:
        pass

    async def run(services: Services, args: Namespace) -> tuple[discord.Embed, discord.ui.View | None]:
        return build_help_embed(walk(await tree_commands())), None

    register("help", "Command list (/help)", add_args, run)
