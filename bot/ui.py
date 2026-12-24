"""The now-playing card with its buttons, and the menu of search results."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord

from .source import Found, Track, TrackError, clock, shorten

if TYPE_CHECKING:
    from .main import MusicBot
    from .player import Player

log = logging.getLogger("musicbot")

NO_MENTIONS = discord.AllowedMentions.none()
REPEAT_LABELS = {"off": "반복", "one": "한 곡 반복", "all": "전체 반복"}
NEXT_REPEAT = {"off": "one", "one": "all", "all": "off"}
MENU_SECONDS = 180


def plain(text: str, limit: int = 200) -> str:
    return discord.utils.escape_markdown(shorten(text, limit))


async def reply(interaction: discord.Interaction, text: str) -> None:
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


async def reply_error(interaction: discord.Interaction, error: Exception) -> None:
    if isinstance(error, TrackError):
        text = str(error)
    else:
        log.error("interaction failed", exc_info=error)
        text = "문제가 생겨서 처리하지 못했어요."
    try:
        await reply(interaction, text)
    except discord.HTTPException as exc:
        log.warning("could not reply: %s", exc)


def require_voice(member: discord.Member) -> discord.VoiceChannel:
    voice = getattr(member, "voice", None)
    if voice is None or not isinstance(voice.channel, discord.VoiceChannel):
        raise TrackError("먼저 음성방에 들어와 주세요.")
    return voice.channel


def same_room(bot: MusicBot, interaction: discord.Interaction) -> Player:
    player = bot.active()
    if player is None:
        raise TrackError("지금 틀고 있는 노래가 없어요.")
    if require_voice(interaction.user) != player.voice.channel:
        raise TrackError(f"{player.voice.channel.mention}에 있는 사람만 쓸 수 있어요.")
    return player


def pressed_player(bot: MusicBot, interaction: discord.Interaction) -> Player:
    """For card buttons: a late press on the previous song's card must not affect the next song."""
    player = same_room(bot, interaction)
    message = player.message
    if message is None or message.id != interaction.message.id or player.shown is not player.current:
        raise TrackError("이미 지난 카드예요. 맨 아래 새 카드의 버튼을 눌러주세요.")
    return player


async def add_track(bot: MusicBot, member: discord.Member, channel: discord.abc.Messageable, track: Track) -> str:
    player = await bot.player_for(member, channel)
    ahead = player.add(track)
    await player.refresh()
    return f"➕ **{plain(track.title)}** ({clock(track.seconds)})" + (f" · 앞에 {ahead}곡" if ahead else "")


def card(bot: MusicBot, player: Player) -> dict:
    track = player.current
    if track is None or player.closed:
        where = f"<#{bot.song_channel_id}>에 제목을 치거나 " if bot.song_channel_id else ""
        hint = f"{where}`/재생`으로 다시 틀 수 있어요."
        return {"embed": discord.Embed(title="⏹️ 노래를 마쳤어요", description=hint, color=0x80848E), "view": None}
    paused = player.voice.is_paused()
    embed = discord.Embed(
        title="⏳ 노래를 불러오는 중이에요" if player.loading else "⏸️ 잠깐 멈췄어요" if paused else "▶️ 노래를 재생합니다",
        description=f"[{plain(track.title)}]({track.page_url})",
        color=0xFEE75C,
    )
    embed.add_field(name="노래 길이", value=f"`{clock(track.seconds)}`")
    embed.add_field(name="신청자", value=plain(track.requested_by, 40) or "-")
    if player.queue:
        lines = [f"{i}. {plain(t.title, 60)} `{clock(t.seconds)}`" for i, t in enumerate(list(player.queue)[:5], 1)]
        if len(player.queue) > 5:
            lines.append(f"외 {len(player.queue) - 5}곡")
        embed.add_field(name=f"대기열 {len(player.queue)}곡", value="\n".join(lines), inline=False)
    embed.set_thumbnail(url=track.thumbnail)
    return {"embed": embed, "view": Controls(bot, paused=paused, repeat=player.repeat)}


class Controls(discord.ui.View):
    """Fixed button ids, so buttons on old cards still answer after a restart."""

    def __init__(self, bot: MusicBot, *, paused: bool = False, repeat: str = "off") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        if paused:
            self.pause.label, self.pause.emoji = "재생", "▶️"
        self.loop.label = REPEAT_LABELS[repeat]
        if repeat != "off":
            self.loop.style = discord.ButtonStyle.success

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await reply_error(interaction, error)

    @discord.ui.button(label="일시정지", emoji="⏸️", style=discord.ButtonStyle.primary, custom_id="music:pause")
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = pressed_player(self.bot, interaction)
        await interaction.response.defer()
        player.toggle_pause()
        await player.refresh()

    @discord.ui.button(label="스킵", emoji="⏭️", style=discord.ButtonStyle.primary, custom_id="music:skip")
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = pressed_player(self.bot, interaction)
        await interaction.response.defer()
        player.skip()

    @discord.ui.button(label="셔플", emoji="🔀", style=discord.ButtonStyle.primary, custom_id="music:shuffle")
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = pressed_player(self.bot, interaction)
        if len(player.queue) < 2:
            raise TrackError("섞을 노래가 없어요. 대기열에 두 곡 이상 있어야 해요.")
        await interaction.response.defer()
        player.shuffle()
        await player.refresh()

    @discord.ui.button(label="반복", emoji="🔁", style=discord.ButtonStyle.primary, custom_id="music:repeat")
    async def loop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = pressed_player(self.bot, interaction)
        await interaction.response.defer()
        player.repeat = NEXT_REPEAT[player.repeat]
        await player.refresh()

    @discord.ui.button(label="종료", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="music:stop")
    async def stop_music(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player = pressed_player(self.bot, interaction)
        await interaction.response.defer()
        await player.stop()


class Results(discord.ui.View):
    """Search results. In the song channel everyone sees them, but only the person who searched can choose."""

    def __init__(self, bot: MusicBot, found: tuple[Found, ...], owner_id: int, *, public: bool = False) -> None:
        super().__init__(timeout=MENU_SECONDS)
        self.bot, self.owner_id, self.public = bot, owner_id, public
        self.found = {f.page_url: f for f in found[:10]}
        self.menu.options = [
            discord.SelectOption(
                label=shorten(f.title, 100), value=url, description=shorten(f"{clock(f.seconds)} · {f.channel}", 100)
            )
            for url, f in self.found.items()
        ]

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await reply_error(interaction, error)

    @discord.ui.select(placeholder="틀 노래를 골라주세요")
    async def menu(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        if interaction.user.id != self.owner_id:
            raise TrackError("검색한 사람만 고를 수 있어요.")
        require_voice(interaction.user)
        await interaction.response.defer()
        track = self.found[select.values[0]].track(interaction.user.display_name)
        text = await add_track(self.bot, interaction.user, interaction.channel, track)
        if self.public:
            self.stop()
            await interaction.delete_original_response()  # the card shows the song and the queue
            return
        # The menu stays, so several songs can be added from one search.
        await interaction.edit_original_response(content=text, view=self)
