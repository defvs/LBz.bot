"""Paginator: a failed page render changes nothing; the page count can follow a list that learns its length."""

from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest

from lbzbot.http import ServiceUnavailable
from lbzbot.views import Paginator


def fake_interaction(edits: list[dict]) -> SimpleNamespace:
    async def defer(**kw):
        return None

    async def edit(**kw):
        edits.append(kw)

    return SimpleNamespace(response=SimpleNamespace(defer=defer, is_done=lambda: True), edit_original_response=edit)


async def test_failed_render_keeps_the_page_and_buttons():
    def render(index: int) -> discord.Embed:
        if index == 2:
            raise ServiceUnavailable(503, "busy", "https://api.listenbrainz.org/1/x")
        return discord.Embed(description=f"page {index}")

    view = Paginator(1, 5, render, start=1)
    edits: list[dict] = []
    with pytest.raises(ServiceUnavailable):
        await view._go(fake_interaction(edits), 2)
    assert view.index == 1 and view.counter.label == "2/5" and not view.prev.disabled
    assert edits == []
    await view._go(fake_interaction(edits), 3)
    assert view.index == 3 and view.counter.label == "4/5" and edits[-1]["embed"].description == "page 3"
    view.stop()


async def test_page_count_reread_after_each_render():
    state = {"pages": 3}

    async def render(index: int) -> discord.Embed:
        if index == 2:  # fetching this page found the list ends early
            state["pages"] = 2
        return discord.Embed(description=f"page {index}")

    view = Paginator(1, lambda: state["pages"], render)
    edits: list[dict] = []
    await view.send(fake_interaction(edits))
    assert view.counter.label == "1/3"
    await view._go(fake_interaction(edits), 2)
    assert view.index == 1 and view.counter.label == "2/2" and view.next.disabled
    assert edits[-1]["embed"].description == "page 1"
    state["pages"] = 6  # and when it grows
    await view._go(fake_interaction(edits), 0)
    assert view.counter.label == "1/6" and not view.last.disabled
    view.stop()
