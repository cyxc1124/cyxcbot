"""
B 站链接自动解析插件

自动识别群聊/好友中的 B 站视频链接、直播间链接、短链与 QQ 小程序分享，
并回复封面、标题、UP 主/主播、时间信息与链接；可选下载并发送视频文件。
"""

from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from nonebot import get_driver, on_message
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger
from nonebot.plugin import PluginMetadata
from nonebot_plugin_apscheduler import scheduler

from shared.adapter.bots import is_official_qq_bot
from shared.adapter.inbound import (
    group_id_of,
    is_group_event,
    is_private_event,
    user_id_of,
)
from shared.adapter.outbound import OfficialReplyLimitError, official_reply_remaining
from shared.adapter.qq_errors import LoggedQQApiError
from shared.config.link_parser_policy import (
    LinkParserScopePolicy,
    resolve_link_parser_policy,
)
from shared.config.message_templates import LinkMessageTemplates
from shared.config.service import get_config_service
from shared.config.shared_media import (
    chmod_shared_media_file,
    ensure_shared_media_dir,
)
from utils.bilibili_api import (
    BilibiliVideoDownloadError,
    DynamicFetcher,
    VideoInfo,
    download_bilibili_video,
    extract_bilibili_refs,
    video_api_manager,
)
from utils.bilibili_api import api_manager as live_api_manager
from utils.bilibili_api.link_parser import (
    AV_PATTERN,
    BILIBILI_SHORT_URL_PATTERN,
    BILIBILI_VIDEO_URL_PATTERN,
    BV_PATTERN,
    DYNAMIC_URL_PATTERN,
    LIVE_URL_PATTERN,
)
from utils.screenshot import get_dynamic_screenshot

from .config import Config, get_config, reload_config
from .message_text import collect_message_text
from .page_selection import (
    SelectionKey,
    cleanup_expired_videos,
    clear_pending_videos,
    forget_video,
    pending_video,
    remember_video,
    selection_key,
    selection_lock,
)
from .sender import (
    build_dynamic_link_message,
    build_live_link_message,
    build_video_link_message,
    build_video_page_menu,
)
from .video_send import all_sends_ok, send_batches, send_video_with_cover_fallback

__plugin_meta__ = PluginMetadata(
    name="B 站链接解析",
    description="自动解析群聊/好友中的 B 站视频、直播链接与 QQ 小程序分享",
    usage="发送 BV 号、B 站链接、短链或 B 站 QQ 小程序分享即可触发",
    type="application",
    config=Config,
    supported_adapters={"~onebot.v11", "~qq"},
)

group_link_parser = on_message(priority=4, block=False)
private_link_parser = on_message(priority=4, block=False)

# ponytail: 流水线限临时文件占盘；编码/发送串行避免并发 ffmpeg + 同目录写冲突。
_PIPELINE_LIMIT = 2
_PIPELINE_SEM = asyncio.Semaphore(_PIPELINE_LIMIT)
_ENCODE_SEND_SEM = asyncio.Semaphore(1)
_PAGE_SELECTION_CLEANUP_JOB_ID = "bilibili_link_parser_page_selection_cleanup"

# 复用 extract_bilibili_refs 的匹配规则，普通聊天不排队、不初始化接口。
_LINK_PATTERNS = (
    BV_PATTERN,
    AV_PATTERN,
    BILIBILI_VIDEO_URL_PATTERN,
    LIVE_URL_PATTERN,
    DYNAMIC_URL_PATTERN,
    BILIBILI_SHORT_URL_PATTERN,
)


@dataclass
class _ResolvedReply:
    message: Message | None = None
    video: VideoInfo | None = None
    video_path: Path | None = None
    templates: LinkMessageTemplates | None = None
    page_menu: bool = False


async def _fetch_dynamic_screenshot(
    dynamic,
    *,
    enabled: bool,
) -> bytes | None:
    if not enabled:
        return None
    screenshot_image, screenshot_error, page_url = await get_dynamic_screenshot(
        dynamic.id, is_article=dynamic.is_article
    )
    if screenshot_error:
        logger.warning("链接解析动态 {} 截图失败: {}", dynamic.id, screenshot_error)
    elif page_url and dynamic.url.startswith("https://t.bilibili.com/"):
        dynamic.url = page_url
    return screenshot_image


async def _maybe_download_video(
    video: VideoInfo,
    *,
    enabled: bool,
    cookie: str | None,
    output_dir: Path,
) -> Path | None:
    if not enabled:
        return None
    if not video.bvid or not video.cid:
        logger.warning(
            "B 站链接解析：缺少 bvid/cid，跳过视频发送 bvid={} cid={}",
            video.bvid,
            video.cid,
        )
        return None
    try:
        path = await download_bilibili_video(
            video_api_manager.api.session,
            bvid=video.bvid,
            cid=video.cid,
            cookie=cookie,
            output_dir=output_dir,
        )
        chmod_shared_media_file(path)
        return path
    except BilibiliVideoDownloadError as exc:
        logger.warning("B 站视频下载失败，降级为封面+文字: {}", exc)
        return None
    except Exception:
        logger.opt(exception=True).warning("B 站视频下载异常，降级为封面+文字")
        return None


async def _video_reply(
    video: VideoInfo,
    config: Config,
    scope: LinkParserScopePolicy,
) -> _ResolvedReply:
    video_path = None
    if scope.send_video_enabled:
        shared_media_configured = (
            get_config_service().get_snapshot().link_parser_shared_media_dir
        )
        video_path = await _maybe_download_video(
            video,
            enabled=True,
            cookie=config.bilibili_cookie or None,
            output_dir=ensure_shared_media_dir(shared_media_configured),
        )
    return _ResolvedReply(
        video=video,
        video_path=video_path,
        templates=config.message_templates,
        message=(
            build_video_link_message(video, config.message_templates)
            if video_path is None
            else None
        ),
    )


async def _resolve_reply(
    config: Config,
    message_text: str,
    scope: LinkParserScopePolicy,
    *,
    enable_dynamic_screenshot: bool,
    pending_key: SelectionKey | None = None,
) -> _ResolvedReply:
    cookie = config.bilibili_cookie or None
    await video_api_manager.init(cookie)
    await live_api_manager.init(cookie)
    session = video_api_manager.api.session
    refs = await extract_bilibili_refs(message_text, session, cookie=cookie)
    if not refs:
        return _ResolvedReply()
    if not cookie:
        logger.warning("B 站链接解析：未配置 Cookie，直播接口可能返回 -352 或解析失败")

    fetcher = DynamicFetcher(session, cookie)
    for ref in refs:
        try:
            if ref.kind == "video":
                if not scope.video_enabled:
                    continue
                if pending_key is not None:
                    forget_video(pending_key)
                video = await video_api_manager.get_video_detail(
                    bvid=ref.bvid, aid=ref.aid
                )
                if video:
                    if ref.page is None and len(video.pages) > 1:
                        return _ResolvedReply(
                            video=video,
                            message=build_video_page_menu(video),
                            page_menu=True,
                        )
                    if ref.page is not None:
                        try:
                            video = video.select_page(ref.page)
                        except ValueError as exc:
                            return _ResolvedReply(
                                video=video,
                                message=Message(MessageSegment.text(str(exc))),
                                page_menu=len(video.pages) > 1,
                            )
                    return await _video_reply(video, config, scope)
            elif ref.kind == "dynamic" and ref.dynamic_id:
                if not scope.dynamic_enabled:
                    continue
                dynamic = await fetcher.fetch_dynamic_detail(
                    str(ref.dynamic_id),
                    cookie=cookie,
                    skip_live_dynamic=False,
                )
                if dynamic:
                    if dynamic.live_room_id and scope.live_enabled:
                        (
                            room_info,
                            user_info,
                        ) = await live_api_manager.get_room_and_user_info(
                            dynamic.live_room_id
                        )
                        if room_info:
                            return _ResolvedReply(
                                message=build_live_link_message(
                                    room_info, user_info, config.message_templates
                                )
                            )
                    screenshot_image = await _fetch_dynamic_screenshot(
                        dynamic, enabled=enable_dynamic_screenshot
                    )
                    return _ResolvedReply(
                        message=build_dynamic_link_message(
                            dynamic,
                            config.message_templates,
                            screenshot_image=screenshot_image,
                            include_dynamic_media=(
                                not enable_dynamic_screenshot
                                or screenshot_image is None
                            ),
                        )
                    )
            elif ref.room_id:
                if not scope.live_enabled:
                    continue
                room_info, user_info = await live_api_manager.get_room_and_user_info(
                    ref.room_id
                )
                if room_info:
                    return _ResolvedReply(
                        message=build_live_link_message(
                            room_info, user_info, config.message_templates
                        )
                    )
        except Exception:
            logger.opt(exception=True).warning("B 站链接解析失败 ref={}", ref)

    logger.warning("B 站链接解析：API 未返回有效内容 refs={}", refs)
    return _ResolvedReply()


def _message_id_of(send_result: object) -> object:
    if isinstance(send_result, dict):
        return send_result.get("message_id")
    return getattr(send_result, "message_id", send_result)


def _cleanup_temp(file_path: Path | None) -> None:
    """发送后删除视频文件；共享目录本身不删（仅清理偶然的 bilibili_* 临时目录）。"""
    if file_path is None:
        return
    try:
        parent = file_path.parent
        file_path.unlink(missing_ok=True)
        if parent.name.startswith("bilibili_") and parent.exists():
            shutil.rmtree(parent, ignore_errors=True)
    except Exception:
        logger.opt(exception=True).debug("清理 B 站临时文件失败: {}", file_path)


async def _handle_link_message(bot: Bot, event: Event) -> None:
    config = get_config()
    snap = get_config_service().get_snapshot()
    user_id = user_id_of(event)

    if is_private_event(event):
        scope = resolve_link_parser_policy(
            snap,
            user_id=user_id,
            is_private=True,
        )
    elif is_group_event(event):
        if user_id and user_id == str(getattr(bot, "self_id", "")):
            return
        scope = resolve_link_parser_policy(
            snap,
            group_id=group_id_of(event),
            user_id=user_id,
            is_private=False,
        )
    else:
        return

    if not scope.video_enabled and not scope.live_enabled and not scope.dynamic_enabled:
        return

    message_text = collect_message_text(event)
    if not message_text:
        return

    key = selection_key(bot, event)
    selection = None
    if re.fullmatch(r"[0-9]+", message_text):
        if not scope.video_enabled or (
            is_official_qq_bot(bot) and not official_reply_remaining(event)
        ):
            return
        video = pending_video(key)
        if video is None:
            return
        page = int(message_text) if len(message_text) <= 9 else 0
        try:
            video = video.select_page(page)
        except ValueError as exc:
            selection = _ResolvedReply(message=Message(MessageSegment.text(str(exc))))
        else:
            # 接收时消费并绑定选择，后续排队和清理不再影响这次请求。
            forget_video(key)
            selection = _ResolvedReply(video=video)
    elif not any(pattern.search(message_text) for pattern in _LINK_PATTERNS):
        return

    logger.debug(
        "B 站链接解析：{} user={}", "选择分 P" if selection else "匹配链接", user_id
    )

    # 先按用户串行，再占下载名额，避免旧请求恢复已被新链接替换的选择。
    async with selection_lock(key):
        if (
            scope.video_enabled
            and scope.send_video_enabled
            and (selection is None or selection.video is not None)
        ):
            if _PIPELINE_SEM.locked():
                logger.info("B 站链接解析：等待流水线名额 user={}", user_id)
            async with _PIPELINE_SEM:
                await _resolve_and_reply(
                    bot,
                    event,
                    config,
                    message_text,
                    scope,
                    enable_dynamic_screenshot=snap.dynamic_enable_screenshot,
                    selection=selection,
                )
            return

        await _resolve_and_reply(
            bot,
            event,
            config,
            message_text,
            scope,
            enable_dynamic_screenshot=snap.dynamic_enable_screenshot,
            selection=selection,
        )


async def _resolve_and_reply(
    bot: Bot,
    event: Event,
    config: Config,
    message_text: str,
    scope: LinkParserScopePolicy,
    *,
    enable_dynamic_screenshot: bool,
    selection: _ResolvedReply | None = None,
) -> None:
    if is_official_qq_bot(bot):
        remaining = official_reply_remaining(event)
        if not remaining:
            return
        if remaining == 1:
            scope = replace(scope, send_video_enabled=False)
            enable_dynamic_screenshot = False
    resolved = selection or _ResolvedReply()
    user_id = user_id_of(event)
    key = selection_key(bot, event)
    try:
        if selection is not None:
            if resolved.video is not None:
                if scope.send_video_enabled:
                    await video_api_manager.init(config.bilibili_cookie or None)
                resolved = await _video_reply(resolved.video, config, scope)
        else:
            resolved = await _resolve_reply(
                config,
                message_text,
                scope,
                enable_dynamic_screenshot=enable_dynamic_screenshot,
                pending_key=key,
            )
        templates = resolved.templates or config.message_templates
        if resolved.video is not None and resolved.video_path is not None:
            if _ENCODE_SEND_SEM.locked():
                logger.info("B 站链接解析：等待前序编码/发送完成 user={}", user_id)
            async with _ENCODE_SEND_SEM:
                send_results = await send_video_with_cover_fallback(
                    bot,
                    event,
                    video=resolved.video,
                    video_path=resolved.video_path,
                    templates=templates,
                )
        elif resolved.message is not None:
            send_results = await send_batches(bot, event, [resolved.message])
        else:
            return

        if not all_sends_ok(send_results):
            logger.warning(
                "B 站链接解析发送未确认成功 user={} results={!r}",
                user_id,
                send_results,
            )
            return

        if resolved.page_menu and resolved.video is not None:
            remember_video(key, resolved.video)

        reply_scope = (
            f"group={group_id_of(event)}" if is_group_event(event) else "private"
        )
        logger.info(
            "已回复 B 站链接解析: user={}, message_ids={}, {}",
            user_id,
            [_message_id_of(item) for item in send_results],
            reply_scope,
        )
    except OfficialReplyLimitError:
        logger.warning(
            "B 站链接解析：本条官方消息的被动回复次数已用完 user={}", user_id
        )
    except LoggedQQApiError:
        # 已由共享发送层按 QQ 平台错误码记录，避免重复异常栈。
        return
    except ActionFailed as exc:
        detail = str(
            getattr(exc, "wording", None) or getattr(exc, "message", None) or exc
        )
        logger.warning(
            "B 站链接解析发送失败 user={} retcode={} detail={!r}",
            user_id,
            getattr(exc, "retcode", None),
            detail[:200],
        )
    except Exception:
        logger.opt(exception=True).error("发送 B 站链接解析结果失败")
    finally:
        _cleanup_temp(resolved.video_path)


@group_link_parser.handle()
async def handle_group_link(bot: Bot, event: Event):
    if not is_group_event(event):
        return
    await _handle_link_message(bot, event)


@private_link_parser.handle()
async def handle_private_link(bot: Bot, event: Event):
    if not is_private_event(event):
        return
    await _handle_link_message(bot, event)


async def _on_config_reload(_snapshot) -> None:
    reload_config()
    config = get_config()
    logger.info(
        "B 站链接解析: 配置已热重载, Cookie={}",
        "已配置" if config.bilibili_cookie else "未配置",
    )


def _register_config_reload() -> None:
    try:
        from shared.config.service import get_config_service

        get_config_service().register_reload_callback(_on_config_reload)
    except Exception:
        logger.opt(exception=True).warning("B 站链接解析：配置热重载注册失败")


driver = get_driver()


async def _cleanup_page_selections() -> None:
    # 协程回调让 APScheduler 在事件循环内清理，避免线程并发访问缓存。
    cleanup_expired_videos()


@driver.on_startup
async def _link_parser_startup() -> None:
    _register_config_reload()
    scheduler.add_job(
        _cleanup_page_selections,
        "interval",
        seconds=30,
        id=_PAGE_SELECTION_CLEANUP_JOB_ID,
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=30,
    )
    config = get_config()
    logger.info("B 站链接解析插件已就绪")
    if not config.bilibili_cookie:
        logger.warning("B 站链接解析: 未登录 B 站，api接口可能返回 -352 或解析失败")


@driver.on_shutdown
async def _link_parser_shutdown() -> None:
    if scheduler.get_job(_PAGE_SELECTION_CLEANUP_JOB_ID) is not None:
        scheduler.remove_job(_PAGE_SELECTION_CLEANUP_JOB_ID)
    clear_pending_videos()
