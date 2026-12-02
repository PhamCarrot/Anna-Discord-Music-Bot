import pytest

from bot.models import SourceKind, TrackReference
from bot.storage import Storage, StorageConflict, StorageNotFound


def track(title="song", external_id="soundcloud:tracks:1"):
    return TrackReference(
        source=SourceKind.SOUNDCLOUD,
        external_id=external_id,
        url=f"https://soundcloud.test/{title}",
        title=title,
        artist="artist",
        duration_seconds=180,
        artwork_url="https://img.test/art.jpg",
    )


async def open_storage(tmp_path, name="test.db"):
    storage = Storage(tmp_path / name)
    await storage.connect()
    return storage


@pytest.mark.asyncio
async def test_guild_settings_and_volume_survive_reopen(tmp_path):
    storage = await open_storage(tmp_path)
    await storage.save_guild_settings(10, 20, [30, 31])
    await storage.set_volume(10, 65)
    await storage.close()
    storage = await open_storage(tmp_path)
    settings = await storage.get_guild_settings(10)
    assert settings.text_channel_id == 20
    assert settings.voice_channel_ids == [30, 31]
    assert settings.volume == 65
    other = await storage.get_guild_settings(11)
    assert other.text_channel_id is None
    assert other.volume == 100
    await storage.close()


@pytest.mark.asyncio
async def test_playlist_crud_limits_move_remove_and_isolation(tmp_path):
    storage = await open_storage(tmp_path)
    playlist = await storage.create_playlist(10, "Test Music", 99)
    with pytest.raises(StorageConflict):
        await storage.create_playlist(10, "test  MUSIC", 100)
    other_guild = await storage.create_playlist(11, "Test Music", 100)
    assert other_guild.id != playlist.id
    first = await storage.add_playlist_entry(playlist.id, track("a", "soundcloud:tracks:a"), 99, 3)
    second = await storage.add_playlist_entry(playlist.id, track("b", "soundcloud:tracks:b"), 99, 3)
    third = await storage.add_playlist_entry(playlist.id, track("c", "soundcloud:tracks:c"), 99, 3)
    with pytest.raises(StorageConflict):
        await storage.add_playlist_entry(playlist.id, track("d", "soundcloud:tracks:d"), 99, 3)
    assert [entry.position for entry in await storage.playlist_entries(playlist.id)] == [0, 1, 2]
    await storage.move_playlist_entry(playlist.id, 3, 1)
    entries = await storage.playlist_entries(playlist.id)
    assert [entry.track.title for entry in entries] == ["c", "a", "b"]
    removed = await storage.remove_playlist_entry(playlist.id, 2)
    assert removed.id == first.id
    entries = await storage.playlist_entries(playlist.id)
    assert [entry.track.title for entry in entries] == ["c", "b"]
    assert second.track.title == "b"
    assert third.track.title == "c"
    await storage.rename_playlist(10, playlist.id, "New Name")
    assert (await storage.get_playlist(10, "new name")).id == playlist.id
    with pytest.raises(StorageNotFound):
        await storage.remove_playlist_entry(playlist.id, 99)
    assert await storage.delete_playlist(10, playlist.id)
    assert await storage.playlist_entries(playlist.id) == []
    await storage.close()


@pytest.mark.asyncio
async def test_favourites_are_idempotent_and_user_isolated(tmp_path):
    storage = await open_storage(tmp_path)
    favourite, created = await storage.add_favourite(1, track("a"))
    assert created
    again, created_again = await storage.add_favourite(1, track("a"))
    assert not created_again
    assert again.id == favourite.id
    other, other_created = await storage.add_favourite(2, track("a"))
    assert other_created
    assert other.id != favourite.id
    assert len(await storage.list_favourites(1)) == 1
    assert len(await storage.list_favourites(2)) == 1
    assert not await storage.remove_favourite(2, favourite.id)
    assert await storage.remove_favourite(1, favourite.id)
    assert await storage.list_favourites(1) == []
    assert len(await storage.list_favourites(2)) == 1
    await storage.close()


@pytest.mark.asyncio
async def test_backup_can_be_restored_and_opened(tmp_path):
    storage = await open_storage(tmp_path)
    playlist = await storage.create_playlist(10, "backup", 99)
    await storage.add_playlist_entry(playlist.id, track("a"), 99, 10)
    backup_path = tmp_path / "backup.db"
    await storage.backup_to(backup_path)
    await storage.close()
    restored = await open_storage(tmp_path, "backup.db")
    playlists = await restored.list_playlists(10)
    assert len(playlists) == 1
    assert playlists[0].name == "backup"
    entries = await restored.playlist_entries(playlists[0].id)
    assert len(entries) == 1
    assert entries[0].track.title == "a"
    await restored.close()


@pytest.mark.asyncio
async def test_playlist_compare_and_delete_rejects_recycled_id(tmp_path):
    storage = Storage(tmp_path / "test.db")
    await storage.connect()
    try:
        first = await storage.create_playlist(1, "ca khuc", 100)
        await storage.delete_playlist(1, first.id)
        second = await storage.create_playlist(1, "nhac moi", 200)
        assert second.id == first.id
        deleted = await storage.delete_playlist(
            1, first.id, expected_name="ca khuc", expected_creator_id=100
        )
        assert not deleted
        survivor = await storage.get_playlist(1, str(second.id))
        assert survivor.name == "nhac moi"
        assert survivor.creator_id == 200
        correct = await storage.delete_playlist(
            1, second.id, expected_name="nhac moi", expected_creator_id=200
        )
        assert correct
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_playlist_entry_reads_never_observe_mid_transaction_state(tmp_path):
    import asyncio

    storage = Storage(tmp_path / "t.db")
    await storage.connect()
    try:
        playlist = await storage.create_playlist(1, "st", 5)
        for index in range(12):
            await storage.add_playlist_entry(playlist.id, track(f"t{index}"), 5, 200)
        inconsistent = []

        async def mutate():
            for round_index in range(6):
                await storage.move_playlist_entry(playlist.id, 1, 12)
                await storage.remove_playlist_entry(playlist.id, 12)
                await storage.add_playlist_entry(playlist.id, track(f"r{round_index}"), 5, 200)

        async def observe():
            for _ in range(200):
                entries = await storage.playlist_entries(playlist.id)
                positions = sorted(entry.position for entry in entries)
                if positions != list(range(len(entries))):
                    inconsistent.append(positions)
                await asyncio.sleep(0)

        await asyncio.gather(mutate(), observe())
        assert inconsistent == []
    finally:
        await storage.close()
