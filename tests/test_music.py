from __future__ import annotations

import asyncio
import types

import pytest

from bot import player as player_module
from bot import main as main_module
from bot import source as source_module
from bot import ui
from bot.player import MAX_QUEUE, Player
from bot.source import MAX_SECONDS, Found, Track, TrackError, clock, pick, search, to_query, units


@pytest.mark.parametrize("url", ["http://192.168.0.1:8080/", "https://youtube.com.evil.io/x", "file:///etc/passwd", "https://soundcloud.com/a"])
def test_only_youtube_links_are_accepted(url):
    with pytest.raises(TrackError):
        to_query(url)


def test_queries():
    with pytest.raises(TrackError):
        to_query("  ")


@pytest.mark.parametrize("url", [
    "https://youtu.be/BzYnNdJhZQw?si=x",
    "https://www.youtube.com/watch?v=BzYnNdJhZQw&list=RDBzYnNdJhZQw&start_radio=1",
    "https://music.youtube.com/watch?list=PL1&v=BzYnNdJhZQw",
    "https://youtube.com/shorts/BzYnNdJhZQw",
])
def test_links_are_reduced_to_the_video(url):
    assert to_query(url) == "https://www.youtube.com/watch?v=BzYnNdJhZQw"


@pytest.mark.parametrize("url", ["https://www.youtube.com/playlist?list=PL1", "https://www.youtube.com/", "https://[bad"])
def test_links_without_a_video_are_refused(url):
    with pytest.raises(TrackError):
        to_query(url)


@pytest.mark.parametrize("info", [None, {"entries": []}, {"url": "x", "is_live": True}, {"url": "x", "duration": MAX_SECONDS + 1}, {"title": "no url"}])
def test_unplayable_results_are_refused(info):
    with pytest.raises(TrackError):
        pick(info)


def test_clock():
    assert clock(253) == "4:13" and clock(3723) == "1:02:03"


class Voice:
    def __init__(self):
        self.channel = types.SimpleNamespace(members=[types.SimpleNamespace(bot=False)])
        self.played, self.after, self.disconnects = [], None, 0
        self.connected = True
        self.guild = types.SimpleNamespace(voice_client=self)
        self.paused = False

    def play(self, source, *, after):
        self.played.append(source)
        self.after = after

    def stop(self):
        if self.after:
            after, self.after = self.after, None
            after(None)

    def is_paused(self):
        return self.paused

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def is_connected(self):
        return self.connected

    async def disconnect(self, force):
        self.disconnects += 1
        await asyncio.sleep(0.01)
        self.guild.voice_client = None


class Chat:
    async def send(self, text, **kw):
        pass


def track(n):
    return Track(f"song{n}", f"page{n}", f"stream{n}", 100)


@pytest.fixture
def voice(monkeypatch):
    monkeypatch.setattr(player_module, "find", lambda url, by="": track(url[-1]))
    monkeypatch.setattr(player_module.discord, "FFmpegOpusAudio", lambda url, **kw: url)
    monkeypatch.setattr(player_module, "BROKEN_SECONDS", 0)
    return Voice()


async def until(check):
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_plays_in_order_and_skips(voice):
    player = Player(voice, Chat())
    assert player.add(track(1)) == 0
    await until(lambda: voice.played == ["stream1"])
    assert player.add(track(2)) == 1
    player.skip()
    await until(lambda: voice.played == ["stream1", "stream2"])
    await player.stop()
    assert player.closed and voice.disconnects == 1 and not player.queue


async def test_leaves_when_idle(voice, monkeypatch):
    monkeypatch.setattr(player_module, "IDLE_SECONDS", 0.05)
    player = Player(voice, Chat())
    await until(lambda: player.closed)
    await player.task
    assert voice.disconnects == 1


async def test_queue_limit(voice):
    player = Player(voice, Chat())
    for i in range(MAX_QUEUE):
        player.add(track(1))
    with pytest.raises(TrackError):
        player.add(track(1))
    await player.stop()


async def test_stop_before_the_task_starts_still_leaves(voice):
    await Player(voice, Chat()).stop()
    assert voice.disconnects == 1


async def test_kick_is_noticed_and_newer_session_is_left_alone(voice):
    player = Player(voice, Chat())
    await asyncio.sleep(0)
    assert player.alive
    voice.guild.voice_client = newer = object()
    assert not player.alive
    await player.stop()
    assert voice.disconnects == 0 and voice.guild.voice_client is newer


async def test_stop_waits_for_a_player_that_is_leaving(voice, monkeypatch):
    monkeypatch.setattr(player_module, "IDLE_SECONDS", 0.02)
    player = Player(voice, Chat())
    await until(lambda: player.closed)
    await player.stop()
    assert voice.disconnects == 1 and voice.guild.voice_client is None


async def test_short_reconnect_keeps_the_queue(voice):
    voice.connected = False
    player = Player(voice, Chat())
    player.add(track(1))
    await asyncio.sleep(0.05)
    assert not voice.played and not player.closed
    voice.connected = True
    await until(lambda: voice.played == ["stream1"])
    await player.stop()


async def test_failed_announcement_does_not_stop_playback(voice):
    class Broken:
        async def send(self, text, **kw):
            raise ConnectionResetError

    player = Player(voice, Broken())
    player.add(track(1))
    await until(lambda: voice.played == ["stream1"])
    await asyncio.sleep(0.02)
    assert player.alive
    await player.stop()


async def test_slow_lookup_is_reported(monkeypatch):
    import time

    monkeypatch.setattr(player_module, "LOOKUP_SECONDS", 0.02)
    monkeypatch.setattr(player_module, "find", lambda *a: time.sleep(0.1))
    with pytest.raises(TrackError):
        await player_module.lookup("x")


def entry(i, seconds, title="t"):
    return {"id": f"video{i:06}", "duration": seconds, "title": title, "channel": "c"}


@pytest.fixture
def pages(monkeypatch):
    source_module._search.cache_clear()
    result = {}
    monkeypatch.setattr(source_module, "_search_page", lambda q: result["song" if q.endswith("official audio") else "plain"])
    yield result
    source_module._search.cache_clear()


def test_search_puts_songs_first_without_duplicates(pages):
    pages["song"] = [entry(1, 7200), entry(2, 200), {"id": "UCchannel", "title": "x"}]
    pages["plain"] = [entry(2, 200), entry(3, 100), entry(4, None), entry(5, MAX_SECONDS + 1)]
    assert [f.page_url[-1] for f in search("아이유")] == ["1", "2", "3"]
    assert to_query("아이유").endswith("video000002")  # not the two-hour mix


def test_search_without_results(pages):
    pages["song"] = pages["plain"] = []
    with pytest.raises(TrackError):
        to_query("zzzz")


def test_labels_fit_discord():
    assert Found("밤편지", "이지금", 254, "u").label == "밤편지 · 이지금 · 4:14"
    assert units(Found("🎄가" * 80, "채널🎧" * 20, 9999, "u").label) <= 100


async def test_only_the_last_keystroke_searches(monkeypatch):
    searched = []
    monkeypatch.setattr(main_module, "TYPING_PAUSE_SECONDS", 0.02)
    monkeypatch.setattr(main_module, "search", lambda t: searched.append(t) or (Found("a", "b", 100, "link"),))
    bot = types.SimpleNamespace(typing={})
    first, last = await asyncio.gather(main_module.suggest(bot, 1, "밤편"), main_module.suggest(bot, 1, "밤편지"))
    assert first == [] and [c.value for c in last] == ["link"] and searched == ["밤편지"]
    assert await main_module.suggest(bot, 1, "https://youtu.be/x") == []


class Card:
    def __init__(self, log):
        self.log = log

    async def edit(self, **kw):
        self.log.append(("edit", kw["embed"].title, kw["view"]))

    async def delete(self):
        self.log.append(("delete",))


class CardChat:
    def __init__(self):
        self.log = []

    async def send(self, text=None, **kw):
        self.log.append(("send", kw["embed"].title, kw["embed"].description))
        return Card(self.log)


def with_card(voice):
    chat = CardChat()
    return Player(voice, chat, lambda p: ui.card(types.SimpleNamespace(song_channel_id=1), p)), chat.log


async def test_card_follows_the_song_and_ends_without_buttons(voice):
    player, log = with_card(voice)
    player.add(track(1))
    await until(lambda: log)
    assert log[0][1].startswith("⏳") and "song1" in log[0][2]
    await until(lambda: log[-1][1].startswith("▶️"))
    player.toggle_pause()
    await player.refresh()
    assert log[-1][1].startswith("⏸️") and log[-1][2].pause.label == "재생"
    player.toggle_pause()
    player.add(track(2))
    player.skip()
    await until(lambda: len([x for x in log if x[0] == "send"]) == 2)
    assert ("delete",) in log
    await player.stop()
    assert log[-1] == ("edit", "⏹️ 노래를 마쳤어요", None)


async def test_repeat_modes(voice):
    player = Player(voice, Chat())
    player.repeat = "one"
    player.add(track(1))
    await until(lambda: len(voice.played) == 1)
    voice.stop()  # the song ends by itself
    await until(lambda: voice.played == ["stream1"] * 2)
    player.add(track(2))
    player.skip()
    await until(lambda: voice.played[-1] == "stream2")
    player.repeat = "all"
    voice.stop()
    await until(lambda: len(voice.played) == 4)
    assert voice.played[-1] == "stream2"
    await player.stop()


async def test_views_fit_discord_limits():
    found = tuple(Found("🎄가" * 80, "채널🎧" * 40, 200 + i, f"https://www.youtube.com/watch?v=video{i:06}") for i in range(13))
    menu = ui.Results(None, found, 1).menu
    assert len(menu.options) == 10
    assert all(units(o.label) <= 100 and units(o.description) <= 100 for o in menu.options)
    assert ui.Controls(None).is_persistent()
    assert found[0].track("x").thumbnail == "https://i.ytimg.com/vi/video000000/hqdefault.jpg"


def request(text, *, voice=True, author_bot=False, channel_id=1):
    calls = []

    async def send(text, **kw):
        calls.append(("send", kw["view"]))

    async def reply(text, **kw):
        calls.append(("reply", text))

    async def delete():
        calls.append(("delete",))

    class Typing:
        async def __aenter__(self): ...
        async def __aexit__(self, *exc): ...

    channel = types.SimpleNamespace(id=channel_id, send=send, typing=Typing)
    author = types.SimpleNamespace(id=7, bot=author_bot, mention="@me", display_name="me", voice=voice)
    return types.SimpleNamespace(content=text, attachments=[], type=main_module.discord.MessageType.default, channel=channel, author=author, reply=reply, delete=delete), calls


@pytest.fixture
def song_bot(monkeypatch):
    def voice_or_error(member):
        if not member.voice:
            raise TrackError("no voice")

    async def fake_search(text):
        fake_search.queries.append(text)
        return (Found("a", "b", 100, "https://www.youtube.com/watch?v=video000001"),)

    fake_search.queries = []
    monkeypatch.setattr(main_module, "require_voice", voice_or_error)
    monkeypatch.setattr(main_module, "search_songs", fake_search)
    return main_module.MusicBot(1, song_channel_id=1), fake_search.queries


async def test_title_in_song_channel_shows_results(song_bot):
    bot, queries = song_bot
    message, calls = request("!재생 밤편지")
    await bot.on_message(message)
    assert queries == ["밤편지"] and [c[0] for c in calls] == ["send", "delete"]
    assert calls[0][1].public and calls[0][1].owner_id == 7


async def test_other_messages_are_left_alone(song_bot):
    bot, queries = song_bot
    for kw in ({"channel_id": 2}, {"author_bot": True}):
        message, calls = request("밤편지", **kw)
        await bot.on_message(message)
        assert not calls
    message, calls = request("!스킵")
    await bot.on_message(message)
    assert not calls
    message, calls = request("밤편지", voice=False)
    await bot.on_message(message)
    assert calls == [("reply", "no voice")] and not queries  # the message is not deleted


async def test_next_song_is_prepared_during_this_one(voice, monkeypatch):
    looked_up = []
    monkeypatch.setattr(player_module, "find", lambda url, by="": looked_up.append(url) or track(url[-1]))
    monkeypatch.setattr(player_module, "CHECK_SECONDS", 0.01)
    player = Player(voice, Chat())
    player.add(track(1))
    player.add(track(2))
    await until(lambda: looked_up == ["page1", "page2"])
    assert voice.played == ["stream1"]
    player.skip()
    await until(lambda: voice.played == ["stream1", "stream2"])
    assert looked_up == ["page1", "page2"]
    await player.stop()


async def test_stop_during_a_card_edit_still_ends_with_the_final_card(voice):
    player, log = with_card(voice)
    slow = asyncio.Event()
    real_edit = Card.edit

    async def edit(self, **kw):
        if not slow.is_set():
            slow.set()
            await asyncio.sleep(0.05)
        await real_edit(self, **kw)

    Card.edit = edit
    try:
        player.add(track(1))
        await slow.wait()
        await player.stop()
        await asyncio.sleep(0.1)
    finally:
        Card.edit = real_edit
    assert log[-1] == ("edit", "⏹️ 노래를 마쳤어요", None)


async def test_song_added_while_the_queue_ends_is_played(voice):
    player, log = with_card(voice)
    player.add(track(1))
    await until(lambda: voice.played)
    real = player._edit_card

    async def edit():
        await real()
        if player.current is None and not player.queue and len(voice.played) == 1:
            player.add(track(2))

    player._edit_card = edit
    voice.stop()
    await until(lambda: voice.played == ["stream1", "stream2"])
    await player.stop()


async def test_broken_song_is_not_repeated(voice, monkeypatch):
    monkeypatch.setattr(player_module, "BROKEN_SECONDS", 3)
    said = []
    player = Player(voice, Chat())
    player._say = lambda text: said.append(text) or asyncio.sleep(0)
    player.repeat = "all"
    player.add(track(1))
    await until(lambda: voice.played)
    voice.stop()
    await until(lambda: said)
    await asyncio.sleep(0.05)
    assert len(voice.played) == 1 and not player.queue
    await player.stop()


def test_old_card_buttons_are_refused():
    song = track(1)
    room = object()
    player = types.SimpleNamespace(voice=types.SimpleNamespace(channel=room), message=types.SimpleNamespace(id=2), shown=song, current=song)
    bot = types.SimpleNamespace(active=lambda: player)
    press = lambda i: types.SimpleNamespace(user=None, message=types.SimpleNamespace(id=i))
    real, ui.require_voice = ui.require_voice, lambda member: room
    try:
        assert ui.pressed_player(bot, press(2)) is player
        with pytest.raises(TrackError):
            ui.pressed_player(bot, press(1))
        player.current = track(2)  # the next song started, its card is not posted yet
        with pytest.raises(TrackError):
            ui.pressed_player(bot, press(2))
    finally:
        ui.require_voice = real


def test_empty_results_are_not_cached(pages):
    pages["song"] = pages["plain"] = []
    assert search("x1") == ()
    pages["plain"] = [entry(1, 100)]
    assert len(search("x1")) == 1
