"""Download X media via the shared aiohttp session (honors proxy)."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from nonebot.log import logger

from utils.media_cleanup import media_cleanup_scope, remove_media_files
from utils.media_download import DownloadFailure

from .models import TweetItem, TweetMediaItem

# 对齐抖音 file:// 直读上限（QQ / NapCat 视频硬顶约 1GB）。
DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
_CHUNK = 256 * 1024


async def download_url(
    session: aiohttp.ClientSession,
    url: str,
    save_path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    failure: DownloadFailure | None = None,
) -> bool:
    failure = failure or DownloadFailure()
    tmp_path = save_path.with_suffix(save_path.suffix + ".tmp")
    published = False
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=300, sock_connect=15)
        ) as response:
            if response.status != 200:
                return failure.record(f"HTTP {response.status}")
            written = 0
            with open(tmp_path, "wb") as handle:
                async for chunk in response.content.iter_chunked(_CHUNK):
                    written += len(chunk)
                    if written > max_bytes:
                        return failure.record(f"超过 {max_bytes} 字节上限")
                    handle.write(chunk)
        if written <= 0:
            return failure.record("空文件")
        os.replace(str(tmp_path), str(save_path))
        published = True
        return True
    except Exception as exc:
        return failure.record(type(exc).__name__)
    finally:
        if not published:
            remove_media_files("X 下载分片", [tmp_path])


def _suffix_for_item(item: TweetMediaItem) -> str:
    if item.kind == "video":
        return ".mp4"
    path = (urlparse(item.url).path or "").lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        if path.endswith(ext):
            return ext if ext != ".jpeg" else ".jpg"
    return ".jpg"


@media_cleanup_scope()
async def materialize_tweet_media(
    session: aiohttp.ClientSession,
    tweet: TweetItem,
    media_dir: Path,
) -> list[Path]:
    """Download image/video attachments into media_dir; set file_path on items.

    文件名带随机后缀，避免监控与链接解析并发同一 tweet 时互相覆盖 / 误删。
    Returns local paths that should be cleaned up after send.
    """
    paths: list[Path] = []
    media_dir.mkdir(parents=True, exist_ok=True)
    try:
        for index, item in enumerate(tweet.media_items):
            if not item.url:
                continue
            unique = secrets.token_hex(4)
            dest = media_dir / f"x_{tweet.id}_{index}_{unique}{_suffix_for_item(item)}"
            failure = DownloadFailure()
            ok = await download_url(session, item.url, dest, failure=failure)
            if not ok:
                logger.warning(
                    "X 媒体下载失败 tweet_id={} kind={} index={} 原因={}，跳过该段",
                    tweet.id,
                    item.kind,
                    index,
                    failure.reason,
                )
                continue
            item.file_path = dest
            paths.append(dest)
    except BaseException:
        cleanup_media_files(paths)
        for item in tweet.media_items:
            if item.file_path in paths:
                item.file_path = None
        raise
    return paths


# 兼容旧名
async def materialize_tweet_videos(
    session: aiohttp.ClientSession,
    tweet: TweetItem,
    media_dir: Path,
) -> list[Path]:
    return await materialize_tweet_media(session, tweet, media_dir)


def cleanup_media_files(items: list[TweetMediaItem] | list[Path]) -> None:
    paths: list[Path] = []
    for item in items:
        if isinstance(item, Path):
            paths.append(item)
        elif item.file_path is not None:
            paths.append(item.file_path)
    remove_media_files("X 临时媒体", paths)
