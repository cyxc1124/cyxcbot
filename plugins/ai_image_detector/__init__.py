"""Reply to a quoted image with a configurable trigger to inspect its provenance."""

import asyncio
import hashlib
from time import monotonic

import aiohttp
from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, MessageSegment
from nonebot.adapters.onebot.v11.exception import (
    ActionFailed,
    ApiNotAvailable,
    NetworkError,
)
from nonebot.log import logger
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule

from shared import ai_image_cache as cache_state
from shared.adapter.inbound import is_group_event, is_tome, plaintext_of
from shared.adapter.outbound import send_event_message
from shared.config.ai_image import VisionProviderRecord, detection_fingerprint
from shared.config.command_aliases import (
    command_aliases_for_event,
    match_plain,
    resolve_entry,
)
from shared.config.service import get_config_service
from shared.config.types import AppConfigSnapshot
from shared.onebot.diagnostics import api_error
from utils.vision_api import (
    VisionAPIError,
    VisionImage,
    judge_image,
    prepare_vision_image,
)

from .c2pa_check import inspect_c2pa
from .cache import cached_result, prune, store_result
from .image import ImageDetectionError, download_image, image_media_type
from .openai_check import check_openai
from .report import VisionResult, build_report

__plugin_meta__ = PluginMetadata(
    name="AI 图片检测",
    description="引用图片检查 C2PA 凭证与 OpenAI SynthID 水印，可接入多个视觉模型共同判断",
    usage="引用一张图片发送触发词（默认 ai吗？，可在 Web Admin → AI 图片检测 → 触发命令 修改）",
    type="application",
    supported_adapters={"~onebot.v11"},
)

COMMAND_ID = "ai_image_detect"
_detection_lock = asyncio.Lock()
_WARNING_INTERVAL = 60
_DOWNLOAD_SOURCE = "QQ 图片下载"
_OPENAI_SOURCE = "OpenAI 来源检测"
_last_warnings: dict[str, dict[str, float]] = {}
_CACHED_NOTES = {
    False: "（同一图片此前已检测过，本次直接返回保存的结果。）",
    True: "（同一图片此前已检测过，本次返回管理员复核后的结果。）",
}


async def is_ai_image_command(bot: Bot, event: MessageEvent) -> bool:
    aliases = await command_aliases_for_event(
        get_config_service().get_snapshot(), bot, event
    )
    entry = aliases.get(COMMAND_ID)
    if entry is None or not entry.enabled:
        return False
    # 只在引用消息时放宽为开头/结尾匹配；「ai吗」是常见句尾，「@机器人 你是ai吗」不应触发。
    return match_plain(
        plaintext_of(event),
        COMMAND_ID,
        aliases,
        is_tome=event.reply is not None and is_group_event(event) and is_tome(event),
    )


ai_image_command = on_message(rule=Rule(is_ai_image_command), priority=5, block=True)


def _vision_source(provider_id: str) -> str:
    return f"视觉模型 id={provider_id}"


def _exception_type(exc: Exception) -> str:
    name = type(exc).__name__
    return name if name.isidentifier() and len(name) <= 80 else "Exception"


def _warn_failure(source: str, reason: str | None) -> None:
    # 只记录本地分类和状态码，避免把上游返回、签名地址或密钥带入日志。
    if reason is None:
        return
    warnings = _last_warnings.setdefault(source, {})
    now = monotonic()
    if reason in warnings and now - warnings[reason] < _WARNING_INTERVAL:
        return
    warnings[reason] = now
    logger.warning("AI 图片检测失败，{}，{}", source, reason)


def _note_recovery(source: str) -> None:
    if _last_warnings.pop(source, None):
        logger.info("AI 图片检测已恢复，{}", source)


async def _openai_outcome(
    data: bytes, media_type: str, snapshot: AppConfigSnapshot, kinds: frozenset[str]
) -> tuple[dict[str, dict] | None, str]:
    key = snapshot.ai_image_openai_api_key
    if not kinds or not key:
        return None, ""
    try:
        result = await check_openai(
            data, media_type, key, proxy=snapshot.ai_image_openai_proxy
        )
    except ImageDetectionError as exc:
        _warn_failure(_OPENAI_SOURCE, exc.log_reason)
        return None, str(exc)
    except Exception as exc:
        logger.error(
            "AI 图片检测失败，{}，异常类型={}", _OPENAI_SOURCE, _exception_type(exc)
        )
        return None, "OpenAI 检测失败，外部检测未完成。"
    _note_recovery(_OPENAI_SOURCE)
    return result, ""


async def _vision_outcome(
    provider: VisionProviderRecord, image: VisionImage, snapshot: AppConfigSnapshot
) -> VisionResult:
    source = _vision_source(provider.id)
    try:
        verdict = await judge_image(
            provider, image, proxy=snapshot.proxy(provider.proxy_id)
        )
    except VisionAPIError as exc:
        _warn_failure(source, exc.log_reason)
        return VisionResult(provider.name, error=exc.message)
    except Exception as exc:
        logger.error("AI 图片检测失败，{}，异常类型={}", source, _exception_type(exc))
        return VisionResult(provider.name, error="检测失败，本次未完成。")
    _note_recovery(source)
    return VisionResult(
        provider.name, verdict.verdict, verdict.confidence, verdict.reason
    )


async def _vision_outcomes(
    data: bytes, providers: list[VisionProviderRecord], snapshot: AppConfigSnapshot
) -> list[VisionResult]:
    if not providers:
        return []
    try:
        # 只编码一次，所有供应商共用同一份 base64。
        image = await asyncio.to_thread(prepare_vision_image, data)
    except VisionAPIError as exc:
        return [
            VisionResult(provider.name, error=exc.message) for provider in providers
        ]
    return list(
        await asyncio.gather(
            *(_vision_outcome(provider, image, snapshot) for provider in providers)
        )
    )


async def _cached_reply(digest: str, fingerprint: str) -> str | None:
    try:
        cached = await cached_result(digest, fingerprint)
    except Exception:
        logger.opt(exception=True).warning("读取 AI 图片检测缓存失败，本次重新检测")
        return None
    if cached is None:
        return None
    result, edited = cached
    return f"{result}\n{_CACHED_NOTES[edited]}"


async def _remember(
    digest: str,
    data: bytes,
    media_type: str,
    report: str,
    fingerprint: str,
    generation: int,
) -> None:
    try:
        await store_result(
            digest, data, media_type, report, fingerprint, generation=generation
        )
    except Exception:
        logger.opt(exception=True).warning("保存 AI 图片检测缓存失败")


async def _apply_cache_limit(snapshot: AppConfigSnapshot) -> bool:
    # 调低上限后立即清理，不必等下一次保存新结果。
    try:
        async with cache_state.write_lock:
            if not snapshot.ai_image_cache_enabled:
                cache_state.invalidate_pending_writes()
            await prune(snapshot.ai_image_cache_max_entries)
    except Exception:
        logger.opt(exception=True).warning("按上限清理 AI 图片检测缓存失败")
        return False
    return True


def _register_config_reload() -> None:
    try:
        get_config_service().register_reload_callback(_apply_cache_limit)
    except Exception as exc:
        logger.warning("AI 图片检测: 配置热重载注册失败: {}", exc)


_register_config_reload()


async def detect_quoted_image(bot: Bot, event: MessageEvent) -> str:
    snapshot = get_config_service().get_snapshot()
    if _last_warnings:
        configured = {
            _vision_source(provider.id)
            for provider in snapshot.ai_image_vision_providers
        }
        for removed in (
            _last_warnings.keys() - configured - {_OPENAI_SOURCE, _DOWNLOAD_SOURCE}
        ):
            del _last_warnings[removed]
    generation = cache_state.generation
    openai_kinds = frozenset(
        kind
        for kind, enabled in (
            ("c2pa", snapshot.ai_image_openai_c2pa_enabled),
            ("synthid", snapshot.ai_image_openai_synthid_enabled),
        )
        if enabled
    )
    providers = [
        provider
        for provider in snapshot.ai_image_vision_providers
        if snapshot.ai_image_vision_enabled and provider.enabled
    ]
    if not (snapshot.ai_image_local_c2pa_enabled or openai_kinds or providers):
        return "管理员尚未启用任何图片检测方式。"
    images = event.reply.message["image"] if event.reply else []
    if len(images) != 1:
        trigger = next(
            iter(resolve_entry(COMMAND_ID, snapshot.command_aliases).triggers), "ai吗？"
        )
        return f"请引用一条只包含一张图片的消息，回复「{trigger}」。"
    segment = images[0]
    url = segment.data.get("url")
    if not url:
        file = segment.data.get("file")
        if not file:
            return "引用的图片没有可下载地址，请重新发送原图。"
        if isinstance(file, str) and file.startswith(("http://", "https://")):
            url = file
        else:
            info = await bot.get_image(file=file)
            url = info.get("url")
    if not isinstance(url, str):
        return "引用的图片没有可下载地址，请重新发送原图。"
    try:
        data = await download_image(url)
    except ImageDetectionError as exc:
        _warn_failure(_DOWNLOAD_SOURCE, exc.log_reason)
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        _warn_failure(_DOWNLOAD_SOURCE, _exception_type(exc))
        raise
    media_type = await asyncio.to_thread(image_media_type, data)
    _note_recovery(_DOWNLOAD_SOURCE)
    digest = hashlib.sha256(data).hexdigest()
    fingerprint = detection_fingerprint(snapshot)
    use_cache = (
        snapshot.ai_image_cache_enabled
        and generation == cache_state.generation
        and get_config_service().get_snapshot().ai_image_cache_enabled
    )
    cached = await _cached_reply(digest, fingerprint) if use_cache else None
    if cached is not None:
        return cached
    local = (
        await asyncio.to_thread(inspect_c2pa, data)
        if snapshot.ai_image_local_c2pa_enabled
        else None
    )
    (remote, remote_error), vision = await asyncio.gather(
        _openai_outcome(data, media_type, snapshot, openai_kinds),
        _vision_outcomes(data, providers, snapshot),
    )
    report = build_report(
        local, remote, remote_error, openai_kinds=openai_kinds, vision=vision
    )
    # 只缓存完整结果，超时、限流等临时失败下次重新检测。
    if (
        use_cache
        and generation == cache_state.generation
        and not remote_error
        and all(result.verdict for result in vision)
    ):
        await _remember(digest, data, media_type, report, fingerprint, generation)
    return report


async def _reply_to_image(
    bot: Bot, event: MessageEvent, text: str, *, busy: bool = False
) -> None:
    reply = MessageSegment.reply(
        event.reply.message_id if event.reply else event.message_id
    )
    try:
        await send_event_message(bot, event, reply + MessageSegment.text(text))
    except (ActionFailed, ApiNotAvailable, NetworkError) as exc:
        logger.error(
            "AI 图片检测回复失败: {} {}",
            "繁忙提示" if busy else "检测结果",
            api_error(exc),
        )


@ai_image_command.handle()
async def handle_ai_image(bot: Bot, event: MessageEvent) -> None:
    if _detection_lock.locked():
        await _reply_to_image(bot, event, "图片检测正在进行，请稍后再试。", busy=True)
        return
    async with _detection_lock:
        try:
            text = await detect_quoted_image(bot, event)
        except ImageDetectionError as exc:
            text = str(exc)
        except aiohttp.ClientError, TimeoutError:
            text = "图片下载失败或超时，请重新发送原图后再试。"
        except Exception as exc:
            # 原始异常可能含图片签名 URL，日志仅保留异常类型。
            logger.error("AI 图片检测失败，异常类型={}", _exception_type(exc))
            text = "图片检测失败，本次无法判断，请稍后重试。"
        await _reply_to_image(bot, event, text)
