"""Build API responses from complete, detached snapshots."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from pydantic import ValidationError

from admin.schemas.push import PushRecordTargetResponse
from shared.push import (
    ACTION_EXPIRE,
    ACTION_IGNORE,
    OUTCOME_EXPIRED,
    OUTCOME_SUCCESS,
    QUEUE_STATUS_PENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    get_push_dispatcher,
)
from shared.push.media import inspect_snapshot_media
from shared.push.types import MEDIA_STATUS_NONE, TARGET_STATUS_SKIPPED


def _inspect_queue_media(snapshots):
    verified = {}
    return [inspect_snapshot_media(*snapshot, verified) for snapshot in snapshots]


async def _serialize_queue_items(items):
    if not items:
        return []
    media = await asyncio.to_thread(
        _inspect_queue_media,
        [(item.payload_json, item.media_status, item.media_note) for item in items],
    )
    dispatcher = get_push_dispatcher()
    channels = dispatcher.channel_service.snapshot_all()
    return [
        _serialize_queue_item(item, dispatcher, channels, current_media)
        for item, current_media in zip(items, media, strict=True)
    ]


def _serialize_queue_target(target, channels) -> Dict[str, Any]:
    status = target.status
    if target.owner_batch_id is not None and status in SENDABLE_TARGET_STATUSES:
        phase = target.execution_phase or "recovering"
        status = "sending" if phase == "running" else phase
    state = channels.get(target.channel)
    return {
        "id": target.id,
        "channel": target.channel,
        "channel_available": bool(state and state.available),
        "target_type": target.target_type,
        "target_id": target.target_id,
        "status": status,
        "owner_batch_id": target.owner_batch_id,
        "part_progress": target.part_progress,
        "total_parts": target.total_parts,
        "last_error": target.last_error,
        "sent_at": target.sent_at,
    }


def _saved_tweet(item) -> str | None:
    if item.source_plugin != "x_monitor" or item.event_type != "tweet":
        return None
    try:
        data = json.loads(item.payload_json)
    except ValueError, TypeError, RecursionError:
        return None
    if isinstance(data, dict) and isinstance(data.get("text"), str):
        return data["text"]
    return None


def _serialize_queue_item(item, dispatcher, channels, media) -> Dict[str, Any]:
    targets = [_serialize_queue_target(t, channels) for t in item.targets]
    counts = dict.fromkeys(
        (
            TARGET_STATUS_PENDING,
            TARGET_STATUS_UNCERTAIN,
            "sending",
            TARGET_STATUS_SENT,
            TARGET_STATUS_FAILED,
            TARGET_STATUS_REJECTED,
            TARGET_STATUS_UNSUBSCRIBED,
            TARGET_STATUS_SKIPPED,
        ),
        0,
    )
    for target in targets:
        status = target["status"]
        if status in ("queued", "recovering", "stopping"):
            status = "sending"
        if status in counts:
            counts[status] += 1
    counts["total"] = len(targets)
    return {
        "handler_available": dispatcher.get_handler(item.source_plugin) is not None,
        "id": item.id,
        "platform": item.platform,
        "source_plugin": item.source_plugin,
        "event_type": item.event_type,
        "source_key": item.source_key,
        "source_name": item.source_name,
        "event_id": item.event_id,
        "event_time": item.event_time,
        "event_time_reliable": item.event_time_reliable,
        "observed_at": item.observed_at,
        "enqueue_reason": item.enqueue_reason,
        "status": item.status,
        "status_reason": item.status_reason,
        "last_outcome": item.last_outcome,
        "last_attempt_at": item.last_attempt_at,
        "summary": item.summary,
        "tweet_text": _saved_tweet(item),
        "source_url": item.source_url,
        "media_status": media.status,
        "media_note": media.note,
        "release_blocked_reason": media.release_blocked_reason,
        "at_all_configured": item.at_all_configured,
        "current_batch_id": item.current_batch_id,
        "version": item.version,
        "progress_version": sum(t.progress_version for t in item.targets),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "target_counts": counts,
        "targets": targets,
    }


def _serialize_batch(batch, phase) -> Dict[str, Any]:
    return {
        "id": batch.id,
        "execution_phase": phase if batch.status == "running" else "finished",
        "status": batch.status,
        "created_by": batch.created_by,
        "total_items": batch.total_items,
        "completed_items": batch.completed_items,
        "failed_items": batch.failed_items,
        "aborted_items": batch.aborted_items,
        "interval_seconds": batch.interval_seconds,
        "at_all": batch.at_all,
        "abort_requested": batch.abort_requested,
        "error": batch.error,
        "created_at": batch.created_at,
        "started_at": batch.started_at,
        "finished_at": batch.finished_at,
        "updated_at": batch.updated_at,
    }


async def _serialize_record_page(rows):
    snapshots = {
        rec.queue_item_id: (rec.pending_payload, MEDIA_STATUS_NONE, None)
        for rec, _ in rows
        if rec.pending_payload
    }
    blocked = {}
    if snapshots:
        media = await asyncio.to_thread(_inspect_queue_media, snapshots.values())
        for item_id, snapshot in zip(snapshots, media, strict=True):
            if snapshot.release_blocked_reason:
                blocked[item_id] = snapshot.release_blocked_reason
    return _serialize_records(rows, blocked)


def _serialize_records(rows, blocked_by_item):
    """A successful batch can still leave other, previously offline targets pending."""
    dispatcher = get_push_dispatcher()
    result = []
    for rec, status in rows:
        pending = (
            rec.queue_item_id is not None
            and status == QUEUE_STATUS_PENDING
            and rec.action not in (ACTION_IGNORE, ACTION_EXPIRE)
            and rec.outcome != OUTCOME_EXPIRED
        )
        blocked = None
        if pending:
            if rec.queue_item_id in blocked_by_item:
                blocked = blocked_by_item[rec.queue_item_id]
            elif dispatcher.get_handler(rec.source_plugin) is None:
                blocked = "来源处理器未就绪"
            elif not rec.has_available_target:
                blocked = "暂无在线且可放行的目标"
        result.append(_serialize_delivery_record(rec, status, pending, blocked))
    return result


def _record_targets(record) -> tuple[list[PushRecordTargetResponse], bool]:
    """Keep the stored counts separate from the readable target evidence."""
    try:
        raw_targets = json.loads(record.targets_json)
    except TypeError, ValueError, RecursionError:
        return [], True
    if not isinstance(raw_targets, list):
        return [], True
    targets = []
    incomplete = len(raw_targets) != record.target_total
    for raw in raw_targets:
        try:
            target = PushRecordTargetResponse.model_validate(raw, strict=True)
            if target.error:
                # JSON permits lone surrogate escapes that HTTP cannot encode.
                target.error.encode("utf-8")
        except ValidationError, UnicodeEncodeError:
            incomplete = True
            continue
        targets.append(target)
    sent = sum(target.status == TARGET_STATUS_SENT for target in targets)
    if sent != record.target_succeeded or (
        record.outcome == OUTCOME_SUCCESS and not sent
    ):
        incomplete = True
    return targets, incomplete


def _serialize_delivery_record(
    record, queue_item_status: Optional[str], pending: bool, blocked: str | None
) -> Dict[str, Any]:
    targets, incomplete = _record_targets(record)
    return {
        "id": record.id,
        "queue_item_id": record.queue_item_id,
        "batch_id": record.batch_id,
        "trigger_mode": record.trigger_mode,
        "action": record.action,
        "outcome": record.outcome,
        "platform": record.platform,
        "source_plugin": record.source_plugin,
        "event_type": record.event_type,
        "source_key": record.source_key,
        "source_name": record.source_name,
        "event_id": record.event_id,
        "event_time": record.event_time,
        "summary": record.summary,
        "source_url": record.source_url,
        "actor": record.actor,
        "target_total": record.target_total,
        "target_succeeded": record.target_succeeded,
        "target_failed": record.target_failed,
        "target_rejected": record.target_rejected,
        "target_skipped": record.target_skipped,
        "targets": targets,
        "targets_incomplete": incomplete,
        "reason": record.reason,
        "created_at": record.created_at,
        "queue_item_status": queue_item_status,
        "queue_item_version": record.queue_item_version,
        "can_re_release": pending and not blocked,
        "re_release_blocked_reason": blocked,
    }
