"""Smoke tests against the live APIs (opt-in: `uv run pytest -m live`)."""

import os

import pytest

from lbzbot.cogs.nowplaying import build_now_playing_embed, fetch_now_playing
from lbzbot.errors import UserError
from lbzbot.services import Services

pytestmark = pytest.mark.live


@pytest.fixture
async def live():
    s = Services.create(force_ipv4=os.environ.get("LBZBOT_FORCE_IPV4") == "1")
    yield s
    await s.close()


async def test_lb_rob(live):
    data = await fetch_now_playing(live, "rob")
    e = build_now_playing_embed(data)
    assert e.title is None and e.description.startswith("**[") and e.author.url == "https://listenbrainz.org/user/rob/"
    assert data.total_listens and data.total_listens > 100_000


async def test_unknown_user(live):
    with pytest.raises(UserError, match="was not found"):
        await fetch_now_playing(live, "nonexistent-lbzbot-user-xyz")


async def test_stats_and_metadata(live):
    page = await live.lb.user_artists("rob", "all_time", count=3)
    assert page is not None and len(page.items) == 3
    meta = await live.lb.recording_metadata(["30d08f4c-d825-4ae1-b79c-44242cddd7c0"])
    assert meta["30d08f4c-d825-4ae1-b79c-44242cddd7c0"].release_group_mbid


async def test_mb_search(live):
    hits = await live.mb.search_artists("Röyksopp", limit=1)
    assert hits and hits[0].mbid == "1c70a3fc-fa3c-4be1-8b55-c3192db8a884"
