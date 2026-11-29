"""Shared views: an owner-restricted base view and button pagination."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord

from stylus import embeds, replies

log = logging.getLogger(__name__)

NOT_YOURS = "These buttons belong to someone else."


class OwnerView(discord.ui.View):
    """View whose buttons only `owner_id` may use. Disables itself on timeout by editing the
    message through the latest interaction (works for user installs: never touches the channel)."""

    def __init__(self, owner_id: int, *, timeout: float = 180.0) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.interaction: discord.Interaction | None = None  # latest interaction that can edit the message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(embed=embeds.error(NOT_YOURS), ephemeral=True)
            return False
        self.interaction = interaction
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button | discord.ui.Select) and getattr(item, "url", None) is None:
                item.disabled = True
        if self.interaction is not None:
            try:
                await self.interaction.edit_original_response(view=self)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        log.exception("view callback failed", exc_info=error)
        try:
            await replies.send_error(interaction, embeds.error_for(error))
        except discord.HTTPException:
            pass


PageRenderer = Callable[[int], Awaitable[discord.Embed] | discord.Embed]
PageCount = int | Callable[[], int]  # a callable is re-read after each render (lists that learn their length)


class Paginator(OwnerView):
    """First / previous / counter / next / last buttons. `render(index)` returns the embed of a page
    (sync or async; may fetch lazily). Buttons are left out when there is one page. `page_count` may be a
    callable, read again after every render."""

    def __init__(self, owner_id: int, page_count: PageCount, render: PageRenderer, *, start: int = 0,
                 timeout: float = 180.0, extra_items: Sequence[discord.ui.Item[Any]] = ()) -> None:
        super().__init__(owner_id, timeout=timeout)
        self._count = page_count
        self.page_count = self._read_count()
        self.index = min(max(0, start), self.page_count - 1)
        self._render = render
        if self.page_count <= 1:
            for item in (self.first, self.prev, self.counter, self.next, self.last):
                self.remove_item(item)
        for item in extra_items:
            self.add_item(item)
        self._sync_buttons()

    def _read_count(self) -> int:
        return max(1, self._count() if callable(self._count) else self._count)

    async def render(self, index: int) -> discord.Embed:
        result = self._render(index)
        embed = await result if isinstance(result, Awaitable) else result
        self.page_count = self._read_count()
        return embeds.fit(embed)

    def _sync_buttons(self) -> None:
        last = self.page_count - 1
        self.first.disabled = self.prev.disabled = self.index <= 0
        self.next.disabled = self.last.disabled = self.index >= last
        self.counter.label = f"{self.index + 1}/{self.page_count}"

    @property
    def has_pages(self) -> bool:
        return self.page_count > 1

    async def send(self, interaction: discord.Interaction, *, ephemeral: bool = False) -> None:
        """Send page `index` as the response to a (possibly deferred) command interaction."""
        embed = await self.render(self.index)
        self._sync_buttons()
        view: discord.ui.View | None = self if self.children else None
        self.interaction = interaction
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=ephemeral)
        if view is None:
            self.stop()

    async def _go(self, interaction: discord.Interaction, index: int) -> None:
        """Render the page first: if that fails, the shown page, counter and buttons stay as they were."""
        await interaction.response.defer()
        index = min(max(0, index), self.page_count - 1)
        embed = await self.render(index)
        if index > self.page_count - 1:  # the list turned out shorter than counted: show its last page
            index = self.page_count - 1
            embed = await self.render(index)
        self.index = index
        self._sync_buttons()
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="≪", style=discord.ButtonStyle.secondary)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button[Paginator]) -> None:
        await self._go(interaction, 0)

    @discord.ui.button(label="‹", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button[Paginator]) -> None:
        await self._go(interaction, self.index - 1)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def counter(self, interaction: discord.Interaction, button: discord.ui.Button[Paginator]) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="›", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button[Paginator]) -> None:
        await self._go(interaction, self.index + 1)

    @discord.ui.button(label="≫", style=discord.ButtonStyle.secondary)
    async def last(self, interaction: discord.Interaction, button: discord.ui.Button[Paginator]) -> None:
        await self._go(interaction, self.page_count - 1)


def page_count(total: int, per_page: int) -> int:
    return max(1, -(-total // per_page))


def list_pages(lines: Sequence[str], per_page: int, make_embed: Callable[[str, int], discord.Embed]
               ) -> Callable[[int], discord.Embed]:
    """Renderer for a fixed list of description lines: `make_embed(description, index)` per page."""
    def render(index: int) -> discord.Embed:
        chunk = lines[index * per_page:(index + 1) * per_page]
        return make_embed("\n".join(chunk), index)
    return render
