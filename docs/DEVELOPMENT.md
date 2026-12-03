# Development

Use Python 3.11 or 3.12 and install FFmpeg and libopus first. Run these commands from the repository root:

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m ruff check bot tests tools main.py
python -m pytest -q
```

The test suite runs offline. Playback tests use fake Discord clients and source adapters. FFmpeg tests use local fixtures and require FFmpeg on PATH.

## Code layout

| Path | Responsibility |
| --- | --- |
| `main.py`, `bot/config.py`, `bot/preflight.py` | Application startup, environment settings, and runtime checks. |
| `bot/discord_ui/` | Slash commands, channel setup, Now Playing, and button interactions. |
| `bot/sources/` | Link routing and YouTube and SoundCloud adapters backed by yt-dlp. |
| `bot/playback/` | Sessions, queue, voice connections, FFmpeg, and playback slots. |
| `bot/storage.py` | SQLite schema and persistent server settings, playlists, and favourites. |

## Playback and persistence

Each guild has one playback session. The session serializes controls and tracks a generation for the active stream. A callback from an old generation cannot advance a new track. The shared slot manager limits concurrent streams across all guilds.

Each adapter resolves the audio URL at playback time. Keep the original track reference in the queue and database. Keep resolved stream URLs and request headers in memory and out of logs.

SQLite stores server settings, shared playlists, and user favourites. Active sessions and pending queues live in memory and end when the process restarts. Check database migrations with an existing database before deploying a schema change.

For a developer-side check of a public SoundCloud URL, run `python tools/check_soundcloud.py <url>`. The tool can report manifest information. Verify full playback separately in Discord.
