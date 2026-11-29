import aiosqlite
import pytest
from cryptography.fernet import Fernet

from lbzbot import accounts
from lbzbot.db import Database
from lbzbot.errors import UserError
from tests.conftest import fake_user

TOKEN = "11111111-2222-3333-4444-555555555555"


async def test_round_trip_encrypts_token(db, tmp_path):
    await db.set_user(1, "rob", TOKEN)
    user = await db.get_user(1)
    assert user.lb_username == "rob" and user.token == TOKEN and user.has_token
    assert TOKEN not in repr(user)
    async with aiosqlite.connect(tmp_path / "lbzbot.db") as raw:
        (blob,) = await (await raw.execute("SELECT token_enc FROM users")).fetchone()
    assert TOKEN not in blob


async def test_update_delete_and_lookup_by_name(db):
    await db.set_user(1, "rob", None)
    await db.set_user(1, "Rob", TOKEN)
    await db.set_user(2, "rob", None)
    owners = await db.get_by_lb_username("ROB")
    assert [o.discord_id for o in owners] == [1, 2]  # token holder first
    assert (await db.delete_user(1)).lb_username == "Rob"
    assert await db.get_user(1) is None
    assert await db.delete_user(1) is None


async def test_wrong_key_drops_token(tmp_path, secret_key):
    d1 = await Database(tmp_path / "x.db", secret_key).connect()
    await d1.set_user(1, "rob", TOKEN)
    await d1.close()
    d2 = await Database(tmp_path / "x.db", Fernet.generate_key().decode()).connect()
    user = await d2.get_user(1)
    assert user.lb_username == "rob" and user.token is None
    await d2.close()


async def test_meta(db):
    assert await db.get_meta("k") is None
    await db.set_meta("k", "v")
    assert await db.get_meta("k") == "v"


async def test_resolve_order(db):
    me, friend, stranger = fake_user(1, "me"), fake_user(2, "friend"), fake_user(3, "stranger")
    await db.set_user(1, "my_lb", TOKEN)
    await db.set_user(2, "friend_lb", None)

    t = await accounts.resolve_target(db, me)
    assert (t.username, t.token, t.invoker_token, t.discord_user) == ("my_lb", TOKEN, TOKEN, me)

    t = await accounts.resolve_target(db, me, user=friend)
    assert (t.username, t.token, t.invoker_token) == ("friend_lb", None, TOKEN)
    assert t.avatar_url.endswith("/2/a.png")

    t = await accounts.resolve_target(db, me, user=friend, username="https://listenbrainz.org/user/other/")
    assert t.username == "other" and t.link is None and t.discord_user is None

    t = await accounts.resolve_target(db, stranger, username="MY_LB")
    assert t.username == "my_lb" and t.link.discord_id == 1 and t.invoker_token is None

    with pytest.raises(UserError, match="stranger has not linked"):
        await accounts.resolve_target(db, me, user=stranger)
    with pytest.raises(UserError, match="/login"):
        await accounts.resolve_target(db, stranger)
