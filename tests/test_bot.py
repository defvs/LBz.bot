"""Bot plumbing: command sync decided against Discord's registered commands, clean shutdown on signals."""

from __future__ import annotations

import asyncio
import os
import signal
from types import SimpleNamespace
from typing import Any

from cryptography.fernet import Fernet

from stylus import bot as bot_mod
from stylus.bot import StylusBot, install_stop_signals, same_commands
from stylus.config import Config


def as_registered(payload: dict[str, Any], i: int) -> dict[str, Any]:
    """A command as Discord returns it from GET /applications/{id}/commands (ids and defaults added, unset
    option flags left out)."""
    options = [{k: v for k, v in o.items() if v not in (False, None, [])} for o in payload.get("options") or []]
    return {**payload, "options": options, "id": str(1000 + i), "application_id": "1", "version": "1",
            "default_permission": True, "nsfw": False}


async def make_bot(tmp_path, dev_guild: int | None = None) -> StylusBot:
    config = Config(discord_token="x", secret_key=Fernet.generate_key().decode(),
                    db_path=str(tmp_path / "stylus.db"), dev_guild_id=dev_guild)
    bot = StylusBot(config)
    await bot.db.connect()
    for module in bot_mod.cog_modules():
        await bot.load_extension(module)
    return bot


class FakeSync:
    """Stands in for the tree's Discord calls: what Discord has registered, and every sync made."""

    def __init__(self, bot: StylusBot, registered: list[dict[str, Any]]) -> None:
        self.registered = {None: registered}
        self.synced: list[int | None] = []
        tree = bot.tree

        async def registered_commands(guild: Any = None) -> list[dict[str, Any]]:
            return self.registered.get(guild.id if guild else None, [])

        async def sync(*, guild: Any = None) -> list[Any]:
            gid = guild.id if guild else None
            self.synced.append(gid)
            cmds = tree.get_commands(guild=guild)
            self.registered[gid] = [as_registered(c.to_dict(tree), i) for i, c in enumerate(cmds)]
            return list(cmds)

        bot.registered_commands = registered_commands  # type: ignore[method-assign]
        tree.sync = sync  # type: ignore[method-assign]


def registered_now(bot: StylusBot) -> list[dict[str, Any]]:
    return [as_registered(c.to_dict(bot.tree), i) for i, c in enumerate(bot.tree.get_commands())]


async def test_same_commands_round_trip(tmp_path):
    bot = await make_bot(tmp_path)
    try:
        local = bot.tree.get_commands()
        assert same_commands(local, registered_now(bot), bot.tree)
        changed = registered_now(bot)
        changed[0]["description"] = "something else"
        assert not same_commands(local, changed, bot.tree)
        assert not same_commands(local, registered_now(bot)[1:], bot.tree)  # one missing on Discord
    finally:
        await bot.close()


async def test_sync_against_discord_not_a_local_hash(tmp_path):
    bot = await make_bot(tmp_path)
    try:
        fake = FakeSync(bot, registered=[])  # nothing registered (a fresh app, or a failed earlier sync)
        await bot.sync_commands()
        assert fake.synced == [None]
        await bot.sync_commands()  # now Discord has them: no second sync
        assert fake.synced == [None]
        fake.registered[None] = fake.registered[None][1:]  # someone deleted one on Discord's side
        await bot.sync_commands()
        assert fake.synced == [None, None]
    finally:
        await bot.close()


async def test_dev_guild_commands_cleared_when_unset(tmp_path):
    bot = await make_bot(tmp_path, dev_guild=42)
    fake = FakeSync(bot, registered=registered_now(bot))
    await bot.sync_commands()
    assert fake.synced == [42] and fake.registered[42]
    await bot.close()

    bot = await make_bot(tmp_path, dev_guild=None)  # restarted without STYLUS_DEV_GUILD_ID
    fake2 = FakeSync(bot, registered=registered_now(bot))
    fake2.registered[42] = fake.registered[42]
    try:
        await bot.sync_commands()
        assert fake2.synced == [42] and fake2.registered[42] == []
        await bot.sync_commands()  # cleared once
        assert fake2.synced == [42]
    finally:
        await bot.close()


async def test_stop_signal_closes_the_bot():
    closed = asyncio.Event()

    async def close() -> None:
        closed.set()

    fake = SimpleNamespace(close=close)
    install_stop_signals(fake, (signal.SIGUSR1,))  # type: ignore[arg-type]
    try:
        os.kill(os.getpid(), signal.SIGUSR1)
        await asyncio.wait_for(closed.wait(), 2)
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGUSR1)
    assert signal.SIGTERM in install_stop_signals.__defaults__[0]  # type: ignore[index]
