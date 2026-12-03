import logging

import aiohttp
import discord
from discord.ext import commands

from bot.config import Config
from bot.discord_ui.banner import BannerRenderer
from bot.discord_ui.panels import PanelController
from bot.playback.discord_voice import DiscordVoiceDriver
from bot.playback.manager import PlaybackManager
from bot.playback.models import OperationResult, QueueItem, SessionEvent, SessionState
from bot.playback.session import AudioSlotManager, PlaybackSession
from bot.sources.manager import SourceManager
from bot.sources.soundcloud import SoundCloudClient
from bot.sources.youtube import YouTubeClient
from bot.storage import Storage

log = logging.getLogger(__name__)


class MusicBot(commands.Bot):
    def __init__(self, config: Config):
        intents = discord.Intents(guilds=True, voice_states=True)
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.config = config
        self.storage = Storage(config.database_path)
        self.sources = SourceManager(SoundCloudClient(), import_limit=config.import_limit, youtube=YouTubeClient())
        self.slots = AudioSlotManager(config.audio_slots)
        self.playback = PlaybackManager(
            self.sources,
            self.slots,
            lambda channel: DiscordVoiceDriver(channel, config.ffmpeg_executable),
            queue_limit=config.queue_limit,
            idle_disconnect_seconds=config.idle_disconnect_seconds,
            paused_release_seconds=config.paused_release_seconds,
            event_handler=self._handle_session_event,
        )
        self.http_session: aiohttp.ClientSession | None = None
        self.banner_renderer = BannerRenderer()
        self.panels: dict[int, PanelController] = {}

    async def setup_hook(self) -> None:
        await self.storage.connect()
        self.http_session = aiohttp.ClientSession()
        self.banner_renderer.session = self.http_session
        from bot.discord_ui.library_commands import LibraryCog
        from bot.discord_ui.music_commands import MusicCog

        await self.add_cog(MusicCog(self))
        await self.add_cog(LibraryCog(self))
        if self.config.allowed_guilds:
            for guild_id in self.config.allowed_guilds:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def close(self) -> None:
        await self.playback.close()
        await self.sources.close()
        if self.banner_renderer is not None:
            await self.banner_renderer.close()
        if self.http_session is not None and not self.http_session.closed:
            await self.http_session.close()
        await self.storage.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in to Discord")

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if self.user is not None and member.id == self.user.id and after.channel is None:
            session = self.playback.get(member.guild.id)
            if session is not None and session.state is not SessionState.ENDED:
                log.warning("Discord removed voice in guild %s during %s", member.guild.id, session.state)
                await session.end_session("Disconnected from voice. Run `/play` to start a new session.")
            return
        session = self.playback.get(member.guild.id)
        if session is None:
            return
        channel = self.get_channel(session.voice_channel_id)
        if channel is None:
            await session.end_session("The voice channel no longer exists")
            return
        listeners = sum(1 for voice_member in channel.members if not voice_member.bot)
        await session.set_listener_count(listeners)

    async def _handle_session_event(self, session: PlaybackSession, event: SessionEvent) -> None:
        guild_id = session.guild_id
        if event.type in {"ended", "stopped"}:
            panel = self.panels.get(guild_id)
            if panel is not None and panel.session is session:
                self.panels.pop(guild_id)
                title = "Music stopped" if event.type == "stopped" else "Playback ended"
                await self._finish_panel(panel, event.message or "Playback session ended.", title=title)
            return
        if self.playback.get(guild_id) is not session or session.state is SessionState.ENDED:
            return
        if event.type not in {"queued", "volume", "removed", "moved", "shuffled", "loop"}:
            log.info("guild %s playback event %s: %s", guild_id, event.type, event.message)
        show_banner = event.type == "started" and event.generation == session.generation
        await self.refresh_panel(session, regenerate_banner=show_banner)

    async def refresh_panel(self, session: PlaybackSession, *, regenerate_banner: bool = False) -> None:
        panel = await self.get_panel(session)
        if panel is None:
            return
        try:
            await panel.refresh(session, regenerate_banner=regenerate_banner)
        except discord.HTTPException as exc:
            log.warning(
                "Now Playing update failed in channel %s (HTTP %s, Discord code %s)",
                panel.channel.id,
                exc.status,
                exc.code,
            )

    async def _finish_panel(self, panel: PanelController, message: str, *, title: str) -> None:
        try:
            await panel.finish(message, title=title)
        except discord.HTTPException as exc:
            log.warning("Could not close Now Playing in channel %s (HTTP %s)", panel.channel.id, exc.status)

    async def get_panel(self, session: PlaybackSession) -> PanelController | None:
        settings = await self.storage.get_guild_settings(session.guild_id)
        if (
            settings.text_channel_id is None
            or self.playback.get(session.guild_id) is not session
            or session.state is SessionState.ENDED
        ):
            return None
        channel = self.get_channel(settings.text_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        panel = self.panels.get(session.guild_id)
        if panel is None or panel.session is not session or panel.channel.id != channel.id:
            replacement = PanelController(self, session.guild_id, channel, session)
            self.panels[session.guild_id] = replacement
            if panel is not None:
                await self._finish_panel(panel, "This Now Playing panel has been replaced.", title="Player moved")
            if self.panels.get(session.guild_id) is not replacement:
                return None
            return replacement
        return panel

    async def send_ephemeral(self, interaction: discord.Interaction, content: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
        else:
            await interaction.response.send_message(content, ephemeral=True)

    def guild_allowed(self, guild_id: int) -> bool:
        return not self.config.allowed_guilds or guild_id in self.config.allowed_guilds

    async def require_allowed_guild(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await self.send_ephemeral(interaction, "Use this command inside a Discord server.")
            return False
        if not self.guild_allowed(interaction.guild.id):
            await self.send_ephemeral(interaction, "This server is not allowed to use the bot.")
            return False
        return True

    async def check_music_channel(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return None, "Use this command inside a Discord server."
        if not self.guild_allowed(interaction.guild.id):
            return None, "This server is not allowed to use the bot."
        settings = await self.storage.get_guild_settings(interaction.guild.id)
        if settings.text_channel_id is None or not settings.voice_channel_ids:
            return None, "Ask a server administrator to run `/setup` to choose the music channels."
        if interaction.channel_id != settings.text_channel_id:
            channel = interaction.guild.get_channel(settings.text_channel_id)
            label = channel.mention if channel is not None else "the configured music channel"
            return None, f"Use music commands in {label}."
        return settings, None

    async def require_music_channel(self, interaction: discord.Interaction):
        settings, error = await self.check_music_channel(interaction)
        if error is not None:
            await self.send_ephemeral(interaction, error)
            return None
        return settings

    async def validate_voice(self, interaction: discord.Interaction, session: PlaybackSession) -> bool:
        voice_state = getattr(interaction.user, "voice", None)
        channel = voice_state.channel if voice_state is not None else None
        if channel is None or channel.id != session.voice_channel_id:
            await self.send_ephemeral(interaction, "Join the bot's voice channel to control playback.")
            return False
        return True

    async def enqueue_tracks(self, interaction: discord.Interaction, tracks) -> OperationResult:
        settings, error = await self.check_music_channel(interaction)
        if settings is None:
            return OperationResult(False, error or "Music playback is not configured for this server")
        voice_state = getattr(interaction.user, "voice", None)
        voice_channel = voice_state.channel if voice_state is not None else None
        if voice_channel is None:
            return OperationResult(False, "Join an allowed voice channel before requesting music")
        if voice_channel.id not in settings.voice_channel_ids:
            return OperationResult(False, "This voice channel is not allowed for music playback")
        items = [
            QueueItem(
                track=track,
                requested_by_id=interaction.user.id,
                requested_by_name=interaction.user.display_name,
            )
            for track in tracks
        ]
        volume = await self.storage.get_volume(interaction.guild.id)
        try:
            return await self.playback.enqueue(interaction.guild.id, voice_channel, items, volume)
        except RuntimeError:
            session = self.playback.get(interaction.guild.id)
            channel = self.get_channel(session.voice_channel_id) if session is not None else None
            label = channel.mention if channel is not None else "another voice channel"
            return OperationResult(False, f"The bot is already playing in {label} on this server")

    def queue_space(self, guild_id: int) -> int:
        session = self.playback.get(guild_id)
        if session is None or session.state is SessionState.ENDED:
            return self.config.queue_limit
        return max(0, session.queue_limit - len(session.queue))
