import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    discord_token: str
    data_dir: Path
    database_path: Path
    ffmpeg_executable: str
    audio_slots: int
    allowed_guilds: frozenset[int]
    log_level: str
    queue_limit: int
    playlist_limit: int
    import_limit: int
    progress_update_seconds: int
    idle_disconnect_seconds: int
    paused_release_seconds: int


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _optional(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def load_config(env_file: str | None = None, require_token: bool = True) -> Config:
    load_dotenv(env_file or ".env", override=False)
    data_dir = Path(os.getenv("MUSICBOT_DATA_DIR", "./data")).expanduser().resolve()
    database_raw = os.getenv("MUSICBOT_DATABASE", "").strip()
    database_path = Path(database_raw).expanduser().resolve() if database_raw else data_dir / "musicbot.db"
    allowed_raw = os.getenv("MUSICBOT_ALLOWED_GUILDS", "").strip()
    allowed_guilds = frozenset(int(part.strip()) for part in allowed_raw.split(",") if part.strip().isdigit())
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if require_token and not token:
        raise ValueError("DISCORD_TOKEN is required")
    audio_slots = _int_env("MUSICBOT_AUDIO_SLOTS", 1, 1, 2)
    return Config(
        discord_token=token,
        data_dir=data_dir,
        database_path=database_path,
        ffmpeg_executable=os.getenv("MUSICBOT_FFMPEG", "ffmpeg"),
        audio_slots=audio_slots,
        allowed_guilds=allowed_guilds,
        log_level=os.getenv("MUSICBOT_LOG_LEVEL", "INFO").upper(),
        queue_limit=_int_env("MUSICBOT_QUEUE_LIMIT", 100, 1, 500),
        playlist_limit=_int_env("MUSICBOT_PLAYLIST_LIMIT", 200, 1, 1000),
        import_limit=_int_env("MUSICBOT_IMPORT_LIMIT", 50, 1, 200),
        progress_update_seconds=_int_env("MUSICBOT_PROGRESS_UPDATE_SECONDS", 20, 5, 120),
        idle_disconnect_seconds=_int_env("MUSICBOT_IDLE_DISCONNECT_SECONDS", 120, 10, 3600),
        paused_release_seconds=_int_env("MUSICBOT_PAUSED_RELEASE_SECONDS", 300, 30, 86400),
    )
