"""X (Twitter) API v2 client."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import aiohttp
from nonebot.log import logger

from shared.config.proxy import ProxyConfig
from shared.monitor.check_cycle import PollFailureCollector

from .media import (
    index_media as _index_media,
)
from .media import (
    media_items_for_tweet as _media_items_for_tweet,
)
from .media import (
    media_urls_for_tweet as _media_urls_for_tweet,
)
from .models import TweetItem, XUser, tweet_id_as_int

_API_BASE = "https://api.x.com/2"


_poll_failures = PollFailureCollector("x_poll_failures")
collect_poll_failures = _poll_failures.collect


def _request_failure(action: str, target: str, reason: str) -> None:
    log = logger.debug if _poll_failures.record(reason) else logger.warning
    log("X API {}失败: {} {}", action, target, reason)


def create_session(proxy: ProxyConfig | None = None) -> aiohttp.ClientSession:
    """Create an aiohttp session.

    HTTPS 代理由 aiohttp 维护 TLS；HTTP/SOCKS5 走 ProxyConnector。
    同 session 上的 API、短链接和媒体请求均经代理。
    """
    if proxy is not None and proxy.is_configured:
        url = proxy.to_url()
        if url:
            if proxy.scheme == "https":
                return aiohttp.ClientSession(proxy=url)

            from aiohttp_socks import ProxyConnector

            return aiohttp.ClientSession(connector=ProxyConnector.from_url(url))
    return aiohttp.ClientSession()


@dataclass
class TimelineCatchup:
    user_id: str
    since_id: str | None
    until_id: str | None = None
    items: dict[str, TweetItem] = field(default_factory=dict)
    fetching: bool = False


def _valid_tweet_id(value: str) -> bool:
    return (
        len(value) <= 32
        and value.isascii()
        and value.isdecimal()
        and not value.startswith("0")
    )


def _valid_timeline_page(payload: Any) -> bool:
    """An error or incomplete page must never look like a successful final page."""
    if not isinstance(payload, dict) or payload.get("errors") or payload.get("error"):
        return False
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return False
    if "next_token" in meta and (
        not isinstance(meta["next_token"], str) or not meta["next_token"].strip()
    ):
        return False
    rows = payload.get("data", [] if meta.get("result_count") == 0 else None)
    if not isinstance(rows, list):
        return False
    if "result_count" in meta and (
        type(meta["result_count"]) is not int or meta["result_count"] != len(rows)
    ):
        return False
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("text", ""), str):
            return False
        if not _valid_tweet_id(str(row.get("id", ""))):
            return False
    return True


class XApiClient:
    """Minimal X API v2 client for user lookup and recent tweets."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        bearer: str,
    ) -> None:
        self.session = session
        self.bearer = (bearer or "").strip()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.bearer}",
            "User-Agent": "cyxcbot-x-monitor/1.0",
        }

    def _request_kwargs(self) -> dict[str, Any]:
        return {"headers": self._headers(), "timeout": 30}

    async def get_user_by_username(self, username: str) -> Optional[XUser]:
        """Resolve username (without @) to XUser."""
        key = (username or "").strip().lstrip("@").strip().lower()
        if not key or not self.bearer:
            return None

        url = f"{_API_BASE}/users/by/username/{key}"
        params = {"user.fields": "name,username"}
        try:
            async with self.session.get(
                url, params=params, **self._request_kwargs()
            ) as response:
                if response.status != 200:
                    _request_failure("查询用户", key, f"HTTP {response.status}")
                    return None
                payload = await response.json()
        except Exception as exc:
            _request_failure("查询用户", key, type(exc).__name__)
            return None

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not data.get("id"):
            logger.debug("X API 未找到用户: {}", key)
            return None

        user = XUser(
            id=str(data["id"]),
            username=str(data.get("username") or key)
            .strip()
            .lstrip("@")
            .strip()
            .lower(),
            name=str(data.get("name") or ""),
        )
        return user

    async def fetch_user_tweets(
        self,
        user_id: str,
        *,
        max_results: int = 5,
        since_id: str | None = None,
        username: str = "",
        name: str = "",
        max_pages: int = 20,
        paginate: bool = False,
        catchup: TimelineCatchup | None = None,
        on_page: Callable[[list[TweetItem]], Awaitable[None]] | None = None,
    ) -> Optional[List[TweetItem]]:
        """Fetch recent tweets for a user id. Returns None on request failure.

        When ``since_id`` is set or ``paginate`` is true, pages are followed via
        ``pagination_token`` until exhausted. If the page cap is hit while more
        results remain, returns ``None`` for one-off callers. Monitors pass
        catch-up state to resume before the oldest fetched ID on the next poll.
        The optional on_page hook must complete before fetching the next page.
        When used, the caller persists and combines posts across catch-up polls.
        A page callback alone cannot advance the feed cursor.
        """
        uid = str(user_id or "").strip()
        if not uid or not self.bearer:
            return None

        # since_id 增量或已初始化的零游标追赶都需要翻页，避免一次只拿最新 5 条漏帖
        use_pagination = bool(since_id) or paginate
        page_size = 100 if use_pagination else max_results
        page_limit = max(1, min(20, int(max_pages))) if use_pagination else 1

        handle = (username or "").strip().lstrip("@").strip()
        display_name = name or handle
        items: List[TweetItem] = []
        pagination_token: str | None = None

        for _ in range(page_limit):
            params = build_user_timeline_params(
                max_results=page_size,
                since_id=since_id,
                until_id=catchup.until_id if catchup is not None else None,
                pagination_token=pagination_token,
            )
            payload = await self._get_user_timeline_page(uid, params)
            if payload is None:
                return None
            if not _valid_timeline_page(payload) or (
                on_page and any("text" not in r for r in payload.get("data", []))
            ):
                _request_failure("拉取推文", uid, "时间线分页不完整")
                return None

            start = len(items)
            media_by_key = _index_media(payload.get("includes"))
            for row in payload.get("data", []):
                tweet_id = str(row["id"])
                media_urls = _media_urls_for_tweet(row, media_by_key)
                media_items = _media_items_for_tweet(row, media_by_key)
                items.append(
                    TweetItem(
                        id=tweet_id,
                        text=str(row.get("text") or ""),
                        created_at=str(row.get("created_at") or ""),
                        username=handle,
                        name=display_name,
                        url=(
                            f"https://x.com/{handle}/status/{tweet_id}"
                            if handle
                            else f"https://x.com/i/status/{tweet_id}"
                        ),
                        media_urls=media_urls,
                        media_items=media_items,
                    )
                )

            if on_page is not None and len(items) > start:
                await on_page(items[start:])

            next_token = payload["meta"].get("next_token", "").strip()
            if not next_token:
                break
            pagination_token = next_token
        else:
            # 触顶 page_limit 且仍有下一页：视为不完整，避免推进游标漏帖
            if use_pagination:
                oldest = min(
                    (item.id for item in items), key=tweet_id_as_int, default=None
                )
                if (
                    catchup is None
                    or oldest is None
                    or tweet_id_as_int(oldest) <= tweet_id_as_int(since_id)
                    or (
                        catchup.until_id is not None
                        and tweet_id_as_int(oldest) >= tweet_id_as_int(catchup.until_id)
                    )
                ):
                    _request_failure("拉取推文", uid, f"翻页未完成（{page_limit} 页）")
                    return None
                # 按页落库的调用方自己合并已采集的推文，无需在内存里保留全部积压。
                if on_page is None:
                    catchup.items.update((item.id, item) for item in items)
                catchup.until_id = oldest
                logger.info(
                    "X API 推文积压将在下一轮继续拉取: user_id={} pages={}",
                    uid,
                    page_limit,
                )
                return []

        if catchup is not None:
            catchup.items.update((item.id, item) for item in items)
            items = list(catchup.items.values())
            catchup.items.clear()
            catchup.until_id = None
        items.sort(key=lambda t: tweet_id_as_int(t.id), reverse=True)
        return items

    async def _get_user_timeline_page(
        self, user_id: str, params: dict[str, str]
    ) -> Optional[dict]:
        url = f"{_API_BASE}/users/{user_id}/tweets"
        try:
            async with self.session.get(
                url, params=params, **self._request_kwargs()
            ) as response:
                if response.status != 200:
                    _request_failure("拉取推文", user_id, f"HTTP {response.status}")
                    return None
                payload = await response.json()
        except Exception as exc:
            _request_failure("拉取推文", user_id, type(exc).__name__)
            return None
        return payload if isinstance(payload, dict) else {}

    async def get_tweet_by_id(self, tweet_id: str) -> Optional[TweetItem]:
        """Fetch a single tweet by ID with author + media expansions."""
        tid = str(tweet_id or "").strip()
        if not tid or not self.bearer:
            return None
        if not _valid_tweet_id(tid):
            logger.warning("X API 拉取单条推文失败: tweet_id=未知 请求 ID 无效")
            return None

        url = f"{_API_BASE}/tweets/{tid}"
        params = {
            "tweet.fields": "created_at,text,attachments,author_id",
            "expansions": "attachments.media_keys,author_id",
            "media.fields": "url,preview_image_url,type,variants",
            "user.fields": "name,username",
        }

        def unavailable(reason: str) -> None:
            # 只用请求的数字 ID 定位，不回显响应错误对象或异常原文。
            logger.warning("X API 拉取单条推文失败: tweet_id={} {}", tid, reason)

        try:
            async with self.session.get(
                url, params=params, **self._request_kwargs()
            ) as response:
                status = response.status
                if not isinstance(status, int) or not 100 <= status <= 599:
                    return unavailable("响应格式异常，HTTP 状态无效")
                if status != 200:
                    if status == 429:
                        return unavailable("HTTP 429 限流")
                    if status in (403, 404, 410):
                        return unavailable(f"HTTP {status} 内容不可用或无权访问")
                    return unavailable(f"HTTP {status}")
                payload = await response.json()
        except (aiohttp.ContentTypeError, ValueError) as exc:
            return unavailable(f"响应格式异常 {type(exc).__name__}")
        except (aiohttp.ClientError, OSError) as exc:
            return unavailable(f"网络异常 {type(exc).__name__}")
        except Exception as exc:
            return unavailable(f"请求异常 {type(exc).__name__}")

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not data.get("id"):
            if isinstance(payload, dict) and (
                payload.get("errors") or payload.get("error")
            ):
                return unavailable("HTTP 200 内容不可用")
            return unavailable("HTTP 200 响应格式异常，缺少推文 ID")
        # 响应 ID 还会用于媒体文件名和日志，只有与已校验的请求 ID 一致才能继续。
        if type(data["id"]) not in (int, str) or str(data["id"]) != tid:
            return unavailable("HTTP 200 响应格式异常，推文 ID 与请求不符")

        try:
            return self._parse_single_tweet(data, payload)
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            return unavailable(f"HTTP 200 响应格式异常 {type(exc).__name__}")

    @staticmethod
    def _parse_single_tweet(data: dict, payload: dict) -> TweetItem:
        includes = (
            payload.get("includes") if isinstance(payload.get("includes"), dict) else {}
        )
        media_by_key = _index_media(includes)
        users_by_id = _index_users(includes)
        author_id = str(data.get("author_id") or "").strip()
        author = users_by_id.get(author_id) or {}
        handle = str(author.get("username") or "").strip().lstrip("@").strip().lower()
        display_name = str(author.get("name") or handle)
        tweet_id_str = str(data["id"])
        return TweetItem(
            id=tweet_id_str,
            author_id=author_id,
            text=str(data.get("text") or ""),
            created_at=str(data.get("created_at") or ""),
            username=handle,
            name=display_name,
            url=(
                f"https://x.com/{handle}/status/{tweet_id_str}"
                if handle
                else f"https://x.com/i/status/{tweet_id_str}"
            ),
            media_urls=_media_urls_for_tweet(data, media_by_key),
            media_items=_media_items_for_tweet(data, media_by_key),
        )


def build_user_timeline_params(
    *,
    max_results: int = 5,
    since_id: str | None = None,
    until_id: str | None = None,
    pagination_token: str | None = None,
) -> dict[str, str]:
    """Build GET /2/users/:id/tweets query params (testable without HTTP)."""
    clamped = max(5, min(100, int(max_results)))
    params: dict[str, str] = {
        "max_results": str(clamped),
        "exclude": "retweets,replies",
        "tweet.fields": "created_at,text,attachments",
        "expansions": "attachments.media_keys",
        "media.fields": "url,preview_image_url,type,variants",
    }
    sid = str(since_id or "").strip()
    if sid and sid != "0" and tweet_id_as_int(sid) > 0:
        params["since_id"] = sid
    if until_id and tweet_id_as_int(until_id) > 0:
        params["until_id"] = until_id
    token = str(pagination_token or "").strip()
    if token:
        params["pagination_token"] = token
    return params


def _index_users(includes: Any) -> Dict[str, dict]:
    if not isinstance(includes, dict):
        return {}
    users = includes.get("users") or []
    result: Dict[str, dict] = {}
    for item in users:
        if isinstance(item, dict) and item.get("id"):
            result[str(item["id"])] = item
    return result
