from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from bot.models import SourceKind


@dataclass(frozen=True)
class ParsedLink:
    kind: SourceKind
    url: str
    media_type: str
    external_id: str | None = None
    playlist_id: str | None = None


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def classify_link(raw: str) -> ParsedLink | None:
    text = raw.strip()
    if text.startswith("spotify:"):
        parts = text.split(":")
        if len(parts) >= 3 and parts[1] in {"track", "album", "playlist"}:
            return ParsedLink(SourceKind.SPOTIFY, text, parts[1], parts[2])
        return None
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    host = _host(text)
    path = parsed.path.rstrip("/")
    parts = [part for part in path.split("/") if part]
    query = parse_qs(parsed.query)
    if host in {"soundcloud.com", "on.soundcloud.com"} or host.endswith(".soundcloud.com"):
        media_type = "playlist" if len(parts) >= 3 and parts[1] == "sets" else "track"
        return ParsedLink(SourceKind.SOUNDCLOUD, text, media_type)
    if host in {"youtu.be"}:
        video_id = parts[0] if parts else None
        playlist_id = query.get("list", [None])[0]
        return ParsedLink(
            SourceKind.YOUTUBE,
            text,
            "playlist" if playlist_id and not video_id else "track",
            video_id,
            playlist_id,
        )
    if host in {"youtube.com", "m.youtube.com"} or host.endswith(".youtube.com"):
        kind = SourceKind.YOUTUBE_MUSIC if host == "music.youtube.com" else SourceKind.YOUTUBE
        video_id = query.get("v", [None])[0]
        playlist_id = query.get("list", [None])[0]
        if path == "/watch" and video_id:
            return ParsedLink(kind, text, "track", video_id, playlist_id)
        if path == "/playlist" and playlist_id:
            return ParsedLink(kind, text, "playlist", None, playlist_id)
        if len(parts) >= 2 and parts[0] in {"shorts", "live"}:
            return ParsedLink(kind, text, "track", parts[1], playlist_id)
        return ParsedLink(kind, text, "unknown")
    if host == "open.spotify.com":
        if len(parts) >= 2 and parts[0] in {"track", "album", "playlist"}:
            return ParsedLink(SourceKind.SPOTIFY, text, parts[0], parts[1])
        return ParsedLink(SourceKind.SPOTIFY, text, "unknown")
    if host == "music.apple.com":
        media_type = "unknown"
        external_id = query.get("i", [None])[0]
        if "album" in parts:
            media_type = "track" if external_id else "album"
        elif "playlist" in parts:
            media_type = "playlist"
        return ParsedLink(SourceKind.APPLE_MUSIC, text, media_type, external_id)
    return ParsedLink(SourceKind.UNKNOWN, text, "unknown")


def looks_like_url(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith(("http://", "https://", "spotify:"))
