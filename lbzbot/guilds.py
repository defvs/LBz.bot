"""Which linked users belong to a server's top listeners.

In a server with the bot: the linked users who are members and can see the channel. The bot runs with
`Intents(guilds=True)` only, so members are not cached: they are looked up by ID with the gateway's Request
Guild Members (`guild.query_members(user_ids=...)`, up to 100 IDs per request). Discord needs the privileged
members intent only to request a whole member list, not for listed IDs; REST `fetch_member` is the fallback
if the gateway request fails. Lookups are cached for a few minutes.

In a server without the bot (the app installed on a user's account), Discord gives no member list: there it
is the linked users who ran a command in that server in the last 90 days (`GuildVisits`). Every command of a
linked user in a server records the visit, with or without the bot, at most once an hour per server and
user. A visit is only read for its own server; /logout and a re-link to another LB name delete the user's
visits, and visits older than 90 days are pruned.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Sequence

import discord

from lbzbot.db import Database

log = logging.getLogger(__name__)

MEMBER_TTL = 300.0
QUERY_MAX = 100  # user IDs per Request Guild Members
CACHE_MAX = 50_000
QUERY_TIMEOUT = 5.0  # discord.py waits 30 s for the member chunk; a card should not
VISIT_EVERY = 3600  # seconds between two writes of one user's visit to one server
VISIT_KEEP = 90 * 86400  # visits older than this do not count and are pruned
PRUNE_EVERY = 86400  # seconds between two prunes


class MemberDirectory:
    """Cached member lookups by user ID (a miss, i.e. not a member, is cached too)."""

    def __init__(self, ttl: float = MEMBER_TTL) -> None:
        self.ttl = ttl
        self._cache: dict[tuple[int, int], tuple[float, discord.Member | None]] = {}

    def _prune(self, now: float) -> None:
        if len(self._cache) > CACHE_MAX:
            for key in [k for k, (exp, _m) in self._cache.items() if exp <= now]:
                del self._cache[key]
            if len(self._cache) > CACHE_MAX:
                self._cache.clear()

    async def members(self, guild: discord.Guild, user_ids: Iterable[int]) -> dict[int, discord.Member]:
        now = time.monotonic()
        self._prune(now)
        out: dict[int, discord.Member] = {}
        missing: list[int] = []
        for uid in dict.fromkeys(user_ids):
            hit = self._cache.get((guild.id, uid))
            if hit is not None and hit[0] > now:
                if hit[1] is not None:
                    out[uid] = hit[1]
            else:
                missing.append(uid)
        for i in range(0, len(missing), QUERY_MAX):
            chunk = missing[i:i + QUERY_MAX]
            found = await self._lookup(guild, chunk)
            for uid in chunk:
                member = found.get(uid)
                self._cache[(guild.id, uid)] = (now + self.ttl, member)
                if member is not None:
                    out[uid] = member
        return out

    async def _lookup(self, guild: discord.Guild, ids: Sequence[int]) -> dict[int, discord.Member]:
        try:
            found = await asyncio.wait_for(guild.query_members(user_ids=list(ids), limit=QUERY_MAX, cache=False),
                                           QUERY_TIMEOUT)
            return {m.id: m for m in found}
        except (asyncio.TimeoutError, discord.ClientException, RuntimeError) as exc:
            log.warning("member query in guild %s failed (%s), using REST", guild.id, type(exc).__name__)
        out: dict[int, discord.Member] = {}
        for uid in ids:
            try:
                out[uid] = await guild.fetch_member(uid)
            except discord.NotFound:
                continue
            except discord.HTTPException as exc:
                log.debug("fetch_member %s failed: %s", uid, exc)
        return out


class GuildVisits:
    """The servers where linked users run commands (db table `guild_visits`). Writes go out in the
    background, at most once per `every` seconds per (server, user) unless their display name changed."""

    def __init__(self, db: Database, *, every: int = VISIT_EVERY, keep: int = VISIT_KEEP) -> None:
        self.db = db
        self.every = every
        self.keep = keep
        self._written: dict[tuple[int, int], tuple[float, str]] = {}  # (guild, user): (time, name) last written
        self._tasks: set[asyncio.Task[None]] = set()
        self._pruned_at: float | None = None

    def seen(self, guild_id: int, discord_id: int, name: str, *, now: float | None = None
             ) -> asyncio.Task[None] | None:
        """A linked user ran a command in this server. Returns the write's task, if one was started. Never
        raises."""
        try:
            now = time.time() if now is None else now
            key = (guild_id, discord_id)
            last = self._written.get(key)
            if last is not None and now - last[0] < self.every and last[1] == name:
                return None
            if len(self._written) > CACHE_MAX:
                self._written = {k: v for k, v in self._written.items() if now - v[0] < self.every}
            self._written[key] = (now, name)
            task = asyncio.ensure_future(self._write(guild_id, discord_id, name, now))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return task
        except Exception:  # noqa: BLE001 - must not stop the command
            log.warning("could not record a visit", exc_info=True)
            return None

    async def _write(self, guild_id: int, discord_id: int, name: str, now: float) -> None:
        try:
            await self.db.record_visit(guild_id, discord_id, name, int(now))
            if self._pruned_at is None or now - self._pruned_at >= PRUNE_EVERY:
                self._pruned_at = now
                pruned = await self.db.prune_visits(int(now) - self.keep)
                if pruned:
                    log.info("pruned %d old server visits", pruned)
        except Exception:  # noqa: BLE001 - background write: log and forget
            self._written.pop((guild_id, discord_id), None)  # try again on the next command
            log.warning("could not record a visit in guild %s", guild_id, exc_info=True)

    async def settle(self) -> None:
        """Wait for the writes in flight."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def visitors(self, guild_id: int, *, now: float | None = None) -> list[tuple[int, str, str]]:
        """(discord_id, display name, LB username) of the linked users seen in this server recently."""
        now = time.time() if now is None else now
        return await self.db.guild_visitors(guild_id, int(now) - self.keep)

    async def forget(self, discord_id: int) -> int:
        """Delete a user's visits (/logout, re-link to another LB name)."""
        await self.settle()
        self._written = {k: v for k, v in self._written.items() if k[1] != discord_id}
        return await self.db.delete_visits(discord_id)

    async def close(self) -> None:
        await self.settle()


def bot_guild(interaction: discord.Interaction) -> tuple[discord.Guild, discord.abc.GuildChannel | discord.Thread] | None:
    """The server and channel of a command, when it runs in a server channel and the bot is a member there.
    (`interaction.guild` can be a stand-in for servers the bot is not in: only the client's cache counts.)"""
    if interaction.guild_id is None:
        return None
    guild = interaction.client.get_guild(interaction.guild_id)
    if guild is None:
        return None
    channel = interaction.channel
    if not isinstance(channel, discord.abc.GuildChannel | discord.Thread) or channel.guild.id != guild.id:
        channel = guild.get_channel_or_thread(interaction.channel_id) if interaction.channel_id else None
    if channel is None:
        return None
    return guild, channel


def visitor_guild(interaction: discord.Interaction) -> int | None:
    """The server ID of a command run in a server the bot is not a member of (a user install)."""
    if interaction.guild_id is None or interaction.client.get_guild(interaction.guild_id) is not None:
        return None
    return interaction.guild_id


def guild_name(interaction: discord.Interaction) -> str | None:
    """The server's name, when Discord sent it (a user install's partial server may have none)."""
    name = getattr(interaction.guild, "name", None)
    return name if isinstance(name, str) and name.strip() else None


async def channel_members(directory: MemberDirectory, guild: discord.Guild,
                          channel: discord.abc.GuildChannel | discord.Thread,
                          links: Sequence[tuple[int, str]]) -> list[tuple[str, str]]:
    """(display name, LB username) of the linked users who are members of the server and can view the
    channel."""
    members = await directory.members(guild, (d for d, _ in links))
    out = []
    for discord_id, lb_username in links:
        member = members.get(discord_id)
        if member is not None and channel.permissions_for(member).view_channel:
            out.append((member.display_name, lb_username))
    return out
