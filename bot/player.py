"""One queue for the server, played in one voice channel at a time."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import discord

from .source import Track, TrackError, find

log = logging.getLogger("musicbot")

MAX_QUEUE = 50
IDLE_SECONDS = 180  # leave when nothing is queued or nobody is listening
RECONNECT_SECONDS = 30
CHECK_SECONDS = 10
LOOKUP_SECONDS = 45
CARD_SECONDS = 5
BROKEN_SECONDS = 3  # a longer song that ends this fast did not really play
PREPARED_SECONDS = 3600  # stream addresses stop working after some hours
FFMPEG_BEFORE = "-rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn -filter:a volume=0.4"


# Separate from the default pool, which Discord connections need for name lookups.
_youtube = ThreadPoolExecutor(6, thread_name_prefix="youtube")


async def in_youtube_thread(function: Callable, *args):
    return await asyncio.get_running_loop().run_in_executor(_youtube, function, *args)


async def lookup(text: str, requested_by: str = "") -> Track:
    try:
        return await asyncio.wait_for(in_youtube_thread(find, text, requested_by), LOOKUP_SECONDS)
    except TimeoutError:
        raise TrackError("유튜브가 응답하지 않아요. 잠시 뒤 다시 해주세요.") from None


class Player:
    def __init__(
        self,
        voice: discord.VoiceClient,
        notify: discord.abc.Messageable,
        card: Callable[[Player], dict] | None = None,
    ) -> None:
        self.voice, self.notify, self.card = voice, notify, card
        self.message: discord.Message | None = None  # the current now-playing card
        self.repeat = "off"  # off, one, all
        self.shown: Track | None = None  # the song that card is about
        self.loading = False
        self._card_lock = asyncio.Lock()
        self._alone = 0
        self._prepared: tuple[str, float, asyncio.Task[Track]] | None = None
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.closed = False
        self._added = asyncio.Event()
        self._skipped = False
        self.task = asyncio.create_task(self._run())

    @property
    def registered(self) -> bool:
        """False once Discord removed the bot from voice, such as after a kick."""
        return self.voice.guild.voice_client is self.voice

    @property
    def alive(self) -> bool:
        return not self.closed and self.registered

    def add(self, track: Track) -> int:
        """Returns how many tracks play before this one."""
        if len(self.queue) >= MAX_QUEUE:
            raise TrackError(f"대기열은 {MAX_QUEUE}곡까지예요.")
        self.queue.append(track)
        self._added.set()
        return len(self.queue) - 1 + (self.current is not None)

    def listeners(self) -> int:
        return sum(not m.bot for m in self.voice.channel.members)

    async def _say(self, text: str) -> None:
        try:
            await self.notify.send(text, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except (discord.DiscordException, aiohttp.ClientError, OSError) as exc:
            log.warning("could not post: %s", exc)

    async def _show_card(self) -> None:
        """Posts the card at the bottom of the chat and removes the previous one."""
        await self._card_step(self._replace_card)

    async def refresh(self) -> None:
        await self._card_step(self._edit_card)

    async def _card_step(self, step: Callable[[], Awaitable[None]]) -> None:
        """One change at a time, and each is finished even when the player is cancelled.

        Otherwise an earlier edit can land after the final one, or a posted card is forgotten.
        """
        if self.card is None:
            return

        async def run() -> None:
            async with self._card_lock:
                try:
                    await asyncio.wait_for(step(), CARD_SECONDS)
                except (discord.DiscordException, aiohttp.ClientError, OSError) as exc:  # includes TimeoutError
                    log.warning("could not update the card: %s", exc or type(exc).__name__)

        await asyncio.shield(asyncio.create_task(run()))

    async def _replace_card(self) -> None:
        old, self.message = self.message, None
        if old is not None:
            try:
                await old.delete()
            except discord.HTTPException as exc:
                log.warning("could not delete the old card: %s", exc)
        shown = self.current
        self.message = await self.notify.send(**self.card(self), allowed_mentions=discord.AllowedMentions.none())
        self.shown = shown

    async def _edit_card(self) -> None:
        if self.message is not None:
            await self.message.edit(**self.card(self))

    async def _run(self) -> None:
        try:
            while True:
                if not self.queue:
                    self._added.clear()
                    await self.refresh()
                    await asyncio.wait_for(self._added.wait(), IDLE_SECONDS)
                self.current = self.queue.popleft()
                try:
                    await self._play(self.current)
                    if self.repeat == "all":
                        self.queue.append(self.current)
                    elif self.repeat == "one" and not self._skipped:
                        self.queue.appendleft(self.current)
                except TrackError as exc:
                    await self._say(f"{self.current.title}: {exc}")
                except discord.ClientException as exc:
                    log.warning("playback stopped: %s", exc)
                    return
                finally:
                    self.current = None
        except TimeoutError:
            pass
        except Exception:
            log.exception("player failed")
        finally:
            await self._disconnect()

    async def _play(self, track: Track) -> None:
        self._skipped = False
        self.loading = True
        await self._show_card()
        try:
            fresh = await self._resolve(track)
            await self._wait_connected()
        finally:
            self.loading = False
        if self._skipped:
            return
        done, loop = asyncio.Event(), asyncio.get_running_loop()
        errors: list[Exception] = []

        def after(error: Exception | None) -> None:
            if error:
                log.warning("ffmpeg: %s", error)
                errors.append(error)
            loop.call_soon_threadsafe(done.set)

        self.voice.play(
            discord.FFmpegOpusAudio(
                fresh.stream_url, bitrate=128, before_options=FFMPEG_BEFORE, options=FFMPEG_OPTIONS
            ),
            after=after,
        )
        started = time.monotonic()
        await self.refresh()
        lost = 0
        while not done.is_set():
            self._prepare_next()
            try:
                await asyncio.wait_for(done.wait(), CHECK_SECONDS)
            except TimeoutError:
                self._alone = 0 if self.listeners() else self._alone + CHECK_SECONDS
                lost = 0 if self.voice.is_connected() else lost + CHECK_SECONDS
                if not self.registered or self._alone >= IDLE_SECONDS or lost >= RECONNECT_SECONDS:
                    raise discord.ClientException("removed, alone or disconnected") from None

        if not self._skipped and (errors or time.monotonic() - started < min(BROKEN_SECONDS, track.seconds / 2)):
            raise TrackError("재생이 끊겨서 다음으로 넘어가요.")  # and is not repeated

    def _prepare_next(self) -> None:
        """A lookup takes about ten seconds on a small server, so the next song is looked up during this one."""
        if self.queue and (self._prepared is None or self._prepared[0] != self.queue[0].page_url):
            self._drop_prepared()
            url = self.queue[0].page_url
            self._prepared = (url, time.monotonic(), asyncio.create_task(lookup(url)))

    def _drop_prepared(self) -> None:
        if self._prepared is not None:
            task, self._prepared = self._prepared[2], None
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # not needed any more
            task.cancel()

    async def _resolve(self, track: Track) -> Track:
        if self._prepared and self._prepared[0] == track.page_url:
            _, started, task = self._prepared
            if time.monotonic() - started < PREPARED_SECONDS:
                try:
                    return await task
                except TrackError:
                    pass  # try once more below
                finally:
                    self._prepared = None
        return await lookup(track.page_url)

    async def _wait_connected(self) -> None:
        """Voice drops for a few seconds when Discord moves the call to another server."""
        for _ in range(RECONNECT_SECONDS):
            if self.voice.is_connected() or not self.registered:
                break
            await asyncio.sleep(1)
        if not self.voice.is_connected():
            raise discord.ClientException("voice connection lost")

    def skip(self) -> None:
        self._skipped = True
        self.voice.stop()

    def toggle_pause(self) -> None:
        if self.voice.is_paused():
            self.voice.resume()
        else:
            self.voice.pause()

    def shuffle(self) -> None:
        random.shuffle(self.queue)

    async def stop(self) -> None:
        self.queue.clear()
        if not self.closed:  # otherwise it is already disconnecting
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        await self._disconnect()

    async def _disconnect(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._drop_prepared()
        self.voice.stop()
        await self._leave()
        await self.refresh()

    async def _leave(self) -> None:
        if not self.registered:  # a second disconnect would remove a newer session
            return
        try:
            await self.voice.disconnect(force=True)
        except Exception:
            log.warning("disconnect failed", exc_info=True)
