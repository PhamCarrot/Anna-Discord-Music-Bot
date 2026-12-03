from bot.models import (
    ErrorReason,
    ResolvedMedia,
    SearchResult,
    SourceError,
    SourceKind,
    StreamDescriptor,
    TrackReference,
)
from bot.sources.ytdlp import YtDlpClient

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


class SoundCloudClient(YtDlpClient):
    source_name = "SoundCloud"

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
