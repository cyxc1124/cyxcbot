"""Classify connected NoneBot bots. Ignore Console; official QQ is not OneBot."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def is_console_bot(bot: Any) -> bool:
    try:
        from nonebot.adapters.console import Bot as ConsoleBot
    except ImportError:
        return False
    return isinstance(bot, ConsoleBot)


def is_official_qq_bot(bot: Any) -> bool:
    try:
        from nonebot.adapters.qq import Bot as QQBot
    except ImportError:
        return False
    return isinstance(bot, QQBot)


def is_current_official_bot(bot: Any) -> bool:
    # SDK 保留创建 Bot 时的 BotInfo 引用。每次换号或换密钥都会创建新对象，
    # 即使切回同一 AppID，也不能接纳上一轮尚未完成的回调。
    return is_official_qq_bot(bot) and any(
        info is bot.bot_info and info.id == bot.self_id
        for info in bot.adapter.qq_config.qq_bots
    )


def is_onebot_v11_bot(bot: Any) -> bool:
    if is_console_bot(bot) or is_official_qq_bot(bot):
        return False
    try:
        from nonebot.adapters.onebot.v11 import Bot as OneBotBot
    except ImportError:
        return False
    return isinstance(bot, OneBotBot)


def is_messaging_bot(bot: Any) -> bool:
    """Bots that may start monitors. Console is ignored."""
    if is_official_qq_bot(bot):
        return is_current_official_bot(bot)
    return not is_console_bot(bot)


def iter_connected_bots() -> Iterator[Any]:
    from nonebot import get_bots

    yield from get_bots().values()


def onebot_push_available(bot: Any) -> bool:
    # The SDK keeps the bot registered across account-level heartbeat outages.
    return getattr(bot, "_cyxcbot_push_online", None) is not False


def iter_onebot_bots() -> list[Any]:
    """OneBot V11 plus test doubles; excludes Console and official QQ."""
    return [
        bot
        for bot in iter_connected_bots()
        if not is_console_bot(bot) and not is_official_qq_bot(bot)
    ]


def iter_official_bots() -> list[Any]:
    return [bot for bot in iter_connected_bots() if is_current_official_bot(bot)]


def messaging_bots() -> list[Any]:
    return [bot for bot in iter_connected_bots() if is_messaging_bot(bot)]
