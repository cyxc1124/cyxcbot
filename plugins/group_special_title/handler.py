"""Handle group special title set commands."""

from __future__ import annotations

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.adapters.onebot.v11.exception import (
    ActionFailed,
    ApiNotAvailable,
    NetworkError,
)
from nonebot.log import logger

from shared.config.command_aliases import command_aliases_for_event
from shared.config.service import get_config_service
from shared.group_special_title import parse_title_from_message, validate_title
from shared.group_special_title_policy import (
    daily_usage_limit_from_snapshot,
    is_group_special_title_enabled_from_snapshot,
)
from shared.logging.inbound import bot_id_for_log
from shared.onebot.diagnostics import api_error

from .usage_store import release_daily_quota, today_usage_date, try_consume_daily_quota


async def _bot_group_role(bot: Bot, group_id: int) -> str | None:
    identity = bot_id_for_log(bot.self_id)
    try:
        user_id = int(bot.self_id)
    except ValueError, TypeError:
        logger.warning(
            "机器人群身份无法确认: group={} self={} 账号格式无效", group_id, identity
        )
        return None
    try:
        info = await bot.get_group_member_info(
            group_id=group_id,
            user_id=user_id,
            no_cache=True,
        )
    except (ActionFailed, ApiNotAvailable, NetworkError) as exc:
        logger.warning(
            "读取机器人群身份失败: group={} self={} {}",
            group_id,
            identity,
            api_error(exc),
        )
        return None
    role = info.get("role") if isinstance(info, dict) else None
    if role not in ("owner", "admin", "member"):
        logger.warning("机器人群身份无法确认: group={} self={}", group_id, identity)
        return None
    return role


async def handle_group_special_title(bot: Bot, event: GroupMessageEvent) -> None:
    """Apply title when message is a title command; never replies in group."""
    snap = get_config_service().get_snapshot()
    title = parse_title_from_message(
        event.message, await command_aliases_for_event(snap, bot, event)
    )
    if title is None:
        return

    group_id = str(event.group_id)
    user_id = str(event.user_id)
    if not is_group_special_title_enabled_from_snapshot(group_id, snap):
        return

    daily_limit = daily_usage_limit_from_snapshot(snap)
    error = validate_title(title)
    if error:
        logger.info(
            "群头衔命令无效: group={} user={} length={} reason={}",
            group_id,
            user_id,
            len(title),
            error,
        )
        return

    bot_role = await _bot_group_role(bot, event.group_id)
    if bot_role is None:
        return
    if bot_role != "owner":
        logger.warning(
            "机器人非群主，无法设置头衔: group={} role={}",
            group_id,
            bot_role,
        )
        return

    usage_date = today_usage_date()
    if not await try_consume_daily_quota(
        group_id, user_id, daily_limit, usage_date=usage_date
    ):
        logger.info(
            "群头衔今日次数已用尽: group={} user={} limit={}",
            group_id,
            user_id,
            daily_limit,
        )
        return

    try:
        await bot.set_group_special_title(
            group_id=event.group_id,
            user_id=event.user_id,
            special_title=title,
        )
    except (ActionFailed, ApiNotAvailable, NetworkError) as exc:
        logger.warning(
            "设置群头衔失败: group={} user={} length={} {}",
            group_id,
            user_id,
            len(title),
            api_error(exc),
        )
    else:
        logger.info(
            "群头衔已设置: group={} user={} length={}", group_id, user_id, len(title)
        )
        return

    # 返还次数若失败，异常链中也不能带上 OneBot 回包。
    if daily_limit > 0:
        await release_daily_quota(group_id, user_id, usage_date=usage_date)
