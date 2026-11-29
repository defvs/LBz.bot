"""Resolve which ListenBrainz user a command is about.

Order: `username` option > `user` option's linked account > the invoker's linked account.
"""

from __future__ import annotations

from dataclasses import dataclass

import discord

from stylus import embeds
from stylus.db import Database, LinkedUser
from stylus.errors import UserError

NOT_LINKED = "No ListenBrainz account is linked. Use /login, or pass the username option."


@dataclass(frozen=True, slots=True)
class Target:
    username: str  # LB username to query
    discord_user: discord.abc.User | None  # Discord user the account belongs to, when known (avatar, buttons)
    link: LinkedUser | None  # the target's stored link (may carry their token)
    invoker_link: LinkedUser | None  # the invoker's own link

    @property
    def token(self) -> str | None:
        """The target's own token (needed for writes such as love/hate)."""
        return self.link.token if self.link else None

    @property
    def any_token(self) -> str | None:
        """Any token usable for read endpoints that require auth (target's, else the invoker's)."""
        return self.token or (self.invoker_link.token if self.invoker_link else None)

    @property
    def avatar_url(self) -> str | None:
        return self.discord_user.display_avatar.url if self.discord_user else None


def clean_username(username: str) -> str:
    name = username.strip()
    for prefix in ("https://listenbrainz.org/user/", "listenbrainz.org/user/"):
        if name.lower().startswith(prefix):
            name = name[len(prefix):]
    return name.strip("/ ")


async def resolve_target(
    db: Database,
    invoker: discord.abc.User,
    user: discord.abc.User | None = None,
    username: str | None = None,
) -> Target:
    """Raises UserError when no LB user can be determined."""
    invoker_link = await db.get_user(invoker.id)
    if username and clean_username(username):
        name = clean_username(username)
        owners = await db.get_by_lb_username(name)
        link = next((o for o in owners if o.discord_id == invoker.id), owners[0] if owners else None)
        discord_user = user if user and link and link.discord_id == user.id else (
            invoker if link and link.discord_id == invoker.id else None)
        return Target(link.lb_username if link else name, discord_user, link, invoker_link)
    if user is not None and user.id != invoker.id:
        link = await db.get_user(user.id)
        if link is None:
            raise UserError(f"{embeds.sanitize(user.display_name)} has not linked a ListenBrainz account.")
        return Target(link.lb_username, user, link, invoker_link)
    if invoker_link is None:
        raise UserError(NOT_LINKED)
    return Target(invoker_link.lb_username, invoker, invoker_link, invoker_link)
