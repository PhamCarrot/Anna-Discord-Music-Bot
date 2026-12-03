from collections.abc import Awaitable, Callable
from typing import Any

from bot.playback.models import OperationResult, QueueItem, SessionEvent, SessionState
from bot.playback.session import AudioSlotManager, PlaybackSession
from bot.sources.manager import SourceManager

DriverFactory = Callable[[Any], Any]
ManagerEventHandler = Callable[[PlaybackSession, SessionEvent], Awaitable[None]]


class PlaybackManager:
    def __init__(
        self,
        sources: SourceManager,
        slots: AudioSlotManager,
        driver_factory: DriverFactory,
        queue_limit: int = 100,
        idle_disconnect_seconds: int = 120,
        paused_release_seconds: int = 300,
        event_handler: ManagerEventHandler | None = None,
    ):
        self.sources = sources
        self.slots = slots
        self.driver_factory = driver_factory
        self.queue_limit = queue_limit
        self.idle_disconnect_seconds = idle_disconnect_seconds
        self.paused_release_seconds = paused_release_seconds
        self.event_handler = event_handler
        self.sessions: dict[int, PlaybackSession] = {}

    def get(self, guild_id: int) -> PlaybackSession | None:
        return self.sessions.get(guild_id)

    async def ensure_session(self, guild_id: int, voice_channel: Any, volume: int) -> tuple[PlaybackSession, bool]:
        while (existing := self.sessions.get(guild_id)) is not None:
            if existing.state is SessionState.ENDED:
                await existing.close()
            elif existing.voice_channel_id == voice_channel.id:
                return existing, False
            elif existing.current is None and not existing.queue and existing.state is SessionState.WAITING:
                await existing.end_session("The bot moved to another voice channel")
            else:
                raise RuntimeError("The bot is already playing in another voice channel")
            if self.sessions.get(guild_id) is existing:
                self.sessions.pop(guild_id)

        async def forward_event(event: SessionEvent) -> None:
            if self.event_handler is not None:
                await self.event_handler(session, event)

        driver = self.driver_factory(voice_channel)
        session = PlaybackSession(
            guild_id=guild_id,
            voice_channel_id=voice_channel.id,
            driver=driver,
            sources=self.sources,
            slots=self.slots,
            volume=volume,
            queue_limit=self.queue_limit,
            idle_disconnect_seconds=self.idle_disconnect_seconds,
            paused_release_seconds=self.paused_release_seconds,
            on_event=forward_event,
        )
        self.sessions[guild_id] = session
        return session, True

    async def enqueue(self, guild_id: int, voice_channel: Any, items: list[QueueItem], volume: int) -> OperationResult:
        session, _created = await self.ensure_session(guild_id, voice_channel, volume)
        return await session.enqueue(items)

    async def stop_and_remove(self, guild_id: int) -> OperationResult:
        session = self.sessions.get(guild_id)
        if session is None:
            return OperationResult(False, "There is no active playback session")
        result = await session.stop()
        if result.ok and self.sessions.get(guild_id) is session:
            self.sessions.pop(guild_id)
        return result

    async def cleanup_finished(self) -> None:
        for guild_id, session in list(self.sessions.items()):
            if session.state is SessionState.ENDED:
                await session.close()
                self.sessions.pop(guild_id, None)

    async def retire_voice(self, guild_id: int) -> None:
        session = self.sessions.get(guild_id)
        if session is not None:
            await session.retire_after_queue()

    async def close(self) -> None:
        for session in list(self.sessions.values()):
            await session.end_session("The bot is shutting down")
            await session.close()
        self.sessions.clear()
