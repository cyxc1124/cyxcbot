"""Validate the actual broadcast on every handoff and render once per reminder."""

from __future__ import annotations

import asyncio
import hashlib
import json

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from sqlalchemy import update

from shared.adapter import outbound
from shared.db.models import LiveMonitorState
from shared.notify.at_all import LIVE_AT_ALL_FALLBACK
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push import media
from shared.push.contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
)
from shared.push.execution import can_prepare_push
from shared.push.live_sources import confirmed_live_starts, live_session_id
from shared.push.permit import invalidate
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    MEDIA_STATUS_DEGRADED,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo, api_manager

from .sessions import valid_observation


def _materialize(segments, kind, status, note):
    parts, missing = media.materialize_push_segments(segments)
    message = Message(MessageSegment(seg["type"], seg["data"]) for seg in parts)
    wire = outbound.convert_onebot_message(message)
    if not any(t != MISSING_PENDING_MEDIA for t, _ in wire):
        raise ValueError("直播快照缺少可发送的正文或媒体")
    if missing:
        status, note = MEDIA_STATUS_DEGRADED, "部分直播素材缺失，仅发送可用分段"
    return PreparedPushMessage(
        message,
        media_status=status,
        media_note=note,
        total_parts_by_channel={CHANNEL_ONEBOT: 1, CHANNEL_OFFICIAL_QQ: len(wire)},
        fingerprint=hashlib.sha256(
            json.dumps(
                segments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest(),
        frozen_segments=kind != "unverified_segments",
    )


class LivePushHandler:
    def __init__(self, monitor):
        self.m = monitor

    async def get_active_targets(self, source_key):
        cfg = self.m.config
        return set(cfg.live_monitor_mapping.get(source_key, [])), set(
            cfg.live_monitor_user_mapping.get(source_key, [])
        )

    async def validate_before_release(self, item):
        key = item.source_key
        sessions = self.m._sessions
        state = self.m.room_states.get(key)
        cfg = self.m.config
        unknown = ReleaseValidationResult(
            "unverifiable", "无法核实当前直播场次，等待复核"
        )
        expired = ReleaseValidationResult("expired", "直播状态或场次已经变化")
        if not state or not sessions.current(key, state):
            return unknown
        room = await api_manager.get_room_info(int(key))
        if not valid_observation(key, room) or cfg is not self.m.config:
            return unknown
        snapshot = json.loads(item.payload_json or "{}")
        original_room = (snapshot.get("room_info") or {}).get("room_id")
        if original_room and original_room != room.room_id:
            return expired
        async with sessions.locks[str(room.room_id)]:
            if not sessions.current(key, state) or cfg is not self.m.config:
                return unknown
            if room.live_start_time > state.start_time and await sessions.supersede(
                item, state, room
            ):
                return expired
            async with self.m.dispatcher.session() as db:
                row = await db.get(LiveMonitorState, key)
                if not row or not row.start_time:
                    return unknown
                data = json.loads(row.pending_notifications or "{}")
                if live_session_id(row, data) != item.event_id:
                    return expired
                saved = data.get("last_live_room_info") or {}
                saved_room = saved.get("room_id")
                if saved_room and saved_room != room.room_id:
                    return expired
                if room.live_start_time and room.live_start_time < row.start_time:
                    return unknown
                if room.live_start_time > row.start_time:
                    return expired
                if room.is_living() and not room.live_start_time:
                    return unknown
                if item.event_type == EVENT_TYPE_LIVE_START:
                    if row.previous_status != "LIVE" or not room.is_living():
                        return expired
                elif item.event_type == EVENT_TYPE_LIVE_END:
                    if room.is_living() or row.previous_status == "LIVE":
                        return expired
                else:
                    return unknown
                if (
                    room.short_room_id
                    and room.live_start_time == row.start_time
                    and (
                        not saved_room
                        or saved.get("short_room_id") != room.short_room_id
                        or saved.get("live_start_time") != row.start_time
                    )
                ):
                    # 保存已确认的同场号码，供发送许可在独立事务中复核。保留原审批和正文。
                    data["last_live_room_info"] = (
                        dict(
                            saved,
                            short_room_id=room.short_room_id,
                            live_start_time=row.start_time,
                        )
                        if saved_room
                        else room.to_dict()
                    )
                    invalidate(db, live_room=key)
                    changed = await db.execute(
                        update(LiveMonitorState)
                        .where(
                            LiveMonitorState.room_id == key,
                            LiveMonitorState.start_time == row.start_time,
                            LiveMonitorState.pending_notifications
                            == row.pending_notifications,
                        )
                        .values(
                            pending_notifications=json.dumps(data, ensure_ascii=False)
                        )
                    )
                    if changed.rowcount != 1:
                        return unknown
                    await db.commit()
        return ReleaseValidationResult("valid")

    async def prepare_message(self, item, *, at_all):
        payload = json.loads(item.payload_json)
        if segments := payload.get("segments"):
            return await asyncio.to_thread(
                _materialize,
                segments,
                payload.get("snapshot_kind"),
                item.media_status,
                item.media_note,
            )
        if not payload.get("room_info") or payload.get("missing_legacy_body"):
            raise ValueError("直播快照不完整")
        room = RoomInfo(**payload["room_info"])
        room.live_status = LiveStatus(room.live_status)
        user = UserInfo(**payload["user_info"]) if payload.get("user_info") else None
        sender = self.m._sender
        direction = "start" if item.event_type == EVENT_TYPE_LIVE_START else "end"
        duration = payload.get("duration_seconds") or 0
        card = await sender._generate_card_if_needed(
            direction, item.source_name, user, room, duration, None
        )
        if not can_prepare_push():
            raise RuntimeError("本次直播消息准备已中止")
        msg = (
            sender.build_start_message(item.source_name, room, card)
            if direction == "start"
            else sender.build_end_message(item.source_name, card, duration)
        )
        raw = [{"type": s.type, "data": dict(s.data)} for s in msg]
        segments, refs, missing = await asyncio.to_thread(
            media.promote_pending_segments, raw
        )
        status, note = await asyncio.to_thread(media.inspect_media_refs, refs)
        if missing or (not card and sender.template_uses_card(direction)):
            status, note = MEDIA_STATUS_DEGRADED, "直播卡片不可用，改发文字及可用封面"
        store = self.m.dispatcher.store
        kind = "rendered_message"
        if not await store.update_item_payload_segments(
            item.id, segments, snapshot_kind=kind, batch_id=item.current_batch_id
        ):
            current = await store.get_item(item.id)
            if not current or not (
                segments := json.loads(current.payload_json).get("segments")
            ):
                raise RuntimeError("直播快照未能保存")
            status, note = current.media_status, current.media_note
        return await asyncio.to_thread(_materialize, segments, kind, status, note)

    async def send_to_target(
        self, item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        if item.event_type == EVENT_TYPE_LIVE_END:
            # Imported snapshots may predate the admission check. Recheck the
            # projected recipient, without disqualifying other group members.
            async with self.m.dispatcher.session() as db:
                row = await db.get(LiveMonitorState, item.source_key)
                data = json.loads(row.pending_notifications or "{}") if row else {}
                if not row or live_session_id(row, data) != item.event_id:
                    return TargetSendResult(
                        False, error="直播场次已失效", actually_attempted=False
                    )
                name = f"{target.target_type}:{target.target_id}"
                confirmed = await confirmed_live_starts(
                    db, item.source_key, item.event_id, data, member=name
                )
                if confirmed.get(name) != target.subscription_id:
                    return TargetSendResult(
                        False, error="缺少同场开播送达回执", actually_attempted=False
                    )
        opts = dict(start=effective_start, on_part_sent=on_part_sent, can_send=can_send)
        if target.target_type == "group":
            await outbound.send_group(
                target.target_id,
                prepared.payload,
                at_all=at_all,
                at_all_fallback=LIVE_AT_ALL_FALLBACK,
                **opts,
            )
        else:
            await outbound.send_user(target.target_id, prepared.payload, **opts)
        return TargetSendResult(True)
