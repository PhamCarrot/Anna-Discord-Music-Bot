# Deployment

Start by [creating and inviting your Discord app](../README.md#set-up-the-bot). Use a separate test server for your first voice check.

## Configuration

Supply values through the environment or a local `.env` copied from [the template](../.env.example). Environment variables take precedence over `.env`.

| Variable | Use |
| --- | --- |
| `DISCORD_TOKEN` | Required Discord bot token. Keep it in the host's secret settings or in a private environment file. |
| `MUSICBOT_ALLOWED_GUILDS` | Comma-separated server IDs. Leave it empty to register global commands. |
| `MUSICBOT_DATA_DIR` | Writeable, persistent directory. Defaults to `./data`. |
| `MUSICBOT_DATABASE` | Optional custom SQLite file path. Defaults to `musicbot.db` in the data directory. |
| `MUSICBOT_FFMPEG` | Optional FFmpeg executable path. Defaults to `ffmpeg` on PATH. |
| `MUSICBOT_AUDIO_SLOTS` | Maximum concurrent streams across all servers. Starts at `1` and can be set to `2`. |

## BotKeep Cloud

1. Select the Python 3.11 or 3.12 profile and import this repository.
2. Set the required values in **Environment**. Point the data directory to storage that survives a redeploy.
3. Use `python main.py --preflight` as the startup command for the check. Read the console output, then set the start command to `python main.py`.
4. Check FFmpeg and libopus in the selected runtime. For YouTube, check that `deno --version` (2.3 or newer) or `node --version` (22 or newer) works in the Python profile's startup environment.
5. Verify that a test playlist survives a restart and a redeploy before relying on the instance for storage. [BotKeep Python guide](https://botkeep.cloud/docs/python)

## Linux with systemd

Install the system packages. On Debian or Ubuntu with Python 3.11 or 3.12:

```bash
sudo apt-get update
sudo apt-get install --no-install-recommends python3 python3-venv ffmpeg libopus0 sqlite3
```

Install [Deno or Node.js](https://github.com/yt-dlp/yt-dlp/wiki/EJS#step-1-install-a-supported-javascript-runtime) for YouTube playback. Make the executable available on the service's PATH.

Place a checkout at `/opt/anna` and create its virtual environment:

```bash
python3 -m venv /opt/anna/.venv
/opt/anna/.venv/bin/python -m pip install -r /opt/anna/requirements.txt
```

Create a dedicated service user and data directory on a fresh host:

```bash
sudo useradd --system --user-group --home-dir /var/lib/anna --shell /usr/sbin/nologin anna
sudo install -d -m 0750 -o anna -g anna /var/lib/anna
sudo install -d -m 0750 -o root -g anna /etc/anna
sudo install -m 0640 -o root -g anna /opt/anna/.env.example /etc/anna/musicbot.env
sudoedit /etc/anna/musicbot.env
```

Set `MUSICBOT_DATA_DIR=/var/lib/anna` in that file. Check the environment as the service user:

```bash
cd /opt/anna
sudo -u anna .venv/bin/python main.py --env-file /etc/anna/musicbot.env --preflight
```

Save the following as `/etc/systemd/system/anna-musicbot.service`:

```ini
[Unit]
Description=Anna Discord Music Bot
Wants=network-online.target
After=network-online.target

[Service]
User=anna
Group=anna
WorkingDirectory=/opt/anna
EnvironmentFile=/etc/anna/musicbot.env
ExecStart=/opt/anna/.venv/bin/python /opt/anna/main.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemd-analyze verify /etc/systemd/system/anna-musicbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now anna-musicbot
sudo journalctl -u anna-musicbot -n 60 --no-pager
```

Keep the host's outbound UDP available for Discord Voice. Preflight checks the local binaries and directory permissions. Verify voice separately by playing an available track in a test channel.

Check YouTube search and voice playback separately. The audio request can require sign-in or return HTTP 403 even when search works. If that happens, try `/play` with `source:SoundCloud`.

## Backups and troubleshooting

Back up the SQLite file before updating. Stop the bot and copy the database, or use SQLite's `.backup` command while it is running. Restore with the bot stopped. Store a copy outside the host.

- **Commands are missing.** Check the installation scopes, the guild IDs, and the startup logs.
- **Anna cannot join or speak.** Check Connect and Speak in the selected voice channel. Verify the host can reach Discord Voice over outbound UDP.
- **The bot joins but playback fails.** Run preflight for FFmpeg, libopus, and yt-dlp. Try another public SoundCloud track to distinguish a track restriction from a host problem.
