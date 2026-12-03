import asyncio
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress

from bot.models import ErrorReason, SourceError, reason_text
from bot.playback.models import (
    ActivePlayback,
    LoopMode,
    OperationResult,
    QueueItem,
    SessionEvent,
    SessionState,
    VoiceDriver,
)
from bot.sources.manager import SourceManager


class AudioSlotManager:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self._used = 0

    @property
    def used(self) -> int:
        return self._used

    @property
    def available(self) -> int:
        return self.capacity - self._used

    def try_acquire(self) -> bool:
        if self._used >= self.capacity:
            return False
        self._used += 1
        return True

    def release(self) -> None:
        if self._used > 0:
            self._used -= 1


EventCallback = Callable[[SessionEvent], Awaitable[None]]


class PlaybackSession:
    def __init__(
        self,
        guild_id: int,
        voice_channel_id: int,
        driver: VoiceDriver,
        sources: SourceManager,
        slots: AudioSlotManager,
        volume: int = 100,
        queue_limit: int = 100,
        idle_disconnect_seconds: int = 120,
        paused_release_seconds: int = 300,
        on_event: EventCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self.driver = driver
        self.sources = sources
        self.slots = slots
        self.volume = volume
        self.queue_limit = queue_limit
        self.idle_disconnect_seconds = idle_disconnect_seconds
        self.paused_release_seconds = paused_release_seconds
        self.on_event = on_event
        self.clock = clock
        self.state = SessionState.IDLE
        self.loop_mode = LoopMode.OFF
        self.queue: deque[QueueItem] = deque()
        self.history: list[QueueItem] = []
        self.current: ActivePlayback | None = None
        self.last_playback_error: str | None = None
        self.accepting_new_tracks = True
        self.listener_count = 1
        self._state_lock = asyncio.Lock()
        self._voice_lock = asyncio.Lock()
        self._control_lock = asyncio.Lock()
        self._generation = 0
        self._open_task: asyncio.Task[None] | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._pause_release_task: asyncio.Task[None] | None = None
        self._event_tasks: set[asyncio.Task[None]] = set()
        self._loop = asyncio.get_running_loop()
        self.driver.set_end_callback(self._driver_end_callback)

    @property
    def generation(self) -> int:
        return self._generation

    def _driver_end_callback(self, generation: int, error: Exception | None) -> None:
        def schedule() -> None:
            task = asyncio.create_task(self.handle_driver_end(generation, error))
            self._event_tasks.add(task)
            task.add_done_callback(self._event_tasks.discard)

        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(schedule)

    def _emit(self, event_type: str, message: str = "", item: QueueItem | None = None, **data: object) -> None:
        if self.on_event is None:
            return
        event = SessionEvent(event_type, message, item, self._generation, data)

        async def send() -> None:
            with suppress(Exception):
                await self.on_event(event)

        task = asyncio.create_task(send())
        self._event_tasks.add(task)
        task.add_done_callback(self._event_tasks.discard)

    def _release_slot(self, active: ActivePlayback | None) -> None:
        if active is not None and active.slot_acquired:
            active.slot_acquired = False
            self.slots.release()

    def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _cancel_idle_locked(self) -> None:
        self._cancel_task(self._idle_task)
        self._idle_task = None

    def _cancel_pause_release_locked(self) -> None:
        self._cancel_task(self._pause_release_task)
        self._pause_release_task = None

    def _schedule_playback_locked(self, item: QueueItem, position: float = 0.0, start_paused: bool = False) -> None:
        self._cancel_idle_locked()
        self._cancel_pause_release_locked()
        self._generation += 1
        active = ActivePlayback(item, self._generation, base_position=max(0.0, position), start_paused=start_paused)
        self.current = active
        self.state = SessionState.OPENING
        self._open_task = asyncio.create_task(self._open_and_play(active))
        self._emit("opening", "Opening the stream", item)

    def _schedule_idle_locked(self) -> None:
        self._cancel_idle_locked()
        self._idle_task = asyncio.create_task(self._idle_timeout())

    async def _idle_timeout(self) -> None:
        try:
            await asyncio.sleep(self.idle_disconnect_seconds)
            async with self._state_lock:
                if self.state is not SessionState.WAITING or self.current is not None or self.queue:
                    return
            await self.end_session("The idle timer expired")
        except asyncio.CancelledError:
            raise

    def _advance_locked(self) -> bool:
        if self.queue:
            item = self.queue.popleft()
            self._schedule_playback_locked(item)
            return False
        self.current = None
        if self.listener_count > 0 and self.accepting_new_tracks:
            self.state = SessionState.WAITING
            self._schedule_idle_locked()
            self._emit("waiting", "The queue is empty. Waiting for tracks.")
        else:
            self.state = SessionState.ENDED
            self._emit("ended", "The queue is empty and no listeners remain")
        return self.state is SessionState.ENDED

    async def enqueue(self, items: list[QueueItem]) -> OperationResult:
        if not items:
            return OperationResult(False, "There are no playable tracks to add")
        async with self._state_lock:
            if self.state is SessionState.ENDED:
                return OperationResult(False, "This playback session has ended")
            if not self.accepting_new_tracks:
                return OperationResult(False, "This session is finishing its queue and cannot accept new tracks")
            capacity = max(0, self.queue_limit - len(self.queue))
            accepted = items[:capacity]
            skipped = len(items) - len(accepted)
            if not accepted:
                return OperationResult(False, f"The queue already has {self.queue_limit} tracks")
            self.queue.extend(accepted)
            self._cancel_idle_locked()
            if self.current is None:
                self._advance_locked()
            self._emit("queued", f"Added {len(accepted)} to the queue", accepted[0], count=len(accepted))
        message = f"Added {len(accepted)} to the queue"
        if skipped:
            message += f". Skipped {skipped} because the queue is full"
        return OperationResult(True, message, {"accepted": len(accepted), "skipped": skipped})

    async def pause(self) -> OperationResult:
        async with self._control_lock, self._state_lock:
            active = self.current
            if self.state is not SessionState.PLAYING or active is None or active.resource_released:
                return OperationResult(False, "There is no track to pause")
            if not self.driver.pause():
                return OperationResult(False, "Could not pause the current track")
            active.paused_at = self.clock()
            self.state = SessionState.PAUSED
            self._pause_release_task = asyncio.create_task(self._release_paused_after_delay(active))
            self._emit("paused", "Paused", active.item)
            return OperationResult(True, "Paused")

    async def resume(self) -> OperationResult:
        async with self._control_lock, self._state_lock:
            active = self.current
            if self.state is not SessionState.PAUSED or active is None:
                return OperationResult(False, "There is no paused track to resume")
            if active.resource_released:
                if self.slots.available <= 0:
                    return OperationResult(False, "All playback slots are busy. Try again later.")
                position = active.position(self.clock())
                item = active.item
                self._generation += 1
                self.current = None
                self._schedule_playback_locked(item, position, False)
                self._emit("resumed", "Reopening the stream to resume playback", item)
                return OperationResult(True, "Reopening the stream to resume playback")
            if not self.driver.resume():
                return OperationResult(False, "Could not resume the current track")
            now = self.clock()
            if active.paused_at is not None:
                active.paused_total += max(0.0, now - active.paused_at)
            active.paused_at = None
            self.state = SessionState.PLAYING
            self._cancel_pause_release_locked()
            self._emit("resumed", "Resumed", active.item)
            return OperationResult(True, "Resumed")

    async def _release_paused_after_delay(self, active: ActivePlayback) -> None:
        try:
            await asyncio.sleep(self.paused_release_seconds)
            async with self._control_lock:
                async with self._state_lock:
                    if self.current is not active or self.state is not SessionState.PAUSED:
                        return
                    position = active.position(self.clock())
                    active.base_position = position
                    active.started_at = None
                    active.paused_total = 0.0
                    active.resource_released = True
                async with self._voice_lock:
                    await self.driver.stop()
                    self._release_slot(active)
                self._emit("paused_resource_released", "Released the stream while playback was paused", active.item)
        except asyncio.CancelledError:
            raise

    async def _invalidate_active(self) -> ActivePlayback | None:
        async with self._state_lock:
            active = self.current
            self._generation += 1
            task = self._open_task
            if task is not None and not task.done():
                task.cancel()
        if task is not None and task is not asyncio.current_task():
            with suppress(asyncio.CancelledError):
                await task
        async with self._voice_lock:
            await self.driver.stop()
            self._release_slot(active)
        return active

    async def next_track(self, expected_generation: int | None = None) -> OperationResult:
        requested_generation = self._generation if expected_generation is None else expected_generation
        async with self._control_lock:
            if self._generation != requested_generation:
                return OperationResult(False, "The track changed before the skip request was handled")
            async with self._state_lock:
                active = self.current
                if active is None:
                    return OperationResult(False, "There is no track to skip")
                skipped = active.item
            invalidated = await self._invalidate_active()
            async with self._state_lock:
                if invalidated is not active:
                    return OperationResult(False, "The track has changed")
                self.current = None
                self._remember_history(skipped)
                should_disconnect = self._advance_locked()
                self._emit("next", "Skipped the track", skipped)
            if should_disconnect:
                await self.driver.disconnect()
            return OperationResult(True, "Skipped the track")

    async def previous_track(self) -> OperationResult:
        position = self.position_seconds()
        if self.current is not None and position >= 5:
            return await self.seek(0)
        async with self._control_lock:
            async with self._state_lock:
                if not self.history:
                    return OperationResult(False, "This session has no previous track")
                active = self.current
            invalidated = await self._invalidate_active()
            async with self._state_lock:
                if active is not None and invalidated is active:
                    self.queue.appendleft(active.item)
                item = self.history.pop()
                self.current = None
                self._schedule_playback_locked(item)
                self._emit("previous", "Opening the previous track", item)
            return OperationResult(True, "Opening the previous track")

    async def seek(self, seconds: float) -> OperationResult:
        if seconds < 0:
            return OperationResult(False, "Invalid seek position")
        async with self._control_lock:
            async with self._state_lock:
                active = self.current
                if active is None or self.state not in {
                    SessionState.OPENING,
                    SessionState.PLAYING,
                    SessionState.PAUSED,
                }:
                    return OperationResult(False, "There is no track you can seek in")
                duration = active.item.track.duration_seconds
                if duration is not None and seconds > duration:
                    return OperationResult(False, "The seek position is past the end of the track")
                item = active.item
                start_paused = self.state is SessionState.PAUSED
            invalidated = await self._invalidate_active()
            async with self._state_lock:
                if invalidated is not active:
                    return OperationResult(False, "The track has changed")
                self.current = None
                self._schedule_playback_locked(item, seconds, start_paused)
                self._emit("seek", f"Seeking to {int(seconds)} seconds", item, position=seconds)
            return OperationResult(True, "Seeking")

    async def stop(self) -> OperationResult:
        async with self._control_lock:
            await self._invalidate_active()
            async with self._state_lock:
                self.queue.clear()
                self.history.clear()
                self.last_playback_error = None
                self.current = None
                self.state = SessionState.ENDED
                self._cancel_idle_locked()
                self._cancel_pause_release_locked()
                self._emit("stopped", "Stopped playback and cleared the queue")
            await self.driver.disconnect()
            return OperationResult(True, "Stopped playback and cleared the queue")

    async def end_session(self, reason: str) -> None:
        async with self._control_lock:
            async with self._state_lock:
                if self.state is SessionState.ENDED:
                    return
                self.state = SessionState.ENDED
                self._generation += 1
                self._cancel_task(self._open_task)
                self._cancel_idle_locked()
                self._cancel_pause_release_locked()
                active = self.current
                self.current = None
                self._emit("ended", reason)
            async with self._voice_lock:
                await self.driver.stop()
                self._release_slot(active)
                await self.driver.disconnect()

    async def retire_after_queue(self) -> None:
        async with self._state_lock:
            self.accepting_new_tracks = False
            self.loop_mode = LoopMode.OFF
            should_end = self.current is None and not self.queue
            self._emit("retiring", "This voice channel was removed. The bot will finish the current queue.")
        if should_end:
            await self.end_session("This voice channel was removed and the queue is empty")

    async def set_listener_count(self, count: int) -> None:
        async with self._state_lock:
            self.listener_count = max(0, count)
            should_end = (
                count == 0 and self.current is None and not self.queue and self.state is SessionState.WAITING
            )
        if should_end:
            await self.end_session("No listeners remain in the voice channel")

    async def set_loop(self, mode: LoopMode) -> OperationResult:
        async with self._state_lock:
            if not self.accepting_new_tracks and mode is not LoopMode.OFF:
                return OperationResult(False, "This session is finishing its queue and cannot loop")
            self.loop_mode = mode
            self._emit("loop", f"Loop: {mode.value}")
        return OperationResult(True, f"Loop mode: {mode.value}")

    async def shuffle(self) -> OperationResult:
        async with self._state_lock:
            if len(self.queue) < 2:
                return OperationResult(False, "Add at least two tracks to shuffle the queue")
            items = list(self.queue)
            random.SystemRandom().shuffle(items)
            self.queue.clear()
            self.queue.extend(items)
            self._emit("shuffled", "Shuffled the queue")
        return OperationResult(True, "Shuffled the queue")

    def _find_item(self, item_id_prefix: str) -> QueueItem | None:
        matches = [item for item in self.queue if item.item_id.startswith(item_id_prefix)]
        return matches[0] if len(matches) == 1 else None

    async def remove(self, item_id_prefix: str) -> OperationResult:
        async with self._state_lock:
            item = self._find_item(item_id_prefix)
            if item is None:
                return OperationResult(False, "The ID does not match a single queue entry")
            self.queue.remove(item)
            self._emit("removed", "Removed the entry from the queue", item)
        return OperationResult(True, f"Removed {item.track.title}")

    async def move(self, item_id_prefix: str, target_position: int) -> OperationResult:
        if target_position < 1:
            return OperationResult(False, "The target position must be at least 1")
        async with self._state_lock:
            item = self._find_item(item_id_prefix)
            if item is None:
                return OperationResult(False, "The ID does not match a single queue entry")
            if target_position > len(self.queue):
                return OperationResult(False, "The target position is past the end of the queue")
            self.queue.remove(item)
            self.queue.insert(target_position - 1, item)
            self._emit("moved", "Moved the queue entry", item, position=target_position)
        return OperationResult(True, f"Moved {item.track.title} to position {target_position}")

    async def set_volume(self, volume: int) -> OperationResult:
        if volume < 0 or volume > 100:
            return OperationResult(False, "Volume must be between 0 and 100")
        async with self._state_lock:
            self.volume = volume
            self.driver.set_volume(volume)
            self._emit("volume", f"Volume: {volume}%", volume=volume)
        return OperationResult(True, f"Set volume to {volume}%")

    def _remember_history(self, item: QueueItem) -> None:
        self.history.append(item)
        if len(self.history) > 50:
            del self.history[: len(self.history) - 50]

    def position_seconds(self) -> float:
        active = self.current
        if active is None:
            return 0.0
        return active.position(self.clock())

    def snapshot(self) -> dict[str, object]:
        active = self.current
        return {
            "state": self.state.value,
            "loop": self.loop_mode.value,
            "current": active.item if active else None,
            "queue": list(self.queue),
            "volume": self.volume,
            "accepting": self.accepting_new_tracks,
            "last_playback_error": self.last_playback_error,
        }

    async def handle_driver_end(self, generation: int, error: Exception | None) -> None:
        async with self._control_lock:
            async with self._state_lock:
                active = self.current
                if active is None or active.generation != generation or self.state is SessionState.ENDED:
                    return
                item = active.item
                position = active.position(self.clock())
            async with self._voice_lock:
                await self.driver.stop()
                self._release_slot(active)
            async with self._state_lock:
                if self.current is not active:
                    return
                self.current = None
                should_disconnect = False
                if error is not None and item.attempts < 1:
                    item.attempts += 1
                    self._emit(
                        "retrying",
                        "Playback failed. Retrying once.",
                        item,
                        error=type(error).__name__,
                    )
                    self._schedule_playback_locked(item, position)
                else:
                    if error is None:
                        self._remember_history(item)
                        if self.accepting_new_tracks and self.loop_mode is LoopMode.TRACK:
                            self._schedule_playback_locked(item)
                            return
                        if self.accepting_new_tracks and self.loop_mode is LoopMode.QUEUE:
                            self.queue.append(item)
                    elif error is not None:
                        if isinstance(error, SourceError):
                            self.last_playback_error = error.message
                        elif isinstance(error, ConnectionError):
                            self.last_playback_error = "The Discord voice connection was lost."
                        else:
                            self.last_playback_error = "Skipped a track that could not be played."
                        self._emit(
                            "track_error",
                            self.last_playback_error,
                            item,
                            error=type(error).__name__,
                        )
                    should_disconnect = self._advance_locked()
            if should_disconnect:
                await self.driver.disconnect()

    async def _open_stream_with_retry(self, item: QueueItem):
        last_error: SourceError | None = None
        for attempt in range(2):
            try:
                return await self.sources.open_stream(item.track)
            except SourceError as exc:
                last_error = exc
                if exc.reason not in {ErrorReason.NETWORK, ErrorReason.TIMEOUT} or attempt == 1:
                    raise
                await asyncio.sleep(1)
        if last_error is not None:
            raise last_error
        raise SourceError(ErrorReason.UNKNOWN, "Could not open the stream")

    async def _open_and_play(self, active: ActivePlayback) -> None:
        keep_slot = False
        try:
            if not self.slots.try_acquire():
                raise SourceError(ErrorReason.CAPACITY, "All playback slots are busy")
            active.slot_acquired = True
            stream = await self._open_stream_with_retry(active.item)
            if active.base_position > 0 and not stream.seekable:
                raise SourceError(ErrorReason.UNSUPPORTED_TYPE, "Seeking is unavailable for this stream")
            async with self._state_lock:
                current = self.current is active and active.generation == self._generation
            if not current:
                return
            async with self._voice_lock:
                async with self._state_lock:
                    current = self.current is active and active.generation == self._generation
                if not current:
                    return
                await self.driver.connect()
                await self.driver.play(stream, active.generation, active.base_position, self.volume)
                async with self._state_lock:
                    if self.current is not active or active.generation != self._generation:
                        return
                    now = self.clock()
                    active.started_at = now
                    active.paused_total = 0.0
                    active.resource_released = False
                    self.last_playback_error = None
                    if active.start_paused:
                        self.driver.pause()
                        active.paused_at = now
                        self.state = SessionState.PAUSED
                        self._pause_release_task = asyncio.create_task(self._release_paused_after_delay(active))
                    else:
                        active.paused_at = None
                        self.state = SessionState.PLAYING
                    keep_slot = True
                    self._emit("started", "Playback started", active.item)
        except asyncio.CancelledError:
            raise
        except SourceError as exc:
            await self._handle_open_failure(active, exc)
        except Exception as exc:
            await self._handle_open_failure(
                active,
                SourceError(ErrorReason.DECODER, f"Decoder or voice startup failed: {type(exc).__name__}"),
            )
        finally:
            if not keep_slot:
                self._release_slot(active)

    async def _handle_open_failure(self, active: ActivePlayback, error: SourceError) -> None:
        async with self._control_lock:
            async with self._state_lock:
                if self.current is not active or active.generation != self._generation:
                    return
                item = active.item
                self.current = None
                if error.reason is ErrorReason.CAPACITY:
                    self.queue.appendleft(item)
                    self.state = SessionState.WAITING
                    self._emit("capacity_full", reason_text(error.reason), item)
                    return
                self.last_playback_error = reason_text(error.reason)
                self._emit("track_error", self.last_playback_error, item, error=error.message)
                should_disconnect = self._advance_locked()
            if should_disconnect:
                await self.driver.disconnect()

    async def close(self) -> None:
        self._cancel_task(self._open_task)
        self._cancel_task(self._idle_task)
        self._cancel_task(self._pause_release_task)
        if self._event_tasks:
            await asyncio.gather(*self._event_tasks, return_exceptions=True)
