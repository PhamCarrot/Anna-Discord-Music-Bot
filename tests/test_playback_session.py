import asyncio

import pytest

from bot.models import SourceKind, StreamDescriptor, TrackReference
from bot.playback.models import LoopMode, QueueItem, SessionState
from bot.playback.session import AudioSlotManager, PlaybackSession


class MutableClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeSourceManager:
    def __init__(self, delay=0.0):
        self.delay = delay
        self.opened = []

    async def open_stream(self, track):
        self.opened.append(track.external_id)
        if self.delay:
            await asyncio.sleep(self.delay)
        return StreamDescriptor(url=f"fake://{track.external_id}", protocol="hls", seekable=True)


class FakeDriver:
    def __init__(self):
        self.end_callback = None
        self.connected = False
        self.playing = False
        self.paused = False
        self.disconnected = False
        self.stop_count = 0
        self.plays = []
        self.current_generation = None
        self.volume = 100

    def set_end_callback(self, callback):
        self.end_callback = callback

    async def connect(self):
        self.connected = True

    async def play(self, stream, generation, seek_seconds, volume):
        await asyncio.sleep(0)
        self.playing = True
        self.paused = False
        self.current_generation = generation
        self.volume = volume
        self.plays.append((stream.url, generation, seek_seconds, volume))

    def pause(self):
        if not self.playing or self.paused:
            return False
        self.paused = True
        return True

    def resume(self):
        if not self.paused:
            return False
        self.paused = False
        return True

    def set_volume(self, volume):
        self.volume = volume

    async def stop(self):
        self.stop_count += 1
        self.playing = False
        self.paused = False

    async def disconnect(self):
        self.disconnected = True
        self.connected = False

    def finish(self, error=None):
        if self.end_callback is not None and self.current_generation is not None:
            self.end_callback(self.current_generation, error)


class EventCollector:
    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)


def track(title="song", duration=180, external_id=None):
    external_id = external_id or f"soundcloud:tracks:{title}"
    return TrackReference(
        source=SourceKind.SOUNDCLOUD,
        external_id=external_id,
        url=f"https://soundcloud.test/{title}",
        title=title,
        artist="artist",
        duration_seconds=duration,
    )


def item(title="song", duration=180, external_id=None):
    return QueueItem(track(title, duration, external_id), 42, "requester")


def make_session(slot_capacity=1, source=None, clock=None, **kwargs):
    slots = AudioSlotManager(slot_capacity)
    driver = FakeDriver()
    events = EventCollector()
    session = PlaybackSession(
        guild_id=1,
        voice_channel_id=2,
        driver=driver,
        sources=source or FakeSourceManager(),
        slots=slots,
        on_event=events,
        clock=clock or MutableClock(),
        idle_disconnect_seconds=60,
        paused_release_seconds=1,
        **kwargs,
    )
    return session, driver, slots, events


async def wait_for(predicate, timeout_seconds=2.0):
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for the condition")


@pytest.mark.asyncio
async def test_enqueue_starts_first_track_and_eof_moves_to_waiting():
    session, driver, slots, _events = make_session()
    result = await session.enqueue([item("a")])
    assert result.ok
    await wait_for(lambda: session.state is SessionState.PLAYING)
    assert driver.connected
    assert len(driver.plays) == 1
    assert slots.used == 1
    generation = driver.current_generation
    driver.finish()
    await wait_for(lambda: session.state is SessionState.WAITING)
    assert slots.used == 0
    assert session.current is None
    assert generation is not None
    await session.close()


@pytest.mark.asyncio
async def test_manual_next_ignores_stale_eof_and_moves_exactly_once():
    session, driver, slots, _events = make_session()
    first = item("a")
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    old_generation = driver.current_generation
    result = await session.next_track(expected_generation=old_generation)
    assert result.ok
    await wait_for(
        lambda: session.current is not None and session.current.item is second and session.state is SessionState.PLAYING
    )
    session._driver_end_callback(old_generation, None)
    await asyncio.sleep(0.08)
    assert session.current is not None
    assert session.current.item is second
    assert len(driver.plays) == 2
    assert slots.used == 1
    await session.close()


@pytest.mark.asyncio
async def test_next_which_arrived_before_eof_does_not_skip_new_track_after_eof_wins():
    session, driver, _slots, _events = make_session()
    first = item("a")
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    old_generation = driver.current_generation
    await session.handle_driver_end(old_generation, None)
    await wait_for(
        lambda: session.current is not None and session.current.item is second and session.state is SessionState.PLAYING
    )
    result = await session.next_track(expected_generation=old_generation)
    assert not result.ok
    assert session.current.item is second
    await session.close()


@pytest.mark.asyncio
async def test_stop_during_slow_lookup_cancels_open_and_releases_slot():
    source = FakeSourceManager(delay=10)
    session, driver, slots, _events = make_session(source=source)
    await session.enqueue([item("a")])
    await wait_for(lambda: session.state is SessionState.OPENING)
    result = await session.stop()
    assert result.ok
    assert session.state is SessionState.ENDED
    assert slots.used == 0
    assert driver.disconnected
    await session.close()


@pytest.mark.asyncio
async def test_seek_restarts_same_item_and_stale_eof_does_not_advance():
    session, driver, _slots, _events = make_session()
    first = item("a", duration=120)
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    old_generation = driver.current_generation
    result = await session.seek(30)
    assert result.ok
    await wait_for(lambda: len(driver.plays) == 2 and session.state is SessionState.PLAYING)
    assert driver.plays[-1][2] == 30
    session._driver_end_callback(old_generation, None)
    await asyncio.sleep(0.08)
    assert session.current.item is first
    assert len(driver.plays) == 2
    await session.close()


@pytest.mark.asyncio
async def test_loop_track_replays_and_manual_next_breaks_manual_skip_requeue():
    session, driver, _slots, _events = make_session()
    first = item("a")
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.set_loop(LoopMode.TRACK)
    generation = driver.current_generation
    await session.handle_driver_end(generation, None)
    await wait_for(lambda: len(driver.plays) == 2 and session.state is SessionState.PLAYING)
    assert session.current.item is first
    result = await session.next_track()
    assert result.ok
    await wait_for(
        lambda: session.current is not None and session.current.item is second and session.state is SessionState.PLAYING
    )
    assert len(driver.plays) == 3
    await session.close()


@pytest.mark.asyncio
async def test_loop_queue_returns_finished_item_to_end():
    session, driver, _slots, _events = make_session()
    first = item("a")
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.set_loop(LoopMode.QUEUE)
    await session.handle_driver_end(driver.current_generation, None)
    await wait_for(
        lambda: session.current is not None and session.current.item is second and session.state is SessionState.PLAYING
    )
    assert list(session.queue)[0] is first
    await session.close()


@pytest.mark.asyncio
async def test_previous_below_five_seconds_returns_prior_item_and_requeues_current():
    clock = MutableClock()
    session, driver, _slots, _events = make_session(clock=clock)
    first = item("a")
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.handle_driver_end(driver.current_generation, None)
    await wait_for(
        lambda: session.current is not None and session.current.item is second and session.state is SessionState.PLAYING
    )
    clock.now += 2
    result = await session.previous_track()
    assert result.ok
    await wait_for(
        lambda: session.current is not None and session.current.item is first and session.state is SessionState.PLAYING
    )
    assert list(session.queue)[0] is second
    await session.close()


@pytest.mark.asyncio
async def test_previous_after_five_seconds_restarts_current():
    clock = MutableClock()
    session, driver, _slots, _events = make_session(clock=clock)
    first = item("a", duration=120)
    await session.enqueue([first])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    clock.now += 6
    result = await session.previous_track()
    assert result.ok
    await wait_for(lambda: len(driver.plays) == 2)
    assert driver.plays[-1][2] == 0
    assert session.current.item is first
    await session.close()


@pytest.mark.asyncio
async def test_remove_move_shuffle_use_stable_item_ids():
    session, _driver, _slots, _events = make_session()
    first = item("a")
    second = item("b")
    third = item("c")
    await session.enqueue([first, second, third])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    assert len(session.queue) == 2
    result = await session.move(third.item_id[:8], 1)
    assert result.ok
    assert list(session.queue)[0] is third
    result = await session.remove(third.item_id[:8])
    assert result.ok
    assert third not in session.queue
    await session.close()


@pytest.mark.asyncio
async def test_pause_resume_position_and_release_restart():
    clock = MutableClock()
    session, driver, slots, _events = make_session(clock=clock)
    await session.enqueue([item("a", duration=120)])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    clock.now += 10
    assert await session.pause()
    position = session.position_seconds()
    assert 9.5 < position < 10.5
    await asyncio.sleep(1.05)
    await wait_for(lambda: slots.used == 0)
    assert session.current.resource_released
    clock.now += 30
    result = await session.resume()
    assert result.ok
    await wait_for(lambda: session.state is SessionState.PLAYING and slots.used == 1)
    assert abs(driver.plays[-1][2] - position) < 0.5
    await session.close()


@pytest.mark.asyncio
async def test_audio_slot_limit_is_shared_across_sessions():
    source = FakeSourceManager()
    slots = AudioSlotManager(1)
    driver_one = FakeDriver()
    driver_two = FakeDriver()
    session_one = PlaybackSession(1, 10, driver_one, source, slots, clock=MutableClock())
    session_two = PlaybackSession(2, 20, driver_two, source, slots, clock=MutableClock())
    await session_one.enqueue([item("a")])
    await wait_for(lambda: session_one.state is SessionState.PLAYING)
    await session_two.enqueue([item("b")])
    await wait_for(lambda: session_two.state is SessionState.WAITING)
    assert session_two.current is None
    assert len(session_two.queue) == 1
    assert slots.used == 1
    await session_one.close()
    await session_two.close()


@pytest.mark.asyncio
async def test_retire_plays_out_queue_then_ends_and_rejects_new_tracks():
    session, driver, _slots, events = make_session()
    await session.enqueue([item("a"), item("b")])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.retire_after_queue()
    assert not session.accepting_new_tracks
    assert session.loop_mode is LoopMode.OFF
    rejected = await session.enqueue([item("c")])
    assert not rejected.ok
    driver.finish()
    await wait_for(lambda: len(driver.plays) == 2)
    assert session.state is SessionState.PLAYING
    driver.finish()
    await wait_for(lambda: session.state is SessionState.ENDED)
    await wait_for(lambda: driver.disconnected)
    assert any(event.type == "retiring" for event in events.events)
    await session.close()


@pytest.mark.asyncio
async def test_retire_with_empty_queue_ends_immediately():
    session, driver, _slots, _events = make_session()
    await session.retire_after_queue()
    await wait_for(lambda: session.state is SessionState.ENDED)
    assert driver.disconnected
    await session.close()


@pytest.mark.asyncio
async def test_empty_channel_while_playing_continues_then_ends_when_queue_drains():
    session, driver, _slots, _events = make_session()
    await session.enqueue([item("a")])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.set_listener_count(0)
    assert session.state is SessionState.PLAYING
    assert not driver.disconnected
    driver.finish()
    await wait_for(lambda: session.state is SessionState.ENDED)
    await wait_for(lambda: driver.disconnected)
    await session.close()


@pytest.mark.asyncio
async def test_waiting_session_ends_immediately_when_channel_empties():
    session, driver, _slots, _events = make_session()
    await session.enqueue([item("a")])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    driver.finish()
    await wait_for(lambda: session.state is SessionState.WAITING)
    assert not driver.disconnected
    await session.set_listener_count(0)
    await wait_for(lambda: session.state is SessionState.ENDED)
    await wait_for(lambda: driver.disconnected)
    await session.close()


@pytest.mark.asyncio
async def test_paused_session_survives_empty_channel():
    session, driver, _slots, _events = make_session()
    await session.enqueue([item("a")])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    result = await session.pause()
    assert result.ok
    await session.set_listener_count(0)
    await asyncio.sleep(0.05)
    assert session.state is SessionState.PAUSED
    assert not driver.disconnected
    await session.close()


@pytest.mark.asyncio
async def test_loop_queue_keeps_playing_in_empty_channel():
    session, driver, _slots, _events = make_session()
    await session.enqueue([item("a"), item("b")])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.set_loop(LoopMode.QUEUE)
    await session.set_listener_count(0)
    first_generation = driver.current_generation
    driver.finish()
    await wait_for(lambda: driver.current_generation != first_generation and session.state is SessionState.PLAYING)
    assert session.state is SessionState.PLAYING
    assert not driver.disconnected
    await session.close()


@pytest.mark.asyncio
async def test_loop_track_error_retries_once_then_skips_without_looping():
    clock = MutableClock()
    session, driver, _slots, events = make_session(clock=clock)
    first = item("a")
    second = item("b")
    await session.enqueue([first, second])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.set_loop(LoopMode.TRACK)
    clock.now += 23
    driver.finish(RuntimeError("decoder died"))
    await wait_for(lambda: len(driver.plays) == 2)
    assert session.current is not None and session.current.item is first
    assert driver.plays[1][2] == 23
    driver.finish(RuntimeError("decoder died again"))
    await wait_for(lambda: len(driver.plays) == 3)
    assert session.current is not None and session.current.item is second
    assert any(event.type == "track_error" for event in events.events)
    await session.close()


@pytest.mark.asyncio
async def test_retired_session_cannot_reenable_loop_and_queue_drains():
    session, driver, _slots, _events = make_session()
    await session.enqueue([item("a"), item("b")])
    await wait_for(lambda: session.state is SessionState.PLAYING)
    await session.retire_after_queue()
    rejected = await session.set_loop(LoopMode.TRACK)
    assert not rejected.ok
    assert session.loop_mode is LoopMode.OFF
    driver.finish()
    await wait_for(lambda: len(driver.plays) == 2)
    driver.finish()
    await wait_for(lambda: session.state is SessionState.ENDED)
    assert len(driver.plays) == 2
    await session.close()
