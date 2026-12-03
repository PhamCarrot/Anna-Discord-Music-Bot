import asyncio
from dataclasses import replace
from os import devnull
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot.config import load_config
from bot.discord_ui.banner import BannerRenderer
from bot.discord_ui.client import MusicBot
from bot.discord_ui.library_commands import LibraryCog
from bot.discord_ui.music_commands import MusicCog, parse_seek_position
from bot.discord_ui.panels import PanelController, format_duration, render_now_playing, render_queue_page
from bot.discord_ui.search_results import SearchResultsView
from bot.discord_ui.setup_views import SetupConfirmView
from bot.models import ErrorReason, ResolvedMedia, SearchResult, SourceError, SourceKind, TrackReference
from bot.playback.manager import PlaybackManager
from bot.playback.models import ActivePlayback, OperationResult, SessionEvent, SessionState
from bot.playback.session import AudioSlotManager, PlaybackSession
from tests.test_playback_session import FakeDriver, FakeSourceManager, MutableClock, item, make_session, wait_for


def test_parse_seek_position():
    assert parse_seek_position("90") == 90
    assert parse_seek_position("1:30") == 90
    assert parse_seek_position("01:02:03") == 3723
    assert parse_seek_position("1:99") is None
    assert parse_seek_position("abc") is None
    assert parse_seek_position("1:2:3:4") is None


def test_format_duration():
    assert format_duration(0) == "0:00"
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"
    assert format_duration(None) == "--:--"


@pytest.mark.asyncio
async def test_queue_page_uses_stable_short_ids():
    session = PlaybackSession(
        1,
        2,
        FakeDriver(),
        FakeSourceManager(),
        AudioSlotManager(1),
        clock=MutableClock(),
        idle_disconnect_seconds=60,
    )
    first = item("first")
    second = item("second")
    session.queue.append(first)
    session.queue.append(second)
    content, page = render_queue_page(session, 0)
    assert page == 0
    assert first.item_id[:8] in content
    assert second.item_id[:8] in content
    assert "Page 1/1" in content
    await session.close()


@pytest.mark.asyncio
async def test_music_bot_accepts_music_and_library_cogs():
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    try:
        await bot.add_cog(MusicCog(bot))
        await bot.add_cog(LibraryCog(bot))
        names = {command.name for command in bot.tree.get_commands()}
        assert {"play", "nowplaying", "queue", "playlist", "favourite", "setup", "settings"}.issubset(names)
        play = bot.tree.get_command("play")
        source = next(param for param in play.parameters if param.name == "source")
        assert not source.required
        assert {choice.value for choice in source.choices} == {"youtube", "soundcloud"}
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_play_routes_text_by_source_and_links_by_platform():
    track = item("test").track
    sources = SimpleNamespace(
        search=AsyncMock(return_value=SearchResult([track])),
        resolve=AsyncMock(return_value=ResolvedMedia([track], "track")),
    )
    bot = SimpleNamespace(
        require_music_channel=AsyncMock(return_value=True),
        enqueue_tracks=AsyncMock(return_value=OperationResult(True, "Queued")),
        sources=sources,
    )
    interaction = SimpleNamespace(
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        user=SimpleNamespace(id=123, display_name="Requester"),
    )
    cog = MusicCog(bot)

    await cog.play.callback(cog, interaction, "Earring")
    sources.search.assert_awaited_once_with("Earring", limit=5, source=SourceKind.YOUTUBE)
    assert "YouTube results" in str(interaction.followup.send.await_args.kwargs["view"].to_components())

    soundcloud = discord.app_commands.Choice(name="SoundCloud", value="soundcloud")
    await cog.play.callback(cog, interaction, "Earring", soundcloud)
    sources.search.assert_awaited_with("Earring", limit=5, source=SourceKind.SOUNDCLOUD)
    assert "SoundCloud results" in str(interaction.followup.send.await_args.kwargs["view"].to_components())

    link = "https://youtu.be/BaW_jenozKc"
    await cog.play.callback(cog, interaction, link, soundcloud)
    sources.resolve.assert_awaited_once_with(link)
    bot.enqueue_tracks.assert_awaited_once_with(interaction, [track])
    assert sources.search.await_count == 2
    assert "Track added" in str(interaction.followup.send.await_args.kwargs["view"].to_components())


@pytest.mark.asyncio
async def test_search_has_five_queue_buttons_and_only_accepts_one_result():
    tracks = [item(f"Result {n}").track for n in range(1, 7)]
    enqueue = AsyncMock(side_effect=[OperationResult(False, "Queue is full"), OperationResult(True, "Queued")])
    view = SearchResultsView(123, "Earrings", "YouTube", tracks, enqueue)
    interaction = SimpleNamespace(
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    assert len(view.buttons) == 5
    assert "Result 5" in str(view.to_components())
    assert "Result 6" not in str(view.to_components())
    await view.buttons[0].callback(interaction)
    assert not view.buttons[0].disabled
    assert view.status.content == "Queue is full"
    await view.buttons[2].callback(interaction)
    assert view.buttons[2].label == "Queued"
    assert all(button.disabled for button in view.buttons)
    await view.buttons[3].callback(interaction)
    assert enqueue.await_count == 2


def test_banner_renderer_produces_png():
    renderer = BannerRenderer()
    track = TrackReference(
        source=SourceKind.SOUNDCLOUD,
        external_id="soundcloud:tracks:1",
        url="https://soundcloud.test/song",
        title="A very long song title that wraps onto two lines in the banner",
        artist="Test Artist",
    )
    data = renderer.render_sync(track, None)
    assert data.startswith(b"\x89PNG")
    assert len(data) > 1000
    assert renderer.render_sync(replace(track, source=SourceKind.YOUTUBE), None) != data


@pytest.mark.asyncio
async def test_banner_download_reads_all_chunks():
    class Content:
        async def iter_chunked(self, _chunk_size):
            yield b"first"
            yield b"second"

    class Response:
        status = 200
        headers = {}
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

    renderer = BannerRenderer(session=SimpleNamespace(closed=False, get=lambda *_args, **_kwargs: Response()))
    assert await renderer._download_artwork("https://example.test/cover.png") == b"firstsecond"


@pytest.mark.asyncio
async def test_panel_explains_blocked_audio_and_next_play_can_join_voice():
    blocked = item("Blocked on YouTube")
    blocked.track = replace(blocked.track, source=SourceKind.YOUTUBE)

    class SourceWithBlockedYouTube(FakeSourceManager):
        async def open_stream(self, track):
            if track.source is SourceKind.YOUTUBE:
                raise SourceError(ErrorReason.UNAUTHORIZED, "Sign-in required")
            return await super().open_stream(track)

    session, driver, _, _ = make_session(source=SourceWithBlockedYouTube())
    try:
        await session.enqueue([blocked])
        await wait_for(lambda: session.state is SessionState.WAITING)
        assert not driver.connected
        assert "requires sign-in" in render_now_playing(session)

        await session.enqueue([item("Available on SoundCloud")])
        await wait_for(lambda: session.state is SessionState.PLAYING)
        assert driver.connected
        assert "Available on SoundCloud" in render_now_playing(session)
        assert session.last_playback_error is None
    finally:
        await session.end_session("Test complete")
        await session.close()


@pytest.mark.asyncio
async def test_now_playing_uploads_banner_and_reposts_deleted_message():
    session, *_ = make_session()
    session.current = ActivePlayback(item("Test track"), 1)
    session.state = SessionState.PLAYING
    deleted = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10008})
    first_message = SimpleNamespace(edit=AsyncMock(side_effect=deleted))
    replacement = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(
        guild=SimpleNamespace(me=None),
        send=AsyncMock(side_effect=[first_message, replacement]),
    )
    renderer = SimpleNamespace(render=AsyncMock(return_value=b"banner"))
    bot = SimpleNamespace(banner_renderer=renderer)
    panel = PanelController(bot, 1, channel, session)
    try:
        await panel.refresh(session, regenerate_banner=True)
        renderer.render.assert_awaited_once_with(session.current.item.track, session.current.item.requested_by_name)
        first_post = channel.send.await_args.kwargs
        assert first_post["files"][0].filename == "now-playing.png"
        payload = str(first_post["view"].to_components())
        assert "attachment://now-playing.png" in payload and "Test track" in payload
        assert "content" not in first_post and "https://soundcloud.test/" not in payload

        await panel.refresh(session)
        assert panel.message is replacement
        assert channel.send.await_count == 2
        assert channel.send.await_args.kwargs["files"][0] is not first_post["files"][0]

        session.current = ActivePlayback(item("Next track"), 2)
        await panel.refresh(session)
        assert replacement.edit.await_args.kwargs["attachments"] == []
    finally:
        await panel.finish("Test completed")
        await session.close()


@pytest.mark.asyncio
async def test_nowplaying_reports_missing_channel_access():
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50013})
    panel = SimpleNamespace(refresh=AsyncMock(side_effect=forbidden))
    bot = SimpleNamespace(
        require_music_channel=AsyncMock(return_value=True),
        playback=SimpleNamespace(get=lambda _: SimpleNamespace(current=None, state=SessionState.WAITING)),
        get_panel=AsyncMock(return_value=panel),
    )
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    cog = MusicCog(bot)
    await cog.nowplaying.callback(cog, interaction)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert "Discord denied access" in interaction.followup.send.await_args.args[0]


@pytest.mark.asyncio
async def test_stop_disables_panel_after_an_in_flight_banner_refresh():
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    manager = PlaybackManager(
        FakeSourceManager(), AudioSlotManager(1), lambda _: FakeDriver(), event_handler=bot._handle_session_event
    )
    bot.playback = manager
    session, _ = await manager.ensure_session(1, SimpleNamespace(id=2), 100)
    session.current = ActivePlayback(item("Test track"), 1)
    session.state = SessionState.PLAYING
    rendering = asyncio.Event()
    release = asyncio.Event()

    async def render(_track, _requester):
        rendering.set()
        await release.wait()
        return b"banner"

    bot.banner_renderer.render = render
    message = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(id=100, guild=SimpleNamespace(me=None), send=AsyncMock(return_value=message))
    panel = PanelController(bot, 1, channel, session)
    bot.panels[1] = panel
    refresh = asyncio.create_task(panel.refresh(session, regenerate_banner=True))
    try:
        await asyncio.wait_for(rendering.wait(), timeout=1)
        assert (await manager.stop_and_remove(1)).ok
        assert manager.get(1) is None
    finally:
        release.set()
        await refresh
        await session.close()
        await bot.close()
    final = message.edit.await_args.kwargs
    assert "Stopped playback" in str(final["view"].to_components())
    assert final["attachments"] == []
    assert all(button.disabled for button in panel.view.walk_children() if isinstance(button, discord.ui.Button))
    assert 1 not in bot.panels


@pytest.mark.asyncio
async def test_stale_terminal_event_does_not_finish_the_replacement_panel():
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    old, *_ = make_session()
    new, *_ = make_session()
    bot.playback.sessions[old.guild_id] = new
    new_panel = SimpleNamespace(session=new, finish=AsyncMock())
    bot.panels[old.guild_id] = new_panel
    try:
        await bot._handle_session_event(old, SessionEvent("ended"))
        assert bot.panels[old.guild_id] is new_panel
        new_panel.finish.assert_not_awaited()
    finally:
        await old.close()
        await bot.close()


@pytest.mark.asyncio
async def test_saving_new_music_channel_moves_the_active_panel(monkeypatch):
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    session, *_ = make_session()
    session.state = SessionState.WAITING
    guild_id = session.guild_id
    bot.playback.sessions[guild_id] = session
    message = SimpleNamespace(edit=AsyncMock())
    old_channel = SimpleNamespace(id=100, send=AsyncMock(return_value=message))
    old_panel = PanelController(bot, guild_id, old_channel, session)
    await old_panel.refresh(session)
    bot.panels[guild_id] = old_panel
    new_channel = Mock(spec=discord.TextChannel, id=101, send=AsyncMock(return_value=message))
    monkeypatch.setattr(bot, "get_channel", lambda _: new_channel)
    monkeypatch.setattr("bot.discord_ui.setup_views.validate_channels", lambda *_: [])
    monkeypatch.setattr(bot.storage, "get_guild_settings", AsyncMock(return_value=SimpleNamespace(text_channel_id=101)))
    monkeypatch.setattr(bot.storage, "save_guild_settings", AsyncMock())
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id), response=SimpleNamespace(edit_message=AsyncMock())
    )
    view = SetupConfirmView(bot, 1, 101, [session.voice_channel_id])
    try:
        await view.save.callback(interaction)
        assert bot.panels[guild_id].channel is new_channel
        assert old_panel.view.is_finished()
        old_buttons = [child for child in old_panel.view.walk_children() if isinstance(child, discord.ui.Button)]
        assert old_buttons and all(button.disabled for button in old_buttons)
        assert "panel has been replaced" in str(message.edit.await_args.kwargs["view"].to_components())
        new_channel.send.assert_awaited_once()
    finally:
        await bot.panels[guild_id].finish("Test completed")
        await bot.close()


@pytest.mark.asyncio
async def test_guild_sync_copies_commands_into_allowed_guilds(monkeypatch, tmp_path):
    sync_calls = []

    async def fake_sync(self, *, guild=None):
        sync_calls.append(guild.id if guild is not None else None)
        return []

    monkeypatch.setattr("discord.app_commands.tree.CommandTree.sync", fake_sync)
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICBOT_ALLOWED_GUILDS", "111,222")
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    try:
        await bot.setup_hook()
        assert sorted(sync_calls) == [111, 222]
        for guild_id in (111, 222):
            names = {command.name for command in bot.tree.get_commands(guild=discord.Object(id=guild_id))}
            assert {"setup", "play", "playlist", "favourite"}.issubset(names)
        outside = {command.name for command in bot.tree.get_commands(guild=discord.Object(id=333))}
        assert outside == set()
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_global_sync_when_no_allowlist(monkeypatch, tmp_path):
    sync_calls = []

    async def fake_sync(self, *, guild=None):
        sync_calls.append(guild.id if guild is not None else None)
        return []

    monkeypatch.setattr("discord.app_commands.tree.CommandTree.sync", fake_sync)
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MUSICBOT_ALLOWED_GUILDS", raising=False)
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    try:
        await bot.setup_hook()
        assert sync_calls == [None]
    finally:
        await bot.close()


class _FakeResponse:
    def __init__(self):
        self.edits = []

    async def edit_message(self, content=None, view=None):
        self.edits.append((content, view))


class _FakeInteraction:
    def __init__(self):
        self.response = _FakeResponse()
        self.response.defer = AsyncMock()
        self.edit_original_response = AsyncMock()


class _FakePlayback:
    def __init__(self, current):
        self.current = current
        self.stopped = []

    def get(self, guild_id):
        return self.current

    async def stop_and_remove(self, guild_id):
        self.stopped.append(guild_id)
        from bot.playback.models import OperationResult

        return OperationResult(True, "Stopped")


class _FakeBot:
    def __init__(self, playback):
        self.playback = playback


@pytest.mark.asyncio
async def test_stop_confirm_binds_exact_session_and_rejects_stale():
    from types import SimpleNamespace

    from bot.discord_ui.panels import ConfirmStopView

    session_a = SimpleNamespace(guild_id=1)
    session_b = SimpleNamespace(guild_id=1)
    playback = _FakePlayback(session_b)
    view = ConfirmStopView(_FakeBot(playback), session_a, owner_id=5)
    interaction = _FakeInteraction()
    confirm_button = next(child for child in view.children if "stop" in str(child.label).lower())
    await confirm_button.callback(interaction)
    assert playback.stopped == []
    assert "expired" in interaction.response.edits[0][0]

    playback.current = session_a
    view_fresh = ConfirmStopView(_FakeBot(playback), session_a, owner_id=5)
    interaction2 = _FakeInteraction()
    confirm2 = next(child for child in view_fresh.children if "stop" in str(child.label).lower())
    await confirm2.callback(interaction2)
    assert playback.stopped == [1]
    assert "Music stopped" in str(interaction2.edit_original_response.await_args.kwargs["view"].to_components())


@pytest.mark.asyncio
async def test_enqueue_returns_failure_silently_without_consuming_response(tmp_path):
    from types import SimpleNamespace

    from bot.storage import Storage

    storage = Storage(tmp_path / "t.db")
    await storage.connect()
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    bot.storage = storage
    try:
        response = SimpleNamespace(calls=[], is_done=lambda: False)

        async def send_message(content=None, ephemeral=None, view=None):
            response.calls.append(content)
            response.is_done = lambda: True

        response.send_message = send_message
        interaction = SimpleNamespace(
            guild=None,
            guild_id=None,
            channel_id=999,
            user=SimpleNamespace(id=1, display_name="u", voice=None),
            response=response,
        )
        result = await bot.enqueue_tracks(interaction, [])
        assert not result.ok
        assert result.message == "Use this command inside a Discord server."
        assert response.calls == []
    finally:
        await bot.close()
        await storage.close()


@pytest.mark.asyncio
async def test_session_for_control_rejects_wrong_text_channel(tmp_path):
    from types import SimpleNamespace

    from bot.discord_ui.music_commands import MusicCog
    from bot.storage import Storage

    storage = Storage(tmp_path / "t.db")
    await storage.connect()
    await storage.save_guild_settings(1, text_channel_id=100, voice_channel_ids=[200])
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    bot.storage = storage
    cog = MusicCog(bot)
    try:
        sent = []

        class Resp:
            def is_done(self):
                return False

            async def send_message(self, content=None, ephemeral=None):
                sent.append(content)

        session = SimpleNamespace(state=SessionState.PLAYING, voice_channel_id=200)
        bot.playback.sessions[1] = session
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1, get_channel=lambda cid: None),
            channel_id=999,
            user=SimpleNamespace(id=5, voice=None),
            response=Resp(),
        )
        result = await cog._session_for_control(interaction)
        assert result is None
        assert any("channel" in text for text in sent)

        sent.clear()
        interaction.channel_id = 100
        interaction.user.voice = SimpleNamespace(channel=SimpleNamespace(id=200))
        result = await cog._session_for_control(interaction)
        assert result is session
        assert sent == []
    finally:
        bot.playback.sessions.clear()
        await bot.close()
        await storage.close()


@pytest.mark.asyncio
async def test_volume_write_without_session_requires_allowed_voice(tmp_path):
    from types import SimpleNamespace

    from bot.discord_ui.music_commands import MusicCog
    from bot.storage import Storage

    storage = Storage(tmp_path / "t.db")
    await storage.connect()
    await storage.save_guild_settings(1, text_channel_id=100, voice_channel_ids=[200])
    bot = MusicBot(load_config(env_file=devnull, require_token=False))
    bot.storage = storage
    cog = MusicCog(bot)
    try:
        sent = []

        class Resp:
            def is_done(self):
                return False

            async def send_message(self, content=None, ephemeral=None):
                sent.append(content)

        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1, get_channel=lambda cid: None),
            channel_id=100,
            user=SimpleNamespace(id=5, voice=None),
            response=Resp(),
        )
        await cog.volume.callback(cog, interaction, percent=55)
        assert await storage.get_volume(1) != 55
        assert any("allowed voice channel" in text for text in sent)

        sent.clear()
        interaction.user.voice = SimpleNamespace(channel=SimpleNamespace(id=200))
        await cog.volume.callback(cog, interaction, percent=55)
        assert await storage.get_volume(1) == 55
    finally:
        await bot.close()
        await storage.close()
