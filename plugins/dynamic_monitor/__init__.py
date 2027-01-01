"""
UP主动态监控插件
监控B站UP主动态更新，并在指定群组发送通知
支持主动查询最新动态和置顶动态
"""

from nonebot import get_driver, on_message
from nonebot.adapters import Bot, Event
from nonebot.log import logger

from shared.adapter.bots import is_console_bot
from shared.adapter.inbound import group_id_of, is_group_event, is_tome, plaintext_of
from shared.adapter.outbound import (
    OfficialReplyLimitError,
    is_event_reply_confirmed,
    send_event_message,
    send_event_text,
)
from shared.adapter.qq_errors import LoggedQQApiError
from shared.config.command_aliases import command_aliases_for_event, match_plain
from shared.config.service import get_config_service
from shared.monitor.startup import log_monitor_failure
from shared.onebot.lifecycle import stop_monitor_if_no_bots

from . import (
    dynamic_extract,  # noqa: F401
    dynamic_monitor,
)
from .config import Config

# 注册生命周期事件
driver = get_driver()


@driver.on_bot_connect
async def _start_dynamic_on_connect(bot):
    """机器人连接后开始监控"""
    if is_console_bot(bot):
        return
    try:
        await dynamic_monitor.start_dynamic_monitor()
    except Exception as exc:
        log_monitor_failure("动态监控初始化失败", exc)


@driver.on_bot_disconnect
async def _(bot):
    """机器人断开连接时，仅在没有其他 Bot 在线时停止监控"""
    try:
        await stop_monitor_if_no_bots(
            dynamic_monitor.stop_dynamic_monitor,
            bot_self_id=bot.self_id,
            monitor_name="动态监控",
        )
    except Exception as exc:
        log_monitor_failure("动态监控停止失败", exc)


@driver.on_shutdown
async def _shutdown_monitor():
    """应用关闭时释放监控资源。"""
    try:
        await dynamic_monitor.stop_dynamic_monitor()
    except Exception as exc:
        log_monitor_failure("应用关闭时动态监控停止失败", exc)


# 创建消息处理器 - 支持@机器人和命令前缀
dynamic_command = on_message(priority=5, block=False)


@dynamic_command.handle()
async def handle_dynamic_commands(bot: Bot, event: Event):
    """处理动态查询命令"""
    if not is_group_event(event):
        return
    config = Config.from_service()

    group_id = group_id_of(event)
    if not group_id:
        return

    # 查找该群对应的UP主
    uids = config.get_uids_by_group_id(group_id)
    if not uids:
        return

    # 检查是否是动态查询命令（触发词可在 Web Admin 设置 → 命令 中自定义）
    message_text = plaintext_of(event)
    command_aliases = await command_aliases_for_event(
        get_config_service().get_snapshot(), bot, event
    )
    mentioned = is_tome(event)
    is_latest = match_plain(
        message_text, "dynamic_query_latest", command_aliases, is_tome=mentioned
    )
    is_pinned = match_plain(
        message_text, "dynamic_query_pinned", command_aliases, is_tome=mentioned
    )

    if not (is_latest or is_pinned):
        return

    from .dynamic_monitor import dynamic_monitor_instance

    if not dynamic_monitor_instance:
        try:
            await send_event_text(bot, event, "动态查询服务暂不可用，请稍后重试")
        except LoggedQQApiError:
            return
        return

    logger.info(
        "动态查询: group={} type={} targets={}",
        group_id,
        "latest" if is_latest else "pinned",
        len(uids),
    )
    label = "最新动态" if is_latest else "置顶动态"
    fetch = (
        dynamic_monitor_instance.get_latest_dynamic
        if is_latest
        else dynamic_monitor_instance.get_pinned_dynamic
    )
    for uid in uids:
        try:
            message = await fetch(uid)
        except Exception:
            logger.opt(exception=True).error("获取UP主 {} {}失败", uid, label)
            message = None

        try:
            if message is None:
                await send_event_text(bot, event, f"UP主 {uid} 查询失败，请稍后重试")
            else:
                receipt = await send_event_message(bot, event, message)
                if is_event_reply_confirmed(bot, receipt):
                    logger.info("UP主 {} {}已回复", uid, label)
                else:
                    logger.warning("UP主 {} {}回复未确认，未自动重发", uid, label)
        except LoggedQQApiError:
            return
        except OfficialReplyLimitError:
            logger.warning("动态查询：本条官方消息的被动回复次数已用完")
            return
        except Exception as exc:
            logger.error("回复UP主 {} {}失败: {}", uid, label, type(exc).__name__)


__plugin_meta__ = {
    "name": "UP主动态监控",
    "description": "监控B站UP主动态更新并在群组发送通知，支持主动查询与动态图片提取",
    "usage": "发送'最新动态'或'置顶动态'可主动查询；发送'#提取{动态ID}'，或引用机器人动态消息发送'#提取'，可提取动态内全部图片",
    "version": "1.2.0",
    "author": "cyxcbot",
}
