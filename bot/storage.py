import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from bot.models import SourceKind, TrackReference

SCHEMA_VERSION = 1


class StorageError(Exception):
    pass


class StorageConflict(StorageError):
    pass


class StorageNotFound(StorageError):
    pass


@dataclass(frozen=True)
class GuildSettings:
    guild_id: int
    text_channel_id: int | None
    voice_channel_ids: list[int]
    volume: int


@dataclass(frozen=True)
class Playlist:
    id: int
    guild_id: int
    name: str
    creator_id: int
    entry_count: int


@dataclass(frozen=True)
class PlaylistEntry:
    id: int
    playlist_id: int
    position: int
    track: TrackReference
    added_by: int


@dataclass(frozen=True)
class Favourite:
    id: int
    user_id: int
    track: TrackReference
    created_at: str


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _track_from_row(row: aiosqlite.Row) -> TrackReference:
    return TrackReference(
        source=SourceKind(row["source"]),
        external_id=row["external_id"],
        url=row["url"],
        title=row["title"],
        artist=row["artist"],
        duration_seconds=row["duration_seconds"],
        artwork_url=row["artwork_url"],
    )


class Storage:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._write_lock = None

    async def connect(self) -> None:
        import asyncio

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = asyncio.Lock()
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA foreign_keys = ON")
        await self._db.execute("PRAGMA journal_mode = WAL")
        await self._migrate()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    def _require_db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Database is not connected")
        return self._db

    async def _migrate(self) -> None:
        db = self._require_db()
        row = await (await db.execute("PRAGMA user_version")).fetchone()
        version = int(row[0])
        if version > SCHEMA_VERSION:
            raise StorageError(f"Database schema {version} is newer than this version of the bot")
        if version == SCHEMA_VERSION:
            return
        async with self._write_lock:
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER PRIMARY KEY,
                    text_channel_id INTEGER,
                    volume INTEGER NOT NULL DEFAULT 100 CHECK(volume BETWEEN 0 AND 100),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS guild_voice_channels (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, channel_id),
                    FOREIGN KEY (guild_id) REFERENCES guild_settings(guild_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL,
                    creator_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (guild_id, name_key)
                );
                CREATE TABLE IF NOT EXISTS playlist_entries (
                    id INTEGER PRIMARY KEY,
                    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    duration_seconds INTEGER,
                    artwork_url TEXT,
                    added_by INTEGER NOT NULL,
                    added_at TEXT NOT NULL,
                    UNIQUE (playlist_id, position)
                );
                CREATE TABLE IF NOT EXISTS favourites (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    duration_seconds INTEGER,
                    artwork_url TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE (user_id, source, external_id)
                );
                """
            )
            await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            await db.commit()

    async def backup_to(self, destination: Path) -> None:
        db = self._require_db()
        await db.commit()
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)

        def copy_database() -> None:
            source = sqlite3.connect(self.path)
            target = sqlite3.connect(destination)
            with target:
                source.backup(target)
            target.close()
            source.close()

        import asyncio

        await asyncio.to_thread(copy_database)

    async def get_guild_settings(self, guild_id: int) -> GuildSettings:
        db = self._require_db()
        cursor = await db.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        if row is None:
            return GuildSettings(guild_id, None, [], 100)
        cursor = await db.execute(
            "SELECT channel_id FROM guild_voice_channels WHERE guild_id = ? ORDER BY position", (guild_id,)
        )
        channels = [int(item[0]) for item in await cursor.fetchall()]
        return GuildSettings(guild_id, row["text_channel_id"], channels, row["volume"])

    async def save_guild_settings(self, guild_id: int, text_channel_id: int, voice_channel_ids: list[int]) -> None:
        db = self._require_db()
        now = utc_now()
        async with self._write_lock:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """
                    INSERT INTO guild_settings(guild_id, text_channel_id, volume, created_at, updated_at)
                    VALUES (?, ?, 100, ?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET text_channel_id = excluded.text_channel_id,
                        updated_at = excluded.updated_at
                    """,
                    (guild_id, text_channel_id, now, now),
                )
                await db.execute("DELETE FROM guild_voice_channels WHERE guild_id = ?", (guild_id,))
                await db.executemany(
                    "INSERT INTO guild_voice_channels(guild_id, channel_id, position) VALUES (?, ?, ?)",
                    [
                        (guild_id, channel_id, index)
                        for index, channel_id in enumerate(dict.fromkeys(voice_channel_ids))
                    ],
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def get_volume(self, guild_id: int) -> int:
        return (await self.get_guild_settings(guild_id)).volume

    async def set_volume(self, guild_id: int, volume: int) -> None:
        if volume < 0 or volume > 100:
            raise ValueError("Volume must be between 0 and 100")
        db = self._require_db()
        now = utc_now()
        async with self._write_lock:
            await db.execute(
                """
                INSERT INTO guild_settings(guild_id, text_channel_id, volume, created_at, updated_at)
                VALUES (?, NULL, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET volume = excluded.volume, updated_at = excluded.updated_at
                """,
                (guild_id, volume, now, now),
            )
            await db.commit()

    async def create_playlist(self, guild_id: int, name: str, creator_id: int) -> Playlist:
        clean = " ".join(name.split()).strip()
        if not clean:
            raise ValueError("Enter a playlist name")
        if len(clean) > 80:
            raise ValueError("Playlist names can be up to 80 characters long")
        db = self._require_db()
        now = utc_now()
        async with self._write_lock:
            try:
                cursor = await db.execute(
                    "INSERT INTO playlists(guild_id, name, name_key, creator_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (guild_id, clean, clean.casefold(), creator_id, now, now),
                )
                await db.commit()
            except aiosqlite.IntegrityError as exc:
                await db.rollback()
                raise StorageConflict("A playlist with that name already exists on this server") from exc
        return Playlist(cursor.lastrowid, guild_id, clean, creator_id, 0)

    async def list_playlists(self, guild_id: int) -> list[Playlist]:
        db = self._require_db()
        cursor = await db.execute(
            """
            SELECT p.*, COUNT(e.id) AS entry_count
            FROM playlists p LEFT JOIN playlist_entries e ON e.playlist_id = p.id
            WHERE p.guild_id = ?
            GROUP BY p.id
            ORDER BY p.name_key
            """,
            (guild_id,),
        )
        return [
            Playlist(row["id"], row["guild_id"], row["name"], row["creator_id"], row["entry_count"])
            for row in await cursor.fetchall()
        ]

    async def get_playlist(self, guild_id: int, name_or_id: str) -> Playlist:
        db = self._require_db()
        if name_or_id.isdigit():
            cursor = await db.execute(
                """
                SELECT p.*, COUNT(e.id) AS entry_count
                FROM playlists p LEFT JOIN playlist_entries e ON e.playlist_id = p.id
                WHERE p.guild_id = ? AND p.id = ?
                GROUP BY p.id
                """,
                (guild_id, int(name_or_id)),
            )
        else:
            cursor = await db.execute(
                """
                SELECT p.*, COUNT(e.id) AS entry_count
                FROM playlists p LEFT JOIN playlist_entries e ON e.playlist_id = p.id
                WHERE p.guild_id = ? AND p.name_key = ?
                GROUP BY p.id
                """,
                (guild_id, " ".join(name_or_id.split()).casefold()),
            )
        row = await cursor.fetchone()
        if row is None:
            raise StorageNotFound("Playlist not found")
        return Playlist(row["id"], row["guild_id"], row["name"], row["creator_id"], row["entry_count"])

    async def delete_playlist(
        self,
        guild_id: int,
        playlist_id: int,
        expected_name: str | None = None,
        expected_creator_id: int | None = None,
    ) -> bool:
        db = self._require_db()
        sql = "DELETE FROM playlists WHERE guild_id = ? AND id = ?"
        params: list = [guild_id, playlist_id]
        if expected_name is not None:
            sql += " AND name = ?"
            params.append(expected_name)
        if expected_creator_id is not None:
            sql += " AND creator_id = ?"
            params.append(expected_creator_id)
        async with self._write_lock:
            cursor = await db.execute(sql, params)
            await db.commit()
            return cursor.rowcount > 0

    async def rename_playlist(self, guild_id: int, playlist_id: int, name: str) -> None:
        clean = " ".join(name.split()).strip()
        if not clean or len(clean) > 80:
            raise ValueError("Playlist names must be between 1 and 80 characters long")
        db = self._require_db()
        async with self._write_lock:
            try:
                cursor = await db.execute(
                    "UPDATE playlists SET name = ?, name_key = ?, updated_at = ? WHERE guild_id = ? AND id = ?",
                    (clean, clean.casefold(), utc_now(), guild_id, playlist_id),
                )
                await db.commit()
            except aiosqlite.IntegrityError as exc:
                await db.rollback()
                raise StorageConflict("A playlist with that name already exists on this server") from exc
        if cursor.rowcount == 0:
            raise StorageNotFound("Playlist not found")

    async def playlist_entries(self, playlist_id: int) -> list[PlaylistEntry]:
        if self._write_lock is None:
            return await self._playlist_entries_unlocked(playlist_id)
        async with self._write_lock:
            return await self._playlist_entries_unlocked(playlist_id)

    async def _playlist_entries_unlocked(self, playlist_id: int) -> list[PlaylistEntry]:
        db = self._require_db()
        cursor = await db.execute(
            "SELECT * FROM playlist_entries WHERE playlist_id = ? ORDER BY position", (playlist_id,)
        )
        return [
            PlaylistEntry(row["id"], row["playlist_id"], row["position"], _track_from_row(row), row["added_by"])
            for row in await cursor.fetchall()
        ]

    async def add_playlist_entry(
        self, playlist_id: int, track: TrackReference, added_by: int, limit: int
    ) -> PlaylistEntry:
        db = self._require_db()
        async with self._write_lock:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute("SELECT COUNT(*) FROM playlist_entries WHERE playlist_id = ?", (playlist_id,))
                count = int((await cursor.fetchone())[0])
                if count >= limit:
                    raise StorageConflict(f"This playlist has reached its limit of {limit} tracks")
                cursor = await db.execute(
                    """
                    INSERT INTO playlist_entries(
                        playlist_id, position, source, external_id, url, title, artist,
                        duration_seconds, artwork_url, added_by, added_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        playlist_id,
                        count,
                        track.source.value,
                        track.external_id,
                        track.url,
                        track.title,
                        track.artist,
                        track.duration_seconds,
                        track.artwork_url,
                        added_by,
                        utc_now(),
                    ),
                )
                await db.commit()
                entry_id = cursor.lastrowid
            except Exception:
                await db.rollback()
                raise
        return PlaylistEntry(entry_id, playlist_id, count, track, added_by)

    async def remove_playlist_entry(self, playlist_id: int, position: int) -> PlaylistEntry:
        db = self._require_db()
        async with self._write_lock:
            await db.execute("BEGIN IMMEDIATE")
            try:
                entries = await self._playlist_entries_unlocked(playlist_id)
                if position < 1 or position > len(entries):
                    raise StorageNotFound("That playlist position is out of range")
                removed = entries[position - 1]
                remaining = [entry for entry in entries if entry.id != removed.id]
                await db.execute("DELETE FROM playlist_entries WHERE playlist_id = ?", (playlist_id,))
                await db.executemany(
                    """
                    INSERT INTO playlist_entries(
                        id, playlist_id, position, source, external_id, url, title, artist,
                        duration_seconds, artwork_url, added_by, added_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            entry.id,
                            playlist_id,
                            index,
                            entry.track.source.value,
                            entry.track.external_id,
                            entry.track.url,
                            entry.track.title,
                            entry.track.artist,
                            entry.track.duration_seconds,
                            entry.track.artwork_url,
                            entry.added_by,
                            utc_now(),
                        )
                        for index, entry in enumerate(remaining)
                    ],
                )
                await db.commit()
                return removed
            except Exception:
                await db.rollback()
                raise

    async def move_playlist_entry(self, playlist_id: int, source_position: int, target_position: int) -> None:
        db = self._require_db()
        async with self._write_lock:
            await db.execute("BEGIN IMMEDIATE")
            try:
                entries = await self._playlist_entries_unlocked(playlist_id)
                if (
                    source_position < 1
                    or source_position > len(entries)
                    or target_position < 1
                    or target_position > len(entries)
                ):
                    raise StorageNotFound("That playlist position is out of range")
                entry = entries.pop(source_position - 1)
                entries.insert(target_position - 1, entry)
                for index, item in enumerate(entries):
                    await db.execute("UPDATE playlist_entries SET position = ? WHERE id = ?", (index + 1000, item.id))
                for index, item in enumerate(entries):
                    await db.execute("UPDATE playlist_entries SET position = ? WHERE id = ?", (index, item.id))
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def add_favourite(self, user_id: int, track: TrackReference) -> tuple[Favourite, bool]:
        db = self._require_db()
        now = utc_now()
        async with self._write_lock:
            cursor = await db.execute(
                """
                INSERT OR IGNORE INTO favourites(
                    user_id, source, external_id, url, title, artist, duration_seconds, artwork_url, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    track.source.value,
                    track.external_id,
                    track.url,
                    track.title,
                    track.artist,
                    track.duration_seconds,
                    track.artwork_url,
                    now,
                ),
            )
            await db.commit()
            created = cursor.rowcount > 0
        cursor = await db.execute(
            "SELECT * FROM favourites WHERE user_id = ? AND source = ? AND external_id = ?",
            (user_id, track.source.value, track.external_id),
        )
        row = await cursor.fetchone()
        favourite = Favourite(row["id"], row["user_id"], _track_from_row(row), row["created_at"])
        return favourite, created

    async def list_favourites(self, user_id: int) -> list[Favourite]:
        db = self._require_db()
        cursor = await db.execute("SELECT * FROM favourites WHERE user_id = ? ORDER BY id", (user_id,))
        return [
            Favourite(row["id"], row["user_id"], _track_from_row(row), row["created_at"])
            for row in await cursor.fetchall()
        ]

    async def remove_favourite(self, user_id: int, favourite_id: int) -> bool:
        db = self._require_db()
        async with self._write_lock:
            cursor = await db.execute("DELETE FROM favourites WHERE user_id = ? AND id = ?", (user_id, favourite_id))
            await db.commit()
            return cursor.rowcount > 0
