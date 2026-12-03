import discord
from discord import app_commands
from discord.ext import commands

from bot.discord_ui.panels import (
    ConfirmActionView,
    ConfirmStopView,
    QueueView,
    format_duration,
    render_queue_page,
    status_card,
)
from bot.discord_ui.search_results import SearchResultsView
from bot.discord_ui.setup_views import SetupWizardView, setup_summary, validate_channels
from bot.links import looks_like_url
from bot.models import ErrorReason, SourceError, SourceKind, reason_text
from bot.playback.models import LoopMode, SessionState


def parse_seek_position(raw: str) -> float | None:
    parts = raw.strip().split(":")
    if not 1 <= len(parts) <= 3 or any(not part.isdigit() for part in parts):
        return None
    values = [int(part) for part in parts]
    if len(values) == 1:
        return float(values[0])
    if len(values) == 2:
        minutes, seconds = values
        return float(minutes * 60 + seconds) if seconds < 60 else None
    hours, minutes, seconds = values
    if minutes >= 60 or seconds >= 60:
        return None
    return float(hours * 3600 + minutes * 60 + seconds)


async def operation_response(interaction: discord.Interaction, operation) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    result = await operation
    await interaction.followup.send(result.message, ephemeral=True)


class SettingsView(discord.ui.View):
    def __init__(self, bot, owner_id: int):
        super().__init__(timeout=120)
        self.bot = bot
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can edit these settings.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Edit channels", style=discord.ButtonStyle.primary)
    async def edit_channels(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "Choose the music text channel and the allowed voice channels.",
            view=SetupWizardView(self.bot, interaction.user.id),
            ephemeral=True,
        )


class MusicCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _session_for_control(self, interaction: discord.Interaction):
        if await self.bot.require_music_channel(interaction) is None:
            return None
        session = self.bot.playback.get(interaction.guild.id)
        if session is None or session.state is SessionState.ENDED:
            await self.bot.send_ephemeral(interaction, "There is no active playback session.")
            return None
        if not await self.bot.validate_voice(interaction, session):
            return None
        return session

    @app_commands.command(name="setup", description="Set up the music text channel and allowed voice channels")
    async def setup(self, interaction: discord.Interaction) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        if not interaction.user.guild_permissions.manage_guild:
            await self.bot.send_ephemeral(interaction, "You need Manage Server permission to run setup.")
            return
        await interaction.response.send_message(
            "Choose the music channels and select Review. Your changes take effect after you save them.",
            view=SetupWizardView(self.bot, interaction.user.id),
            ephemeral=True,
        )

    @app_commands.command(name="settings", description="Show current music bot settings")
    async def settings(self, interaction: discord.Interaction) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        if not interaction.user.guild_permissions.manage_guild:
            await self.bot.send_ephemeral(interaction, "You need Manage Server permission to view settings.")
            return
        settings = await self.bot.storage.get_guild_settings(interaction.guild.id)
        if settings.text_channel_id is None:
            content = "This server has no music channels yet. Select Edit channels to set them up."
        else:
            missing = validate_channels(
                self.bot, interaction.guild, settings.text_channel_id, settings.voice_channel_ids
            )
            content = setup_summary(interaction.guild, settings.text_channel_id, settings.voice_channel_ids, missing)
            content += f"\nSaved volume: `{settings.volume}%`"
        await interaction.response.send_message(
            content, view=SettingsView(self.bot, interaction.user.id), ephemeral=True
        )

    @app_commands.command(name="help", description="Show music bot help")
    async def help(self, interaction: discord.Interaction) -> None:
        content = (
            "Search YouTube with `/play` and a track name. Choose **SoundCloud** in `source` to search there. "
            "You can also paste a direct link.\n"
            "Playback: `/nowplaying`, `/queue list`, `/pause`, `/resume`, "
            "`/next`, `/previous`, `/stop`, `/shuffle`, `/loop`, `/seek`, `/volume`.\n"
            "Library: `/playlist` for server playlists and `/favourite` for your own tracks.\n"
            "Join the bot's voice channel to control playback. Administrators can use `/setup` and `/settings`."
        )
        await self.bot.send_ephemeral(interaction, content)

    @app_commands.command(name="play", description="Play a track or playlist by URL, or search by name")
    @app_commands.describe(query="Track or playlist URL, or track name", source="Search source (defaults to YouTube)")
    @app_commands.choices(source=[
        app_commands.Choice(name="YouTube", value=SourceKind.YOUTUBE.value),
        app_commands.Choice(name="SoundCloud", value=SourceKind.SOUNDCLOUD.value),
    ])
    async def play(
        self, interaction: discord.Interaction, query: str, source: app_commands.Choice[str] | None = None
    ) -> None:
        if await self.bot.require_music_channel(interaction) is None:
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if looks_like_url(query):
                resolved = await self.bot.sources.resolve(query)
                tracks = resolved.tracks
                if not tracks:
                    await interaction.followup.send("This link has no playable tracks.", ephemeral=True)
                    return
                if resolved.kind == "playlist":
                    space = self.bot.queue_space(interaction.guild.id)
                    if space <= 0:
                        await interaction.followup.send("The queue is full.", ephemeral=True)
                        return
                    count = min(space, len(tracks))
                    total = resolved.total_count or len(tracks)
                    text = (
                        f"**{resolved.title}** has {total} playable tracks. "
                        f"The queue has {space} slots. Add up to the first {count} tracks?"
                    )

                    owner_id = interaction.user.id
                    guild_id = interaction.guild.id

                    def make_confirm_playlist(track_snapshot):
                        async def confirm_playlist(confirm_interaction: discord.Interaction) -> None:
                            space_now = self.bot.queue_space(guild_id)
                            if space_now <= 0:
                                await confirm_interaction.response.edit_message(
                                    content="The queue filled up while you were confirming. No tracks were added.",
                                    view=None,
                                )
                                return
                            if space_now < len(track_snapshot):
                                shrunk = track_snapshot[:space_now]
                                await confirm_interaction.response.edit_message(
                                    content=(
                                        f"The queue changed. Slots left: {space_now}. "
                                        f"Confirm again to add the first {len(shrunk)} tracks."
                                    ),
                                    view=ConfirmActionView(
                                        owner_id, f"Add {len(shrunk)}", make_confirm_playlist(shrunk)
                                    ),
                                )
                                return
                            result = await self.bot.enqueue_tracks(confirm_interaction, track_snapshot)
                            await confirm_interaction.response.edit_message(content=result.message, view=None)

                        return confirm_playlist

                    await interaction.followup.send(
                        text,
                        view=ConfirmActionView(
                            interaction.user.id, f"Add {count}", make_confirm_playlist(tracks[:count])
                        ),
                        ephemeral=True,
                    )
                    return
                result = await self.bot.enqueue_tracks(interaction, tracks)
                if result.ok:
                    track = tracks[0]
                    title = discord.utils.escape_markdown(track.title[:160])
                    requester = discord.utils.escape_markdown(interaction.user.display_name[:80])
                    details = f"**{title}**\n{format_duration(track.duration_seconds)} · Requested by {requester}"
                    await interaction.followup.send(
                        view=status_card("Track added", details),
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                else:
                    await interaction.followup.send(result.message, ephemeral=True)
                return
            search_source = SourceKind(source.value) if source is not None else SourceKind.YOUTUBE
            source_name = source.name if source is not None else "YouTube"
            results = await self.bot.sources.search(query, limit=5, source=search_source)
        except SourceError as exc:
            detail = exc.message if exc.reason is ErrorReason.UNSUPPORTED_TYPE else reason_text(exc.reason)
            if exc.retry_after:
                detail += f" Try again in about {int(exc.retry_after)} seconds."
            await interaction.followup.send(detail, ephemeral=True)
            return
        if not results.tracks:
            await interaction.followup.send("No playable tracks matched your search.", ephemeral=True)
            return

        view = SearchResultsView(interaction.user.id, query, source_name, results.tracks, self.bot.enqueue_tracks)
        view.message = await interaction.followup.send(
            view=view,
            ephemeral=True,
            wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="nowplaying", description="Show or refresh the Now Playing panel")
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        if await self.bot.require_music_channel(interaction) is None:
            return
        session = self.bot.playback.get(interaction.guild.id)
        if session is None or session.state is SessionState.ENDED:
            await self.bot.send_ephemeral(interaction, "There is no active playback session.")
            return
        await interaction.response.defer(ephemeral=True)
        panel = await self.bot.get_panel(session)
        if panel is None:
            await interaction.followup.send("I couldn't access the configured music channel.", ephemeral=True)
            return
        try:
            await panel.refresh(session, regenerate_banner=session.current is not None)
        except discord.Forbidden:
            await interaction.followup.send(
                "Discord denied access to the Now Playing panel. Check the bot's channel permissions in `/settings`.",
                ephemeral=True,
            )
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Discord couldn't update Now Playing (HTTP {exc.status}).", ephemeral=True)
        else:
            await interaction.followup.send("Updated Now Playing.", ephemeral=True)

    @app_commands.command(name="pause", description="Pause playback")
    async def pause(self, interaction: discord.Interaction) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.pause())

    @app_commands.command(name="resume", description="Resume playback")
    async def resume(self, interaction: discord.Interaction) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.resume())

    @app_commands.command(name="next", description="Skip to the next track")
    async def next(self, interaction: discord.Interaction) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.next_track())

    @app_commands.command(name="previous", description="Restart this track or go back to the previous one")
    async def previous(self, interaction: discord.Interaction) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.previous_track())

    @app_commands.command(name="stop", description="Stop playback and clear the queue after confirmation")
    async def stop(self, interaction: discord.Interaction) -> None:
        session = await self._session_for_control(interaction)
        if session is None:
            return
        await interaction.response.send_message(
            f"Stop playback, clear the queue ({len(session.queue)} waiting), and leave the voice channel?",
            view=ConfirmStopView(self.bot, session, interaction.user.id),
            ephemeral=True,
        )

    @app_commands.command(name="shuffle", description="Shuffle tracks waiting in the queue")
    async def shuffle(self, interaction: discord.Interaction) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.shuffle())

    @app_commands.command(name="loop", description="Set loop mode")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="off", value="off"),
            app_commands.Choice(name="track", value="track"),
            app_commands.Choice(name="queue", value="queue"),
        ]
    )
    async def loop(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.set_loop(LoopMode(mode.value)))

    @app_commands.command(name="seek", description="Seek within the current track")
    @app_commands.describe(position="Position in ss, m:ss, or h:mm:ss")
    async def seek(self, interaction: discord.Interaction, position: str) -> None:
        session = await self._session_for_control(interaction)
        if session is None:
            return
        seconds = parse_seek_position(position)
        if seconds is None:
            await self.bot.send_ephemeral(interaction, "Invalid position. Use `ss`, `m:ss`, or `h:mm:ss`.")
            return
        await operation_response(interaction, session.seek(seconds))

    @app_commands.command(name="volume", description="Show or set server volume")
    @app_commands.describe(percent="Volume from 0 to 100. Leave blank to see the current level")
    async def volume(self, interaction: discord.Interaction, percent: int | None = None) -> None:
        if await self.bot.require_music_channel(interaction) is None:
            return
        session = self.bot.playback.get(interaction.guild.id)
        if percent is None:
            current = session.volume if session is not None else await self.bot.storage.get_volume(interaction.guild.id)
            await self.bot.send_ephemeral(interaction, f"Current volume: `{current}%`.")
            return
        if percent < 0 or percent > 100:
            await self.bot.send_ephemeral(interaction, "Volume must be between 0 and 100.")
            return
        if session is not None and not await self.bot.validate_voice(interaction, session):
            return
        if session is None:
            settings = await self.bot.storage.get_guild_settings(interaction.guild.id)
            voice_state = getattr(interaction.user, "voice", None)
            voice_channel = voice_state.channel if voice_state is not None else None
            if voice_channel is None or voice_channel.id not in settings.voice_channel_ids:
                await self.bot.send_ephemeral(
                    interaction, "Join an allowed voice channel to change the volume."
                )
                return
        try:
            await self.bot.storage.set_volume(interaction.guild.id, percent)
        except Exception:
            await self.bot.send_ephemeral(interaction, "Could not save the new server volume.")
            return
        if session is not None:
            result = await session.set_volume(percent)
            await self.bot.send_ephemeral(interaction, result.message)
        else:
            await self.bot.send_ephemeral(interaction, f"Saved {percent}% as this server's volume.")

    queue_group = app_commands.Group(name="queue", description="Inspect and edit the queue")

    @queue_group.command(name="list", description="Show the waiting queue")
    async def queue_list(self, interaction: discord.Interaction) -> None:
        if await self.bot.require_music_channel(interaction) is None:
            return
        session = self.bot.playback.get(interaction.guild.id)
        if session is None:
            await self.bot.send_ephemeral(interaction, "There is no active playback session.")
            return
        content, page = render_queue_page(session, 0)
        await interaction.response.send_message(
            content, view=QueueView(session, interaction.user.id, page), ephemeral=True
        )

    @queue_group.command(name="remove", description="Remove a queued item by its short ID")
    @app_commands.describe(item_id="Short ID shown in /queue list")
    async def queue_remove(self, interaction: discord.Interaction, item_id: str) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.remove(item_id))

    @queue_group.command(name="move", description="Move a queued item by its short ID")
    @app_commands.describe(item_id="Short ID shown in /queue list", position="Target position, starting at 1")
    async def queue_move(self, interaction: discord.Interaction, item_id: str, position: int) -> None:
        session = await self._session_for_control(interaction)
        if session is not None:
            await operation_response(interaction, session.move(item_id, position))
