"""Compatibility adapters for migrating pre-queue persisted pending states.

Converts legacy ``DynamicMonitorState.pending_deliveries``,
``LiveMonitorState.pending_notifications``, and ``XMonitorState.pending_*``
into ``PushEnqueueRequest`` objects while preserving:
- Confirmed recipients (never resent)
- Confirmed Official QQ / X batch segment offsets
- Original recipient roster boundaries
- Media assets promoted out of 12h ephemeral ``pending_media`` storage
- Conservative ``event_time_reliable=False`` when true publish time is absent
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from shared.adapter.ids import normalize_target_id, normalize_target_ids
from shared.db.defaults import utcnow
from shared.notify import x_delivery
from shared.notify.delivery import pending_event_time, pending_observed_at
from shared.push.media import (
    EMPTY_MEDIA_NOTE,
    inspect_media_refs,
    only_missing_media,
    prepare_media_items,
    promote_pending_segments,
)
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_MISSING,
    MEDIA_STATUS_NONE,
    PLATFORM_BILIBILI,
    PLATFORM_X,
    PLUGIN_DYNAMIC_MONITOR,
    PLUGIN_LIVE_MONITOR,
    PLUGIN_X_MONITOR,
    REASON_LEGACY_PENDING,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    PlannedTarget,
    PushEnqueueRequest,
    channel_for_target_id,
    from_unix_timestamp,
)

X_COMPLETED_TARGET = x_delivery.COMPLETED_TARGET
X_QUEUED_TARGET = x_delivery.QUEUED_TARGET
X_CONFIRMED_TARGET = x_delivery.CONFIRMED_TARGET
X_REJECTED_TARGET = x_delivery.REJECTED_TARGET
X_UNKNOWN_TARGET = x_delivery.UNKNOWN_TARGET
X_ROSTER_PREFIX = x_delivery.ROSTER_PREFIX


def _extract_text_preview(segments: list[dict[str, Any]], limit: int = 200) -> str:
    parts: list[str] = []
    for seg in segments:
        if seg.get("type") == "text":
            text = str((seg.get("data") or {}).get("text", "")).strip()
            if text:
                parts.append(text)
    merged = " ".join(parts).strip()
    if len(merged) > limit:
        return merged[: limit - 1] + "…"
    return merged


def build_request_from_legacy_pending_delivery(
    *,
    platform: str,
    source_plugin: str,
    event_type: str,
    source_key: str,
    event_id: str,
    pending_data: dict[str, Any],
    source_name: str = "",
    source_url: str = "",
    event_time: Optional[datetime] = None,
    event_time_reliable: bool = False,
    confirmed_groups: list[str] | None = None,
    confirmed_users: list[str] | None = None,
    extra_payload: dict[str, Any] | None = None,
    enqueue_reason: str = REASON_LEGACY_PENDING,
) -> PushEnqueueRequest:
    """Convert a legacy serialized ``PendingDelivery`` dict into a PushEnqueueRequest.

    A pre-marker created_at may be the time an older plugin loaded the row.
    Only a verified capture time can establish observation. A verified publish
    time is a separate input and must never be inferred from the retry clock.
    """
    raw_segments = list(pending_data.get("message") or [])
    promoted_segments, stored_refs, missing_refs = promote_pending_segments(
        raw_segments
    )

    if missing_refs and only_missing_media(promoted_segments):
        media_status = MEDIA_STATUS_MISSING
        media_note = EMPTY_MEDIA_NOTE
    elif stored_refs and missing_refs:
        media_status = MEDIA_STATUS_DEGRADED
        media_note = (
            f"历史快照中有 {len(missing_refs)} 项媒体已缺失，放行时将跳过缺失媒体段"
        )
    elif missing_refs:
        media_status = MEDIA_STATUS_DEGRADED
        media_note = "历史快照中的本地媒体文件已缺失，放行时仅发送可用文本与剩余分段"
    elif stored_refs:
        media_status, media_note = inspect_media_refs(stored_refs)
    else:
        media_status = MEDIA_STATUS_NONE
        media_note = None

    at_all = bool(pending_data.get("at_all", False))

    def starts(key):
        progress = {}
        for raw, offset in (pending_data.get(key) or {}).items():
            target = normalize_target_id(raw)
            progress[target] = max(progress.get(target, 0), int(offset or 0))
        return progress

    group_starts = starts("group_starts")
    user_starts = starts("user_starts")

    targets: list[PlannedTarget] = []
    seen: set[tuple[str, str]] = set()

    for gid in normalize_target_ids(confirmed_groups or []):
        gid_str = str(gid)
        seen.add(("group", gid_str))
        targets.append(
            PlannedTarget(
                target_type="group",
                target_id=gid_str,
                channel=channel_for_target_id(gid_str),
                status=TARGET_STATUS_SENT,
                evidence_kind="whole",
            )
        )
    for uid in normalize_target_ids(confirmed_users or []):
        uid_str = str(uid)
        seen.add(("user", uid_str))
        targets.append(
            PlannedTarget(
                target_type="user",
                target_id=uid_str,
                channel=channel_for_target_id(uid_str),
                status=TARGET_STATUS_SENT,
                evidence_kind="whole",
            )
        )

    for gid in normalize_target_ids(pending_data.get("groups") or []):
        gid_str = str(gid)
        if ("group", gid_str) in seen:
            continue
        seen.add(("group", gid_str))
        ch = channel_for_target_id(gid_str)
        prog = group_starts.get(gid_str, 0)
        targets.append(
            PlannedTarget(
                target_type="group",
                target_id=gid_str,
                channel=ch,
                status=TARGET_STATUS_PENDING,
                part_progress=prog,
                had_at_all_prefix=bool(
                    at_all and prog > 0 and ch == CHANNEL_OFFICIAL_QQ
                ),
            )
        )

    for uid in normalize_target_ids(pending_data.get("users") or []):
        uid_str = str(uid)
        if ("user", uid_str) in seen:
            continue
        seen.add(("user", uid_str))
        targets.append(
            PlannedTarget(
                target_type="user",
                target_id=uid_str,
                channel=channel_for_target_id(uid_str),
                status=TARGET_STATUS_PENDING,
                part_progress=user_starts.get(uid_str, 0),
                had_at_all_prefix=False,
            )
        )

    snapshot_time = pending_observed_at(pending_data)
    observed_at = from_unix_timestamp(snapshot_time)
    payload: dict[str, Any] = {
        "snapshot_kind": "pending_delivery",
        "segments": promoted_segments,
        "at_all": at_all,
        "snapshot_created_at": snapshot_time,
        "media_refs": stored_refs,
    }
    if extra_payload:
        payload.update(extra_payload)

    summary = _extract_text_preview(promoted_segments)
    return PushEnqueueRequest(
        platform=platform,
        source_plugin=source_plugin,
        event_type=event_type,
        source_key=str(source_key),
        source_name=source_name,
        event_id=str(event_id),
        event_time=event_time,
        event_time_reliable=event_time_reliable is True and event_time is not None,
        observed_at=observed_at,
        enqueue_reason=enqueue_reason,
        imported_pending=True,
        summary=summary,
        source_url=source_url,
        media_status=media_status,
        media_note=media_note,
        payload=payload,
        at_all_configured=at_all,
        targets=targets,
    )


def build_request_from_legacy_dynamic_entry(
    uid: str,
    entry: dict[str, Any],
    *,
    source_name: str = "",
) -> PushEnqueueRequest:
    """Build a PushEnqueueRequest from one row in DynamicMonitorState.pending_deliveries."""
    dynamic_id = str(entry["dynamic_id"])
    is_pinned = bool(entry.get("is_pinned", False))
    event_type = EVENT_TYPE_PINNED if is_pinned else EVENT_TYPE_DYNAMIC
    # Optional explicit publish time if written by newer versions; legacy rows omit it.
    raw_event_ts = entry.get("event_time")
    event_time = from_unix_timestamp(raw_event_ts) if raw_event_ts else None
    event_time_reliable = pending_event_time(entry) is not None
    return build_request_from_legacy_pending_delivery(
        platform=PLATFORM_BILIBILI,
        source_plugin=PLUGIN_DYNAMIC_MONITOR,
        event_type=event_type,
        source_key=uid,
        source_name=source_name or f"UP主_{uid}",
        event_id=dynamic_id,
        pending_data=entry,
        source_url=str(
            entry.get("source_url") or f"https://t.bilibili.com/{dynamic_id}"
        ),
        event_time=event_time,
        event_time_reliable=event_time_reliable,
        extra_payload={
            "dynamic_id": dynamic_id,
            "uid": uid,
            "is_pinned": is_pinned,
        },
    )


def build_request_from_legacy_live_entry(
    room_id: str,
    status: str,
    pending_data: dict[str, Any],
    *,
    session_id: str,
    streamer_name: str = "",
    start_time: Optional[int] = None,
    room_info_dict: Optional[dict[str, Any]] = None,
    user_info_dict: Optional[dict[str, Any]] = None,
) -> PushEnqueueRequest:
    """Build a PushEnqueueRequest from legacy LiveMonitorState pending delivery."""
    event_type = EVENT_TYPE_LIVE_START if status == "start" else EVENT_TYPE_LIVE_END
    event_time = (
        from_unix_timestamp(start_time) if status == "start" and start_time else None
    )
    return build_request_from_legacy_pending_delivery(
        platform=PLATFORM_BILIBILI,
        source_plugin=PLUGIN_LIVE_MONITOR,
        event_type=event_type,
        source_key=room_id,
        source_name=streamer_name or f"房间{room_id}",
        event_id=session_id,
        pending_data=pending_data,
        source_url=f"https://live.bilibili.com/{room_id}",
        event_time=event_time,
        # LiveRoomState.start_time can be a local fallback. Only a matching
        # start from the saved room snapshot establishes the original time.
        event_time_reliable=(
            event_time is not None
            and (room_info_dict or {}).get("live_start_time") == start_time
            and type(start_time) in (float, int)
            and event_time <= utcnow()
        ),
        extra_payload={
            "room_id": room_id,
            "live_status_kind": status,
            "session_id": session_id,
            "start_time": start_time,
            "room_info": room_info_dict,
            "user_info": user_info_dict,
        },
    )


def legacy_x_layout_matches(item, target, prepared, *, at_all: bool) -> bool:
    """A v2 digest covers batch kinds and the group reminder policy, not the wire cursor."""
    if (
        item.source_plugin != PLUGIN_X_MONITOR
        or not target.part_progress
        or target.target_type != "group"
    ):
        return True
    payload = json.loads(item.payload_json or "{}")
    if "legacy_fingerprint" not in payload:
        return True
    old = str(payload["legacy_fingerprint"] or "").removeprefix(X_ROSTER_PREFIX).strip()
    if old != target.plan_fingerprint:
        # A later renderer already froze a new plan.
        return target.total_parts is not None
    if not old.startswith("v2:"):
        return False

    from nonebot.adapters.onebot.v11.message import Message

    from shared.adapter.outbound import convert_onebot_message
    from shared.notify.at_all import X_AT_ALL_FALLBACK

    if not isinstance(prepared.payload, Message):
        return False
    batches = x_delivery.reply_batches(prepared.payload)
    if not batches or old != x_delivery.plan_fingerprint(
        batches, at_all_enabled=item.at_all_configured
    ):
        return False
    if target.channel == CHANNEL_ONEBOT:
        # OneBot always sent a separate reminder batch. A current setting is
        # not evidence of the old setting, even if the renderer accepts both.
        return (
            target.had_at_all_prefix == item.at_all_configured
            and len(batches) == prepared.total_parts_by_channel.get(target.channel)
            and (
                not at_all
                or not target.had_at_all_prefix
                or target.channel in prepared.at_all_prefix_channels
            )
        )
    original = Message([segment for batch in batches for segment in batch])
    body = convert_onebot_message(original)
    if (
        not body
        or body != convert_onebot_message(prepared.payload)
        or len(body) != prepared.total_parts_by_channel.get(target.channel)
    ):
        return False
    # X flattened its reminder with the first text, but emitted a separate
    # message before media. Never use that independent reminder as body:0.
    if item.at_all_configured:
        wire = convert_onebot_message(Message(f"{X_AT_ALL_FALLBACK} ") + original)
        return len(wire) == len(body)
    return True


def build_request_from_legacy_x_pending(
    username: str,
    *,
    tweet_id: str,
    fingerprint: str,
    group_entries: list[tuple[str, int]],
    user_entries: list[tuple[str, int]],
    display_name: str = "",
    tweet_payload: dict[str, Any] | None = None,
    event_time: Optional[datetime] = None,
    event_time_reliable: bool = False,
    at_all_configured: bool = False,
    enqueue_reason: str = REASON_LEGACY_PENDING,
) -> PushEnqueueRequest:
    """Build a PushEnqueueRequest from legacy XMonitorState pending columns."""
    clean_fp = (fingerprint or "").removeprefix(X_ROSTER_PREFIX).strip()
    targets: list[PlannedTarget] = []

    for kind, entries in (("group", group_entries), ("user", user_entries)):
        for target_id, offset in x_delivery.pending_offsets(entries).items():
            if offset == X_QUEUED_TARGET:
                continue
            channel = channel_for_target_id(target_id)
            progress = max(0, offset)
            error = None
            if offset == X_CONFIRMED_TARGET:
                status = TARGET_STATUS_SENT
            elif offset == X_REJECTED_TARGET:
                status = TARGET_STATUS_REJECTED
                error = "旧 X 投递已明确拒绝"
            elif offset == X_COMPLETED_TARGET or offset <= X_UNKNOWN_TARGET:
                status = TARGET_STATUS_UNCERTAIN
                error = "旧 X 投递已停止重试，送达待核实"
                if offset <= X_UNKNOWN_TARGET:
                    progress = X_UNKNOWN_TARGET - offset
            else:
                status = TARGET_STATUS_PENDING
            targets.append(
                PlannedTarget(
                    target_type=kind,
                    target_id=target_id,
                    channel=channel,
                    status=status,
                    last_error=error,
                    evidence_kind="whole" if offset == X_CONFIRMED_TARGET else "cursor",
                    part_progress=progress,
                    plan_fingerprint=clean_fp,
                    had_at_all_prefix=bool(
                        kind == "group"
                        and at_all_configured
                        and progress
                        and channel == CHANNEL_ONEBOT
                    ),
                )
            )

    payload: dict[str, Any] = {
        "snapshot_kind": "x_legacy_pending" if not tweet_payload else "x_tweet",
        "tweet_id": str(tweet_id),
        "username": username,
        "legacy_fingerprint": fingerprint,
        "plan_fingerprint": clean_fp,
    }
    summary = f"@{username} 的历史推文 #{tweet_id}（待恢复内容）"
    media_status = MEDIA_STATUS_NONE
    media_note: Optional[str] = "旧版本未保存推文正文，放行前将尝试重新获取推文内容"
    if tweet_payload:
        payload = {**tweet_payload, **payload}
        text = str(tweet_payload.get("text") or "").strip()
        if text:
            summary = text[:199] + "…" if len(text) > 200 else text
        media_items = tweet_payload.get("media_items") or []
        media_note = None
        if media_items:
            payload["media_items"], media_status, media_note = prepare_media_items(
                media_items
            )

    return PushEnqueueRequest(
        platform=PLATFORM_X,
        source_plugin=PLUGIN_X_MONITOR,
        event_type=EVENT_TYPE_TWEET,
        source_key=username,
        source_name=display_name or username,
        event_id=str(tweet_id),
        event_time=event_time,
        event_time_reliable=event_time_reliable is True and event_time is not None,
        enqueue_reason=enqueue_reason,
        imported_pending=True,
        summary=summary,
        source_url=f"https://x.com/{username}/status/{tweet_id}",
        media_status=media_status,
        media_note=media_note,
        payload=payload,
        at_all_configured=at_all_configured,
        targets=targets,
    )
