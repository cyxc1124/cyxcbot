"""
抖音链接自动解析插件

识别群聊/好友中的抖音分享链接，下载视频/图集/Live 图并回传。
Live 图以视频消息发送。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from nonebot import get_driver, on_message
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.log import logger
from nonebot.plugin import PluginMetadata

from shared.adapter.bots import is_official_qq_bot
from shared.adapter.inbound import (
    group_id_of,
    is_group_event,
    is_private_event,
    user_id_of,
)
from shared.adapter.outbound import (
    OfficialReplyLimitError,
    official_reply_remaining,
    send_event_message,
)
from shared.adapter.qq_errors import LoggedQQApiError
from shared.config.douyin_link_parser_policy import resolve_douyin_link_parser_policy
from shared.config.link_parser_policy import has_enabled_parser_session
from shared.config.service import get_config_service
from shared.config.shared_media import (
    chmod_shared_media_file,
    ensure_shared_media_dir,
)
from utils.douyin_api import (
    DouyinResolveError,
    extract_douyin_urls,
    resolve_and_download,
)

from .config import Config, get_config, reload_config
from .message_text import collect_message_text
from .official_reply import prepare_official_reply
from .send_result import is_onebot_send_success
from .sender import build_douyin_link_message, reply_batches

__plugin_meta__ = PluginMetadata(
    name="抖音链接解析",
    description="自动解析群聊/好友中的抖音分享链接并回传视频/图集/Live 图",
    usage="发送含抖音短链或作品链接即可触发",
    type="application",
    config=Config,
    supported_adapters={"~onebot.v11", "~qq"},
)

group_douyin_link_parser = on_message(priority=4, block=False)
private_douyin_link_parser = on_message(priority=4, block=False)

# ponytail: 流水线准入限制共享目录临时文件占盘（下载可并行到上限）；发送另串行化，
# 避免协议端并发读大文件。CDN 慢只占准入名额，不拖死已下完的发送。
_PIPELINE_LIMIT = 2
_PIPELINE_SEM = asyncio.Semaphore(_PIPELINE_LIMIT)
_SEND_SEM = asyncio.Semaphore(1)


async def _handle_douyin_link_message(bot: Bot, event: Event) -> None:
    config = get_config()
    snap = get_config_service().get_snapshot()
    user_id = user_id_of(event)

    if is_private_event(event):
        scope = resolve_douyin_link_parser_policy(
            snap,
            user_id=user_id,
            is_private=True,
        )
    elif is_group_event(event):
        if user_id and user_id == str(getattr(bot, "self_id", "")):
            return
        scope = resolve_douyin_link_parser_policy(
            snap,
            group_id=group_id_of(event),
            user_id=user_id,
            is_private=False,
        )
    else:
        return

    if not scope.enabled:
        return

    message_text = collect_message_text(event)
    urls = extract_douyin_urls(message_text)
    if not urls:
        return

    if not config.douyin_cookie:
        # 对齐 douyin-downloader：无 Cookie 仅警告，仍尝试游客态解析
        logger.warning("抖音链接解析：未配置 Cookie，将继续尝试（失败率可能较高）")

    logger.debug("抖音链接解析：匹配链接 user={} count={}", user_id, len(urls))

    if _PIPELINE_SEM.locked():
        logger.info("抖音链接解析：等待流水线名额 user={}", user_id)

    async with _PIPELINE_SEM:
        await _download_and_reply(bot, event, config, message_text)


async def _download_and_reply(
    bot: Bot,
    event: Event,
    config: Config,
    message_text: str,
) -> None:
    result = None
    generated: list[Path] = []
    user_id = user_id_of(event)
    try:
        official = is_official_qq_bot(bot)
        if official and not official_reply_remaining(event):
            logger.warning("抖音链接解析：本事件的官方回复次数已用完 user={}", user_id)
            return
        # 与 B 站一致：媒体扁平写入共享根目录（无 douyin_* 子目录）。
        media_dir = ensure_shared_media_dir(
            get_config_service().get_snapshot().link_parser_shared_media_dir
        )
        # CDN 可能长时间超时；不放在发送锁内（仍占流水线名额，限制临时文件数）
        result = await resolve_and_download(
            message_text, config.douyin_cookie, tmp_dir=media_dir
        )
        for item in result.items or ():
            chmod_shared_media_file(item.file_path)
        if result.file_path:
            chmod_shared_media_file(result.file_path)
        if _SEND_SEM.locked():
            logger.info("抖音链接解析：等待前序发送完成 user={}", user_id)
        async with _SEND_SEM:
            reply = build_douyin_link_message(result, config.message_templates)
            if official:
                reply, generated = await prepare_official_reply(
                    reply, official_reply_remaining(event), media_dir
                )
            # 含 video 时拆成媒体 + 文案两条：同条混排时 QQ 常只显示视频
            batches = reply_batches(reply)
            send_results: list[object] = [
                await send_event_message(bot, event, batch) for batch in batches
            ]

        if not send_results or not all(
            is_onebot_send_success(item) for item in send_results
        ):
            logger.warning(
                "抖音链接解析发送未确认成功 user={} aweme_id={} results={!r}",
                user_id,
                result.aweme_id,
                send_results,
            )
            return

        reply_scope = (
            f"group={group_id_of(event)}" if is_group_event(event) else "private"
        )
        logger.info(
            "已回复抖音链接解析: user={}, aweme_id={}, message_ids={}, {}",
            user_id,
            result.aweme_id,
            [_message_id_of(item) for item in send_results],
            reply_scope,
        )
    except LoggedQQApiError, OfficialReplyLimitError:
        logger.warning(
            "抖音链接解析：官方消息未完成 user={} aweme_id={}",
            user_id,
            getattr(result, "aweme_id", None),
        )
    except DouyinResolveError as exc:
        logger.warning("抖音链接解析失败: {}", exc)
    except ActionFailed as exc:
        # NapCat 常把整段 invoke payload 塞进 message，避免 ERROR 刷屏
        detail = str(
            getattr(exc, "wording", None) or getattr(exc, "message", None) or exc
        )
        logger.warning(
            "抖音链接解析发送失败 user={} aweme_id={} retcode={} detail={!r}",
            user_id,
            getattr(result, "aweme_id", None),
            getattr(exc, "retcode", None),
            detail[:200],
        )
    except Exception:
        logger.opt(exception=True).error("抖音链接解析处理异常")
    finally:
        # send_* 返回有效 message_id 表示协议端已接受，可立即清理；
        # 失败路径同样清理，避免临时文件泄漏（共享根目录本身不删）。
        if result is not None:
            _cleanup_result_files(result)
        for path in generated:
            path.unlink(missing_ok=True)


def _message_id_of(send_result: object) -> object:
    if isinstance(send_result, dict):
        return send_result.get("message_id")
    return getattr(send_result, "message_id", send_result)


def _cleanup_result_files(result) -> None:
    paths: list[Path] = []
    if result.items:
        paths.extend(item.file_path for item in result.items)
    elif result.file_path:
        paths.append(result.file_path)
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            logger.opt(exception=True).debug("清理抖音临时文件失败: {}", path)


@group_douyin_link_parser.handle()
async def handle_group_douyin_link(bot: Bot, event: Event):
    if not is_group_event(event):
        return
    await _handle_douyin_link_message(bot, event)


@private_douyin_link_parser.handle()
async def handle_private_douyin_link(bot: Bot, event: Event):
    if not is_private_event(event):
        return
    await _handle_douyin_link_message(bot, event)


async def _on_config_reload(_snapshot) -> None:
    reload_config()
    config = get_config()
    logger.info(
        "抖音链接解析: 配置已热重载, Cookie={}",
        "已配置" if config.douyin_cookie else "未配置",
    )


def _register_config_reload() -> None:
    try:
        get_config_service().register_reload_callback(_on_config_reload)
    except Exception:
        logger.opt(exception=True).warning("抖音链接解析：配置热重载注册失败")


driver = get_driver()


@driver.on_startup
async def _douyin_link_parser_startup() -> None:
    _register_config_reload()
    snapshot = get_config_service().get_snapshot()
    if not has_enabled_parser_session(
        snapshot,
        snapshot.douyin_link_parser_group_policies,
        snapshot.douyin_link_parser_user_policies,
    ):
        logger.debug("抖音链接解析：没有启用的会话")
        return
    config = get_config()
    logger.info("抖音链接解析插件已就绪")
    if not config.douyin_cookie:
        logger.warning(
            "抖音链接解析: 未配置 Cookie，将以游客态尝试；建议在设置中配置以提高成功率"
        )
