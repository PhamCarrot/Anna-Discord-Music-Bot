import aiohttp

from bot.links import classify_link, looks_like_url
from bot.models import (
    ErrorReason,
    ResolvedMedia,
    SearchResult,
    SourceError,
    SourceKind,
    StreamDescriptor,
    TrackReference,
)
from bot.sources.soundcloud import SoundCloudClient


class SourceManager:
    def __init__(
        self,
        soundcloud: SoundCloudClient | None,
        import_limit: int = 50,
        session: aiohttp.ClientSession | None = None,
    ):
        self.soundcloud = soundcloud
        self.import_limit = import_limit
        self.session = session

    async def close(self) -> None:
        if self.soundcloud is not None:
            await self.soundcloud.close()
        if self.session is not None:
            await self.session.close()

    def _soundcloud(self) -> SoundCloudClient:
        if self.soundcloud is None:
            raise SourceError(ErrorReason.SOURCE_NOT_CONFIGURED, "SoundCloud is unavailable")
        return self.soundcloud

    async def resolve(self, query: str) -> ResolvedMedia:
        if not looks_like_url(query):
            raise SourceError(ErrorReason.INVALID_URL, "The query is not a URL")
        parsed = classify_link(query)
        if parsed is None or parsed.kind is SourceKind.UNKNOWN:
            raise SourceError(ErrorReason.INVALID_URL, "Unrecognized music source")
        if parsed.kind is not SourceKind.SOUNDCLOUD:
            raise SourceError(
                ErrorReason.SOURCE_DISABLED,
                f"Playback from {parsed.kind.value} is currently unavailable",
            )
        resolved = await self._soundcloud().resolve_url(query.strip())
        if resolved.kind == "playlist" and len(resolved.tracks) > self.import_limit:
            return ResolvedMedia(
                resolved.tracks[: self.import_limit],
                resolved.kind,
                resolved.title,
                resolved.url,
                len(resolved.tracks),
            )
        return resolved

    async def search(self, query: str, limit: int = 5) -> SearchResult:
        return await self._soundcloud().search_tracks(query, limit)

    async def open_stream(self, track: TrackReference) -> StreamDescriptor:
        if track.source is not SourceKind.SOUNDCLOUD:
            raise SourceError(
                ErrorReason.SOURCE_DISABLED,
                f"Playback from {track.source.value} is currently unavailable",
            )
        return await self._soundcloud().open_stream(track)
