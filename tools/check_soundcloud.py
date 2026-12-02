import asyncio
import re
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.models import SourceError
from bot.sources.soundcloud import SoundCloudClient

DEFAULT_URL = "https://soundcloud.com/malcolmtodd-sc/earrings"
EXTINF_RE = re.compile(r"#EXTINF:([\d.]+)")


def redact(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}{parts.path[:48]}... (query hidden)"


async def measure_hls_duration(
    session: aiohttp.ClientSession, playlist_url: str, headers: dict, depth: int = 0
) -> float | None:
    if depth > 2:
        return None
    async with session.get(playlist_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
        if response.status != 200:
            print(f"Manifest returned HTTP {response.status}")
            return None
        text = await response.text()
    if "#EXT-X-STREAM-INF" in text:
        for line in text.splitlines():
            candidate = line.strip()
            if candidate and not candidate.startswith("#"):
                nested = candidate if candidate.startswith("http") else playlist_url.rsplit("/", 1)[0] + "/" + candidate
                return await measure_hls_duration(session, nested, headers, depth + 1)
        return None
    durations = [float(match) for match in EXTINF_RE.findall(text)]
    return sum(durations) if durations else None


async def check(url: str) -> int:
    client = SoundCloudClient()
    try:
        try:
            resolved = await client.resolve_url(url)
        except SourceError as exc:
            print(f"Could not resolve the URL: {exc.message} (reason={exc.reason.value})")
            return 2 if exc.reason.value in {"network", "timeout"} else 3
        if not resolved.tracks:
            print("The URL did not return any tracks.")
            return 2
        track = resolved.tracks[0]
        print(f"Track: {track.title} — {track.artist}")
        print(f"id={track.external_id} · duration_metadata={track.duration_seconds}s")
        try:
            stream = await client.open_stream(track)
        except SourceError as exc:
            print(f"Could not open the stream: {exc.message} (reason={exc.reason.value})")
            return 3 if exc.reason.value in {"preview_only", "restricted"} else 4
        print(f"Stream: protocol={stream.protocol} seekable={stream.seekable} url={redact(stream.url)}")
        print(f"Decoder header names: {sorted(stream.headers)}")
        async with aiohttp.ClientSession() as session:
            measured = await measure_hls_duration(session, stream.url, stream.headers)
        if measured is None or track.duration_seconds is None:
            print("I could not read the duration from the HLS manifest. Check the stream with FFmpeg.")
            return 4
        print(f"Stream duration: {measured:.1f}s. Track metadata: {track.duration_seconds}s.")
        if track.duration_seconds > 45 and measured <= 35:
            print("PREVIEW: The stream is about 30 seconds long and the track is much longer.")
            return 3
        if measured >= 0.9 * track.duration_seconds:
            print("FULL-LENGTH MANIFEST: The stream duration matches the track metadata.")
            print("Verify playback in a Discord voice channel.")
            return 0
        print("INCONCLUSIVE: Check playback to verify the stream duration.")
        return 4
    finally:
        await client.close()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, OSError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    return asyncio.run(check(url))


if __name__ == "__main__":
    raise SystemExit(main())
