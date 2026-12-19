"""直播通知快照、统一发送前复核及单目标回执。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.outbound import convert_onebot_message
from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.notify.delivery import DeliveryCancelledError
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push.dispatcher import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
    get_push_dispatcher,
)
from shared.push.media import (
    inspect_media_refs,
    materialize_push_segments,
    promote_pending_segments,
)
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_NONE,
    PLATFORM_BILIBILI,
    PLUGIN_LIVE_MONITOR,
    SENDABLE_TARGET_STATUSES,
    PlannedTarget,
    PushEnqueueRequest,
    ensure_utc,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo, api_manager

from .models import assess_session

if TYPE_CHECKING:
    from shared.db.models import PushQueueItem, PushQueueTarget

    from .live_monitor import LiveMonitor


def build_live_summary(
    *,
    status: str,
    streamer_name: str,
    room_id: str,
    room_info: Optional[RoomInfo] = None,
    recovery_live: bool = False,
) -> str:
    """Build concise queue summary for a live start / live end reminder."""
    name = (streamer_name or "").strip() or f"房间{room_id}"
    title = (room_info.title or "").strip() if room_info else ""
    if status == "start":
        prefix = "【正在直播】" if recovery_live else "【开播】"
        return (
            f"{prefix}{name}：{title}"
            if title
            else f"{prefix}{name} 正在直播（房间 {room_id}）"
        )
    return f"【下播】{name} 已下播（房间 {room_id}）"


def _promote_message_segments(
    message: Message,
) -> tuple[list[dict[str, Any]], str, Optional[str]]:
    raw_segments = [
        {"type": seg.type, "data": dict(seg.data)} for seg in Message(message)
    ]
    final_segments, unique_refs, missing_refs = promote_pending_segments(raw_segments)
    if missing_refs:
        return (
            final_segments,
            MEDIA_STATUS_DEGRADED,
            f"历史直播快照中有 {len(missing_refs)} 项图片已缺失，放行时将跳过缺失段",
        )
    if unique_refs:
        status, note = inspect_media_refs(unique_refs)
        return final_segments, status, note
    return final_segments, MEDIA_STATUS_NONE, None


def build_live_enqueue_request(
    *,
    room_id: str,
    status: str,
    session_id: str,
    start_time: int,
    streamer_name: str,
    enqueue_reason: str,
    targets: list[PlannedTarget],
    event_time: Optional[datetime],
    event_time_reliable: bool,
    observed_at: Optional[datetime],
    at_all_configured: bool,
    room_info: Optional[RoomInfo] = None,
    user_info: Optional[UserInfo] = None,
    duration_seconds: int = 0,
    start_delivery_recorded: bool = True,
    recovery_live: bool = False,
    rendered_message: Optional[Message] = None,
    card_enabled: bool = False,
) -> PushEnqueueRequest:
    """Build a PushEnqueueRequest for a Bilibili live start or live end reminder."""
    event_type = EVENT_TYPE_LIVE_START if status == "start" else EVENT_TYPE_LIVE_END
    source_name = (streamer_name or "").strip() or f"房间{room_id}"
    source_url = f"https://live.bilibili.com/{room_id}"
    payload: dict[str, Any] = {
        "snapshot_kind": "live_session",
        "room_id": str(room_id),
        "live_status_kind": status,
        "session_id": session_id,
        "start_time": int(start_time or 0),
        "streamer_name": source_name,
        "duration_seconds": int(duration_seconds or 0),
        "start_delivery_recorded": bool(start_delivery_recorded),
        "recovery_live": bool(recovery_live),
        "room_info": (
            room_info.to_dict()
            if room_info is not None and hasattr(room_info, "to_dict")
            else None
        ),
        "user_info": (
            user_info.to_dict()
            if user_info is not None and hasattr(user_info, "to_dict")
            else None
        ),
        "at_all": bool(at_all_configured and status == "start"),
    }

    if rendered_message is not None:
        segments, media_status, media_note = _promote_message_segments(rendered_message)
        payload["segments"] = segments
    else:
        media_status = MEDIA_STATUS_DEFERRED if card_enabled else MEDIA_STATUS_NONE
        media_note = "直播卡片将在首次投递前生成" if card_enabled else None

    return PushEnqueueRequest(
        platform=PLATFORM_BILIBILI,
        source_plugin=PLUGIN_LIVE_MONITOR,
        event_type=event_type,
        source_key=str(room_id),
        source_name=source_name,
        event_id=session_id,
        event_time=event_time,
        event_time_reliable=bool(event_time_reliable and event_time is not None),
        observed_at=observed_at,
        enqueue_reason=enqueue_reason,
        summary=build_live_summary(
            status=status,
            streamer_name=source_name,
            room_id=room_id,
            room_info=room_info,
            recovery_live=recovery_live,
        ),
        source_url=source_url,
        media_status=media_status,
        media_note=media_note,
        payload=payload,
        at_all_configured=bool(at_all_configured and status == "start"),
        targets=targets,
    )


def _deserialize_room_info(raw: Any) -> Optional[RoomInfo]:
    if not isinstance(raw, dict):
        return None
    try:
        copy = dict(raw)
        if "live_status" in copy and not isinstance(copy["live_status"], LiveStatus):
            copy["live_status"] = LiveStatus(copy["live_status"])
        return RoomInfo(**copy)
    except Exception:
        return None


def _deserialize_user_info(raw: Any) -> Optional[UserInfo]:
    if not isinstance(raw, dict):
        return None
    try:
        return UserInfo(**raw)
    except Exception:
        return None


class LivePushHandler:
    """Implements PushPluginHandler for Bilibili live start/end queue items."""

    def __init__(self, monitor: Optional["LiveMonitor"] = None) -> None:
        self._monitor = monitor
        self._validated_snapshots: dict[
            int, tuple[Optional[RoomInfo], Optional[UserInfo]]
        ] = {}

    def _store(self):
        if self._monitor is not None:
            return self._monitor._get_dispatcher().store
        return get_push_dispatcher().store

    def _active_config(self):
        if self._monitor is not None:
            return self._monitor.config
        from .config import Config

        return Config.from_service()

    def _active_sender(self):
        if self._monitor is not None:
            return self._monitor._sender
        from .sender import LiveNotificationSender

        cfg = self._active_config()
        return LiveNotificationSender(
            include_room_info=cfg.include_room_info,
            templates=cfg.message_templates,
        )

    def _cache_validated_snapshot(
        self,
        item_id: int,
        room_info: Optional[RoomInfo],
        user_info: Optional[UserInfo],
    ) -> None:
        while len(self._validated_snapshots) >= 64:
            self._validated_snapshots.pop(next(iter(self._validated_snapshots)), None)
        self._validated_snapshots[item_id] = (room_info, user_info)

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        cfg = self._active_config()
        groups = set(cfg.live_monitor_mapping.get(source_key, []))
        users = set(cfg.live_monitor_user_mapping.get(source_key, []))
        return groups, users

    async def validate_before_release(
        self, item: "PushQueueItem"
    ) -> ReleaseValidationResult:
        """Re-check live room status and session identity before sending (#464)."""
        self._validated_snapshots.pop(item.id, None)
        payload: dict[str, Any] = {}
        if item.payload_json:
            try:
                loaded = json.loads(item.payload_json)
                if isinstance(loaded, dict):
                    payload = loaded
            except json.JSONDecodeError:
                payload = {}

        monitor = self._monitor
        state = monitor.room_states.get(item.source_key) if monitor else None
        epoch = state.observation_epoch if state else 0
        if item.event_type not in (EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END):
            return ReleaseValidationResult("expired", "未知的直播事件")
        if not state or not state.session_id:
            return ReleaseValidationResult("unverifiable", "尚未恢复房间场次，等待核实")
        if state.session_id != item.event_id:
            return ReleaseValidationResult("expired", "场次已变更，旧提醒已失效")
        start = item.event_type == EVENT_TYPE_LIVE_START
        if start and state.previous_status != LiveStatus.LIVE:
            return ReleaseValidationResult("expired", "本场已下播")
        if not start and (
            payload.get("start_delivery_recorded") is False
            or not state.start_delivery_recorded
            or not (state.start_delivered_groups or state.start_delivered_users)
        ):
            return ReleaseValidationResult("expired", "缺少该场次开播送达证据")
        config = self._active_config()
        try:
            room_info, user_info = await api_manager.get_room_and_user_info(
                int(item.source_key)
            )
        except Exception:
            logger.warning("复核房间 {} 直播状态异常", item.source_key)
            return ReleaseValidationResult(
                status="unverifiable",
                reason=f"无法核实房间 {item.source_key} 当前直播状态，已保留待决",
            )

        if (
            monitor.room_states.get(item.source_key) is not state
            or config is not self._active_config()
            or state.observation_epoch != epoch
        ):
            return ReleaseValidationResult("unverifiable", "复核期间房间观测已改变")
        observed_at = ensure_utc(item.observed_at)
        decision = assess_session(
            room_info,
            was_live=start,
            has_receipts=bool(
                state.start_delivered_groups or state.start_delivered_users
            ),
            known_start=max(state.known_start, int(payload.get("start_time") or 0)),
            observed_at=state.session_observed_at
            or (int(observed_at.timestamp()) if observed_at else 0),
        )
        if decision in ("stale", "unknown"):
            return ReleaseValidationResult(
                "unverifiable", "房间快照过期或无法核实，保留待决"
            )
        if decision == "new" or (start and decision == "ended"):
            return ReleaseValidationResult(
                "expired", "本场已下播或已进入新场次，旧提醒已失效"
            )
        self._cache_validated_snapshot(item.id, room_info, user_info)
        return ReleaseValidationResult(status="valid")

    async def prepare_message(
        self, item: "PushQueueItem", *, at_all: bool
    ) -> PreparedPushMessage:
        validated_room, validated_user = self._validated_snapshots.pop(
            item.id, (None, None)
        )
        payload: dict[str, Any] = {}
        if item.payload_json:
            try:
                loaded = json.loads(item.payload_json)
                if isinstance(loaded, dict):
                    payload = loaded
            except json.JSONDecodeError:
                payload = {}

        media_status: Optional[str] = None
        media_note: Optional[str] = None
        segments = payload.get("segments")
        frozen = bool(isinstance(segments, list) and segments)
        if not frozen:
            room_info = (
                _deserialize_room_info(payload.get("room_info")) or validated_room
            )
            user_info = (
                _deserialize_user_info(payload.get("user_info")) or validated_user
            )
            streamer_name = (user_info.name if user_info else None) or str(
                payload.get("streamer_name")
                or item.source_name
                or f"房间{item.source_key}"
            )
            status = "start" if item.event_type == EVENT_TYPE_LIVE_START else "end"
            duration = int(payload.get("duration_seconds") or 0)
            sender = self._active_sender()
            card = await sender._generate_card_if_needed(
                status,
                streamer_name,
                user_info,
                room_info,
                duration,
                None,
            )
            if status == "start":
                message = sender.build_start_message(
                    streamer_name=streamer_name,
                    room_info=room_info,
                    card_image=card,
                )
            else:
                message = sender.build_end_message(
                    streamer_name=streamer_name,
                    card_image=card,
                    duration_seconds=duration,
                )

            # 不把新渲染的结果冒充旧偏移对应的快照。其他无历史偏移的目标仍可独立发送。
            unknown_plan = any(
                t.status in SENDABLE_TARGET_STATUSES
                and t.part_progress
                and not t.plan_fingerprint
                for t in item.targets
            )
            segments, media_status, media_note = _promote_message_segments(message)
            store = self._store()
            if not unknown_plan and not await store.update_item_payload_segments(
                item.id, segments, batch_id=item.current_batch_id
            ):
                # 同一事件的另一批次可能已先冻结正文，必须复用胜出的快照。
                saved = await store.get_item(item.id)
                segments = (
                    json.loads(saved.payload_json or "{}").get("segments")
                    if saved
                    else None
                )
                if not segments:
                    raise RuntimeError("直播消息快照未保存")
        fingerprint = hashlib.sha256(
            json.dumps(
                segments, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        materialized, missing_refs = materialize_push_segments(segments)
        message = Message(
            MessageSegment(seg["type"], seg.get("data") or {}) for seg in materialized
        )
        official = convert_onebot_message(message)
        if not any(kind != MISSING_PENDING_MEDIA for kind, _ in official):
            raise ValueError("直播通知没有可发送的正文")
        if missing_refs:
            media_status = MEDIA_STATUS_DEGRADED
            media_note = f"历史直播快照有 {len(missing_refs)} 项图片缺失，已跳过缺失段"
        return PreparedPushMessage(
            payload=message,
            media_status=media_status,
            media_note=media_note,
            fingerprint=fingerprint,
            frozen_segments=frozen,
            total_parts_by_channel={
                CHANNEL_ONEBOT: 1,
                CHANNEL_OFFICIAL_QQ: len(official),
            },
            at_all_prefix_channels=(
                frozenset({CHANNEL_OFFICIAL_QQ})
                if item.event_type == EVENT_TYPE_LIVE_START
                else frozenset()
            ),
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
        use_at_all = bool(
            at_all
            and target.target_type == "group"
            and item.event_type == EVENT_TYPE_LIVE_START
        )
        if self._monitor is not None:
            state = self._monitor.room_states.get(item.source_key)
            if not state or state.session_id != item.event_id:
                return TargetSendResult(
                    False, actually_attempted=False, error="场次已变化"
                )
            if (
                item.event_type == EVENT_TYPE_LIVE_END
                and target.target_id
                not in getattr(state, f"start_delivered_{target.target_type}s")
            ):
                return TargetSendResult(
                    False,
                    terminal_rejected=True,
                    actually_attempted=False,
                    error="目标缺少本场开播送达证据",
                )
        total_parts = prepared.total_parts_by_channel[target.channel] + int(
            use_at_all and target.channel in prepared.at_all_prefix_channels
        )
        last_part = effective_start

        async def _track_part(next_part: int) -> None:
            nonlocal last_part
            last_part = next_part
            await on_part_sent(next_part)

        try:
            await self._active_sender().send_to_target(
                target.target_type,
                target.target_id,
                message,
                at_all=use_at_all,
                start=effective_start,
                on_part_sent=_track_part,
                can_send=can_send,
            )

            # 目标执行槽仍被占用，记录回执时不能等待房间锁。
            if self._monitor is not None:
                try:
                    await self._monitor.record_manual_delivery(
                        item.source_key,
                        event_type=item.event_type,
                        event_id=item.event_id,
                        target_type=target.target_type,
                        target_id=target.target_id,
                    )
                except Exception:
                    logger.warning(
                        "房间 {} 台账暂未更新，将从推送回执恢复", item.source_key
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
                    "投递直播提醒 {} 到 {}:{} 失败",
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
