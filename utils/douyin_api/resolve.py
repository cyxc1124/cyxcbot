"""Public orchestration: share text → detail → download video / album media."""

from __future__ import annotations

import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from nonebot.log import logger

from utils.media_cleanup import (
    media_cleanup_scope,
    remove_media_files,
    remove_owned_directory,
)
from utils.media_download import DownloadFailure

from .client import DouyinAPIClient, LoginRequiredError, RequestDiagnostics
from .cookies import cookies_from_header
from .download import DEFAULT_MAX_BYTES, download_file
from .media_urls import extract_album_urls, get_content_type, guess_media_extension
from .url_parser import parse_video_url
from .validators import extract_douyin_urls, is_short_url, normalize_short_url
from .video_urls import build_video_url_candidates, download_headers

ContentTypeLabel = Literal["video", "album"]
MediaKind = Literal["video", "image"]
MAX_ALBUM_LIVE_VIDEOS = 3


@dataclass(frozen=True)
class DouyinMediaItem:
    kind: MediaKind
    file_path: Path


@dataclass
class DouyinVideoResult:
    aweme_id: str
    title: str
    author: str
    share_url: str
    file_path: Path
    detail: dict[str, Any]
    content_type: ContentTypeLabel = "video"
    items: list[DouyinMediaItem] = field(default_factory=list)
    omitted_live_count: int = 0

    def __post_init__(self) -> None:
        if not self.items and self.file_path:
            self.items = [DouyinMediaItem(kind="video", file_path=self.file_path)]


class DouyinResolveError(Exception):
    """Raised when a share link cannot be resolved/downloaded."""


def _author_name(detail: dict[str, Any]) -> str:
    author = detail.get("author") if isinstance(detail.get("author"), dict) else {}
    return str(
        author.get("nickname")
        or author.get("unique_id")
        or author.get("short_id")
        or ""
    ).strip()


def _title(detail: dict[str, Any], *, content_type: ContentTypeLabel) -> str:
    desc = str(detail.get("desc") or "").strip()
    if desc:
        return desc
    aweme_id = detail.get("aweme_id") or ""
    label = "抖音图集" if content_type == "album" else "抖音视频"
    return f"{label} {aweme_id}".strip()


def _share_url(
    detail: dict[str, Any],
    fallback: str,
    *,
    content_type: ContentTypeLabel,
) -> str:
    """Prefer canonical www.douyin.com links over tracking share_url.

    ``share_info.share_url`` is often ``iesdouyin.com/share/video/...`` with
    query noise, and albums still use ``/video/`` even though the real page is
    ``/note/{id}``.
    """
    aweme_id = str(detail.get("aweme_id") or "").strip()
    if aweme_id:
        if content_type == "album":
            return f"https://www.douyin.com/note/{aweme_id}"
        return f"https://www.douyin.com/video/{aweme_id}"
    return fallback


def _result(
    *,
    aweme_id: str,
    detail: dict[str, Any],
    resolved_url: str,
    content_type: ContentTypeLabel,
    items: list[DouyinMediaItem],
    omitted_live_count: int,
) -> DouyinVideoResult:
    return DouyinVideoResult(
        aweme_id=aweme_id,
        title=_title(detail, content_type=content_type),
        author=_author_name(detail),
        share_url=_share_url(detail, resolved_url, content_type=content_type),
        file_path=items[0].file_path,
        detail=detail,
        content_type=content_type,
        items=items,
        omitted_live_count=omitted_live_count,
    )


async def _download_video(
    client: DouyinAPIClient,
    detail: dict[str, Any],
    aweme_id: str,
    work_dir: Path,
    *,
    file_stem: str,
    max_bytes: int,
    outputs: list[Path] | None = None,
) -> list[DouyinMediaItem]:
    candidates = build_video_url_candidates(client, detail)
    if not candidates:
        raise DouyinResolveError("未找到可下载的视频地址")

    save_path = work_dir / f"{file_stem}.mp4"
    if outputs is not None:
        outputs.append(save_path)
    session = await client.get_session()
    for url, headers in candidates:
        failure = DownloadFailure()
        ok = await download_file(
            url,
            save_path,
            session,
            headers=headers,
            max_bytes=max_bytes,
            failure=failure,
        )
        if ok and save_path.exists() and save_path.stat().st_size > 0:
            logger.info(
                "抖音视频已下载 aweme_id={} size={}",
                aweme_id,
                save_path.stat().st_size,
            )
            return [DouyinMediaItem(kind="video", file_path=save_path)]
    raise DouyinResolveError(
        f"视频下载失败 aweme_id={aweme_id} 全部候选地址不可用，最后原因={failure.reason}"
    )


async def _download_album(
    client: DouyinAPIClient,
    detail: dict[str, Any],
    aweme_id: str,
    work_dir: Path,
    *,
    file_stem: str,
    max_bytes: int,
    outputs: list[Path] | None = None,
) -> tuple[list[DouyinMediaItem], int]:
    album_urls = extract_album_urls(detail)
    if not album_urls:
        raise DouyinResolveError("未找到可下载的图集地址")

    session = await client.get_session()
    headers = download_headers(client)
    items: list[DouyinMediaItem] = []
    failures = []
    remaining_live = MAX_ALBUM_LIVE_VIDEOS
    omitted_live_count = 0
    for index, media in enumerate(album_urls):
        if media.kind == "video":
            if remaining_live == 0:
                omitted_live_count += 1
                continue
            remaining_live -= 1
        ext = guess_media_extension(media.url, kind=media.kind)
        save_path = work_dir / f"{file_stem}_{index:02d}{ext}"
        if outputs is not None:
            outputs.append(save_path)
        failure = DownloadFailure()
        ok = await download_file(
            media.url,
            save_path,
            session,
            headers=headers,
            max_bytes=max_bytes,
            failure=failure,
        )
        if ok and save_path.exists() and save_path.stat().st_size > 0:
            items.append(DouyinMediaItem(kind=media.kind, file_path=save_path))
        else:
            failures.append(f"index={index} kind={media.kind} 原因={failure.reason}")

    if failures:
        summary = (
            f"抖音图集下载失败 aweme_id={aweme_id} 共 {len(failures)} 项，"
            + "，".join(failures[:5])
        )
        if not items:
            raise DouyinResolveError(summary)
        logger.warning("{}", summary)

    live_count = sum(1 for item in items if item.kind == "video")
    image_count = sum(1 for item in items if item.kind == "image")
    logger.info(
        "抖音图集已下载 aweme_id={} images={} live={} total={} omitted_live={}",
        aweme_id,
        image_count,
        live_count,
        len(items),
        omitted_live_count,
    )
    return items, omitted_live_count


@media_cleanup_scope()
async def resolve_and_download(
    share_text: str,
    cookie_header: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    tmp_dir: Optional[Path] = None,
) -> DouyinVideoResult:
    """Resolve the first Douyin URL in ``share_text`` and download media.

    Cookie 缺省或字段不全仍尝试请求，
    真正失败由短链/详情/下载结果决定（如 LoginRequiredError）。

    Supports video and albums, with at most three Live Photo clips per album.
    """
    cookies = cookies_from_header(cookie_header)
    urls = extract_douyin_urls(share_text)
    if not urls:
        raise DouyinResolveError("未识别到抖音链接")

    async with DouyinAPIClient(cookies) as client:
        resolved_url = urls[0]
        short_link = is_short_url(resolved_url)
        if short_link:
            short = RequestDiagnostics()
            final = await client.resolve_short_url(
                normalize_short_url(resolved_url), diagnostics=short
            )
            if not final:
                raise DouyinResolveError(f"短链解析失败，原因={short.reason}")
            resolved_url = final

        parsed = parse_video_url(resolved_url)
        if not parsed or not parsed.get("aweme_id"):
            if short_link:
                raise DouyinResolveError("短链解析失败，未取得有效作品 ID")
            raise DouyinResolveError("无法从链接提取作品 ID")

        aweme_id = str(parsed["aweme_id"])
        report = RequestDiagnostics()
        try:
            detail = await client.get_video_detail(aweme_id, diagnostics=report)
        except LoginRequiredError:
            raise DouyinResolveError(
                f"获取作品详情失败 aweme_id={aweme_id} attempts={report.attempts} 抖音登录已失效，请更新 Cookie"
            ) from None
        if not detail:
            raise DouyinResolveError(
                f"获取作品详情失败 aweme_id={aweme_id} attempts={report.attempts} 最后原因={report.reason}"
            )

        kind = get_content_type(detail)
        content_type: ContentTypeLabel = "album" if kind == "image" else "video"

        # tmp_dir 为空时自建系统临时目录（失败整目录删）；非空时写入调用方目录
        # （与 B 站一样扁平落盘，文件名带 uuid，避免共享根下并发冲突）。
        owned_temp = tmp_dir is None
        work_dir = (
            Path(tmp_dir) if tmp_dir else Path(tempfile.mkdtemp(prefix="douyin_"))
        )
        work_dir.mkdir(parents=True, exist_ok=True)
        file_stem = f"douyin_{aweme_id}_{uuid.uuid4().hex[:8]}"
        # 共享目录中只清理本次分配的确切路径，不能按文件名前缀删除。
        outputs: list[Path] = []
        succeeded = False
        omitted_live_count = 0
        try:
            if content_type == "album":
                items, omitted_live_count = await _download_album(
                    client,
                    detail,
                    aweme_id,
                    work_dir,
                    file_stem=file_stem,
                    max_bytes=max_bytes,
                    outputs=outputs,
                )
            else:
                items = await _download_video(
                    client,
                    detail,
                    aweme_id,
                    work_dir,
                    file_stem=file_stem,
                    max_bytes=max_bytes,
                    outputs=outputs,
                )
            result = _result(
                aweme_id=aweme_id,
                detail=detail,
                resolved_url=resolved_url,
                content_type=content_type,
                items=items,
                omitted_live_count=omitted_live_count,
            )
            succeeded = True
            return result
        finally:
            if owned_temp and not succeeded:
                remove_owned_directory("抖音下载目录", work_dir)
            elif not owned_temp and not succeeded:
                remove_media_files("抖音下载产物", outputs)
