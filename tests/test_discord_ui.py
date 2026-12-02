import discord
import pytest

from bot.config import load_config
from bot.discord_ui.banner import BannerRenderer
from bot.discord_ui.client import MusicBot
from bot.discord_ui.library_commands import LibraryCog
from bot.discord_ui.music_commands import MusicCog, parse_seek_position
from bot.discord_ui.panels import format_duration, progress_bar, render_queue_page
from bot.models import SourceKind, TrackReference
from bot.playback.models import SessionState
from bot.playback.session import AudioSlotManager, PlaybackSession
from tests.test_playback_session import FakeDriver, FakeSourceManager, MutableClock, item


def test_parse_seek_position():
    assert parse_seek_position("90") == 90
    assert parse_seek_position("1:30") == 90
    assert parse_seek_position("01:02:03") == 3723
    assert parse_seek_position("1:99") is None
    assert parse_seek_position("abc") is None
    assert parse_seek_position("1:2:3:4") is None


def test_format_duration_and_progress_bar():
    assert format_duration(0) == "0:00"
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"
    assert format_duration(None) == "--:--"
    assert progress_bar(50, 100, 10) == "█████─────"
    assert progress_bar(10, None, 10) == "──────────"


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
    bot = MusicBot(load_config(require_token=False))
    try:
        await bot.add_cog(MusicCog(bot))
        await bot.add_cog(LibraryCog(bot))
        names = {command.name for command in bot.tree.get_commands()}
        assert {"play", "nowplaying", "queue", "playlist", "favourite", "setup", "settings"}.issubset(names)
    finally:
        await bot.close()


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


@pytest.mark.asyncio
async def test_guild_sync_copies_commands_into_allowed_guilds(monkeypatch, tmp_path):
    sync_calls = []

    async def fake_sync(self, *, guild=None):
        sync_calls.append(guild.id if guild is not None else None)
        return []

    monkeypatch.setattr("discord.app_commands.tree.CommandTree.sync", fake_sync)
    monkeypatch.setenv("MUSICBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICBOT_ALLOWED_GUILDS", "111,222")
    bot = MusicBot(load_config(require_token=False))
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
    bot = MusicBot(load_config(require_token=False))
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


@pytest.mark.asyncio
async def test_enqueue_returns_failure_silently_without_consuming_response(tmp_path):
    from types import SimpleNamespace

    from bot.storage import Storage

    storage = Storage(tmp_path / "t.db")
    await storage.connect()
    bot = MusicBot(load_config(require_token=False))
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
    bot = MusicBot(load_config(require_token=False))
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
    bot = MusicBot(load_config(require_token=False))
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
