import asyncio
import json
import logging
import sys

from bot.models import (
    ErrorReason,
    ResolvedMedia,
    SearchResult,
    SourceError,
    SourceKind,
    StreamDescriptor,
    TrackReference,
)

log = logging.getLogger(__name__)

PREVIEW_MARKERS = ("preview", "snip")


def normalize_track_id(raw: object) -> str:
    text = str(raw or "").strip()
    for prefix in ("soundcloud:tracks:", "soundcloud:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return f"soundcloud:tracks:{text}"


def track_from_payload(data: dict) -> TrackReference | None:
    if not isinstance(data, dict):
        return None
    permalink = data.get("webpage_url") or data.get("permalink_url")
    track_id = data.get("id")
    if not permalink or track_id in (None, ""):
        return None
    duration = data.get("duration")
    thumbnails = data.get("thumbnails") or []
    artwork = None
    if thumbnails and isinstance(thumbnails, list):
        artwork = thumbnails[-1].get("url")
    if artwork is None:
        artwork = data.get("thumbnail")
    return TrackReference(
        source=SourceKind.SOUNDCLOUD,
        external_id=normalize_track_id(track_id),
        url=permalink,
        title=data.get("title") or "Unknown track",
        artist=data.get("uploader") or data.get("uploader_id") or "Unknown artist",
        duration_seconds=int(duration) if isinstance(duration, int | float) and duration else None,
        artwork_url=artwork,
        access="playable",
    )


def _classify_stderr(stderr: str) -> ErrorReason:
    text = stderr.lower()
    if "geo restriction" in text or "not available in your country" in text:
        return ErrorReason.RESTRICTED
    if "404" in text or "not found" in text:
        return ErrorReason.NOT_FOUND
    if "403" in text or "forbidden" in text or "private" in text:
        return ErrorReason.RESTRICTED
    if "429" in text or "too many requests" in text:
        return ErrorReason.QUOTA
    if "timed out" in text or "timeout" in text:
        return ErrorReason.TIMEOUT
    return ErrorReason.NETWORK


def select_audio_format(formats: list) -> dict | None:
    candidates = []
    preview = False
    for fmt in formats or []:
        if not isinstance(fmt, dict) or not fmt.get("url"):
            continue
        acodec = fmt.get("acodec")
        if acodec in (None, "none"):
            continue
        label = f"{fmt.get('format_id') or ''} {fmt.get('format') or ''}".lower()
        if any(marker in label for marker in PREVIEW_MARKERS):
            preview = True
            continue
        protocol = fmt.get("protocol") or ""
        score = 0
        if "m3u8" in protocol:
            score += 10
        if "aac" in (fmt.get("format_id") or "") or "mp4a" in (acodec or ""):
            score += 4
        abr = fmt.get("abr") or 0
        candidates.append((score, abr, fmt))
    if not candidates:
        if preview:
            raise SourceError(ErrorReason.PREVIEW_ONLY, "Only a preview is available for this track")
        return None
    candidates.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return candidates[0][2]


class SoundCloudClient:
    def __init__(
        self,
        timeout: float = 25.0,
        concurrency: int = 2,
        python_executable: str | None = None,
    ):
        self.timeout = timeout
        self.python_executable = python_executable or sys.executable
        self._semaphore = asyncio.Semaphore(concurrency)

    async def close(self) -> None:
        return None

    async def _run_extractor(self, args: list[str]) -> str:
        command = [self.python_executable, "-m", "yt_dlp", "--ignore-config", *args]
        async with self._semaphore:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=self.timeout)
            except (TimeoutError, asyncio.CancelledError):
                process.kill()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    log.warning("yt-dlp did not exit after it was killed")
                raise
        if process.returncode != 0:
            stderr_text = stderr.decode("utf-8", errors="replace")[-500:]
            reason = _classify_stderr(stderr_text)
            tail = stderr_text.splitlines()[-1][:160] if stderr_text else ""
            log.info("yt-dlp exited with code %s: %s", process.returncode, tail)
            raise SourceError(reason, f"SoundCloud extraction failed ({reason.value})")
        return stdout.decode("utf-8", errors="replace")

    async def _extract_json(self, args: list[str]) -> dict:
        raw = await self._run_extractor(args)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SourceError(ErrorReason.NETWORK, "The SoundCloud extractor returned unreadable JSON") from exc
        if not isinstance(payload, dict):
            raise SourceError(ErrorReason.NETWORK, "The SoundCloud extractor returned an unexpected JSON type")
        return payload

    async def resolve_url(self, url: str) -> ResolvedMedia:
        payload = await self._extract_json(["--flat-playlist", "-J", url])
        entries = payload.get("entries")
        if entries:
            tracks = [track for track in (track_from_payload(entry) for entry in entries) if track is not None]
            if not tracks:
                raise SourceError(ErrorReason.NOT_FOUND, "This playlist has no readable tracks")
            return ResolvedMedia(
                tracks=tracks,
                kind="playlist",
                title=payload.get("title"),
                url=payload.get("webpage_url") or url,
                total_count=len(entries),
            )
        track = track_from_payload(payload)
        if track is None:
            raise SourceError(ErrorReason.NOT_FOUND, "Could not read a SoundCloud track from this URL")
        return ResolvedMedia(tracks=[track], kind="track", title=track.title, url=track.url)

    async def search_tracks(self, query: str, limit: int = 5) -> SearchResult:
        target = f"scsearch{limit}:{query}"
        payload = await self._extract_json(["--flat-playlist", "-J", target])
        tracks = [
            track
            for track in (track_from_payload(entry) for entry in payload.get("entries") or [])
            if track is not None
        ][:limit]
        if not tracks:
            raise SourceError(ErrorReason.NOT_FOUND, "No matching tracks found")
        return SearchResult(tracks=tracks)

    async def open_stream(self, track: TrackReference) -> StreamDescriptor:
        if track.source is not SourceKind.SOUNDCLOUD:
            raise SourceError(ErrorReason.INVALID_URL, "This track is not from SoundCloud")
        payload = await self._extract_json(["-J", track.url])
        fmt = select_audio_format(payload.get("formats") or [])
        if fmt is None:
            raise SourceError(ErrorReason.RESTRICTED, "SoundCloud returned no playable audio for this track")
        headers = {}
        for name, value in (fmt.get("http_headers") or {}).items():
            if isinstance(value, str):
                headers[name] = value
        protocol = "hls" if "m3u8" in (fmt.get("protocol") or "") else "https"
        return StreamDescriptor(url=fmt["url"], headers=headers, protocol=protocol, seekable=True)
