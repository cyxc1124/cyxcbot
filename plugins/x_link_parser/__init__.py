"""
X (Twitter) 链接自动解析插件

识别群聊/好友中的 x.com / twitter.com / t.co 链接，拉取推文并以文字+图片/视频回传。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from nonebot import get_driver, on_message
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11 import MessageSegment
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
from shared.config.link_parser_policy import has_enabled_parser_session
from shared.config.service import get_config_service
from shared.config.shared_media import chmod_shared_media_file, ensure_shared_media_dir
from shared.config.x_link_parser_policy import resolve_x_link_parser_policy
from shared.onebot.diagnostics import api_error, unconfirmed_segment
from utils.media_cleanup import media_cleanup_scope
from utils.x_api import XApiClient, create_session, extract_x_tweet_ids, extract_x_urls
from utils.x_api.download import cleanup_media_files, materialize_tweet_media

from .config import Config, get_config, reload_config
from .message_text import collect_message_text
from .send_result import is_onebot_send_success
from .sender import build_x_link_message, official_reply_message, reply_batches

__plugin_meta__ = PluginMetadata(
    name="X 链接解析",
    description="自动解析群聊/好友中的 X (Twitter) 链接并回传推文文字、图片与视频",
    usage="发送含 x.com / twitter.com / t.co 链接即可触发",
    type="application",
    config=Config,
    supported_adapters={"~onebot.v11", "~qq"},
)

group_x_link_parser = on_message(priority=4, block=False)
private_x_link_parser = on_message(priority=4, block=False)

# ponytail: 限制并发解析，避免刷屏时打爆 X API 配额；发送另串行化。
_PIPELINE_LIMIT = 2
_PIPELINE_SEM = asyncio.Semaphore(_PIPELINE_LIMIT)
_SEND_SEM = asyncio.Semaphore(1)


_missing_bearer_reported: str | None = None


def _check_bearer(config: Config) -> bool:
    global _missing_bearer_reported
    if config.x_api_bearer:
        _missing_bearer_reported = None
        return True
    reason = (
        "已保存的 Bearer Token 无法解密"
        if config.x_api_bearer_unreadable
        else "未配置 Bearer Token"
    )
    if _missing_bearer_reported != reason:
        _missing_bearer_reported = reason
        logger.warning("X 链接解析：{}，跳过解析。请检查「X → 账号与代理」", reason)
    return False


async def _handle_x_link_message(bot: Bot, event: Event) -> None:
    config = get_config()
    snap = get_config_service().get_snapshot()
    user_id = user_id_of(event)

    if is_private_event(event):
        scope = resolve_x_link_parser_policy(
            snap,
            user_id=user_id,
            is_private=True,
        )
    elif is_group_event(event):
        if user_id and user_id == str(getattr(bot, "self_id", "")):
            return
        scope = resolve_x_link_parser_policy(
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
    urls = extract_x_urls(message_text)
    if not urls:
        return

    if not _check_bearer(config):
        return

    logger.debug("X 链接解析：匹配链接 user={} count={}", user_id, len(urls))

    if _PIPELINE_SEM.locked():
        logger.info("X 链接解析：等待流水线名额 user={}", user_id)

    async with _PIPELINE_SEM:
        await _fetch_and_reply(bot, event, config, message_text)


@media_cleanup_scope()
async def _fetch_and_reply(
    bot: Bot,
    event: Event,
    config: Config,
    message_text: str,
) -> None:
    session = create_session(config.x_proxy)
    client = XApiClient(session, config.x_api_bearer)
    downloaded: list[Path] = []
    user_id = user_id_of(event)
    try:
        tweet_ids = await extract_x_tweet_ids(message_text, session)
        if not tweet_ids:
            logger.debug("X 链接解析：未解析到推文 ID user={}", user_id)
            return
        official = is_official_qq_bot(bot)
        multiple_links = official and len(tweet_ids) > 1
        if official:
            tweet_ids = tweet_ids[:1]

        media_dir = ensure_shared_media_dir(
            get_config_service().get_snapshot().link_parser_shared_media_dir
        )

        for tweet_id in tweet_ids:
            if official and not official_reply_remaining(event):
                logger.warning(
                    "X 链接解析：本事件的官方回复次数已用完 user={}", user_id
                )
                break
            tweet = await client.get_tweet_by_id(tweet_id)
            if tweet is None:
                continue

            # CDN 可能较慢；下载不占发送锁（仍占流水线名额）。
            paths = await materialize_tweet_media(session, tweet, media_dir)
            for path in paths:
                chmod_shared_media_file(path)
            downloaded.extend(paths)

            if _SEND_SEM.locked():
                logger.info("X 链接解析：等待前序发送完成 user={}", user_id)
            async with _SEND_SEM:
                reply = build_x_link_message(tweet, config.message_templates)
                if official:
                    if multiple_links:
                        reply.insert(
                            0,
                            MessageSegment.text(
                                "官方 Bot 每条消息仅解析首个 X 链接，请将其他链接分开发送。\n"
                            ),
                        )
                    reply = official_reply_message(
                        reply, official_reply_remaining(event)
                    )
                batches = reply_batches(reply)
                send_results: list[object] = [
                    await send_event_message(bot, event, batch) for batch in batches
                ]

            problem = unconfirmed_segment(send_results, is_onebot_send_success)
            if problem:
                logger.warning(
                    "X 链接解析发送未确认成功 target={} {}",
                    "group" if is_group_event(event) else "private",
                    problem,
                )
                continue

            reply_scope = (
                f"group={group_id_of(event)}" if is_group_event(event) else "private"
            )
            logger.info(
                "已回复 X 链接解析: user={}, tweet_id={}, batches={}, {}",
                user_id,
                tweet_id,
                len(send_results),
                reply_scope,
            )
    except LoggedQQApiError:
        return
    except OfficialReplyLimitError:
        logger.warning("X 链接解析：官方消息未完成 user={}", user_id)
    except ActionFailed as exc:
        logger.warning(
            "X 链接解析发送失败 target={} {}",
            "group" if is_group_event(event) else "private",
            api_error(exc),
        )
    except Exception as exc:
        logger.error(
            "X 链接解析处理异常 target={} {}",
            "group" if is_group_event(event) else "private",
            api_error(exc),
        )
    finally:
        cleanup_media_files(downloaded)
        await session.close()


@group_x_link_parser.handle()
async def handle_group_x_link(bot: Bot, event: Event):
    if not is_group_event(event):
        return
    await _handle_x_link_message(bot, event)


@private_x_link_parser.handle()
async def handle_private_x_link(bot: Bot, event: Event):
    if not is_private_event(event):
        return
    await _handle_x_link_message(bot, event)


async def _on_config_reload(_snapshot) -> None:
    reload_config()
    config = get_config()
    if config.x_api_bearer:
        _check_bearer(config)
    if config.x_api_bearer_unreadable:
        logger.debug("X 链接解析：已保存的 Bearer Token 无法解密，暂停解析")
        return
    logger.info(
        "X 链接解析: 配置已热重载, Bearer={}",
        "已配置" if config.x_api_bearer else "未配置",
    )


def _register_config_reload() -> None:
    try:
        get_config_service().register_reload_callback(_on_config_reload)
    except Exception:
        logger.opt(exception=True).warning("X 链接解析：配置热重载注册失败")


driver = get_driver()


@driver.on_startup
async def _x_link_parser_startup() -> None:
    _register_config_reload()
    snapshot = get_config_service().get_snapshot()
    if not has_enabled_parser_session(
        snapshot,
        snapshot.x_link_parser_group_policies,
        snapshot.x_link_parser_user_policies,
    ):
        logger.debug("X链接解析：没有启用的会话")
        return
    config = get_config()
    if _check_bearer(config):
        logger.info("X 链接解析插件已就绪")
