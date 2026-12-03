import asyncio
import json
import sys

import pytest

from bot.links import classify_link
from bot.models import ErrorReason, SourceError, SourceKind
from bot.sources.manager import SourceManager
from bot.sources.soundcloud import SoundCloudClient, normalize_track_id, select_audio_format, track_from_payload
from bot.sources.youtube import YouTubeClient
from bot.sources.ytdlp import _classify_stderr

TRACK_JSON = {
    "id": 45268079,
    "title": "Test Track",
    "uploader": "Test Artist",
    "duration": 324.057,
    "webpage_url": "https://soundcloud.com/artist/bai-hat",
    "thumbnails": [{"url": "https://img.test/small.jpg"}, {"url": "https://img.test/big.jpg"}],
}

FORMAT_HLS = {
    "format_id": "hls_aac_96k",
    "protocol": "m3u8_native",
    "acodec": "mp4a.40.2",
    "url": "https://playback.media-streaming.soundcloud.cloud/signed/index.m3u8",
    "http_headers": {"User-Agent": "ua-test", "Accept": "*/*"},
    "abr": 96,
}


def fake_client(handler, client_class=SoundCloudClient):
    client = client_class(timeout=1)

    async def run(args):
        return handler(args)

    client._run_extractor = run
    return client


def test_classify_supported_and_unsupported_links():
    assert classify_link("https://soundcloud.com/a/b").kind is SourceKind.SOUNDCLOUD
    assert classify_link("https://www.youtube.com/watch?v=x").kind is SourceKind.YOUTUBE
    assert classify_link("https://open.spotify.com/track/x").kind is SourceKind.SPOTIFY
    assert classify_link("https://[") is None


def test_track_payload_mapping_and_id_normalization():
    track = track_from_payload(TRACK_JSON)
    assert track is not None
    assert track.external_id == "soundcloud:tracks:45268079"
    assert track.url == "https://soundcloud.com/artist/bai-hat"
    assert track.artwork_url == "https://img.test/big.jpg"
    assert track.duration_seconds == 324
    assert normalize_track_id("soundcloud:tracks:1") == "soundcloud:tracks:1"
    assert normalize_track_id("123") == "soundcloud:tracks:123"
    assert track_from_payload({"id": 1}) is None


@pytest.mark.asyncio
async def test_resolve_track_url():
    client = fake_client(lambda args: json.dumps(TRACK_JSON))
    resolved = await client.resolve_url("https://soundcloud.com/artist/bai-hat")
    assert resolved.kind == "track"
    assert resolved.tracks[0].title == "Test Track"


@pytest.mark.asyncio
async def test_resolve_playlist_and_import_cap():
    entries = [dict(TRACK_JSON, id=i, webpage_url=f"https://soundcloud.com/a/t{i}") for i in range(60)]
    payload = {"title": "set", "entries": entries, "webpage_url": "https://soundcloud.com/a/sets/x"}
    client = fake_client(lambda args: json.dumps(payload))
    manager = SourceManager(client, import_limit=50)
    resolved = await manager.resolve("https://soundcloud.com/a/sets/x")
    assert resolved.kind == "playlist"
    assert len(resolved.tracks) == 50


@pytest.mark.asyncio
async def test_search_uses_scsearch_and_limits_results():
    captured = []

    def handler(args):
        captured.extend(args)
        entries = [dict(TRACK_JSON, id=i, webpage_url=f"https://soundcloud.com/a/t{i}") for i in range(5)]
        return json.dumps({"entries": entries})

    client = fake_client(handler)
    result = await client.search_tracks("ten bai", limit=5)
    assert any(str(arg).startswith("scsearch5:ten bai") for arg in captured)
    assert len(result.tracks) == 5
    assert all(track.external_id.startswith("soundcloud:tracks:") for track in result.tracks)


@pytest.mark.asyncio
async def test_open_stream_prefers_audio_hls_and_carries_headers():
    payload = dict(TRACK_JSON)
    payload["formats"] = [
        {"format_id": "hls_opus_64k", "protocol": "m3u8_native", "acodec": "opus", "url": "https://cdn.test/opus"},
        FORMAT_HLS,
    ]
    client = fake_client(lambda args: json.dumps(payload))
    track = track_from_payload(TRACK_JSON)
    stream = await client.open_stream(track)
    assert stream.url == FORMAT_HLS["url"]
    assert stream.protocol == "hls"
    assert stream.headers.get("User-Agent") == "ua-test"


def test_select_audio_format_rejects_preview_only():
    with pytest.raises(SourceError) as excinfo:
        select_audio_format([{"format_id": "preview_mp3", "acodec": "mp3", "url": "https://x", "format": "preview"}])
    assert excinfo.value.reason is ErrorReason.PREVIEW_ONLY


def test_select_audio_format_skips_video_only_and_none():
    fmt = select_audio_format(
        [
            {"format_id": "video", "acodec": "none", "url": "https://x"},
            dict(FORMAT_HLS),
        ]
    )
    assert fmt is FORMAT_HLS or fmt["url"] == FORMAT_HLS["url"]


@pytest.mark.asyncio
async def test_extractor_error_classification():
    def geo(args):
        raise SourceError(ErrorReason.RESTRICTED, "geo")

    client = fake_client(geo)
    with pytest.raises(SourceError) as excinfo:
        await client.resolve_url("https://soundcloud.com/a/b")
    assert excinfo.value.reason is ErrorReason.RESTRICTED


@pytest.mark.asyncio
async def test_malformed_json_maps_to_network_error():
    client = fake_client(lambda args: "not-json{{{")
    with pytest.raises(SourceError) as excinfo:
        await client.resolve_url("https://soundcloud.com/a/b")
    assert excinfo.value.reason is ErrorReason.NETWORK


@pytest.mark.asyncio
async def test_open_stream_without_audio_format_is_restricted():
    payload = dict(TRACK_JSON)
    payload["formats"] = [{"format_id": "video", "acodec": "none", "url": "https://x"}]
    client = fake_client(lambda args: json.dumps(payload))
    track = track_from_payload(TRACK_JSON)
    with pytest.raises(SourceError) as excinfo:
        await client.open_stream(track)
    assert excinfo.value.reason is ErrorReason.RESTRICTED


@pytest.mark.asyncio
async def test_stderr_classification():
    assert _classify_stderr("ERROR: geo restriction") is ErrorReason.RESTRICTED
    assert _classify_stderr("ERROR: Sign in to confirm your age") is ErrorReason.RESTRICTED
    assert _classify_stderr("ERROR: Sign in to confirm you’re not a bot") is ErrorReason.UNAUTHORIZED
    assert _classify_stderr("HTTP Error 404: Not Found") is ErrorReason.NOT_FOUND
    assert _classify_stderr("HTTP Error 429") is ErrorReason.QUOTA
    assert _classify_stderr("operation timed out") is ErrorReason.TIMEOUT
    assert _classify_stderr("connection reset") is ErrorReason.NETWORK


@pytest.mark.asyncio
async def test_subprocess_killed_on_timeout(monkeypatch):
    client = SoundCloudClient(timeout=0.3, concurrency=1)
    create_subprocess = asyncio.create_subprocess_exec
    process = None

    async def start_slow_child(*_command, **kwargs):
        nonlocal process
        process = await create_subprocess(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
        return process

    monkeypatch.setattr("bot.sources.ytdlp.asyncio.create_subprocess_exec", start_slow_child)
    with pytest.raises(SourceError) as excinfo:
        await client.search_tracks("test")
    assert excinfo.value.reason is ErrorReason.TIMEOUT
    assert process is not None and process.returncode is not None


@pytest.mark.asyncio
async def test_youtube_search_link_resolution_and_audio_keep_the_same_video():
    video = {"id": "BaW_jenozKc", "title": "Test Video", "uploader": "Test Channel", "duration": 10}
    watch = "https://www.youtube.com/watch?v=BaW_jenozKc"
    audio_url = "https://media.example/audio.webm"
    calls = []

    def extract(args):
        calls.append(args)
        if args[-1] == "ytsearch5:test video":
            return json.dumps({"entries": [None, video, dict(video, id="bad/id")]})
        return json.dumps(dict(video, url=audio_url, http_headers={"User-Agent": "test"}, protocol="https"))

    manager = SourceManager(None, youtube=fake_client(extract, YouTubeClient))
    results = await manager.search("test video", source=SourceKind.YOUTUBE)
    assert len(results.tracks) == 1
    track = results.tracks[0]
    assert (track.source, track.url) == (SourceKind.YOUTUBE, watch)
    resolved = await manager.resolve("https://youtu.be/BaW_jenozKc?list=PLabc")
    assert resolved.tracks == [track]
    stream = await manager.open_stream(track)
    assert (stream.url, stream.headers, stream.protocol) == (audio_url, {"User-Agent": "test"}, "https")
    assert calls[0] == ["--flat-playlist", "-J", "ytsearch5:test video"]
    assert all("--no-playlist" in args and args[-1] == watch for args in calls[1:])


@pytest.mark.asyncio
async def test_youtube_music_and_youtube_batch_playlists_do_not_route_to_a_video():
    manager = SourceManager(None, youtube=fake_client(lambda _: pytest.fail("unexpected extraction"), YouTubeClient))
    with pytest.raises(SourceError) as music:
        await manager.resolve("https://music.youtube.com/watch?v=BaW_jenozKc")
    with pytest.raises(SourceError) as playlist:
        await manager.resolve("https://www.youtube.com/playlist?list=PLabc")
    assert music.value.reason is ErrorReason.SOURCE_DISABLED
    assert playlist.value.reason is ErrorReason.UNSUPPORTED_TYPE
