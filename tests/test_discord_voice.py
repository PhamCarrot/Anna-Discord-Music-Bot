import asyncio
import shutil
from types import SimpleNamespace
from unittest.mock import Mock

import discord
import pytest

from bot.models import StreamDescriptor
from bot.playback.discord_voice import DiscordVoiceDriver, ErrorForwardingVolumeTransformer, FFmpegDiagnostics

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="FFmpeg is required on PATH")


def test_ffmpeg_reports_cdn_rejection_without_stream_url():
    diagnostics = FFmpegDiagnostics()
    diagnostics.write(b"x" * 8192 + b"\nHTTP err")
    diagnostics.write(b"or 403 Forbidden\nhttps://example.test/audio?sig=signed")
    rejection = diagnostics.rejection()
    assert len(diagnostics.getvalue()) == 4096
    assert rejection is not None
    assert rejection.message == "The audio host rejected the stream (HTTP 403)."


@pytest.mark.parametrize("protocol", ["https", "hls"])
def test_remote_audio_uses_read_timeout_and_reconnect(protocol):
    driver = DiscordVoiceDriver(SimpleNamespace())
    options = driver._before_options(StreamDescriptor("https://example.test/audio", protocol=protocol), 12.5)
    assert "-rw_timeout 8000000" in options
    assert "-reconnect_on_http_error 408,500,502,503,504" in options
    assert "-ss 12.500" in options
    assert ("-protocol_whitelist" in options) == (protocol == "hls")


def test_audio_timing_excludes_first_read_and_eof(monkeypatch):
    class Frames(discord.AudioSource):
        def __init__(self):
            self.remaining = iter([b"\x00\x00", b"\x00\x00", b""])

        def read(self):
            return next(self.remaining)

    times = iter([0, 0.2, 0.2, 0.3, 0.3, 0.6])
    clock = SimpleNamespace(perf_counter=lambda: next(times))
    monkeypatch.setattr("bot.playback.discord_voice.time", clock)
    source = ErrorForwardingVolumeTransformer(Frames(), 1.0)
    for _ in range(3):
        source.read()
    assert source.slow_reads == 1
    assert source.longest_slow_read == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_voice_loss_without_decoder_error_reaches_playback(monkeypatch):
    voice = Mock()
    voice.is_connected.return_value = True
    voice.is_playing.return_value = False
    voice.is_paused.return_value = False
    driver = DiscordVoiceDriver(SimpleNamespace(guild=SimpleNamespace(voice_client=voice)))
    ended = Mock()
    driver.set_end_callback(ended)
    monkeypatch.setattr(discord, "FFmpegPCMAudio", Mock())
    monkeypatch.setattr(
        "bot.playback.discord_voice.ErrorForwardingVolumeTransformer", Mock(return_value=SimpleNamespace(slow_reads=0))
    )
    await driver.play(StreamDescriptor("https://example.test/audio"), generation=9, seek_seconds=0, volume=100)
    voice.is_connected.return_value = False
    voice.play.call_args.kwargs["after"](None)
    generation, error = ended.call_args.args
    assert generation == 9
    assert isinstance(error, ConnectionError)


@needs_ffmpeg
def test_volume_transformer_forwards_decoder_error_to_player():
    source = discord.FFmpegPCMAudio("input-that-does-not-exist-xyz.mp3", executable=FFMPEG)
    try:
        import time

        deadline = time.monotonic() + 5
        error = None
        while time.monotonic() < deadline:
            source.read()
            error = getattr(source, "_current_error", None)
            if error is not None:
                break
            time.sleep(0.02)
        assert error is not None
        wrapper = ErrorForwardingVolumeTransformer(source, 1.0)
        assert getattr(wrapper, "_current_error", None) is error
        vanilla = discord.PCMVolumeTransformer(source, 1.0)
        assert getattr(vanilla, "_current_error", None) is None
    finally:
        source.cleanup()


@needs_ffmpeg
@pytest.mark.asyncio
async def test_terminate_decoder_kills_long_running_ffmpeg():
    source = discord.FFmpegPCMAudio(
        "anullsrc=r=48000:cl=stereo",
        executable=FFMPEG,
        before_options="-f lavfi",
    )
    try:
        assert source._process.poll() is None
        channel = SimpleNamespace(guild=SimpleNamespace(voice_client=None))
        driver = DiscordVoiceDriver(channel, FFMPEG)
        driver._pcm_source = source
        await asyncio.wait_for(driver._terminate_decoder(), timeout=6)
        assert await asyncio.to_thread(source._process.wait, 2) is not None
    finally:
        source.cleanup()
