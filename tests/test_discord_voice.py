import asyncio
import shutil
from types import SimpleNamespace

import discord
import pytest

from bot.playback.discord_voice import DiscordVoiceDriver, ErrorForwardingVolumeTransformer

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="FFmpeg is required on PATH")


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
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2
        while source._process.poll() is None and loop.time() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        assert source._process.poll() is not None
    finally:
        source.cleanup()
