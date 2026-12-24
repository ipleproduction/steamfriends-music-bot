"""Discord client and slash commands."""

from __future__ import annotations

import asyncio
import logging
import os
import signal

import discord
from discord import app_commands

from .player import LOOKUP_SECONDS, Player, in_youtube_thread, lookup
from .source import Found, TrackError, clock, search
from .ui import MENU_SECONDS, Controls, Results, add_track, card, plain, reply, reply_error, require_voice, same_room

log = logging.getLogger("musicbot")

TYPING_PAUSE_SECONDS = 0.25
SUGGEST_SECONDS = 2.3  # Discord drops suggestions after 3 seconds


class MusicBot(discord.Client):
    def __init__(self, guild_id: int, song_channel_id: int = 0) -> None:
        intents = discord.Intents.none()
        intents.guilds = intents.voice_states = True
        if song_channel_id:  # titles typed in the song channel
            intents.guild_messages = intents.message_content = True
        self.song_channel_id = song_channel_id
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.guild_ref = discord.Object(id=guild_id)
        self.tree = app_commands.CommandTree(self)
        self.player: Player | None = None
        self.join_lock = asyncio.Lock()
        self.typing: dict[int, str] = {}

    async def setup_hook(self) -> None:
        add_commands(self)
        self.add_view(Controls(self))

    async def on_ready(self) -> None:
        log.info("logged in as %s", self.user)
        if self.get_guild(self.guild_ref.id) is None:
            log.warning("not in guild %s yet; waiting for an invite", self.guild_ref.id)
            return
        await self._sync()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if guild.id == self.guild_ref.id:
            await self._sync()

    async def _sync(self) -> None:
        try:
            await self.tree.sync()  # clears global commands left by the bot's previous code
            await self.tree.sync(guild=self.guild_ref)
            log.info("slash commands synced")
        except discord.HTTPException:
            log.exception("slash command sync failed")

    def active(self) -> Player | None:
        return self.player if self.player is not None and self.player.alive else None

    async def on_message(self, message: discord.Message) -> None:
        if message.channel.id != self.song_channel_id or message.author.bot or not message.content.strip():
            return
        if message.attachments or message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        text = message.content.strip()
        if text.startswith("!"):  # commands of the bots used here before
            command, _, text = text.partition(" ")
            if command != "!재생" or not text.strip():
                return
        try:
            async with message.channel.typing():
                await self.request(message, text.strip()[:200])
        except TrackError as exc:
            await message.reply(str(exc), delete_after=8, mention_author=False)
        except discord.HTTPException:
            log.exception("song request failed")

    async def request(self, message: discord.Message, text: str) -> None:
        member = message.author
        require_voice(member)
        if "://" in text:
            await add_track(self, member, message.channel, await lookup(text, member.display_name))
        else:
            view = Results(self, await search_songs(text), member.id, public=True)
            title = f"🔎 {member.mention} **{plain(text, 80)}** 검색 결과"
            await message.channel.send(title, view=view, delete_after=MENU_SECONDS)
        try:
            await message.delete()
        except discord.HTTPException as exc:
            log.warning("could not delete a request message: %s", exc)

    async def player_for(self, member: discord.Member, text_channel: discord.abc.Messageable) -> Player:
        channel = require_voice(member)
        async with self.join_lock:
            player = self.active()
            if player is not None:
                if player.voice.channel == channel:
                    player.notify = text_channel  # the next card appears where people are asking
                    return player
                if player.listeners():
                    raise TrackError(f"지금 {player.voice.channel.mention}에서 노래하고 있어요.")
            if self.player is not None:
                await self.player.stop()  # also waits for one that is still leaving
                self.player = None
            perms = channel.permissions_for(channel.guild.me)
            if not (perms.view_channel and perms.connect and perms.speak):
                raise TrackError("이 음성방에 들어갈 권한이 없어요.")
            try:
                voice = await channel.connect(timeout=20, self_deaf=True)
            except (discord.DiscordException, TimeoutError) as exc:
                log.exception("could not join voice")
                raise TrackError("음성방에 들어가지 못했어요.") from exc
            self.player = Player(voice, text_channel, lambda player: card(self, player))
            return self.player


async def search_songs(text: str) -> tuple[Found, ...]:
    try:
        found = await asyncio.wait_for(in_youtube_thread(search, text), LOOKUP_SECONDS)
    except TimeoutError:
        raise TrackError("유튜브가 응답하지 않아요. 잠시 뒤 다시 해주세요.") from None
    if not found:
        raise TrackError("노래를 찾지 못했어요.")
    return found


async def suggest(bot: MusicBot, user_id: int, text: str) -> list[app_commands.Choice[str]]:
    """Songs to choose from while the user types. Choosing one sends its link."""
    text = text.strip()
    bot.typing[user_id] = text
    if len(text) < 2 or "://" in text:
        return []
    await asyncio.sleep(TYPING_PAUSE_SECONDS)
    if bot.typing.get(user_id) != text:  # a newer keystroke will search instead
        return []
    try:
        # A search that runs late still finishes and is cached for the next keystroke.
        found = await asyncio.wait_for(in_youtube_thread(search, text), SUGGEST_SECONDS)
    except (TrackError, TimeoutError):
        return []
    return [app_commands.Choice(name=f.label, value=f.page_url) for f in found[:12]]


def add_commands(bot: MusicBot) -> None:
    def command(name: str, description: str):
        return bot.tree.command(name=name, description=description, guild=bot.guild_ref)

    @command("재생", "노래 틀기 (제목이나 유튜브 링크)")
    @app_commands.rename(query="노래")
    @app_commands.describe(query="노래 제목으로 검색해서 골라요. 유튜브 링크도 돼요")
    async def play(interaction: discord.Interaction, query: str) -> None:
        require_voice(interaction.user)
        await interaction.response.defer(ephemeral=True)
        if "://" in query:
            track = await lookup(query, interaction.user.display_name)
            await reply(interaction, await add_track(bot, interaction.user, interaction.channel, track))
            return
        view = Results(bot, await search_songs(query.strip()), interaction.user.id)
        await interaction.followup.send(f"🔎 **{plain(query, 80)}** 검색 결과", view=view, ephemeral=True)

    @play.autocomplete("query")
    async def play_suggestions(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return await suggest(bot, interaction.user.id, current)

    @command("건너뛰기", "지금 노래 넘기기")
    async def skip(interaction: discord.Interaction) -> None:
        same_room(bot, interaction).skip()
        await reply(interaction, "⏭️ 넘겼어요.")

    @command("정지", "노래를 멈추고 대기열을 비운 뒤 나가기")
    async def stop(interaction: discord.Interaction) -> None:
        player = same_room(bot, interaction)
        await reply(interaction, "⏹️ 노래를 멈췄어요.")
        await player.stop()

    @command("삭제", "대기열에서 노래 빼기")
    @app_commands.rename(number="번호")
    @app_commands.describe(number="카드나 /대기열에 보이는 번호")
    async def remove(interaction: discord.Interaction, number: app_commands.Range[int, 1]) -> None:
        player = same_room(bot, interaction)
        if number > len(player.queue):
            raise TrackError("그 번호의 노래가 없어요.")
        track = player.queue[number - 1]
        del player.queue[number - 1]
        await reply(interaction, f"🗑️ **{plain(track.title)}** 뺐어요.")
        await player.refresh()

    @command("대기열", "지금 노래와 다음 노래 보기")
    async def show_queue(interaction: discord.Interaction) -> None:
        player = bot.active()
        if player is None or player.current is None:
            raise TrackError("지금 틀고 있는 노래가 없어요.")
        tracks = [player.current, *player.queue]
        lines = [
            f"{'🎵' if i == 0 else f'{i}.'} {discord.utils.escape_markdown(t.title[:80])}"
            f" ({clock(t.seconds)}) · {discord.utils.escape_markdown(t.requested_by)}"
            for i, t in enumerate(tracks[:11])
        ]
        if len(tracks) > 11:
            lines.append(f"외 {len(tracks) - 11}곡")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await reply_error(interaction, getattr(error, "original", error))


async def amain() -> None:
    discord.utils.setup_logging(level=logging.INFO)
    bot = MusicBot(int(os.environ["GUILD_ID"]), int(os.environ.get("SONG_CHANNEL_ID") or 0))
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    async with bot:
        runner = asyncio.create_task(bot.start(os.environ["DISCORD_TOKEN"]))
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        if runner.done():
            runner.result()
        elif (player := bot.active()) is not None:
            await player.stop()


def run() -> None:
    asyncio.run(amain())
