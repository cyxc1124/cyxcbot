"""Bilibili and QQ (OneBot) connection status."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List

import aiohttp
from nonebot.log import logger

from shared.adapter.bots import iter_official_bots, iter_onebot_bots
from shared.config.service import get_config_service
from shared.monitor.check_cycle import PollFailureCollector
from shared.onebot.diagnostics import api_error

_nav_failures = PollFailureCollector("bilibili_account_probe")
_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_NAV_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
}


def bilibili_status_message(status: Dict[str, Any]) -> str:
    """Human-readable message for settings / login API responses."""
    if status.get("logged_in"):
        username = status.get("username")
        uid = status.get("uid")
        if username and uid:
            return f"已登录 · {username}（UID {uid}）"
        if uid:
            return f"已登录 · UID {uid}"
        return "已登录"

    messages = {
        "not_configured": "尚未登录 B 站账号",
        "unreadable": "已保存的 B 站账号无法读取，请核对原 WEB_SECRET_KEY 并重启",
        "session_expired": "登录已失效，请重新登录",
        "verify_failed": "无法验证登录状态",
    }
    return messages.get(str(status.get("status")), "未知状态")


def _bilibili_cookies() -> tuple[str, ...] | None:
    snap = get_config_service().get_snapshot()
    # The dashboard cache must distinguish unreadable accounts from no login.
    if snap.bilibili_accounts_unreadable:
        return None
    return (
        snap.bilibili_cookie,
        *(account.cookie for account in snap.bilibili_accounts[1:]),
    )


async def get_bilibili_connection_status() -> Dict[str, Any]:
    return await _probe_bilibili_accounts(_bilibili_cookies())


def _bilibili_status(status: str) -> dict[str, Any]:
    return {
        "status": status,
        "configured": status in ("session_expired", "verify_failed"),
        "logged_in": False,
        "username": None,
        "uid": None,
    }


def _verification_failed(reason: str) -> dict[str, Any]:
    if not _nav_failures.record(reason):
        logger.warning("B 站账号验证失败（{}）", reason)
    return _bilibili_status("verify_failed")


async def _probe_bilibili_accounts(cookies: tuple[str, ...] | None) -> Dict[str, Any]:
    if cookies is None:
        return _bilibili_status("unreadable")
    result = None
    failures: Counter[str] = Counter()
    for cookie in cookies:
        with _nav_failures.collect() as probe:
            checked = await check_bilibili_cookie(cookie)
        if probe.reason:
            failures[probe.reason] += 1
        if checked["logged_in"]:
            result = checked
            break
        # An inconclusive check prevents declaring the entire account pool expired.
        if result is None or checked.get("status") == "verify_failed":
            result = checked
    if failures:
        reasons = "，".join(
            f"{reason} × {count}" for reason, count in failures.most_common(3)
        )
        logger.warning("B 站账号检查，{} 个验证失败（{}）", failures.total(), reasons)
    return result or _bilibili_status("not_configured")


@dataclass
class _BilibiliStatusProbe:
    cookies: tuple[str, ...] | None
    task: asyncio.Task[dict[str, Any]] = field(init=False)
    checked_at: float = float("-inf")

    async def run(self) -> dict[str, Any]:
        status = await _probe_bilibili_accounts(self.cookies)
        self.checked_at = time.monotonic()
        return status


_bilibili_status_probe: _BilibiliStatusProbe | None = None


async def _dashboard_bilibili_status() -> dict[str, Any]:
    global _bilibili_status_probe
    cookies = _bilibili_cookies()
    probe = _bilibili_status_probe
    if (
        probe is None
        or probe.cookies != cookies
        or (probe.task.done() and time.monotonic() - probe.checked_at >= 30)
    ):
        probe = _BilibiliStatusProbe(cookies)
        probe.task = asyncio.create_task(probe.run())
        _bilibili_status_probe = probe
    return await asyncio.shield(probe.task)


async def check_bilibili_cookie(cookie: str) -> Dict[str, Any]:
    """Verify exactly this account without advancing HTTP rotation."""

    if not cookie:
        return _bilibili_status("not_configured")

    try:
        headers = {**_NAV_HEADERS, "Cookie": cookie}
        async with aiohttp.ClientSession() as session:
            async with session.get(
                _NAV_URL, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    return _verification_failed(f"HTTP {resp.status}")
                data = await resp.json()
    except Exception as exc:
        return _verification_failed(type(exc).__name__)

    code = data.get("code") if isinstance(data, dict) else None
    if type(code) is not int or abs(code) > 999999:
        return _verification_failed("响应格式异常")
    if code == -101:
        return _bilibili_status("session_expired")
    if code != 0:
        return _verification_failed(f"平台码 {code}")

    nav = data.get("data")
    if not isinstance(nav, dict) or not isinstance(nav.get("isLogin"), bool):
        return _verification_failed("响应格式异常")
    if not nav["isLogin"]:
        return _bilibili_status("session_expired")
    username = nav.get("uname")
    mid = nav.get("mid")
    if username is not None and not isinstance(username, str):
        return _verification_failed("响应格式异常")
    if mid is not None and not str(mid).isdigit():
        return _verification_failed("响应格式异常")
    return {
        "status": "logged_in",
        "configured": True,
        "logged_in": True,
        "username": username,
        "uid": str(mid) if mid is not None else None,
    }


async def get_qq_connection_status(
    *, include_login_info: bool = True
) -> Dict[str, Any]:
    bots = iter_onebot_bots()
    if not bots:
        return {
            "connected": False,
            "bot_count": 0,
            "bots": [],
            "message": "未连接 OneBot，请检查 QQ 协议端",
        }

    bot_infos: List[Dict[str, Any]] = []
    for bot in bots:
        self_id = getattr(bot, "self_id", "")
        qq = str(self_id)
        nickname: str | None = None
        if include_login_info:
            try:
                info = await bot.call_api("get_login_info")
                qq = str(info.get("user_id", self_id))
                nickname = info.get("nickname")
            except Exception as exc:
                logger.debug(
                    "get_login_info failed for {}: {}", self_id, api_error(exc)
                )

        bot_infos.append({"qq": qq, "nickname": nickname})

    if not include_login_info:
        message = f"已连接 {len(bot_infos)} 个 OneBot 实例"
    elif len(bot_infos) == 1:
        bot = bot_infos[0]
        label = bot["nickname"] or bot["qq"]
        message = f"QQ {bot['qq']}（{label}）"
    else:
        message = f"已连接 {len(bot_infos)} 个 QQ 账号"

    return {
        "connected": True,
        "bot_count": len(bot_infos),
        "bots": bot_infos,
        "message": message,
    }


async def get_official_qq_connection_status() -> Dict[str, Any]:
    snap = get_config_service().get_snapshot()
    app_id = (snap.official_qq_app_id or "").strip()
    configured = bool(app_id and snap.official_qq_app_secret_set)
    unreadable = snap.official_qq_app_secret_set and not snap.official_qq_app_secret
    connected = (
        configured
        and not unreadable
        and any(str(bot.self_id) == app_id for bot in iter_official_bots())
    )
    if unreadable:
        message = "官方 Bot 已保存的 AppSecret 无法解密，请检查加密密钥或重新填写"
    elif not configured:
        message = "未配置官方 Bot，请在系统设置中填写 AppID 与 AppSecret"
    elif connected:
        message = f"官方 Bot 已连接 AppID {app_id}"
    elif snap.official_qq_use_websocket:
        message = "已配置官方 Bot，等待 WebSocket 连接"
    else:
        message = "已配置官方 Bot，等待首次有效 Webhook 事件"
    return {
        "configured": configured,
        "secret_unreadable": unreadable,
        "connected": connected,
        "app_id": app_id,
        "is_sandbox": False,
        "use_websocket": snap.official_qq_use_websocket,
        "message": message,
    }


async def get_connections_status() -> Dict[str, Any]:
    bilibili, qq, official_qq = await asyncio.gather(
        _dashboard_bilibili_status(),
        get_qq_connection_status(),
        get_official_qq_connection_status(),
    )
    return {"bilibili": bilibili, "qq": qq, "official_qq": official_qq}
