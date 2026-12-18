"""Unified push queue adapter and manual release handler for Bilibili live monitor."""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.outbound import convert_onebot_message, send_group, send_user
from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.notify.at_all import LIVE_AT_ALL_FALLBACK
from shared.notify.delivery import DeliveryCancelledError
from shared.push.dispatcher import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
)
from shared.push.media import (
    PUSH_MEDIA_PREFIX,
    inspect_media_refs,
    materialize_push_segments,
    promote_pending_segments,
    store_bytes,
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
    PlannedTarget,
    PushEnqueueRequest,
    channel_for_target_id,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo, api_manager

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
    promoted, stored_refs, missing_refs = promote_pending_segments(raw_segments)
    final_segments: list[dict[str, Any]] = []
    all_refs = list(stored_refs)
    for seg in promoted:
        data = seg.get("data")
        if seg.get("type") == "image" and isinstance(data, dict):
            file_val = data.get("file")
            if isinstance(file_val, str) and file_val.startswith("base64://"):
                try:
                    raw_bytes = base64.b64decode(file_val[len("base64://") :])
                    ref = store_bytes(raw_bytes, ext=".png")
                    all_refs.append(ref)
                    final_segments.append(
                        {"type": "image", "data": {**data, "file": ref}}
                    )
                    continue
                except Exception:
                    logger.opt(exception=True).warning(
                        "持久化直播卡片图片失败，保留原始段"
                    )
            elif isinstance(file_val, str) and file_val.startswith(PUSH_MEDIA_PREFIX):
                all_refs.append(file_val)
        final_segments.append(seg)

    unique_refs = list(dict.fromkeys(all_refs))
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
        media_note = (
            "直播卡片将在人工放行时按最新房间信息生成" if card_enabled else None
        )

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

        if (
            item.event_type == EVENT_TYPE_LIVE_END
            and payload.get("start_delivery_recorded") is False
        ):
            return ReleaseValidationResult(
                status="expired",
                reason="旧记录缺少该场次开播送达证据，不再盲发下播提醒",
            )

        try:
            try:
                room_info, user_info = await api_manager.get_room_and_user_info(
                    int(item.source_key)
                )
            except RuntimeError:
                if (
                    api_manager._api is None
                    or api_manager._session is None
                    or api_manager._session.closed
                ):
                    await api_manager.init(self._active_config().bilibili_cookie)
                    room_info, user_info = await api_manager.get_room_and_user_info(
                        int(item.source_key)
                    )
                else:
                    raise
        except Exception as exc:
            logger.opt(exception=True).warning(
                "放行前复核房间 {} 直播状态异常", item.source_key
            )
            return ReleaseValidationResult(
                status="unverifiable",
                reason=f"无法核实房间 {item.source_key} 当前直播状态（{exc}），已保留待决",
            )

        if room_info is None:
            return ReleaseValidationResult(
                status="unverifiable",
                reason=f"获取房间 {item.source_key} 当前直播状态失败，暂不发送并保留待决",
            )

        if item.event_type == EVENT_TYPE_LIVE_START:
            if not room_info.is_living():
                return ReleaseValidationResult(
                    status="expired",
                    reason="该场直播已经下播，开播/正在直播提醒已失效",
                )
            expected_start = int(payload.get("start_time") or 0)
            current_start = int(getattr(room_info, "live_start_time", 0) or 0)
            if (
                expected_start > 0
                and current_start > 0
                and current_start != expected_start
            ):
                return ReleaseValidationResult(
                    status="expired",
                    reason="直播间已重新开播进入新场次，旧场次开播提醒已失效",
                )
            self._cache_validated_snapshot(item.id, room_info, user_info)
            return ReleaseValidationResult(status="valid")

        if item.event_type == EVENT_TYPE_LIVE_END:
            if room_info.is_living():
                return ReleaseValidationResult(
                    status="expired",
                    reason="直播间当前已重新开播，旧场次下播提醒已失效",
                )
            self._cache_validated_snapshot(item.id, room_info, user_info)
            return ReleaseValidationResult(status="valid")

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
        if isinstance(segments, list) and segments:
            materialized, missing_refs = materialize_push_segments(segments)
            message = Message(
                MessageSegment(seg["type"], seg.get("data") or {})
                for seg in materialized
                if isinstance(seg, dict) and seg.get("type")
            )
            if missing_refs:
                media_status = MEDIA_STATUS_DEGRADED
                media_note = (
                    f"历史直播快照有 {len(missing_refs)} 项图片缺失，已跳过缺失段"
                )
        else:
            room_info = validated_room or _deserialize_room_info(
                payload.get("room_info")
            )
            user_info = validated_user or _deserialize_user_info(
                payload.get("user_info")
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

        official_base_parts = len(convert_onebot_message(message))
        official_parts = official_base_parts + (
            1
            if at_all
            and item.event_type == EVENT_TYPE_LIVE_START
            and official_base_parts > 0
            else 0
        )
        return PreparedPushMessage(
            payload=message,
            media_status=media_status,
            media_note=media_note,
            total_parts_by_channel={
                CHANNEL_ONEBOT: 1,
                CHANNEL_OFFICIAL_QQ: max(1, official_parts),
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
        ch = target.channel or channel_for_target_id(target.target_id)
        if ch == CHANNEL_OFFICIAL_QQ:
            official_parts = len(convert_onebot_message(message))
            if use_at_all and official_parts > 0:
                official_parts += 1
            total_parts = max(1, official_parts)
        else:
            total_parts = prepared.total_parts_by_channel.get(ch, 1)
        last_part = effective_start

        async def _track_part(next_part: int) -> None:
            nonlocal last_part
            last_part = next_part
            await on_part_sent(next_part)

        try:
            if target.target_type == "group":
                await send_group(
                    target.target_id,
                    message,
                    at_all=use_at_all,
                    at_all_fallback=LIVE_AT_ALL_FALLBACK,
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

            # 通过叶级持久化锁原子更新场次送达台账并写库，避免与恢复事务竞争且严禁持有房间锁导致 AB-BA 死锁。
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
                    logger.debug(
                        "更新房间 {} 场次送达台账失败（忽略）", item.source_key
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
                    "人工放行直播提醒 {} 到 {}:{} 失败",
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
