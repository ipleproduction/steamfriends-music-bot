"""Finds tracks on YouTube with yt-dlp."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

import yt_dlp

MAX_SECONDS = 3 * 3600
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "socket_timeout": 15,
    # Never the generic extractor: it would fetch any address, including the home network.
    "allowed_extractors": [r"youtube", r"youtube:search"],
}

SEARCH_OPTIONS = OPTIONS | {"extract_flat": True, "noplaylist": False, "socket_timeout": 6}


class TrackError(Exception):
    """The message is shown to the user."""


@dataclass(frozen=True)
class Track:
    title: str
    page_url: str
    stream_url: str
    seconds: int
    requested_by: str = ""

    @property
    def thumbnail(self) -> str:
        return f"https://i.ytimg.com/vi/{self.page_url.rsplit('=', 1)[-1]}/hqdefault.jpg"


def to_query(text: str) -> str:
    text = text.strip()
    if not text:
        raise TrackError("노래 제목이나 유튜브 링크를 적어주세요.")
    if "://" in text:
        try:
            url = urlsplit(text)
        except ValueError:
            raise TrackError("링크를 읽지 못했어요.") from None
        if url.scheme not in ("http", "https") or url.hostname not in YOUTUBE_HOSTS:
            raise TrackError("유튜브 링크만 틀 수 있어요.")
        # Keep only the video: yt-dlp refuses links that also name a playlist.
        video = parse_qs(url.query).get("v", [url.path.rstrip("/").rsplit("/", 1)[-1]])[0]
        if url.path.startswith("/playlist") or not VIDEO_ID.fullmatch(video):
            raise TrackError("영상 하나의 링크를 넣어주세요. 재생목록은 틀 수 없어요.")
        return f"https://www.youtube.com/watch?v={video}"
    found = search(text)
    if not found:
        raise TrackError("노래를 찾지 못했어요.")
    # A bare search should play a song, not an hours-long mix or a short teaser.
    return next((f for f in found if 60 <= f.seconds <= 900), found[0]).page_url


def clock(seconds: int) -> str:
    h, rest = divmod(seconds, 3600)
    return f"{h}:{rest // 60:02}:{rest % 60:02}" if h else f"{rest // 60}:{rest % 60:02}"


@dataclass(frozen=True)
class Found:
    title: str
    channel: str
    seconds: int
    page_url: str

    def track(self, requested_by: str) -> Track:
        """The stream address is looked up when the song starts."""
        return Track(self.title, self.page_url, "", self.seconds, requested_by)

    @property
    def label(self) -> str:
        """Discord allows 100 characters, counted as UTF-16 units to be safe."""
        tail = f" · {shorten(self.channel, 24)} · {clock(self.seconds)}"
        return shorten(self.title, 98 - units(tail)) + tail


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def shorten(text: str, limit: int) -> str:
    if units(text) <= limit:
        return text
    while units(text) > limit - 1:
        text = text[:-1]
    return text.rstrip() + "…"


def _search_page(query: str) -> list[dict]:
    with yt_dlp.YoutubeDL(SEARCH_OPTIONS) as ydl:
        return [e for e in ydl.extract_info(query, download=False)["entries"] if e]


class _Incomplete(Exception):
    """Carries results that should be used once but not cached."""


def search(text: str) -> tuple[Found, ...]:
    """Blocking. Songs first, then plain results for the exact words."""
    try:
        return _search(text)
    except _Incomplete as exc:
        return exc.args[0]


@lru_cache(maxsize=256)
def _search(text: str) -> tuple[Found, ...]:
    with ThreadPoolExecutor(2) as pool:
        # A bare artist name otherwise returns news and talk clips.
        pages = [pool.submit(_search_page, q) for q in (f"ytsearch8:{text} official audio", f"ytsearch5:{text}")]
    entries, failed = [], None
    for page in pages:
        try:
            entries += page.result()
        except yt_dlp.utils.YoutubeDLError as exc:
            failed = exc
    if failed and not entries:
        raise TrackError("유튜브에서 노래를 가져오지 못했어요.") from failed
    found = {}
    for e in entries:
        seconds = int(e.get("duration") or 0)  # missing for channels and live streams
        if VIDEO_ID.fullmatch(e.get("id") or "") and 0 < seconds <= MAX_SECONDS:
            url = f"https://www.youtube.com/watch?v={e['id']}"
            found.setdefault(url, Found(e.get("title") or "제목 없음", e.get("channel") or "", seconds, url))
    result = tuple(found.values())
    if failed or not result:
        raise _Incomplete(result)
    return result


def pick(info: dict | None) -> dict:
    if info and "entries" in info:
        info = next((e for e in info["entries"] if e), None)
    if not info:
        raise TrackError("노래를 찾지 못했어요.")
    if info.get("is_live"):
        raise TrackError("실시간 방송은 틀 수 없어요.")
    if (info.get("duration") or 0) > MAX_SECONDS:
        raise TrackError("3시간이 넘는 영상은 틀 수 없어요.")
    if not info.get("url"):
        raise TrackError("이 영상은 틀 수 없어요.")
    return info


def find(text: str, requested_by: str = "") -> Track:
    """Blocking; call it in a thread."""
    query = to_query(text)
    try:
        with yt_dlp.YoutubeDL(OPTIONS) as ydl:
            info = pick(ydl.extract_info(query, download=False))
    except yt_dlp.utils.YoutubeDLError as exc:
        raise TrackError("유튜브에서 노래를 가져오지 못했어요.") from exc
    return Track(
        title=info.get("title") or "제목 없음",
        page_url=info.get("webpage_url") or "",
        stream_url=info["url"],
        seconds=int(info.get("duration") or 0),
        requested_by=requested_by,
    )
