import asyncio
import io
import math

import discord

from bot.playback.models import QueueItem, SessionState
from bot.playback.session import PlaybackSession


def format_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "--:--"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def progress_bar(position: float, duration: int | None, width: int = 18) -> str:
    if not duration:
        return "─" * width
    ratio = min(1.0, max(0.0, position / duration))
    filled = min(width, int(math.floor(ratio * width)))
    return "█" * filled + "─" * (width - filled)


def item_line(index: int, item: QueueItem) -> str:
    duration = format_duration(item.track.duration_seconds)
    return (
        f"`{index}.` `{item.item_id[:8]}` **{item.track.title}** — {item.track.artist} "
        f"`{duration}` · {item.requested_by_name}"
    )


def render_now_playing(session: PlaybackSession) -> str:
    snapshot = session.snapshot()
    state = snapshot["state"]
    loop = snapshot["loop"]
    volume = snapshot["volume"]
    current = snapshot["current"]
    queue = snapshot["queue"]
    if current is None:
        return (
            f"**Now Playing**\nNo track is playing. Tracks queued: {len(queue)}. Loop `{loop}` · Volume `{volume}%`"
        )
    position = float(snapshot["position"])
    duration = current.track.duration_seconds
    state_text = {
        SessionState.OPENING.value: "Opening stream",
        SessionState.PLAYING.value: "Playing",
        SessionState.PAUSED.value: "Paused",
        SessionState.WAITING.value: "Waiting",
        SessionState.ENDED.value: "Ended",
    }.get(str(state), str(state))
    lines = [
        "**Now Playing**",
        f"**{current.track.title}** — {current.track.artist}",
        f"{state_text} · `{format_duration(position)} {progress_bar(position, duration)} {format_duration(duration)}`",
        (
            f"Source: {current.track.url}\nRequested by: {current.requested_by_name} · "
            f"Queued: {len(queue)} · Loop `{loop}` · Volume `{volume}%`"
        ),
    ]
    if not session.accepting_new_tracks:
        lines.append("This session will finish its queue before it leaves.")
    return "\n".join(lines)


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


class NowPlayingView(discord.ui.View):
    def __init__(self, bot, guild_id: int, session: PlaybackSession):
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        self.session = session
        self.last_generation: int | None = None

    def update_state(self, session: PlaybackSession) -> None:
        self.last_generation = session.generation
        self.pause_resume.label = "Resume" if session.state is SessionState.PAUSED else "Pause"
        self.previous.disabled = session.state is SessionState.ENDED
        self.pause_resume.disabled = session.state is SessionState.ENDED
        self.next_track.disabled = session.state is SessionState.ENDED
        self.queue_button.disabled = False
        self.stop_button.disabled = session.state is SessionState.ENDED
        self.favourite.disabled = session.current is None

    def disable_all(self) -> None:
        for child in self.children:
            child.disabled = True

    async def _session(self, interaction: discord.Interaction) -> PlaybackSession | None:
        session = self.bot.playback.get(self.guild_id)
        if session is not self.session or session.state is SessionState.ENDED:
            if not interaction.response.is_done():
                await interaction.response.send_message("This playback session has ended.", ephemeral=True)
            return None
        if not await self.bot.validate_voice(interaction, session):
            return None
        return session

    async def _reply_result(self, interaction: discord.Interaction, result) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(result.message, ephemeral=True)
        else:
            await interaction.response.send_message(result.message, ephemeral=True)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, row=0)
    async def previous(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is not None:
            await self._reply_result(interaction, await session.previous_track())

    @discord.ui.button(label="Pause", style=discord.ButtonStyle.primary, row=0)
    async def pause_resume(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is None:
            return
        if session.state is SessionState.PAUSED:
            result = await session.resume()
        else:
            result = await session.pause()
        await self._reply_result(interaction, result)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, row=0)
    async def next_track(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is not None:
            await self._reply_result(interaction, await session.next_track(self.last_generation))

    @discord.ui.button(label="Queue", style=discord.ButtonStyle.secondary, row=1)
    async def queue_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        session = await self._session(interaction)
        if session is None:
            return
        content, page = render_queue_page(session, 0)
        await interaction.response.send_message(
            content, view=QueueView(session, interaction.user.id, page), ephemeral=True
        )

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, row=1)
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

    @discord.ui.button(label="Favourite", style=discord.ButtonStyle.secondary, row=1)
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
        result = await self.bot.playback.stop_and_remove(self.session.guild_id)
        await interaction.response.edit_message(content=result.message, view=None)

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
        self._progress_task: asyncio.Task | None = None
        self._banner_item_id: str | None = None
        self._lock = asyncio.Lock()

    async def refresh(self, session: PlaybackSession, regenerate_banner: bool = False) -> None:
        async with self._lock:
            content = render_now_playing(session)
            self.view.update_state(session)
            file = None
            current = session.current.item if session.current else None
            if regenerate_banner and current is not None and self._banner_item_id != current.item_id:
                try:
                    banner = await self.bot.banner_renderer.render(current.item.track)
                    file = discord.File(io.BytesIO(banner), filename="now-playing.png")
                    file.description = f"Artwork for {current.item.track.title} by {current.item.track.artist}"
                    self._banner_item_id = current.item_id
                except Exception:
                    file = None
            try:
                if self.message is None:
                    kwargs = {"content": content, "view": self.view}
                    if file is not None:
                        kwargs["file"] = file
                    self.message = await self.channel.send(**kwargs)
                else:
                    kwargs = {"content": content, "view": self.view}
                    if file is not None:
                        kwargs["attachments"] = [file]
                    await self.message.edit(**kwargs)
            except discord.NotFound:
                self.message = None
            self._ensure_progress_task(session)

    def _ensure_progress_task(self, session: PlaybackSession) -> None:
        if self._progress_task is not None and not self._progress_task.done():
            return
        if session.state is SessionState.ENDED:
            return
        self._progress_task = asyncio.create_task(self._progress_loop(session))

    async def _progress_loop(self, session: PlaybackSession) -> None:
        try:
            while session.state is not SessionState.ENDED:
                await asyncio.sleep(self.bot.config.progress_update_seconds)
                if session.state is SessionState.PLAYING:
                    await self.refresh(session)
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def finish(self, session: PlaybackSession, text: str) -> None:
        if self._progress_task is not None:
            self._progress_task.cancel()
        self.view.disable_all()
        if self.message is not None:
            try:
                await self.message.edit(content=f"{render_now_playing(session)}\n\n{text}", view=self.view)
            except discord.NotFound:
                self.message = None
