import discord
from discord import app_commands
from discord.ext import commands

from bot.discord_ui.panels import ConfirmActionView, TrackSelectView, format_duration
from bot.links import looks_like_url
from bot.models import SourceError, reason_text
from bot.storage import StorageConflict, StorageNotFound


def can_manage_playlist(member: discord.Member, playlist) -> bool:
    return bool(member.guild_permissions.manage_guild) or member.id == playlist.creator_id


class LibraryCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _single_track(self, interaction: discord.Interaction, query: str, callback) -> None:
        try:
            if looks_like_url(query):
                resolved = await self.bot.sources.resolve(query)
                if resolved.kind != "track" or len(resolved.tracks) != 1:
                    await interaction.followup.send("Use a link to a single track.", ephemeral=True)
                    return
                await callback(resolved.tracks[0])
                return
            results = await self.bot.sources.search(query, limit=5)
        except SourceError as exc:
            await interaction.followup.send(reason_text(exc.reason), ephemeral=True)
            return
        if not results.tracks:
            await interaction.followup.send("No playable tracks matched your search.", ephemeral=True)
            return

        async def selected(select_interaction: discord.Interaction, track) -> None:
            await callback(track, select_interaction)

        lines = ["Pick a track within 60 seconds:"]
        for index, track in enumerate(results.tracks, 1):
            lines.append(f"`{index}.` **{track.title}** — {track.artist} `{format_duration(track.duration_seconds)}`")
        await interaction.followup.send(
            "\n".join(lines),
            view=TrackSelectView(interaction.user.id, results.tracks, selected),
            ephemeral=True,
        )

    playlist_group = app_commands.Group(name="playlist", description="Manage server playlists")

    @playlist_group.command(name="create", description="Create an empty server playlist")
    @app_commands.describe(name="Playlist name")
    async def playlist_create(self, interaction: discord.Interaction, name: str) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        try:
            playlist = await self.bot.storage.create_playlist(interaction.guild.id, name, interaction.user.id)
        except (ValueError, StorageConflict) as exc:
            await self.bot.send_ephemeral(interaction, str(exc))
            return
        await self.bot.send_ephemeral(interaction, f"Created **{playlist.name}** (ID `{playlist.id}`).")

    @playlist_group.command(name="list", description="List server playlists")
    async def playlist_list(self, interaction: discord.Interaction) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        playlists = await self.bot.storage.list_playlists(interaction.guild.id)
        if not playlists:
            await self.bot.send_ephemeral(interaction, "This server has no playlists yet.")
            return
        lines = ["Server playlists:"]
        for playlist in playlists[:30]:
            lines.append(
                f"`{playlist.id}` **{playlist.name}** · Tracks: {playlist.entry_count} · <@{playlist.creator_id}>"
            )
        await self.bot.send_ephemeral(interaction, "\n".join(lines))

    async def _get_playlist(self, interaction: discord.Interaction, playlist: str):
        try:
            return await self.bot.storage.get_playlist(interaction.guild.id, playlist)
        except StorageNotFound as exc:
            await self.bot.send_ephemeral(interaction, str(exc))
            return None

    @playlist_group.command(name="show", description="Show entries in a server playlist")
    @app_commands.describe(playlist="Playlist name or ID")
    async def playlist_show(self, interaction: discord.Interaction, playlist: str) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        found = await self._get_playlist(interaction, playlist)
        if found is None:
            return
        entries = await self.bot.storage.playlist_entries(found.id)
        if not entries:
            await self.bot.send_ephemeral(interaction, f"The playlist **{found.name}** is empty.")
            return
        lines = [f"**{found.name}** · Tracks: {len(entries)}"]
        for entry in entries[:30]:
            lines.append(
                f"`{entry.position + 1}.` **{entry.track.title}** — {entry.track.artist} "
                f"`{format_duration(entry.track.duration_seconds)}`"
            )
        if len(entries) > 30:
            lines.append(f"{len(entries) - 30} more tracks.")
        await self.bot.send_ephemeral(interaction, "\n".join(lines))

    @playlist_group.command(name="add", description="Add a track to a server playlist")
    @app_commands.describe(playlist="Playlist name or ID", query="Track URL or name")
    async def playlist_add(self, interaction: discord.Interaction, playlist: str, query: str) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        found = await self._get_playlist(interaction, playlist)
        if found is None:
            return
        await interaction.response.defer(ephemeral=True)

        async def add_track(track, inner_interaction: discord.Interaction | None = None) -> None:
            try:
                entry = await self.bot.storage.add_playlist_entry(
                    found.id, track, interaction.user.id, self.bot.config.playlist_limit
                )
                message = f"Added **{track.title}** to **{found.name}** at position {entry.position + 1}."
            except StorageConflict as exc:
                message = str(exc)
            target = inner_interaction or interaction
            if target.response.is_done():
                await target.followup.send(message, ephemeral=True)
            elif inner_interaction is not None:
                await target.response.edit_message(content=message, view=None)
            else:
                await target.followup.send(message, ephemeral=True)

        await self._single_track(interaction, query, add_track)

    async def _require_playlist_manager(self, interaction: discord.Interaction, playlist: str):
        found = await self._get_playlist(interaction, playlist)
        if found is None:
            return None
        if not can_manage_playlist(interaction.user, found):
            await self.bot.send_ephemeral(
                interaction, "Only the playlist creator or a server administrator can edit this playlist."
            )
            return None
        return found

    @playlist_group.command(name="remove", description="Remove an entry from a server playlist")
    @app_commands.describe(playlist="Playlist name or ID", position="Track position, starting at 1")
    async def playlist_remove(self, interaction: discord.Interaction, playlist: str, position: int) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        found = await self._require_playlist_manager(interaction, playlist)
        if found is None:
            return
        try:
            removed = await self.bot.storage.remove_playlist_entry(found.id, position)
            await self.bot.send_ephemeral(
                interaction, f"Removed **{removed.track.title}** from **{found.name}**."
            )
        except StorageNotFound as exc:
            await self.bot.send_ephemeral(interaction, str(exc))

    @playlist_group.command(name="rename", description="Rename a server playlist")
    @app_commands.describe(playlist="Playlist name or ID", new_name="New Name")
    async def playlist_rename(self, interaction: discord.Interaction, playlist: str, new_name: str) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        found = await self._require_playlist_manager(interaction, playlist)
        if found is None:
            return
        try:
            await self.bot.storage.rename_playlist(interaction.guild.id, found.id, new_name)
            await self.bot.send_ephemeral(interaction, f"Renamed the playlist to **{new_name}**.")
        except (ValueError, StorageConflict, StorageNotFound) as exc:
            await self.bot.send_ephemeral(interaction, str(exc))

    @playlist_group.command(name="move", description="Move an entry inside a server playlist")
    @app_commands.describe(playlist="Playlist name or ID", source="Current position", target="Target position")
    async def playlist_move(self, interaction: discord.Interaction, playlist: str, source: int, target: int) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        found = await self._require_playlist_manager(interaction, playlist)
        if found is None:
            return
        try:
            await self.bot.storage.move_playlist_entry(found.id, source, target)
            await self.bot.send_ephemeral(interaction, f"Moved track {source} to position {target}.")
        except StorageNotFound as exc:
            await self.bot.send_ephemeral(interaction, str(exc))

    @playlist_group.command(name="delete", description="Delete a server playlist after confirmation")
    @app_commands.describe(playlist="Playlist name or ID")
    async def playlist_delete(self, interaction: discord.Interaction, playlist: str) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        found = await self._require_playlist_manager(interaction, playlist)
        if found is None:
            return

        async def confirm(confirm_interaction: discord.Interaction) -> None:
            if not can_manage_playlist(confirm_interaction.user, found):
                await confirm_interaction.response.edit_message(
                    content="You no longer have permission to delete this playlist.",
                    view=None,
                )
                return
            deleted = await self.bot.storage.delete_playlist(
                interaction.guild.id,
                found.id,
                expected_name=found.name,
                expected_creator_id=found.creator_id,
            )
            if deleted:
                message = f"Deleted **{found.name}**."
            else:
                message = "This playlist changed or was deleted. No playlist was removed."
            await confirm_interaction.response.edit_message(content=message, view=None)

        await interaction.response.send_message(
            f"Delete **{found.name}** and all {found.entry_count} saved entries?",
            view=ConfirmActionView(interaction.user.id, "Delete playlist", confirm),
            ephemeral=True,
        )

    @playlist_group.command(name="play", description="Queue tracks from a server playlist")
    @app_commands.describe(playlist="Playlist name or ID")
    async def playlist_play(self, interaction: discord.Interaction, playlist: str) -> None:
        if await self.bot.require_music_channel(interaction) is None:
            return
        found = await self._get_playlist(interaction, playlist)
        if found is None:
            return
        entries = await self.bot.storage.playlist_entries(found.id)
        if not entries:
            await self.bot.send_ephemeral(interaction, f"The playlist **{found.name}** is empty.")
            return
        space = self.bot.queue_space(interaction.guild.id)
        count = min(space, len(entries))
        if count <= 0:
            await self.bot.send_ephemeral(interaction, "The queue is full.")
            return
        tracks = [entry.track for entry in entries[:count]]
        text = (
            f"**{found.name}** has {len(entries)} tracks. Queue space: {space}. "
            f"Add the first {count} tracks from this list?"
        )
        owner_id = interaction.user.id
        guild_id = interaction.guild.id

        def make_confirm(track_snapshot):
            async def confirm(confirm_interaction: discord.Interaction) -> None:
                space_now = self.bot.queue_space(guild_id)
                if space_now <= 0:
                    await confirm_interaction.response.edit_message(
                        content="The queue filled up while you were confirming. No tracks were added.",
                        view=None,
                    )
                    return
                if space_now < len(track_snapshot):
                    shrunk = track_snapshot[:space_now]
                    await confirm_interaction.response.edit_message(
                        content=(
                            f"The queue changed. Slots left: {space_now}. "
                            f"Confirm again to add the first {len(shrunk)} tracks from **{found.name}**."
                        ),
                        view=ConfirmActionView(owner_id, f"Add {len(shrunk)}", make_confirm(shrunk)),
                    )
                    return
                result = await self.bot.enqueue_tracks(confirm_interaction, track_snapshot)
                await confirm_interaction.response.edit_message(content=result.message, view=None)

            return confirm

        await interaction.response.send_message(
            text,
            view=ConfirmActionView(interaction.user.id, f"Add {count}", make_confirm(tracks)),
            ephemeral=True,
        )

    favourite_group = app_commands.Group(name="favourite", description="Manage your personal favourites")

    @favourite_group.command(name="add", description="Add a track to your favourites")
    @app_commands.describe(query="Track URL or name. Leave blank to save the current track")
    async def favourite_add(self, interaction: discord.Interaction, query: str | None = None) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        if query is None:
            session = self.bot.playback.get(interaction.guild.id)
            if session is None or session.current is None:
                await self.bot.send_ephemeral(interaction, "No track is playing. Enter a URL or track name to save.")
                return
            _favourite, created = await self.bot.storage.add_favourite(interaction.user.id, session.current.item.track)
            message = "Added to your favourites." if created else "This track is already in your favourites."
            await self.bot.send_ephemeral(interaction, message)
            return
        await interaction.response.defer(ephemeral=True)

        async def add_track(track, inner_interaction: discord.Interaction | None = None) -> None:
            _favourite, created = await self.bot.storage.add_favourite(interaction.user.id, track)
            message = "Added to your favourites." if created else "This track is already in your favourites."
            target = inner_interaction or interaction
            if inner_interaction is not None and not target.response.is_done():
                await target.response.edit_message(content=message, view=None)
            else:
                await target.followup.send(message, ephemeral=True)

        await self._single_track(interaction, query, add_track)

    @favourite_group.command(name="list", description="List your favourites")
    async def favourite_list(self, interaction: discord.Interaction) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        favourites = await self.bot.storage.list_favourites(interaction.user.id)
        if not favourites:
            await self.bot.send_ephemeral(interaction, "You have no favourites yet.")
            return
        lines = ["Your favourites:"]
        for favourite in favourites[:30]:
            lines.append(
                f"`{favourite.id}` **{favourite.track.title}** — {favourite.track.artist} "
                f"`{format_duration(favourite.track.duration_seconds)}`"
            )
        if len(favourites) > 30:
            lines.append(f"{len(favourites) - 30} more favourites.")
        await self.bot.send_ephemeral(interaction, "\n".join(lines))

    async def _find_favourite(self, interaction: discord.Interaction, favourite_id: int):
        favourites = await self.bot.storage.list_favourites(interaction.user.id)
        for favourite in favourites:
            if favourite.id == favourite_id:
                return favourite
        await self.bot.send_ephemeral(interaction, "That track is not in your favourites.")
        return None

    @favourite_group.command(name="play", description="Play one of your favourites")
    @app_commands.describe(favourite_id="ID shown in /favourite list")
    async def favourite_play(self, interaction: discord.Interaction, favourite_id: int) -> None:
        if await self.bot.require_music_channel(interaction) is None:
            return
        favourite = await self._find_favourite(interaction, favourite_id)
        if favourite is None:
            return
        await interaction.response.defer(ephemeral=True)
        result = await self.bot.enqueue_tracks(interaction, [favourite.track])
        await interaction.followup.send(result.message, ephemeral=True)

    @favourite_group.command(name="remove", description="Remove one of your favourites")
    @app_commands.describe(favourite_id="ID shown in /favourite list")
    async def favourite_remove(self, interaction: discord.Interaction, favourite_id: int) -> None:
        if not await self.bot.require_allowed_guild(interaction):
            return
        removed = await self.bot.storage.remove_favourite(interaction.user.id, favourite_id)
        message = "Removed from your favourites." if removed else "That track is not in your favourites."
        await self.bot.send_ephemeral(interaction, message)
