"""Snapshot rendering and delivery for automatic and approved dynamic push plans."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.outbound import convert_onebot_message, send_group, send_user
from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.notify.delivery import (
    DeliveryCancelledError,
)
from shared.push.dispatcher import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
)
from shared.push.media import (
    inspect_media_refs,
    materialize_push_segments,
    promote_pending_segments,
)
from shared.push.queue_store import get_push_queue_store
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_VIDEO,
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_NONE,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    PlannedTarget,
    PushEnqueueRequest,
    channel_for_target_id,
)
from utils.bilibili_api.dynamic_models import DynamicItem

if TYPE_CHECKING:
    from shared.db.models import PushQueueItem, PushQueueTarget

    from .dynamic_monitor import DynamicMonitor


def dynamic_event_type(dynamic: Any, *, is_pinned: bool) -> str:
    """Classify a Bilibili dynamic into unified push queue event_type."""
    if is_pinned:
        return EVENT_TYPE_PINNED
    if getattr(dynamic, "type", 0) == 8:
        return EVENT_TYPE_VIDEO
    return EVENT_TYPE_DYNAMIC


def build_dynamic_summary(dynamic: Any, *, is_pinned: bool, limit: int = 200) -> str:
    """Build concise human-readable queue summary for a Bilibili dynamic or video."""
    name = str(getattr(dynamic, "name", "") or f"UP主_{getattr(dynamic, 'uid', '')}")
    title = str(getattr(dynamic, "title", "") or "").strip()
    body = str(getattr(dynamic, "body_text", "") or "").strip()
    forward = str(getattr(dynamic, "forward_text", "") or "").strip()
    get_desc = getattr(dynamic, "get_type_description", None)
    type_desc = str(get_desc() if callable(get_desc) else "发布了新动态").strip()

    prefix = (
        "[置顶] "
        if is_pinned
        else ("[新投稿] " if getattr(dynamic, "type", 0) == 8 else "")
    )
    snippet = title or body or forward
    if snippet:
        snippet = " ".join(snippet.split())
        text = f"{prefix}{name}：{snippet}"
    else:
        text = f"{prefix}{name} {type_desc}"

    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _promote_message_segments(
    message: Message,
) -> tuple[list[dict[str, Any]], str, Optional[str]]:
    """Serialize a OneBot Message and persist any inline/pending media into push_media."""
    raw_segments = [
        {"type": seg.type, "data": dict(seg.data)} for seg in Message(message)
    ]
    promoted, stored_refs, missing_refs = promote_pending_segments(raw_segments)

    if missing_refs:
        return (
            promoted,
            MEDIA_STATUS_DEGRADED,
            f"消息快照中有 {len(missing_refs)} 项媒体缺失，发送时将跳过缺失媒体段",
        )
    status, note = inspect_media_refs(stored_refs)
    return promoted, status, note


def _fingerprint(segments: list[dict[str, Any]]) -> str:
    # 按保存的段和媒体引用计算。运行时内联图片、缺失图片占位不改变原位置。
    data = json.dumps(
        segments, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(data.encode()).hexdigest()


def build_dynamic_enqueue_request(
    *,
    uid: str,
    dynamic: Any,
    is_pinned: bool,
    enqueue_reason: str,
    targets: list[PlannedTarget],
    event_time: Optional[datetime],
    event_time_reliable: bool,
    observed_at: Optional[datetime],
    at_all_configured: bool,
    rendered_message: Optional[Message] = None,
    screenshot_enabled: bool = True,
    previous_pinned_id: Optional[int] = None,
) -> PushEnqueueRequest:
    """Build a PushEnqueueRequest for a Bilibili dynamic, video, or pinned item."""
    event_type = dynamic_event_type(dynamic, is_pinned=is_pinned)
    source_name = str(getattr(dynamic, "name", "") or f"UP主_{uid}")
    source_url = str(
        getattr(dynamic, "url", "") or f"https://t.bilibili.com/{dynamic.id}"
    )
    summary = build_dynamic_summary(dynamic, is_pinned=is_pinned)

    to_snapshot = getattr(dynamic, "to_snapshot_dict", None)
    dynamic_snapshot = (
        to_snapshot()
        if callable(to_snapshot)
        else {
            "id": int(dynamic.id),
            "uid": int(getattr(dynamic, "uid", uid) or 0),
            "name": source_name,
            "timestamp": getattr(dynamic, "timestamp", 0) or 0,
            "timestamp_reliable": bool(
                getattr(dynamic, "timestamp_reliable", event_time_reliable)
            ),
            "type": int(getattr(dynamic, "type", 0) or 0),
            "title": str(getattr(dynamic, "title", "") or ""),
            "content": str(getattr(dynamic, "content", "") or ""),
            "body_text": str(getattr(dynamic, "body_text", "") or ""),
            "images": list(getattr(dynamic, "images", None) or []),
            "author_type": str(getattr(dynamic, "author_type", "") or ""),
            "is_pinned": bool(is_pinned),
            "live_room_id": getattr(dynamic, "live_room_id", None),
            "avatar": str(getattr(dynamic, "avatar", "") or ""),
            "forward_text": str(getattr(dynamic, "forward_text", "") or ""),
            "stats": dict(getattr(dynamic, "stats", None) or {}),
            "url": source_url,
        }
    )

    if not event_time_reliable or event_time is None:
        dynamic_snapshot.update(timestamp=0, timestamp_reliable=False)
    if rendered_message is not None:
        segments, media_status, media_note = _promote_message_segments(rendered_message)
        payload: dict[str, Any] = {
            "snapshot_kind": "rendered_message",
            "is_pinned": is_pinned,
            "segments": segments,
            "dynamic": dynamic_snapshot,
            "at_all": at_all_configured,
        }
    else:
        has_images = bool(dynamic_snapshot.get("images"))
        if screenshot_enabled or has_images:
            media_status = MEDIA_STATUS_DEFERRED
            media_note = "图片/截图将在投递前生成"
        else:
            media_status = MEDIA_STATUS_NONE
            media_note = None
        payload = {
            "snapshot_kind": "dynamic_item",
            "is_pinned": is_pinned,
            "dynamic": dynamic_snapshot,
            "at_all": at_all_configured,
        }

    resolved_event_time = event_time if event_time_reliable else None
    if is_pinned:
        payload["previous_pinned_id"] = previous_pinned_id
        if observed_at is not None:
            payload["pin_observed_at"] = observed_at.isoformat()

    return PushEnqueueRequest(
        platform=PLATFORM_BILIBILI,
        source_plugin=PLUGIN_DYNAMIC_MONITOR,
        event_type=event_type,
        source_key=str(uid),
        source_name=source_name,
        event_id=str(dynamic.id),
        event_time=resolved_event_time,
        event_time_reliable=bool(
            event_time_reliable and resolved_event_time is not None
        ),
        observed_at=observed_at,
        enqueue_reason=enqueue_reason,
        summary=summary,
        source_url=source_url,
        media_status=media_status,
        media_note=media_note,
        payload=payload,
        at_all_configured=at_all_configured,
        targets=targets,
    )


def total_parts_by_channel_for_message(
    message: Message,
) -> dict[str, int]:
    """Count total delivery parts per channel for progress display."""
    official_parts = len(convert_onebot_message(message))
    return {
        CHANNEL_ONEBOT: 1,
        CHANNEL_OFFICIAL_QQ: max(1, official_parts),
    }


def _reconstruct_message_from_segments(
    segments: list[dict[str, Any]],
) -> tuple[Message, Optional[str], Optional[str]]:
    materialized, missing_refs = materialize_push_segments(segments)
    message = Message(
        MessageSegment(seg["type"], seg.get("data") or {})
        for seg in materialized
        if isinstance(seg, dict) and seg.get("type")
    )
    if missing_refs:
        return (
            message,
            MEDIA_STATUS_DEGRADED,
            f"有 {len(missing_refs)} 项历史媒体文件已缺失，已跳过缺失媒体段",
        )
    return message, None, None


class DynamicPushHandler:
    """Implements PushPluginHandler for Bilibili dynamic/video/pinned queue items."""

    def __init__(self, monitor: Optional["DynamicMonitor"] = None) -> None:
        self._monitor = monitor

    def _active_config(self):
        if self._monitor is not None:
            return self._monitor.config
        from .config import Config

        return Config.from_service()

    def can_auto_send(self, item: "PushQueueItem", target: "PushQueueTarget") -> bool:
        if self._monitor is None:
            return False
        if item.event_type == EVENT_TYPE_PINNED:
            return not self._monitor._hold_reason(
                target.channel, item.observed_at, True
            )
        return not self._monitor._hold_reason(
            target.channel, item.event_time, item.event_time_reliable
        )

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        cfg = self._active_config()
        groups = set(cfg.dynamic_monitor_mapping.get(source_key, []))
        users = set(cfg.dynamic_monitor_user_mapping.get(source_key, []))
        return groups, users

    async def validate_before_release(
        self, item: "PushQueueItem"
    ) -> ReleaseValidationResult:
        """Re-check item validity before manual release.

        - Manual release is NEVER blocked by ``online_push_timeout_minutes`` (#461).
        - Pinned dynamic reminders MUST re-verify current Bilibili pinned status (#463):
          unpinned/replaced -> ``expired``; API failure -> ``unverifiable`` (never blindly send).
        """
        if item.event_type != EVENT_TYPE_PINNED:
            return ReleaseValidationResult(status="valid")

        fetcher = self._monitor.fetcher if self._monitor is not None else None
        if fetcher is None:
            return ReleaseValidationResult(
                status="unverifiable",
                reason="动态抓取器未就绪，暂无法核实 UP 主当前置顶状态",
            )

        config = self._active_config()
        cookie = config.bilibili_cookie or None
        try:
            result = await fetcher.fetch_user_dynamics(
                item.source_key, cookie=cookie, after_id=None
            )
        except Exception:
            logger.warning("复核 UP主 {} 置顶状态异常", item.source_key)
            return ReleaseValidationResult(
                status="unverifiable",
                reason="无法核实 UP 主当前置顶状态，已保留待发送",
            )

        if config is not self._active_config() or not result:
            return ReleaseValidationResult(
                status="unverifiable",
                reason="获取 UP 主当前置顶状态失败，暂不发送并保留待决",
            )

        _, current_pinned_id = result
        if current_pinned_id is None:
            return ReleaseValidationResult(
                status="expired",
                reason="UP 主已取消置顶，该置顶提醒已失效",
            )
        if str(current_pinned_id) != str(item.event_id):
            return ReleaseValidationResult(
                status="expired",
                reason=f"UP 主置顶动态已更换为 {current_pinned_id}，旧置顶提醒已失效",
            )
        return ReleaseValidationResult(status="valid")

    async def prepare_message(
        self, item: "PushQueueItem", *, at_all: bool
    ) -> PreparedPushMessage:
        payload: dict[str, Any] = {}
        if item.payload_json:
            try:
                loaded = json.loads(item.payload_json)
                if isinstance(loaded, dict):
                    payload = loaded
            except json.JSONDecodeError:
                payload = {}

        # Case 1: Pre-rendered / legacy PendingDelivery snapshot with serialized segments.
        segments = payload.get("segments")
        if isinstance(segments, list) and segments:
            message, media_status, media_note = _reconstruct_message_from_segments(
                segments
            )
            return PreparedPushMessage(
                payload=message,
                media_status=media_status,
                media_note=media_note,
                total_parts_by_channel=total_parts_by_channel_for_message(message),
                fingerprint=_fingerprint(segments),
                frozen_segments=payload.get("snapshot_kind") != "unverified_segments",
            )

        # Case 2: Deferred dynamic snapshot -> lazily render screenshot/card on release.
        dyn_data = payload.get("dynamic")
        if not isinstance(dyn_data, dict):
            raise RuntimeError(f"待发送动态 {item.event_id} 缺少消息快照数据")

        dynamic = DynamicItem.from_snapshot_dict(dyn_data)
        is_pinned = bool(payload.get("is_pinned", item.event_type == EVENT_TYPE_PINNED))
        cfg = self._active_config()
        if (
            self._monitor is not None
            and self._monitor.fetcher is not None
            and (not dynamic.name or dynamic.name.startswith("UP主_"))
        ):
            try:
                dynamic.name = await self._monitor._resolve_author_name(dynamic)
            except Exception:
                logger.debug("补全UP主 {} 名称失败，沿用快照名称", dynamic.uid)

        screenshot_image: Optional[bytes] = None
        media_status: Optional[str] = None
        media_note: Optional[str] = None
        if cfg.enable_screenshot and self._monitor is not None:
            screenshot_image = await self._monitor._fetch_dynamic_screenshot(dynamic)
            if screenshot_image is not None:
                media_status = MEDIA_STATUS_AVAILABLE
                media_note = None
            else:
                media_status = MEDIA_STATUS_DEGRADED
                media_note = "生成动态图片失败，已降级为文本与原图发送"
        elif cfg.enable_screenshot:
            media_status = MEDIA_STATUS_DEGRADED
            media_note = "动态监控未运行，已降级为文本与原图发送"

        if self._monitor is not None and self._monitor.sender is not None:
            sender = self._monitor.sender
        else:
            from .sender import DynamicSender

            sender = DynamicSender(cfg.message_templates)
        message = sender.build_dynamic_message(
            dynamic,
            screenshot_image,
            is_pinned=is_pinned,
            include_dynamic_media=(
                not cfg.enable_screenshot or screenshot_image is None
            ),
        )
        segments, status, note = _promote_message_segments(message)
        if media_status is None:
            media_status, media_note = status, note
        if item.current_batch_id is not None:
            store = (
                self._monitor._get_queue_store()
                if self._monitor
                else get_push_queue_store()
            )
            # 旧偏移缺少相应的已保存分段时，本次新渲染不能为其补造续发依据。
            unproven = any(
                t.part_progress and not t.plan_fingerprint for t in item.targets
            )
            frozen = await store.update_item_payload_segments(
                item.id,
                segments,
                batch_id=item.current_batch_id,
                snapshot_kind="unverified_segments" if unproven else "rendered_message",
            )
            if not frozen:
                # 同一事件的另一个批次可能已先固化不同的模板，只可沿用胜出的分段。
                saved = await store.get_item(item.id)
                if not saved or not json.loads(saved.payload_json or "{}").get(
                    "segments"
                ):
                    raise RuntimeError("动态分段未能固化，等待重新确认")
                return await self.prepare_message(saved, at_all=at_all)
        return PreparedPushMessage(
            payload=message,
            media_status=media_status,
            media_note=media_note,
            total_parts_by_channel=total_parts_by_channel_for_message(message),
            fingerprint=_fingerprint(segments),
        )

    async def send_to_target(
        self,
        item: "PushQueueItem",
        prepared: PreparedPushMessage,
        target: "PushQueueTarget",
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent: Callable[[int], Awaitable[None]],
        can_send: Callable[[], bool],
    ) -> TargetSendResult:
        message: Message = prepared.payload
        target_channel = target.channel or channel_for_target_id(target.target_id)
        total_parts = prepared.total_parts_by_channel[target_channel]
        if (
            at_all
            and target.target_type == "group"
            and target_channel == CHANNEL_OFFICIAL_QQ
        ):
            total_parts += 1
        last_part = effective_start

        async def _track_part(next_part: int) -> None:
            nonlocal last_part
            await on_part_sent(next_part)
            last_part = next_part

        try:
            if target.target_type == "group":
                await send_group(
                    target.target_id,
                    message,
                    at_all=at_all,
                    start=effective_start,
                    on_part_sent=_track_part,
                    can_send=can_send,
                )
            else:
                await send_user(
                    target.target_id,
                    message,
                    start=effective_start,
                    on_part_sent=_track_part,
                    can_send=can_send,
                )
            return TargetSendResult(
                success=True,
                part_progress=max(last_part, total_parts),
                total_parts=total_parts,
            )
        except DeliveryCancelledError:
            return TargetSendResult(
                success=False,
                part_progress=last_part if last_part > effective_start else None,
                total_parts=total_parts,
                error="推送已取消",
                actually_attempted=last_part > effective_start,
            )
        except Exception as exc:
            err_text = str(exc)
            terminal = is_terminal_qq_error_text(err_text)
            if not terminal:
                logger.opt(exception=True).warning(
                    "推送动态 {} 到 {}:{} 失败",
                    item.event_id,
                    target.target_type,
                    target.target_id,
                )
            return TargetSendResult(
                success=False,
                terminal_rejected=terminal,
                part_progress=last_part if last_part > effective_start else None,
                total_parts=total_parts,
                error=err_text,
            )
