from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SourceKind(StrEnum):
    SOUNDCLOUD = "soundcloud"
    YOUTUBE = "youtube"
    YOUTUBE_MUSIC = "youtube_music"
    SPOTIFY = "spotify"
    APPLE_MUSIC = "apple_music"
    UNKNOWN = "unknown"


class ErrorReason(StrEnum):
    SOURCE_DISABLED = "source_disabled"
    SOURCE_NOT_CONFIGURED = "source_not_configured"
    INVALID_URL = "invalid_url"
    NOT_FOUND = "not_found"
    RESTRICTED = "restricted"
    PREVIEW_ONLY = "preview_only"
    QUOTA = "quota"
    CAPACITY = "capacity"
    TIMEOUT = "timeout"
    DECODER = "decoder"
    NETWORK = "network"
    UNAUTHORIZED = "unauthorized"
    UNSUPPORTED_TYPE = "unsupported_type"
    UNKNOWN = "unknown"


class SourceError(Exception):
    def __init__(self, reason: ErrorReason, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class TrackReference:
    source: SourceKind
    external_id: str
    url: str
    title: str
    artist: str
    duration_seconds: int | None = None
    artwork_url: str | None = None
    access: str = "playable"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def stable_key(self) -> str:
        return f"{self.source}:{self.external_id}"


@dataclass(frozen=True)
class StreamDescriptor:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    protocol: str = "hls"
    seekable: bool = True
    expires_at: float | None = None


@dataclass(frozen=True)
class SearchResult:
    tracks: list[TrackReference]


@dataclass(frozen=True)
class ResolvedMedia:
    tracks: list[TrackReference]
    kind: str
    title: str | None = None
    url: str | None = None
    total_count: int | None = None


def reason_text(reason: ErrorReason) -> str:
    messages = {
        ErrorReason.SOURCE_DISABLED: "Playback from this source is currently unavailable.",
        ErrorReason.SOURCE_NOT_CONFIGURED: "Ask a server administrator to configure this source.",
        ErrorReason.INVALID_URL: "This link is invalid or uses an unsupported format.",
        ErrorReason.NOT_FOUND: "I couldn't find any tracks for that link or search.",
        ErrorReason.RESTRICTED: "This track is restricted or unavailable for playback.",
        ErrorReason.PREVIEW_ONLY: "Only a preview is available for this track.",
        ErrorReason.QUOTA: "The source is rate-limiting requests. Try again later.",
        ErrorReason.CAPACITY: "All playback slots are busy. Try again later.",
        ErrorReason.TIMEOUT: "The source took too long to respond.",
        ErrorReason.DECODER: "FFmpeg could not decode this stream.",
        ErrorReason.NETWORK: "I couldn't connect to the source.",
        ErrorReason.UNAUTHORIZED: "The source requires sign-in from this host before it will play the track.",
        ErrorReason.UNSUPPORTED_TYPE: "This type of content is unsupported.",
        ErrorReason.UNKNOWN: "An unexpected error occurred while opening this source.",
    }
    return messages.get(reason, messages[ErrorReason.UNKNOWN])
