import discord

TEXT_PERMISSIONS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "embed_links": "Embed Links",
    "attach_files": "Attach Files",
    "read_message_history": "Read Message History",
}

VOICE_PERMISSIONS = {
    "view_channel": "View Channel",
    "connect": "Connect",
    "speak": "Speak",
}


def _channel_id(value) -> int:
    return int(getattr(value, "id", value))


def validate_channels(bot, guild: discord.Guild, text_channel_id: int, voice_channel_ids: list[int]) -> list[str]:
    missing: list[str] = []
    me = guild.me
    if me is None and bot.user is not None:
        me = guild.get_member(bot.user.id)
    if me is None:
        return ["I couldn't check permissions because my server member data is unavailable"]
    text_channel = guild.get_channel(text_channel_id)
    if text_channel is None:
        missing.append("The text channel no longer exists")
    else:
        permissions = text_channel.permissions_for(me)
        for attr, label in TEXT_PERMISSIONS.items():
            if not getattr(permissions, attr, False):
                missing.append(f"{text_channel.mention}: missing {label}")
    for channel_id in voice_channel_ids:
        channel = guild.get_channel(channel_id)
        if channel is None:
            missing.append(f"Voice channel {channel_id} no longer exists")
            continue
        permissions = channel.permissions_for(me)
        for attr, label in VOICE_PERMISSIONS.items():
            if not getattr(permissions, attr, False):
                missing.append(f"{channel.mention}: missing {label}")
    return missing


def setup_summary(guild: discord.Guild, text_channel_id: int, voice_channel_ids: list[int], missing: list[str]) -> str:
    text_channel = guild.get_channel(text_channel_id)
    text_label = text_channel.mention if text_channel is not None else str(text_channel_id)
    voices = []
    for channel_id in voice_channel_ids:
        channel = guild.get_channel(channel_id)
        voices.append(channel.mention if channel is not None else str(channel_id))
    lines = [
        "Review music channel settings",
        f"Text channel: {text_label}",
        "Allowed voice channels: " + ", ".join(voices),
    ]
    if missing:
        lines.append("Missing permissions:")
        lines.extend(f"- {item}" for item in missing)
        lines.append("You can save these settings. Grant the missing permissions before using those channels.")
    else:
        lines.append("The bot has the required permissions in all selected channels.")
    return "\n".join(lines)


class TextChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="Select a text channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.text_channel_id = _channel_id(self.values[0])
        await interaction.response.defer()


class VoiceChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="Select allowed voice channels",
            channel_types=[discord.ChannelType.voice],
            min_values=1,
            max_values=10,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.voice_channel_ids = [_channel_id(value) for value in self.values]
        await interaction.response.defer()


class SetupWizardView(discord.ui.View):
    def __init__(self, bot, owner_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.owner_id = owner_id
        self.text_channel_id: int | None = None
        self.voice_channel_ids: list[int] = []
        self.add_item(TextChannelSelect())
        self.add_item(VoiceChannelSelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who started setup can edit it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Review", style=discord.ButtonStyle.primary, row=3)
    async def review(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if self.text_channel_id is None or not self.voice_channel_ids:
            await interaction.response.send_message(
                "Select one text channel and at least one voice channel.", ephemeral=True
            )
            return
        missing = validate_channels(self.bot, interaction.guild, self.text_channel_id, self.voice_channel_ids)
        content = setup_summary(interaction.guild, self.text_channel_id, self.voice_channel_ids, missing)
        await interaction.response.edit_message(
            content=content,
            view=SetupConfirmView(self.bot, self.owner_id, self.text_channel_id, self.voice_channel_ids),
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=3)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Setup cancelled. No settings were changed.", view=None)


class SetupConfirmView(discord.ui.View):
    def __init__(self, bot, owner_id: int, text_channel_id: int, voice_channel_ids: list[int]):
        super().__init__(timeout=120)
        self.bot = bot
        self.owner_id = owner_id
        self.text_channel_id = text_channel_id
        self.voice_channel_ids = voice_channel_ids

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who started setup can save it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Save settings", style=discord.ButtonStyle.success)
    async def save(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        missing = validate_channels(self.bot, interaction.guild, self.text_channel_id, self.voice_channel_ids)
        await self.bot.storage.save_guild_settings(interaction.guild.id, self.text_channel_id, self.voice_channel_ids)
        session = self.bot.playback.get(interaction.guild.id)
        if session is not None and session.voice_channel_id not in self.voice_channel_ids:
            await self.bot.playback.retire_voice(interaction.guild.id)
        content = "Music channel settings saved."
        if missing:
            content += "\nMissing permissions:\n" + "\n".join(f"- {item}" for item in missing)
        await interaction.response.edit_message(content=content, view=None)
        panel = self.bot.panels.get(interaction.guild.id)
        if session is not None and panel is not None and panel.channel.id != self.text_channel_id:
            await self.bot.refresh_panel(session, regenerate_banner=session.current is not None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Setup cancelled. No settings were changed.", view=None)
