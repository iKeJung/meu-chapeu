import asyncio
import math
import threading
from datetime import datetime, timezone

import httpx
import tempfile
import urllib.parse
import yt_dlp
import isodate  # type: ignore[import-untyped]
import re

from logs import logger as base_logger
from config import config
from media_file import MediaFile
from pathlib import Path
from arguments import args

__all__ = ["fetch_media_for_query", "MediaFetchError", "is_soundcloud_query"]

_API_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
_API_INFO_URL = "https://www.googleapis.com/youtube/v3/videos"

_logger = base_logger.bind(context="YoutubeDL")
_SAVE_DIR = Path(tempfile.gettempdir()) / 'meu-chapeu'

_client = httpx.AsyncClient()


class MediaFetchError(Exception):
    pass


class _YoutubeDLLogger:
    def debug(self, msg):
        if args.ydl_verbose:
            _logger.info(msg)

    def warning(self, msg):
        _logger.warning(msg)

    def error(self, msg):
        _logger.error(msg)


_YDL_OPTS = {
    'format': 'bestaudio',
    'fixup': 'never',
    'logger': _YoutubeDLLogger(),
    'outtmpl': str(_SAVE_DIR / "%(id)s"),
    'allowed_extractors': ["youtube"],
    'verbose': args.ydl_verbose,
    'extractor_args': {'youtube': {'skip': ['hls', 'translated_subs']}},
    'noplaylist': True
}

_ydl = yt_dlp.YoutubeDL(params=_YDL_OPTS)  # type: ignore[arg-type]

_SC_HOSTS = {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}
_SC_SHORT_HOSTS = {"on.soundcloud.com", "snd.sc"}
_SC_LOCKS = [threading.Lock() for _ in range(64)]
_SC_OPTS = {
    "format": "bestaudio",
    "logger": _YoutubeDLLogger(),
    "fixup": "never",
    "verbose": args.ydl_verbose,
    "allowed_extractors": ["soundcloud", "soundcloud:search"],
    "socket_timeout": 5,
    "retries": 1,
    "extractor_retries": 1,
    "playlistend": 1,
}


def is_soundcloud_query(query: str) -> bool:
    query = query.strip()
    if query.lower().startswith("sc:"):
        return True
    return urllib.parse.urlsplit(query).netloc.lower() in _SC_HOSTS | _SC_SHORT_HOSTS


async def _soundcloud_target(query: str) -> str | None:
    if query.lower().startswith("sc:"):
        term = query[3:].strip()
        return f"scsearch1:{term}" if term else None

    url = urllib.parse.urlsplit(query)
    if url.scheme not in ("http", "https"):
        return None
    if url.netloc.lower() in _SC_SHORT_HOSTS:
        if not re.fullmatch(r"/[a-zA-Z0-9_-]+/?", url.path):
            return None
        # Inspect the redirect before making any request to its destination.
        response = await _client.get(f"https://{url.netloc}{url.path}", follow_redirects=False)
        if not response.is_redirect:
            return None
        url = urllib.parse.urlsplit(response.headers.get("location", ""))

    if url.netloc.lower() not in _SC_HOSTS or url.scheme not in ("http", "https"):
        return None
    if not re.fullmatch(r"/[\w-]+/[\w:-]+/?", url.path):
        return None
    return "https://soundcloud.com" + url.path.rstrip("/")


def _download_soundcloud(info: dict, path: Path) -> None:
    # Concurrent requests for one track must not write the same .part file.
    with _SC_LOCKS[hash(path) % len(_SC_LOCKS)]:
        if path.is_file():
            return
        try:
            opts = dict(_SC_OPTS, outtmpl=str(path))
            with yt_dlp.YoutubeDL(opts, auto_init=False) as ydl:
                # Reuse the selected audio URL without resolving the track again.
                ydl.process_info(info.copy())
        except (yt_dlp.utils.YoutubeDLError, OSError) as exc:
            raise MediaFetchError("SoundCloud download failed") from exc
        if not path.is_file():
            raise MediaFetchError("SoundCloud did not return an audio file")


def _soundcloud_media(target: str) -> MediaFile | None:
    with yt_dlp.YoutubeDL(dict(_SC_OPTS)) as ydl:
        info = ydl.extract_info(target, download=False)
    if info and target.startswith("scsearch1:"):
        info = next(iter(info.get("entries") or []), None)
    if not info or not info.get("duration") or not info.get("url"):
        return None
    if not str(info.get("id")).isdecimal() or not info.get("webpage_url"):
        return None

    track_id = f"soundcloud-{info['id']}"
    path = _file_path(track_id)
    timestamp = info.get("timestamp")
    return MediaFile(
        id=track_id, file_path=path, link=info["webpage_url"],
        title=info.get("title") or "SoundCloud", thumbnail=info.get("thumbnail"),
        duration=math.ceil(info["duration"]), views=info.get("view_count"),
        likes=info.get("like_count"),
        published_at=datetime.fromtimestamp(timestamp, timezone.utc) if timestamp is not None else None,
        download=lambda: _download_soundcloud(info, path),
    )


async def _video_id_from_search(query: str) -> str | None:
    params = {"part": "snippet",
              "type": "video",
              "key": config.google_api_token,
              "q": query,
              "regionCode": "BR",
              "relevanceLanguage": "pt"}
    headers = {"Accept": "application/json"}
    _logger.info(f"Searching YouTube for query '{query}'")
    res = await _client.get(_API_SEARCH_URL, headers=headers, params=params)
    if res.status_code == 200:
        results = res.json()["items"]
        if len(results) > 0:
            video_id = results[0]["id"]["videoId"]
            _logger.info(f"Found video ID {video_id} for query '{query}'")
            return video_id
        _logger.info(f"Search for '{query}' returned no results")
        return None
    else:
        _logger.warning(f"YouTube API returned {res.status_code}")
        return None


def _file_path(video_id: str) -> Path:
    return _SAVE_DIR / video_id


def _youtube_link(video_id: str) -> str:
    return f"https://youtube.com/watch?v={video_id}"


def _download(video_id: str) -> None:
    path = _file_path(video_id)
    if path.is_file():
        _logger.info(f"Video ID {video_id} is already downloaded, skipping download")
        return

    _logger.info(f"Downloading video ID {video_id}")
    try:
        _ydl.download([_youtube_link(video_id)])
    except yt_dlp.utils.DownloadError as e:
        _logger.error(f"Failed to download video ID {video_id}")
        raise MediaFetchError(f"Could not download video ID {video_id}") from e
    _logger.info(f"Downloaded video ID {video_id} successfully")


def _is_youtube_url(netloc: str) -> bool:
    return netloc.lower() in ["youtu.be", "www.youtube.com", "youtube.com"]


def _validate_video_id(video_id: str | None) -> str | None:
    if video_id is not None and re.fullmatch(r'[a-zA-Z0-9_-]{11}', video_id) is not None:
        return video_id
    return None


def _video_id_from_url(user_query: str) -> str | None:
    parsed_url = urllib.parse.urlparse(user_query)
    parsed_qs = urllib.parse.parse_qs(parsed_url.query)

    if _is_youtube_url(parsed_url.netloc):
        if "v" in parsed_qs:
            return _validate_video_id(parsed_qs["v"][0])
        return _validate_video_id(parsed_url.path[-11:])
    return None


async def _get_video_id(user_query: str) -> str | None:
    video_id = _video_id_from_url(user_query)
    if video_id is not None:
        _logger.info(f"Extracted video ID {video_id} from user query '{user_query}'")
        return video_id
    return await _video_id_from_search(user_query)


async def _build_media_file(video_id: str) -> MediaFile | None:
    params = {"part": ["snippet", "contentDetails", "statistics"],
              "key": config.google_api_token,
              "id": video_id}
    headers = {"Accept": "application/json"}
    _logger.info(f"Fetching metadata for video ID {video_id}")
    res = await _client.get(_API_INFO_URL, headers=headers, params=params)
    if res.status_code == 200:
        data = res.json()["items"][0]
        return MediaFile(id=video_id,
                         file_path=_file_path(video_id),
                         link=_youtube_link(video_id),
                         title=data["snippet"]["title"],
                         thumbnail=data["snippet"]["thumbnails"]["default"]["url"],
                         duration=int(isodate.parse_duration(data["contentDetails"]["duration"]).total_seconds()),
                         views=int(data["statistics"]["viewCount"]),
                         likes=int(data["statistics"]["likeCount"]) if "likeCount" in data["statistics"] else None,
                         published_at=isodate.parse_datetime(data["snippet"]["publishedAt"]),
                         download=lambda: _download(video_id))
    return None


async def fetch_media_for_query(user_query: str) -> MediaFile | None:
    user_query = user_query.strip()
    if is_soundcloud_query(user_query):
        try:
            async with asyncio.timeout(15):
                target = await _soundcloud_target(user_query)
                return await asyncio.to_thread(_soundcloud_media, target) if target else None
        except (TimeoutError, httpx.HTTPError, yt_dlp.utils.YoutubeDLError, ValueError, OSError):
            _logger.warning("SoundCloud track lookup failed")
            return None

    video_id = await _get_video_id(user_query)
    if video_id is None:
        _logger.warning(f"Failed to find video for query '{user_query}'")
        return None

    media_file = await _build_media_file(video_id)
    if media_file is None:
        _logger.error(f"Failed to retrieve data about video ID {video_id} for query '{user_query}'")
        return None

    return media_file
