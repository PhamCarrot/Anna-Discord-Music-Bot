import asyncio
import io
import logging
import re
import shlex
import time

import discord

from bot.models import ErrorReason, SourceError, StreamDescriptor
from bot.playback.models import VoiceDriver

log = logging.getLogger(__name__)
HTTP_REJECTION = re.compile(rb"HTTP error (401|403|410)\b")


class FFmpegDiagnostics(io.BytesIO):
    def write(self, data: bytes) -> int:
        tail = (self.getvalue() + data)[-4096:]
        self.seek(0)
        super().write(tail)
        self.truncate()
        return len(data)

    def rejection(self) -> SourceError | None:
        match = HTTP_REJECTION.search(self.getvalue())
        if match is None:
            return None
        status = match.group(1).decode("ascii")
        return SourceError(ErrorReason.RESTRICTED, f"The audio host rejected the stream (HTTP {status}).")


class ErrorForwardingVolumeTransformer(discord.PCMVolumeTransformer):
    def __init__(self, source: discord.AudioSource, volume: float):
        super().__init__(source, volume)
        self.slow_reads = 0
        self.longest_slow_read = 0.0
        self._has_audio = False

    @property
    def _current_error(self):
        return getattr(self.original, "_current_error", None)

    def read(self) -> bytes:
        started = time.perf_counter()
        data = super().read()
        read_time = time.perf_counter() - started
        if data and self._has_audio and read_time >= 0.080:
            self.slow_reads += 1
            self.longest_slow_read = max(self.longest_slow_read, read_time)
        self._has_audio |= bool(data)
        return data


class DiscordVoiceDriver(VoiceDriver):
    def __init__(self, channel: discord.VoiceChannel, ffmpeg_executable: str = "ffmpeg"):
        self.channel = channel
        self.ffmpeg_executable = ffmpeg_executable
        self._end_callback = None
        self._volume_source: discord.PCMVolumeTransformer | None = None
        self._pcm_source: discord.FFmpegPCMAudio | None = None
        self._play_generation: int | None = None
        self._lock = asyncio.Lock()
        self.cleanup_timeout = 5.0

    def set_end_callback(self, callback) -> None:
        self._end_callback = callback

    def _voice_client(self) -> discord.VoiceClient | None:
        return self.channel.guild.voice_client

    async def connect(self) -> None:
        voice_client = self._voice_client()
        if voice_client is not None and voice_client.is_connected():
            if voice_client.channel is not None and voice_client.channel.id == self.channel.id:
                return
            await voice_client.move_to(self.channel)
            return
        await self.channel.connect(reconnect=True)

    def _before_options(self, stream: StreamDescriptor, seek_seconds: float) -> str:
        parts = []
        if seek_seconds > 0:
            parts.extend(["-ss", f"{seek_seconds:.3f}"])
        if stream.protocol in {"hls", "https"}:
            parts.extend(
                [
                    "-rw_timeout",
                    "8000000",
                    "-reconnect",
                    "1",
                    "-reconnect_on_network_error",
                    "1",
                    "-reconnect_on_http_error",
                    "408,500,502,503,504",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "3",
                ]
            )
        if stream.protocol == "hls":
            parts.extend(["-protocol_whitelist", "file,http,https,tcp,tls,crypto"])
        if stream.headers:
            header_text = "".join(f"{name}: {value}\r\n" for name, value in stream.headers.items())
            parts.extend(["-headers", header_text])
        return " ".join(shlex.quote(part) if part.startswith("-") is False else part for part in parts)

    async def play(
        self,
        stream: StreamDescriptor,
        generation: int,
        seek_seconds: float,
        volume: int,
    ) -> None:
        async with self._lock:
            voice_client = self._voice_client()
            if voice_client is None or not voice_client.is_connected():
                raise RuntimeError("The voice client is not connected")
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()
            diagnostics = FFmpegDiagnostics()
            source = discord.FFmpegPCMAudio(
                stream.url,
                executable=self.ffmpeg_executable,
                before_options=self._before_options(stream, seek_seconds),
                stderr=diagnostics,
            )
            volume_source = ErrorForwardingVolumeTransformer(source, volume=volume / 100)
            self._volume_source = volume_source
            self._pcm_source = source
            self._play_generation = generation

            def after(error: Exception | None) -> None:
                if self._play_generation != generation:
                    return
                if rejection := diagnostics.rejection():
                    error = rejection
                if error is None and not voice_client.is_connected():
                    error = ConnectionError("Discord voice connection was lost during playback")
                if volume_source.slow_reads:
                    log.info(
                        "Audio delivery via %s: %d reads took at least 80 ms (longest %.0f ms)",
                        stream.protocol,
                        volume_source.slow_reads,
                        volume_source.longest_slow_read * 1000,
                    )
                if self._end_callback is not None:
                    self._end_callback(generation, error)

            voice_client.play(volume_source, after=after)

    def pause(self) -> bool:
        voice_client = self._voice_client()
        if voice_client is None or not voice_client.is_playing() or voice_client.is_paused():
            return False
        voice_client.pause()
        return True

    def resume(self) -> bool:
        voice_client = self._voice_client()
        if voice_client is None or not voice_client.is_paused():
            return False
        voice_client.resume()
        return True

    def set_volume(self, volume: int) -> None:
        if self._volume_source is not None:
            self._volume_source.volume = volume / 100

    async def _terminate_decoder(self) -> None:
        source = self._pcm_source
        if source is None:
            return

        def kill() -> None:
            try:
                source._kill_process()
            except Exception:
                log.warning("Could not stop the FFmpeg process", exc_info=True)

        await asyncio.to_thread(kill)

    async def _wait_player_thread(self, voice_client: discord.VoiceClient | None) -> None:
        player = getattr(voice_client, "_player", None) if voice_client is not None else None
        if player is None or not player.is_alive():
            return
        await asyncio.to_thread(player.join, self.cleanup_timeout)
        if player.is_alive():
            log.warning("The audio thread did not stop within %.1fs", self.cleanup_timeout)

    async def _stop_playback_locked(self, voice_client: discord.VoiceClient | None) -> None:
        self._play_generation = None
        if voice_client is not None:
            voice_client.stop()
        await self._terminate_decoder()
        await self._wait_player_thread(voice_client)
        self._volume_source = None
        self._pcm_source = None

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_playback_locked(self._voice_client())

    async def disconnect(self) -> None:
        async with self._lock:
            voice_client = self._voice_client()
            await self._stop_playback_locked(voice_client)
            if voice_client is not None:
                await voice_client.disconnect(force=False)
