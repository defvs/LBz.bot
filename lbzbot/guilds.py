"""Which linked users are members of a server and can see a channel (for the server top listeners).

The bot runs with `Intents(guilds=True)` only, so members are not cached: they are looked up by ID with the
gateway's Request Guild Members (`guild.query_members(user_ids=...)`, up to 100 IDs per request). Discord
needs the privileged members intent only to request a whole member list, not for listed IDs; REST
`fetch_member` is the fallback if the gateway request fails. Lookups are cached for a few minutes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Sequence

import discord

log = logging.getLogger(__name__)

MEMBER_TTL = 300.0
QUERY_MAX = 100  # user IDs per Request Guild Members
CACHE_MAX = 50_000
QUERY_TIMEOUT = 5.0  # discord.py waits 30 s for the member chunk; a card should not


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
