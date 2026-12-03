import asyncio
from contextlib import suppress
from functools import partial

import discord

from bot.discord_ui.panels import format_duration
from bot.models import TrackReference


class SearchResultsView(discord.ui.LayoutView):
    def __init__(self, owner_id: int, query: str, source_name: str, tracks: list[TrackReference], enqueue):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.enqueue = enqueue
        self.buttons: list[discord.ui.Button] = []
        self.message: discord.WebhookMessage | None = None
        self._queued = False
        self._lock = asyncio.Lock()
        self.status = discord.ui.TextDisplay("Choose a track to add to the queue.")
        box = discord.ui.Container(
            discord.ui.TextDisplay(f"### {source_name} results\n{discord.utils.escape_markdown(query[:180])}"),
            self.status,
            accent_colour=discord.Colour(0x558C87),
        )
        for index, track in enumerate(tracks[:5], 1):
            title = discord.utils.escape_markdown(track.title[:100])
            artist = discord.utils.escape_markdown(track.artist[:64])
            button = discord.ui.Button(label="Queue", style=discord.ButtonStyle.primary)
            button.callback = partial(self._select, button, track)
            self.buttons.append(button)
            box.add_item(discord.ui.Separator())
            box.add_item(discord.ui.Section(
                f"**{index}. {title}**\n{artist} · `{format_duration(track.duration_seconds)}`", accessory=button
            ))
        self.add_item(box)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("Only the person who searched can queue a result.", ephemeral=True)
        return False

    async def _select(self, button: discord.ui.Button, track: TrackReference, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        async with self._lock:
            if self._queued:
                await interaction.followup.send("A track from this search is already queued.", ephemeral=True)
                return
            result = await self.enqueue(interaction, [track])
            self.status.content = result.message
            if result.ok:
                self._queued = True
                button.label = "Queued"
                button.style = discord.ButtonStyle.success
                for item in self.buttons:
                    item.disabled = True
            await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def on_timeout(self) -> None:
        async with self._lock:
            if self.message is None or self._queued:
                return
            self.status.content = "Search expired. Run `/play` to search again."
            for button in self.buttons:
                button.disabled = True
            with suppress(discord.HTTPException):
                await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
