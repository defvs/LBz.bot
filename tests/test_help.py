"""/help lists every command of the tree; command definitions stay within Discord's limits."""

from __future__ import annotations

import re

import discord
from discord import app_commands

from lbzbot import embeds
from lbzbot.cogs import help as help_cog


async def test_help_lists_every_tree_command() -> None:
    cmds = await help_cog.tree_commands()
    infos = help_cog.walk(cmds)
    names = [i.name for i in infos]
    assert {c.name for c in cmds} <= set(names)
    assert names[:5] == ["lb", "recent", "topartists", "topalbums", "toptracks"]
    embed = help_cog.build_help_embed(infos)
    assert embed.title == "LBz.bot commands"
    for c in cmds:
        assert f"**/{c.name}** - " in embed.description
    assert "/login" in embed.description and "listenbrainz.org/settings" in embed.description
    assert len(embed) <= embeds.TOTAL_MAX


def test_help_groups_unknown_commands_and_mentions() -> None:
    group = app_commands.Group(name="zeta", description="Group")

    @group.command(name="sub", description="A subcommand")
    async def sub(interaction: discord.Interaction) -> None: ...

    @app_commands.command(name="alpha", description="Alpha *thing*")
    async def alpha(interaction: discord.Interaction) -> None: ...

    @app_commands.command(name="lb", description="Now playing")
    async def lb(interaction: discord.Interaction) -> None: ...

    infos = help_cog.walk([group, alpha, lb], ids={"lb": 123, "zeta": 456})
    assert [i.name for i in infos] == ["lb", "alpha", "zeta sub"]
    text = help_cog.build_help_embed(infos).description
    assert text.startswith("</lb:123> - Now playing\n**/alpha** - Alpha \\*thing\\*\n</zeta sub:456> - A subcommand")


async def test_command_definitions_fit_discord_limits() -> None:
    tree = await help_cog.load_tree()
    payloads = {c.name: c.to_dict(tree) for c in tree.get_commands()}
    for payload in payloads.values():
        assert re.fullmatch(r"[-_a-z0-9]{1,32}", payload["name"])
        assert 1 <= len(payload["description"]) <= 100
        for opt in payload.get("options", []):
            assert re.fullmatch(r"[-_a-z0-9]{1,32}", opt["name"]) and len(opt["description"]) <= 100
            assert len(opt.get("choices", [])) <= 25
    range_opt = next(o for o in payloads["topartists"]["options"] if o["name"] == "range")
    assert len(range_opt["choices"]) == 9 and not range_opt.get("required")
