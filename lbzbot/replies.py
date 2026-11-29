"""Sending replies so that errors stay private even after a public `defer()`."""

from __future__ import annotations

import discord

SENT = "lbzbot_sent"


async def send(interaction: discord.Interaction, *, embed: discord.Embed, view: discord.ui.View | None = None,
               ephemeral: bool = False) -> None:
    """Reply to a command (deferred or not) and mark it answered."""
    kwargs = {"embed": embed, "ephemeral": ephemeral}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)
    interaction.extras[SENT] = True


async def send_error(interaction: discord.Interaction, embed: discord.Embed) -> None:
    """Ephemeral error. A public "thinking..." placeholder of a command is deleted first, because the
    first followup after a defer inherits the defer's visibility."""
    if not interaction.response.is_done():
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return
    if interaction.type is discord.InteractionType.application_command and not interaction.extras.get(SENT):
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass
    await interaction.followup.send(embed=embed, ephemeral=True)
