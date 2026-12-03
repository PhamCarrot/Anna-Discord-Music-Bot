# Anna Discord Music Bot

[Tiếng Việt](docs/README.vi.md)

Anna is a self-hosted Discord music bot for small servers. It plays tracks from YouTube and SoundCloud in voice channels. You can search by title, queue a track from a link, and control playback from the **Now Playing** panel.

Each server has its own queue and shared playlists. Favourites belong to the person who saved them. Anna keeps server settings, playlists, and favourites in SQLite.

## Set up the bot

Use Python 3.11 or 3.12, FFmpeg with HTTPS/HLS and AAC support, and libopus. For YouTube playback, put [Deno 2.3+ or Node.js 22+](https://github.com/yt-dlp/yt-dlp/wiki/EJS) on the bot process's PATH. The Python dependencies include yt-dlp and its YouTube scripts.

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications). Enable **Guild Install** with the `bot` and `applications.commands` scopes.
2. Invite it to your server. Give it **View Channel**, **Send Messages**, **Embed Links**, **Attach Files**, **Read Message History**, **Connect**, and **Speak** in the channels it will use.
3. Clone the repo, install dependencies, and copy the config template.

   ```bash
   git clone https://github.com/PhamCarrot/Anna-Discord-Music-Bot.git
   cd Anna-Discord-Music-Bot
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   cp .env.example .env
   ```

4. Set `DISCORD_TOKEN` in `.env`. For a private bot, set `MUSICBOT_ALLOWED_GUILDS` to your server ID or a comma-separated list of IDs. Start with one audio slot.

   ```bash
   .venv/bin/python main.py --preflight
   .venv/bin/python main.py
   ```

   On Windows, use `py -3.11 -m venv .venv`, `Copy-Item .env.example .env`, and `.venv\Scripts\python.exe` in place of `.venv/bin/python`.

5. In Discord, run `/setup` using an account with **Manage Server**. Pick a music text channel and the voice channels Anna may join. Join one of those voice channels and use `/play` in the music text channel.

## Commands

| Command | What it does |
| --- | --- |
| `/play` | Shows up to five YouTube results with a Queue button per track. Choose `source:SoundCloud` to search SoundCloud. Direct links use their own platform. |
| `/nowplaying` | Shows the playback controls, current track, and queue. |
| `/queue list`, `/queue remove`, `/queue move` | Shows and edits upcoming tracks. |
| `/seek`, `/shuffle`, `/loop`, `/volume` | Changes playback and the queue. |
| `/playlist`, `/favourite` | Manages shared server playlists and personal favourites. |
| `/setup`, `/settings`, `/help` | Sets up music channels or shows command help. |

Anna accepts individual YouTube videos and SoundCloud tracks and playlists. YouTube search can work on hosts where the audio server rejects playback. Use media you have permission to share in your voice channel.

See [Deployment](docs/DEPLOYMENT.md) for Linux and BotKeep Cloud, or [Development](docs/DEVELOPMENT.md) for the code layout and checks.

Licensed under the [GNU AGPL v3.0](LICENSE).
