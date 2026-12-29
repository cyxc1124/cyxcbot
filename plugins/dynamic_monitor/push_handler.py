"""Rendering and transport for approved Bilibili messages."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.log import logger

from shared.adapter import outbound
from shared.adapter.ids import normalize_target_ids
from shared.db.models import PushQueueItem, PushQueueTarget
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push import media
from shared.push.contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
)
from shared.push.execution import can_prepare_push
from shared.push.rate_limiter import DispatchAbortedError
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_VIDEO,
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_MISSING,
)
from utils.bilibili_api.dynamic_models import DynamicItem

if TYPE_CHECKING:
    from .dynamic_monitor import DynamicMonitor


def _materialize(segments, kind, status, note):
    parts, missing = media.materialize_push_segments(segments)
    message = Message(MessageSegment(p["type"], p["data"]) for p in parts)
    converted = outbound.convert_onebot_message(message)
    if not any(t != MISSING_PENDING_MEDIA for t, _ in converted):
        raise ValueError("没有可发送的动态正文或媒体，请核实原始快照")
    if missing:
        status, note = (
            MEDIA_STATUS_DEGRADED,
            f"有 {len(missing)} 项媒体不可用，保留原有分段位置",
        )
    elif status == MEDIA_STATUS_MISSING:
        status, note = MEDIA_STATUS_AVAILABLE, None
    # The wire cursor is relative to the original body, not to a temporary
    # materialization with missing images or to this batch's @all preference.
    body = json.dumps(
        segments, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return PreparedPushMessage(
        message,
        media_status=status,
        media_note=note,
        total_parts_by_channel={CHANNEL_ONEBOT: 1, CHANNEL_OFFICIAL_QQ: len(converted)},
        fingerprint=hashlib.sha256(body.encode()).hexdigest(),
        frozen_segments=kind != "unverified_segments",
    )


class DynamicPushHandler:
    def __init__(self, monitor: DynamicMonitor):
        self.monitor = monitor

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        config = self.monitor.config
        return (
            set(
                normalize_target_ids(config.dynamic_monitor_mapping.get(source_key, []))
            ),
            set(
                normalize_target_ids(
                    config.dynamic_monitor_user_mapping.get(source_key, [])
                )
            ),
        )

    async def validate_before_release(
        self, item: PushQueueItem
    ) -> ReleaseValidationResult:
        if item.event_type == EVENT_TYPE_PINNED:
            return await self.monitor._timeline.pins.validate(item)
        if item.event_type not in (EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO):
            return ReleaseValidationResult("unverifiable", "当前来源无法核实该提醒")
        timeline = self.monitor._timeline
        if timeline is not None:
            uid = item.source_key
            await timeline.retry_publications(
                uid, self.monitor._check_generation.get(uid, 0), item.event_id
            )
        return ReleaseValidationResult("valid")

    async def prepare_message(
        self, item: PushQueueItem, *, at_all: bool
    ) -> PreparedPushMessage:
        payload = json.loads(item.payload_json)
        if segments := payload.get("segments"):
            return await asyncio.to_thread(
                _materialize,
                segments,
                payload.get("snapshot_kind"),
                item.media_status,
                item.media_note,
            )
        if not payload.get("dynamic") or payload.get("missing_legacy_body"):
            raise ValueError("动态消息快照不完整，无法安全补发")

        monitor = self.monitor
        dynamic = DynamicItem.from_snapshot_dict(payload["dynamic"])
        if not dynamic.name or dynamic.name.startswith("UP主_"):
            try:
                dynamic.name = await monitor._resolve_author_name(dynamic)
            except Exception:
                logger.debug("动态 {} 无法补全作者名，沿用原快照", item.event_id)
        screenshot = None
        if monitor.config.enable_screenshot and can_prepare_push():
            screenshot = await monitor._fetch_dynamic_screenshot(dynamic)
        if not can_prepare_push():
            raise DispatchAbortedError("当前计划已停止准备")
        message = monitor.sender.build_dynamic_message(
            dynamic,
            screenshot,
            is_pinned=bool(payload.get("is_pinned")),
            include_dynamic_media=screenshot is None,
        )
        if not outbound.convert_onebot_message(message):
            raise ValueError("动态模板未生成可发送的正文或媒体")
        raw = [{"type": seg.type, "data": dict(seg.data)} for seg in message]
        segments, refs, missing = await asyncio.to_thread(
            media.promote_pending_segments, raw
        )
        status, note = await asyncio.to_thread(media.inspect_media_refs, refs)
        if missing:
            status, note = MEDIA_STATUS_DEGRADED, "部分动态素材缺失，仅发送剩余内容"
        elif monitor.config.enable_screenshot and screenshot is None:
            status, note = MEDIA_STATUS_DEGRADED, "生成动态图片失败，改用文字与可用原图"

        unverified = any(
            t.part_progress and not t.plan_fingerprint for t in item.targets
        )
        kind = "unverified_segments" if unverified else "rendered_message"
        store = monitor.dispatcher.store
        if not await store.update_item_payload_segments(
            item.id, segments, batch_id=item.current_batch_id, snapshot_kind=kind
        ):
            # Another channel may have won the first-render race.
            saved = await store.get_item(item.id)
            if not saved:
                raise RuntimeError("动态消息已不可用")
            payload = json.loads(saved.payload_json)
            segments = payload.get("segments")
            if not segments:
                raise RuntimeError("动态正文保存失败，请核实当前状态")
            kind, status, note = (
                payload.get("snapshot_kind"),
                saved.media_status,
                saved.media_note,
            )
        return await asyncio.to_thread(_materialize, segments, kind, status, note)

    async def send_to_target(
        self,
        item: PushQueueItem,
        prepared: PreparedPushMessage,
        target: PushQueueTarget,
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent,
        can_send,
    ) -> TargetSendResult:
        group = target.target_type == "group"
        if target.channel == CHANNEL_OFFICIAL_QQ:
            offset = effective_start - int(group and at_all and effective_start > 0)
            remaining = outbound.convert_onebot_message(prepared.payload)[offset:]
            if not any(kind != MISSING_PENDING_MEDIA for kind, _ in remaining):
                return TargetSendResult(
                    False, actually_attempted=False, error="待续发媒体已缺失"
                )
        options = dict(
            start=effective_start, on_part_sent=on_part_sent, can_send=can_send
        )
        if group:
            await outbound.send_group(
                target.target_id, prepared.payload, at_all=at_all, **options
            )
        else:
            await outbound.send_user(target.target_id, prepared.payload, **options)
        # Only the adapter's checkpoints count as delivery, including on retry.
        return TargetSendResult(True)
