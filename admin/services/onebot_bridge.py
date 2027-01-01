"""Bridge to OneBot for group list and messaging."""

from __future__ import annotations

import re
import time
from typing import List, Literal

from nonebot import get_bots
from nonebot.log import logger

from shared.adapter.bots import is_console_bot, is_official_qq_bot
from shared.adapter.sessions import (
    SessionKind,
    list_sessions,
    session_rows_as_friends,
    session_rows_as_groups,
)
from shared.logging.inbound import bot_id_for_log
from shared.onebot.diagnostics import api_error


def _validated_roster(
    result: object, id_key: Literal["group_id", "user_id"]
) -> list[dict]:
    """Validate the whole response before merging any row from this bot."""
    if not isinstance(result, list):
        raise ValueError("OneBot 名单不是列表")
    labels = ("group_name",) if id_key == "group_id" else ("nickname", "remark")
    for item in result:
        if not isinstance(item, dict):
            raise ValueError("OneBot 名单条目不是对象")
        identifier = str(item.get(id_key, "")).strip()
        if not re.fullmatch(r"[1-9][0-9]*", identifier):
            raise ValueError(f"OneBot 名单缺少有效的 {id_key}")
        if any(
            item.get(key) is not None and not isinstance(item[key], str)
            for key in labels
        ):
            raise ValueError("OneBot 名单名称格式错误")
        count = item.get("member_count")
        if (
            id_key == "group_id"
            and count is not None
            and not re.fullmatch(r"[0-9]+", str(count))
        ):
            raise ValueError("OneBot 群成员数格式错误")
    return result


def _onebot_bots() -> dict:
    return {
        sid: bot
        for sid, bot in get_bots().items()
        if not is_console_bot(bot) and not is_official_qq_bot(bot)
    }


OneBotListFetchStatus = Literal["ok", "offline", "incomplete"]
# Backward-compatible alias for friend-list callers/tests.
FriendListFetchStatus = OneBotListFetchStatus


async def _merge_official_sessions(
    rows: List[dict], kind: SessionKind, status: OneBotListFetchStatus
) -> tuple[List[dict], OneBotListFetchStatus]:
    for row in rows:
        row.setdefault("source", "onebot")
    try:
        sessions = await list_sessions(kind)
        if kind == "group":
            extra = session_rows_as_groups(sessions)
            key = "group_id"
        else:
            extra = session_rows_as_friends(sessions)
            key = "user_id"
    except Exception:
        logger.warning("读取官方 QQ 会话缓存失败，名单不完整: kind={}", kind)
        return rows, "incomplete"
    seen = {row[key] for row in rows}
    for item in extra:
        if item[key] not in seen:
            rows.append(item)
            seen.add(item[key])
    return rows, status


async def get_group_list_with_status() -> tuple[List[dict], OneBotListFetchStatus]:
    """Return ``(groups, status)``.

    *status*:
    - ``ok``: all connected OneBots and the official group cache loaded
    - ``offline``: no OneBot connected, official group cache loaded
    - ``incomplete``: a OneBot or official group cache fetch failed
    """
    groups, status = await _read_onebot_groups(_onebot_bots(), required=False)
    return await _merge_official_sessions(groups, "group", status)


async def get_onebot_groups() -> tuple[List[dict], OneBotListFetchStatus]:
    """Return only the OneBot groups and their own completeness."""
    return await _read_onebot_groups(_onebot_bots(), required=True)


async def _read_onebot_groups(
    bots: dict, *, required: bool
) -> tuple[List[dict], OneBotListFetchStatus]:
    groups: List[dict] = []
    if not bots:
        logger.log(
            "WARNING" if required else "DEBUG", "OneBot 未连接，跳过获取 OneBot 群列表"
        )
        return [], "offline"

    success_count = 0
    for bot in bots.values():
        try:
            result = await bot.call_api("get_group_list")
            for item in _validated_roster(result, "group_id"):
                groups.append(
                    {
                        "group_id": str(item["group_id"]).strip(),
                        "group_name": item.get("group_name"),
                        "member_count": item.get("member_count"),
                    }
                )
            success_count += 1
        except Exception as exc:
            logger.error(
                "从机器人 {} 获取群列表失败: {}",
                bot_id_for_log(bot.self_id),
                api_error(exc),
            )

    seen = set()
    unique = []
    for g in groups:
        gid = g["group_id"]
        if gid and gid not in seen:
            seen.add(gid)
            unique.append(g)

    return unique, "ok" if success_count == len(bots) else "incomplete"


async def get_group_list_with_availability() -> tuple[List[dict], bool]:
    """Return ``(groups, available)``.

    *available* is true only for a complete roster from both sources.
    """
    groups, status = await get_group_list_with_status()
    return groups, status == "ok"


async def get_group_list() -> List[dict]:
    """Fetch group list from connected OneBot bots."""
    groups, _ = await get_group_list_with_status()
    return groups


def _merge_user(
    users: dict[str, dict],
    user_id: str,
    nickname: str | None,
    *,
    self_ids: set[str],
) -> None:
    uid = str(user_id).strip()
    if not uid or uid in self_ids:
        return
    label = (nickname or "").strip() or None
    if uid in users:
        if label and not users[uid].get("nickname"):
            users[uid]["nickname"] = label
        return
    users[uid] = {"user_id": uid, "nickname": label}


# (timestamp, users, bot self_ids that produced the complete fetch)
_FRIEND_LIST_CACHE: tuple[float, list[dict], frozenset[str]] | None = None
_FRIEND_LIST_CACHE_TTL_SECONDS = 120


def invalidate_user_list_cache() -> None:
    global _FRIEND_LIST_CACHE
    _FRIEND_LIST_CACHE = None


async def get_friend_list_with_availability() -> tuple[
    List[dict], OneBotListFetchStatus
]:
    """Return ``(friends, status)``.

    *status*:
    - ``ok``: all connected OneBots and the official C2C cache loaded
    - ``offline``: no OneBot connected, official C2C cache loaded
    - ``incomplete``: a OneBot or official C2C cache fetch failed

    Incomplete results are not cached. Cached ``ok`` results are only reused when the
    live bot set still matches the bots that produced the cache entry.
    """
    global _FRIEND_LIST_CACHE
    now = time.time()
    bots = _onebot_bots()
    live_bot_ids = frozenset(str(bot.self_id) for bot in bots.values())

    if (
        _FRIEND_LIST_CACHE is not None
        and now - _FRIEND_LIST_CACHE[0] < _FRIEND_LIST_CACHE_TTL_SECONDS
    ):
        _cached_ts, cached_users, cached_bot_ids = _FRIEND_LIST_CACHE
        if not bots:
            _FRIEND_LIST_CACHE = None
            logger.debug("OneBot 未连接，清除旧好友列表缓存")
            return await _merge_official_sessions([], "c2c", "offline")
        if live_bot_ids == cached_bot_ids:
            return [dict(user) for user in cached_users], "ok"
        # Bot set changed within TTL — do not trust the previous complete snapshot.
        _FRIEND_LIST_CACHE = None

    friends, status = await _read_onebot_friends(bots, required=False)
    result, status = await _merge_official_sessions(friends, "c2c", status)
    if status == "ok":
        _FRIEND_LIST_CACHE = (now, result, live_bot_ids)
    return [dict(user) for user in result], status


async def get_onebot_friends() -> tuple[List[dict], OneBotListFetchStatus]:
    """Skip the mixed roster cache when checking OneBot-only permissions."""
    return await _read_onebot_friends(_onebot_bots(), required=True)


async def _read_onebot_friends(
    bots: dict, *, required: bool
) -> tuple[List[dict], OneBotListFetchStatus]:
    users: dict[str, dict] = {}
    if not bots:
        logger.log(
            "WARNING" if required else "DEBUG",
            "OneBot 未连接，跳过获取 OneBot 好友列表",
        )
        return [], "offline"

    bot_list = list(bots.values())
    self_ids = {str(bot.self_id) for bot in bot_list}
    success_count = 0

    for bot in bot_list:
        try:
            result = await bot.call_api("get_friend_list")
            for item in _validated_roster(result, "user_id"):
                nickname = item.get("remark") or item.get("nickname")
                _merge_user(users, str(item["user_id"]), nickname, self_ids=self_ids)
            success_count += 1
        except Exception as exc:
            logger.error(
                "从机器人 {} 获取好友列表失败: {}",
                bot_id_for_log(bot.self_id),
                api_error(exc),
            )

    result = sorted(users.values(), key=lambda item: item["user_id"])
    if success_count != len(bot_list):
        logger.warning(
            "好友列表获取不完整 ({}/{})，跳过缓存",
            success_count,
            len(bot_list),
        )
        return result, "incomplete"
    return result, "ok"


async def get_friend_list() -> List[dict]:
    """Fetch QQ users from the bot friend list only."""
    users, _ = await get_friend_list_with_availability()
    return users


async def get_user_list() -> List[dict]:
    """Backward-compatible alias for friend list."""
    return await get_friend_list()
