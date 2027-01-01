"""
B站视频查询插件
查询UP主最新投稿视频

功能特点：
1. 响应用户命令查询UP主最新视频
2. 和动态监控共用订阅映射配置
3. 只在配置的群组中响应命令

命令：
- 最新视频: 查询该群配置的UP主的最新视频
- 最新投稿: 同上
"""

from nonebot import get_driver, on_message
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11.message import Message
from nonebot.log import logger

from shared.adapter.bots import is_official_qq_bot
from shared.adapter.inbound import group_id_of, is_group_event, is_tome, plaintext_of
from shared.adapter.outbound import (
    official_reply_remaining,
    reply_error_summary,
    send_event_message,
    send_event_text,
)
from shared.adapter.qq_errors import LoggedQQApiError
from shared.config.command_aliases import command_aliases_for_event, match_plain
from shared.config.service import get_config_service
from shared.group_policy import is_group_message_enabled_from_snapshot
from shared.notify.message_template import safe_text

from .config import get_cached_config, reload_config
from .sender import VideoSender

__plugin_meta__ = {
    "name": "B站视频查询",
    "description": "查询UP主最新投稿视频，和动态监控共用配置",
    "usage": "在配置的群组中发送'最新视频'或'最新投稿'查询UP主最新投稿",
    "version": "1.0.0",
    "author": "cyxcbot",
}

driver = get_driver()

# 全局发送器
video_sender = VideoSender()

# 创建消息处理器
video_command = on_message(priority=5, block=False)


@driver.on_startup
async def _video_monitor_startup() -> None:
    config = get_cached_config()
    uid_count = len(config.dynamic_monitor_mapping)
    logger.info("视频查询插件已就绪: 监控映射含 {} 个UP主", uid_count)
    if not uid_count or config.bilibili_cookie:
        return
    snapshot = get_config_service().get_snapshot()
    command = snapshot.command_aliases.get("video_query_latest")
    if command is not None and not command.enabled:
        return
    if any(
        is_group_message_enabled_from_snapshot(group_id, snapshot)
        for groups in config.dynamic_monitor_mapping.values()
        for group_id in groups
    ):
        logger.warning("视频查询: 未配置 B 站 Cookie，视频接口可能受限")


async def _on_config_reload(_snapshot) -> None:
    config = reload_config()
    logger.info(
        "视频查询: 配置已热重载, 监控映射含 {} 个UP主",
        len(config.dynamic_monitor_mapping),
    )


def _register_config_reload() -> None:
    try:
        from shared.config.service import get_config_service

        get_config_service().register_reload_callback(_on_config_reload)
    except Exception as exc:
        logger.warning("视频查询: 配置热重载注册失败: {}", exc)


_register_config_reload()


@video_command.handle()
async def handle_video_commands(bot: Bot, event: Event):
    """处理视频查询命令"""
    if not is_group_event(event):
        return
    config = get_cached_config()

    group_id = group_id_of(event)
    if not group_id:
        return

    # 查找该群对应的UP主
    uids = config.get_uids_by_group_id(group_id)
    if not uids:
        return

    # 检查是否是视频查询命令（触发词可在 Web Admin 设置 → 命令 中自定义）
    command_aliases = await command_aliases_for_event(
        get_config_service().get_snapshot(), bot, event
    )
    is_command = match_plain(
        plaintext_of(event),
        "video_query_latest",
        command_aliases,
        is_tome=is_tome(event),
    )

    if not is_command:
        return

    official = is_official_qq_bot(bot)
    if official and not official_reply_remaining(event):
        return

    try:
        logger.info("最新视频查询: group={} targets={}", group_id, len(uids))

        from shared.monitor.concurrency import run_with_concurrency
        from utils.bilibili_api import video_api_manager

        try:
            await video_api_manager.init(config.bilibili_cookie)
        except Exception as exc:
            # 初始化异常可能包含账号凭据，不能将原始异常或异常链写入日志。
            logger.error("视频查询 API 初始化失败: {}", type(exc).__name__)
            try:
                await send_event_text(bot, event, "视频查询服务暂不可用，请稍后重试")
            except LoggedQQApiError:
                return
            except Exception as send_exc:
                logger.error("无法发送视频查询失败提示: {}", type(send_exc).__name__)
            return

        async def fetch_videos(uid: str):
            return await video_api_manager.get_user_videos(
                int(uid), page=1, page_size=5
            )

        fetch_results = await run_with_concurrency(uids, fetch_videos)

        official_messages = []
        for uid, videos in zip(uids, fetch_results):
            try:
                if isinstance(videos, BaseException):
                    raise videos

                if videos is None:
                    reply = f"UP主 {uid} 视频查询失败，请稍后重试"
                elif not videos:
                    reply = f"UP主 {uid} 暂无投稿视频"
                else:
                    reply = video_sender.build_video_message(videos)
            except Exception as exc:
                logger.error("获取UP主 {} 最新视频失败: {}", uid, type(exc).__name__)
                reply = f"UP主 {uid} 视频查询失败，请稍后重试"

            if official:
                official_messages.append(
                    Message(safe_text(reply)) if isinstance(reply, str) else reply
                )
                continue

            try:
                if isinstance(reply, str):
                    await send_event_text(bot, event, reply)
                else:
                    await send_event_message(bot, event, reply)
                    logger.info("UP主 {} 最新视频已回复到群 {}", uid, group_id)
            except Exception as exc:
                logger.error(
                    "回复UP主 {} 最新视频失败: {}", uid, reply_error_summary(exc)
                )

    except Exception as exc:
        logger.error("处理视频查询命令失败: {}", type(exc).__name__)
        try:
            await send_event_text(bot, event, "系统错误，请稍后重试")
        except LoggedQQApiError:
            return
        except Exception as send_exc:
            logger.error("发送系统错误消息失败: {}", reply_error_summary(send_exc))
        return

    if official:
        try:
            progress = await video_sender.send_official_reply(
                bot, event, official_messages
            )
        except LoggedQQApiError:
            return
        except Exception as exc:
            logger.error("回复最新视频汇总失败: {}", reply_error_summary(exc))
        else:
            if progress is None:
                logger.debug("最新视频汇总未发送到官方群 {}", group_id)
                return
            logger.info(
                "最新视频汇总已向官方群 {} 提交文案 {}/{} 段，封面 {}/{} 张",
                group_id,
                progress.captions_sent,
                progress.captions_total,
                progress.covers_sent,
                progress.covers_total,
            )
