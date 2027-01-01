"""Extract Bilibili video and live room references from message text."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from html import unescape
from typing import Iterable, Literal
from urllib.parse import parse_qs, urlparse

import aiohttp

from shared.monitor.concurrency import run_with_concurrency
from utils.short_link import (
    http_failure_reason,
    report_short_link_failures,
    request_failure_reason,
)

BV_PATTERN = re.compile(r"BV1[a-zA-Z0-9]{9}")
AV_PATTERN = re.compile(r"(?:^|[^\w])av(\d+)", re.IGNORECASE)
BILIBILI_SHORT_LINK_HOSTS = ("b23.tv", "bili2233.cn")
_SHORT_LINK_HOST_PATTERN = "|".join(
    re.escape(host) for host in BILIBILI_SHORT_LINK_HOSTS
)
BILIBILI_SHORT_URL_PATTERN = re.compile(
    rf"https?://(?:www\.)?(?:{_SHORT_LINK_HOST_PATTERN})"
    r"/[A-Za-z0-9]+(?:\?[^\s<>\"']*)?",
    re.IGNORECASE,
)
BILIBILI_VIDEO_URL_PATTERN = re.compile(
    r"https?://(?:www\.|m\.)?bilibili\.com/video/(BV1[a-zA-Z0-9]{9}|av\d+)"
    r"/?(?:\?[^\s<>\"']*)?",
    re.IGNORECASE,
)
LIVE_URL_PATTERN = re.compile(
    r"https?://(?:www\.|m\.)?live\.bilibili\.com(?:/blanc)?/(\d+)",
    re.IGNORECASE,
)
DYNAMIC_URL_PATTERN = re.compile(
    r"https?://(?:www\.|m\.)?bilibili\.com/opus/(\d+)"
    r"|https?://t\.bilibili\.com/(\d+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BilibiliRef:
    kind: Literal["video", "live", "dynamic"]
    bvid: str | None = None
    aid: int | None = None
    room_id: int | None = None
    dynamic_id: int | None = None
    page: int | None = None  # 0 表示显式指定了非法的 p 参数。


def _normalize_bvid(value: str) -> str:
    if value.upper().startswith("BV"):
        return value if value.startswith("BV") else value.upper()
    return value


def _live_room_id_from_url(url: str) -> int | None:
    match = LIVE_URL_PATTERN.search(url)
    if match:
        return int(match.group(1))

    parsed = urlparse(url)
    if "live.bilibili.com" not in parsed.netloc:
        return None

    query = parse_qs(parsed.query)
    for key in ("room_id", "roomId"):
        values = query.get(key)
        if values and str(values[0]).isdigit():
            return int(values[0])

    path_match = re.search(r"/(\d+)", parsed.path)
    if path_match:
        return int(path_match.group(1))

    return None


def _dynamic_id_from_url(url: str) -> int | None:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        opus_match = re.search(r"/opus/(\d+)", parsed.path, re.IGNORECASE)
        if opus_match:
            return int(opus_match.group(1))

    if host == "t.bilibili.com":
        path_match = re.fullmatch(r"/(\d+)/?", parsed.path)
        if path_match:
            return int(path_match.group(1))

    return None


def _video_ref_from_url(url: str) -> BilibiliRef | None:
    url = unescape(url).rstrip(".,，。!！;；)）]】")
    values = parse_qs(urlparse(url).query, keep_blank_values=True).get("p")
    page = None
    if values is not None:
        page = (
            int(values[0])
            if len(values) == 1 and re.fullmatch(r"[0-9]{1,9}", values[0])
            else 0
        )
    match = BILIBILI_VIDEO_URL_PATTERN.search(url)
    if match:
        ref = match.group(1)
        if ref.lower().startswith("av"):
            return BilibiliRef(kind="video", aid=int(ref[2:]), page=page)
        return BilibiliRef(kind="video", bvid=_normalize_bvid(ref), page=page)

    path = urlparse(url).path
    bv_match = BV_PATTERN.search(path)
    if bv_match:
        return BilibiliRef(
            kind="video", bvid=_normalize_bvid(bv_match.group(0)), page=page
        )

    av_match = re.search(r"/video/av(\d+)", path, re.IGNORECASE)
    if av_match:
        return BilibiliRef(kind="video", aid=int(av_match.group(1)), page=page)

    bv_in_url = BV_PATTERN.search(url)
    if bv_in_url:
        return BilibiliRef(
            kind="video", bvid=_normalize_bvid(bv_in_url.group(0)), page=page
        )

    return None


def _ref_from_url(url: str) -> BilibiliRef | None:
    video_ref = _video_ref_from_url(url)
    if video_ref:
        return video_ref

    room_id = _live_room_id_from_url(url)
    if room_id:
        return BilibiliRef(kind="live", room_id=room_id)

    dynamic_id = _dynamic_id_from_url(url)
    if dynamic_id:
        return BilibiliRef(kind="dynamic", dynamic_id=dynamic_id)

    return None


def _request_headers(
    cookie: str | None = None, *, referer: str = "https://www.bilibili.com/"
) -> dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer,
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


async def resolve_short_url(
    session: aiohttp.ClientSession,
    url: str,
    *,
    cookie: str | None = None,
    failures: Counter[str] | None = None,
) -> str | None:
    """Follow Bilibili short-link redirects and return the final URL."""
    try:
        if urlparse(url).hostname not in ("b23.tv", "www.b23.tv"):
            cookie = None
        async with session.get(
            url,
            allow_redirects=True,
            headers=_request_headers(cookie),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            final = str(response.url)
            reason = http_failure_reason(response.status)
            # 落地页受限时，已展开的作品 ID 仍可用于后续 API 查询。
            if reason is None or _ref_from_url(final):
                return final
    except Exception as exc:
        reason = request_failure_reason(exc)
    if failures is None:
        report_short_link_failures("B 站短链", Counter([reason]))
    else:
        failures[reason] += 1
    return None


def _dedupe_preserve_order(items: Iterable[BilibiliRef]) -> list[BilibiliRef]:
    seen: set[tuple] = set()
    result: list[BilibiliRef] = []
    for item in items:
        key = (
            item.kind,
            item.bvid,
            item.aid,
            item.room_id,
            item.dynamic_id,
            item.page,
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


async def extract_bilibili_refs(
    text: str,
    session: aiohttp.ClientSession,
    *,
    cookie: str | None = None,
    max_count: int = 3,
) -> list[BilibiliRef]:
    """Extract unique video or live room references from plain text."""
    refs: list[BilibiliRef] = []

    for match in BILIBILI_VIDEO_URL_PATTERN.finditer(text):
        ref = _video_ref_from_url(match.group(0))
        if ref:
            refs.append(ref)

    # 完整链接优先，避免链接中的 BV/AV 被再次识别成未指定分 P 的引用。
    bare_text = BILIBILI_VIDEO_URL_PATTERN.sub(" ", text)
    for match in BV_PATTERN.finditer(bare_text):
        refs.append(BilibiliRef(kind="video", bvid=_normalize_bvid(match.group(0))))

    for match in AV_PATTERN.finditer(bare_text):
        refs.append(BilibiliRef(kind="video", aid=int(match.group(1))))

    for match in LIVE_URL_PATTERN.finditer(text):
        refs.append(BilibiliRef(kind="live", room_id=int(match.group(1))))

    for match in DYNAMIC_URL_PATTERN.finditer(text):
        raw_id = next(group for group in match.groups() if group)
        refs.append(BilibiliRef(kind="dynamic", dynamic_id=int(raw_id)))

    short_urls = [match.group(0) for match in BILIBILI_SHORT_URL_PATTERN.finditer(text)]
    failures: Counter[str] = Counter()
    cursor = 0
    while cursor < len(short_urls):
        unique_refs = _dedupe_preserve_order(refs)
        if len(unique_refs) >= max_count:
            break

        remaining = max_count - len(unique_refs)
        batch = short_urls[cursor : cursor + remaining]
        cursor += len(batch)

        async def resolve_short_link(url: str) -> str | None:
            return await resolve_short_url(
                session, url, cookie=cookie, failures=failures
            )

        for final_url in await run_with_concurrency(batch, resolve_short_link):
            if isinstance(final_url, BaseException) or not final_url:
                continue
            parsed = _ref_from_url(final_url)
            if parsed:
                refs.append(parsed)

    report_short_link_failures("B 站短链", failures)
    return _dedupe_preserve_order(refs)[:max_count]


async def extract_video_refs(
    text: str,
    session: aiohttp.ClientSession,
    *,
    cookie: str | None = None,
    max_count: int = 3,
) -> list[tuple[str | None, int | None]]:
    """Backward-compatible video-only extraction."""
    refs = await extract_bilibili_refs(
        text, session, cookie=cookie, max_count=max_count
    )
    result: list[tuple[str | None, int | None]] = []
    for ref in refs:
        if ref.kind == "video":
            result.append((ref.bvid, ref.aid))
    return result
