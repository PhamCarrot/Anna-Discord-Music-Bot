import re

from bot.links import classify_link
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

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
AUDIO_FORMAT = "bestaudio[protocol=https]/bestaudio[protocol^=m3u8]"


def _video_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _track_from_payload(data: object) -> TrackReference | None:
    if not isinstance(data, dict):
        return None
    video_id = data.get("id")
    if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
        return None
    if data.get("live_status") in {"is_live", "is_upcoming"} or data.get("is_live"):
        return None
    duration = data.get("duration")
    artwork = data.get("thumbnail")
    if not artwork:
        thumbnails = data.get("thumbnails") or []
        artwork = next(
            (entry["url"] for entry in reversed(thumbnails) if isinstance(entry, dict) and entry.get("url")), None
        )
    return TrackReference(
        source=SourceKind.YOUTUBE,
        external_id=video_id,
        url=_video_url(video_id),
        title=data.get("title") or "Unknown track",
        artist=data.get("artist") or data.get("uploader") or data.get("channel") or "Unknown artist",
        duration_seconds=int(duration) if isinstance(duration, int | float) else None,
        artwork_url=artwork,
    )


class YouTubeClient(YtDlpClient):
    source_name = "YouTube"
    options = ("--js-runtimes", "node")

    async def search_tracks(self, query: str, limit: int = 5) -> SearchResult:
        payload = await self._extract_json(["--flat-playlist", "-J", f"ytsearch{limit}:{query}"])
        tracks = [track for entry in payload.get("entries") or [] if (track := _track_from_payload(entry))][:limit]
        if not tracks:
            raise SourceError(ErrorReason.NOT_FOUND, "No matching YouTube videos found")
        return SearchResult(tracks)

    async def resolve_url(self, url: str) -> ResolvedMedia:
        parsed = classify_link(url)
        if parsed is None or parsed.kind is not SourceKind.YOUTUBE:
            raise SourceError(ErrorReason.INVALID_URL, "This link is not from YouTube")
        if parsed.media_type == "playlist":
            raise SourceError(ErrorReason.UNSUPPORTED_TYPE, "Use a YouTube video link to add a track")
        video_id = parsed.external_id or ""
        if not VIDEO_ID.fullmatch(video_id):
            raise SourceError(ErrorReason.INVALID_URL, "Invalid YouTube video ID")
        payload = await self._extract_video(video_id)
        track = _track_from_payload(payload)
        if track is None or track.external_id != video_id:
            raise SourceError(ErrorReason.RESTRICTED, "This YouTube video is unavailable for playback")
        return ResolvedMedia([track], "track", track.title, track.url)

    async def open_stream(self, track: TrackReference) -> StreamDescriptor:
        video_id = track.external_id
        if track.source is not SourceKind.YOUTUBE or not VIDEO_ID.fullmatch(video_id):
            raise SourceError(ErrorReason.INVALID_URL, "This track is not a valid YouTube video")
        payload = await self._extract_video(video_id)
        if payload.get("id") != video_id or not payload.get("url") or payload.get("is_live"):
            raise SourceError(ErrorReason.RESTRICTED, "YouTube returned no playable audio for this video")
        headers = {name: value for name, value in (payload.get("http_headers") or {}).items() if isinstance(value, str)}
        protocol = "hls" if "m3u8" in (payload.get("protocol") or "") else "https"
        return StreamDescriptor(url=payload["url"], headers=headers, protocol=protocol)

    async def _extract_video(self, video_id: str) -> dict:
        return await self._extract_json(["--no-playlist", "-f", AUDIO_FORMAT, "-J", _video_url(video_id)])
