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
from bot.sources.youtube import YouTubeClient


class SourceManager:
    def __init__(
        self,
        soundcloud: SoundCloudClient | None,
        import_limit: int = 50,
        session: aiohttp.ClientSession | None = None,
        *,
        youtube: YouTubeClient | None = None,
    ):
        self.soundcloud = soundcloud
        self.youtube = youtube
        self.import_limit = import_limit
        self.session = session

    async def close(self) -> None:
        if self.soundcloud is not None:
            await self.soundcloud.close()
        if self.youtube is not None:
            await self.youtube.close()
        if self.session is not None:
            await self.session.close()

    def _provider(self, source: SourceKind) -> SoundCloudClient | YouTubeClient:
        if source is SourceKind.SOUNDCLOUD:
            provider = self.soundcloud
        elif source is SourceKind.YOUTUBE:
            provider = self.youtube
        else:
            raise SourceError(ErrorReason.SOURCE_DISABLED, f"Playback from {source.value} is currently unavailable")
        if provider is None:
            raise SourceError(ErrorReason.SOURCE_NOT_CONFIGURED, f"Playback from {source.value} is unavailable")
        return provider

    async def resolve(self, query: str) -> ResolvedMedia:
        if not looks_like_url(query):
            raise SourceError(ErrorReason.INVALID_URL, "The query is not a URL")
        parsed = classify_link(query)
        if parsed is None or parsed.kind is SourceKind.UNKNOWN:
            raise SourceError(ErrorReason.INVALID_URL, "Unrecognized music source")
        resolved = await self._provider(parsed.kind).resolve_url(parsed.url)
        if resolved.kind == "playlist" and len(resolved.tracks) > self.import_limit:
            return ResolvedMedia(
                resolved.tracks[: self.import_limit],
                resolved.kind,
                resolved.title,
                resolved.url,
                len(resolved.tracks),
            )
        return resolved

    async def search(self, query: str, limit: int = 5, *, source: SourceKind = SourceKind.SOUNDCLOUD) -> SearchResult:
        return await self._provider(source).search_tracks(query, limit)

    async def open_stream(self, track: TrackReference) -> StreamDescriptor:
        return await self._provider(track.source).open_stream(track)
