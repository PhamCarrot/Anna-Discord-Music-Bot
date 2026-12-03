import asyncio
import io
import logging
import math

import discord

from bot.models import SourceKind
from bot.playback.models import QueueItem, SessionState
from bot.playback.session import PlaybackSession

log = logging.getLogger(__name__)


def format_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "--:--"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def item_line(index: int, item: QueueItem) -> str:
    duration = format_duration(item.track.duration_seconds)
    return (
        f"`{index}.` `{item.item_id[:8]}` **{item.track.title}** — {item.track.artist} "
        f"`{duration}` · {item.requested_by_name}"
    )


def render_now_playing(session: PlaybackSession, *, with_banner: bool = False) -> str:
    snapshot = session.snapshot()
    current = snapshot["current"]
    queue_summary = f'Queue {len(snapshot["queue"])} · Loop {snapshot["loop"]} · Volume {snapshot["volume"]}%'
    if current is None:
        error = snapshot["last_playback_error"]
        status = f"Playback failed. {error}" if error else "Waiting for a track."
        return f"### Now playing\n{status}\n-# {queue_summary}"
    state = snapshot["state"]
    status = {
        SessionState.OPENING.value: "Reopening audio" if current.attempts else "Opening audio",
        SessionState.PLAYING.value: "Playing",
        SessionState.PAUSED.value: "Paused",
    }.get(state, "Waiting")
    if not session.accepting_new_tracks:
        status += " · Finishing the current queue"
    if with_banner:
        return f"-# {status} · {queue_summary}"
    title = discord.utils.escape_markdown(current.track.title[:160])
    artist = discord.utils.escape_markdown(current.track.artist[:100])
    requester = discord.utils.escape_markdown(current.requested_by_name[:80])
    duration = format_duration(current.track.duration_seconds)
    return f"### {title}\n{artist} · {duration} · Requested by {requester}\n-# {status} · {queue_summary}"


def status_card(title: str, body: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"### {title}\n{body}"),
        accent_colour=discord.Colour(0x558C87),
    ))
    return view


def render_queue_page(session: PlaybackSession, page: int, per_page: int = 10) -> tuple[str, int]:
    items = list(session.queue)
    page_count = max(1, math.ceil(len(items) / per_page))
    page = min(max(0, page), page_count - 1)
    start = page * per_page
    lines = []
    current = session.current.item if session.current else None
    if current is not None:
        lines.append(f"Now playing: **{current.track.title}** — {current.track.artist}")
    else:
        lines.append("No track is playing.")
    if not items:
        lines.append("The queue is empty.")
    else:
        lines.append("Up next:")
        for index, queue_item in enumerate(items[start : start + per_page], start + 1):
            lines.append(item_line(index, queue_item))
    lines.append(f"Page {page + 1}/{page_count} · Use the short IDs with `/queue remove` or `/queue move`.")
    return "\n".join(lines), page


class NowPlayingView(discord.ui.LayoutView):
    controls = discord.ui.ActionRow()
    library = discord.ui.ActionRow()

    def __init__(self, bot, guild_id: int, session: PlaybackSession):
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        self.session = session
        self.last_generation: int | None = None
        self.clear_items()

    def render(self, session: PlaybackSession, *, with_banner: bool) -> None:
        self.update_state(session)
        current = session.current.item if session.current else None
        accent = 0xCF744F if current is not None and current.track.source is SourceKind.SOUNDCLOUD else 0x558C87
        box = discord.ui.Container(accent_colour=discord.Colour(accent))
        if with_banner:
            description = render_now_playing(session)[:500]
            box.add_item(discord.ui.MediaGallery(
                discord.MediaGalleryItem("attachment://now-playing.png", description=description)
            ))
        box.add_item(discord.ui.TextDisplay(render_now_playing(session, with_banner=with_banner)))
        box.add_item(self.controls)
        box.add_item(self.library)
        self.clear_items().add_item(box)

    def update_state(self, session: PlaybackSession) -> None:
        self.last_generation = session.generation
        self.pause_resume.label = "Resume" if session.state is SessionState.PAUSED else "Pause"
        self.previous.disabled = session.current is None and not session.history
        self.pause_resume.disabled = session.state not in {SessionState.PLAYING, SessionState.PAUSED}
        self.next_track.disabled = session.current is None
        self.queue_button.disabled = False
        self.stop_button.disabled = session.state is SessionState.ENDED
        self.favourite.disabled = session.current is None

    def disable_all(self) -> None:
        for button in [*self.controls.children, *self.library.children]:
            button.disabled = True

    async def _session(self, interaction: discord.Interaction) -> PlaybackSession | None:
        session = self.bot.playback.get(self.guild_id)
        if session is not self.session or session.state is SessionState.ENDED:
            if not interaction.response.is_done():
                await interaction.response.send_message("This playback session has ended.", ephemeral=True)
            return None
        if not await self.bot.validate_voice(interaction, session):
            return None
        return session

    async def _control(self, interaction: discord.Interaction, operation) -> None:
        await interaction.response.defer()
        result = await operation()
        if not result.ok:
            await interaction.followup.send(result.message, ephemeral=True)

    @controls.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is not None:
            await self._control(interaction, session.previous_track)

    @controls.button(label="Pause", style=discord.ButtonStyle.primary)
    async def pause_resume(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is None:
            return
        operation = session.resume if session.state is SessionState.PAUSED else session.pause
        await self._control(interaction, operation)

    @controls.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_track(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is not None:
            generation = self.last_generation
            await self._control(interaction, lambda: session.next_track(generation))

    @library.button(label="Queue", style=discord.ButtonStyle.secondary)
    async def queue_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is None:
            return
        content, page = render_queue_page(session, 0)
        await interaction.response.send_message(
            content, view=QueueView(session, interaction.user.id, page), ephemeral=True
        )

    @controls.button(label="Stop", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is None:
            return
        view = ConfirmStopView(self.bot, session, interaction.user.id)
        await interaction.response.send_message(
            f"Stop playback, clear the queue ({len(session.queue)} waiting), and leave the voice channel?",
            view=view,
            ephemeral=True,
        )

    @library.button(label="Favourite", style=discord.ButtonStyle.secondary)
    async def favourite(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is None or session.current is None:
            return
        _favourite, created = await self.bot.storage.add_favourite(interaction.user.id, session.current.item.track)
        message = "Added to your favourites." if created else "This track is already in your favourites."
        await interaction.response.send_message(message, ephemeral=True)


class QueueView(discord.ui.View):
    def __init__(self, session: PlaybackSession, owner_id: int, page: int):
        super().__init__(timeout=120)
        self.session = session
        self.owner_id = owner_id
        self.page = page

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the queue viewer can change pages.", ephemeral=True)
            return False
        return True

    async def _update(self, interaction: discord.Interaction, delta: int) -> None:
        content, page = render_queue_page(self.session, self.page + delta)
        self.page = page
        await interaction.response.edit_message(content=content, view=self)

    @discord.ui.button(label="Previous page", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._update(interaction, -1)

    @discord.ui.button(label="Next page", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._update(interaction, 1)


class ConfirmStopView(discord.ui.View):
    def __init__(self, bot, session: PlaybackSession, owner_id: int):
        super().__init__(timeout=60)
        self.bot = bot
        self.session = session
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can confirm this action.", ephemeral=True)
            return False
        return await self.bot.validate_voice(interaction, self.session)

    @discord.ui.button(label="Confirm stop", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        current = self.bot.playback.get(self.session.guild_id)
        if current is not self.session:
            await interaction.response.edit_message(
                content="This confirmation has expired because the playback session ended.",
                view=None,
            )
            return
        await interaction.response.defer()
        result = await self.bot.playback.stop_and_remove(self.session.guild_id)
        title = "Music stopped" if result.ok else "Couldn't stop playback"
        await interaction.edit_original_response(
            content=None, embeds=[], attachments=[], view=status_card(title, result.message)
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Stop cancelled.", view=None)


class ConfirmActionView(discord.ui.View):
    def __init__(self, owner_id: int, confirm_label, callback):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.callback = callback
        self.confirm.label = confirm_label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can confirm this action.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.callback(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled.", view=None)


class TrackSelectView(discord.ui.View):
    def __init__(self, owner_id: int, tracks, callback):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.tracks = tracks
        self.callback = callback
        select = discord.ui.Select(
            placeholder="Select a track",
            options=[
                discord.SelectOption(
                    label=track.title[:100],
                    description=f"{track.artist} · {format_duration(track.duration_seconds)}"[:100],
                    value=str(index),
                )
                for index, track in enumerate(tracks[:5])
            ],
        )
        select.callback = self._selected
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who searched can select a track.", ephemeral=True)
            return False
        return True

    async def _selected(self, interaction: discord.Interaction) -> None:
        index = int(interaction.data["values"][0])
        await self.callback(interaction, self.tracks[index])


class PanelController:
    def __init__(self, bot, guild_id: int, channel: discord.TextChannel, session: PlaybackSession):
        self.bot = bot
        self.guild_id = guild_id
        self.channel = channel
        self.session = session
        self.message: discord.Message | None = None
        self.view = NowPlayingView(bot, guild_id, session)
        self._banner_item_id: str | None = None
        self._finished = False
        self._lock = asyncio.Lock()

    async def refresh(self, session: PlaybackSession, regenerate_banner: bool = False) -> None:
        async with self._lock:
            if self._finished or session.state is SessionState.ENDED:
                return
            current = session.current.item if session.current else None
            current_id = current.item_id if current else None
            has_banner = current_id is not None and self._banner_item_id == current_id
            file = None
            if current is not None and regenerate_banner and not has_banner:
                file = await self._make_banner(current)
            if self.message is not None:
                self.view.render(session, with_banner=has_banner or file is not None)
                edit_kwargs = {}
                if file is not None:
                    edit_kwargs["attachments"] = [file]
                elif self._banner_item_id is not None and not has_banner:
                    edit_kwargs["attachments"] = []
                try:
                    await self.message.edit(
                        view=self.view, allowed_mentions=discord.AllowedMentions.none(), **edit_kwargs
                    )
                except discord.NotFound:
                    self.message = None
                    if current is not None and (has_banner or file is not None):
                        file = await self._make_banner(current)
            if self.message is None:
                self.view.render(session, with_banner=file is not None)
                files = [file] if file is not None else []
                self.message = await self.channel.send(
                    view=self.view, files=files, allowed_mentions=discord.AllowedMentions.none()
                )
                has_banner = False
            self._banner_item_id = current_id if has_banner or file is not None else None

    async def _make_banner(self, item: QueueItem) -> discord.File | None:
        member = self.channel.guild.me
        if member is not None and not self.channel.permissions_for(member).attach_files:
            return None
        try:
            banner = await self.bot.banner_renderer.render(item.track, item.requested_by_name)
            return discord.File(
                io.BytesIO(banner),
                filename="now-playing.png",
                description=f"Artwork for {item.track.title} by {item.track.artist}",
            )
        except Exception:
            log.exception("Could not render Now Playing banner in guild %s", self.guild_id)
            return None

    async def finish(self, text: str, *, title: str = "Playback ended") -> None:
        if self._finished:
            return
        self._finished = True
        self.view.stop()
        async with self._lock:
            self.view.disable_all()
            if self.message is not None:
                try:
                    await self.message.edit(view=status_card(title, text), attachments=[])
                except discord.NotFound:
                    self.message = None
