"""Bridge to plugin monitor instances (only admin module may import plugins)."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from datetime import datetime
from itertools import batched
from typing import Any, Dict, List, Optional

from nonebot.log import logger
from sqlalchemy import select

from shared.config.service import get_config_service
from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDispatchJob,
    PushQueueItem,
    PushQueueTarget,
)
from shared.monitor.poll_schedule import (
    compute_dynamic_poll_schedule,
    compute_live_poll_schedule,
)
from shared.push import (
    ACTION_EXPIRE,
    ACTION_IGNORE,
    ACTIVE_QUEUE_STATUSES,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    EVENT_TYPE_VIDEO,
    OUTCOME_EXPIRED,
    PLATFORM_BILIBILI,
    PLATFORM_X,
    QUEUE_STATUS_PENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TRIGGER_MODE_MANUAL,
    get_channel_availability_service,
    get_push_dispatcher,
    get_push_queue_store,
    validate_dynamic_online_push_timeout,
    validate_push_target_interval,
)
from shared.push.media import inspect_snapshot_media
from shared.push.outbox import CLAIMED, READY
from shared.push.types import TARGET_STATUS_SKIPPED, ensure_utc


def get_dynamic_monitor_instance():
    from plugins.dynamic_monitor.dynamic_monitor import dynamic_monitor_instance

    return dynamic_monitor_instance


def get_live_monitor_instance():
    from plugins.live_monitor.live_monitor import live_monitor_instance

    return live_monitor_instance


def get_x_monitor_instance():
    from plugins.x_monitor.x_monitor import x_monitor_instance

    return x_monitor_instance


async def reload_dynamic_monitor() -> bool:
    from plugins.dynamic_monitor import dynamic_monitor as dynamic_monitor_mod

    snap = get_config_service().get_snapshot()
    has_targets = bool(snap.dynamic_monitor_mapping)
    instance_before = dynamic_monitor_mod.dynamic_monitor_instance

    if instance_before is None and not has_targets:
        return False

    try:
        await dynamic_monitor_mod.sync_from_config_reload(snap)
    except Exception:
        logger.opt(exception=True).error("动态监控热重载失败")
        return False

    instance_after = dynamic_monitor_mod.dynamic_monitor_instance
    if instance_before is None and instance_after is not None:
        logger.info("动态监控已从空配置状态启动")
    elif instance_before is not None and instance_after is None:
        logger.info("动态监控目标已清空，监控已停止")

    return True


async def reload_live_monitor() -> bool:
    from plugins.live_monitor import live_monitor as live_monitor_mod

    snap = get_config_service().get_snapshot()
    has_targets = bool(snap.live_monitor_mapping)
    instance_before = live_monitor_mod.live_monitor_instance

    if instance_before is None and not has_targets:
        return False

    try:
        await live_monitor_mod.sync_from_config_reload(snap)
    except Exception:
        logger.opt(exception=True).error("直播监控热重载失败")
        return False

    instance_after = live_monitor_mod.live_monitor_instance
    if instance_before is None and instance_after is not None:
        logger.info("直播监控已从空配置状态启动")
    elif instance_before is not None and instance_after is None:
        logger.info("直播监控目标已清空，监控已停止")

    return True


async def reload_x_monitor() -> bool:
    from plugins.x_monitor import x_monitor as x_monitor_mod

    snap = get_config_service().get_snapshot()
    has_targets = bool(snap.x_monitor_mapping)
    instance_before = x_monitor_mod.x_monitor_instance

    if instance_before is None and not has_targets:
        return False

    try:
        await x_monitor_mod.sync_from_config_reload(snap)
    except Exception:
        logger.opt(exception=True).error("X 监控热重载失败")
        return False

    instance_after = x_monitor_mod.x_monitor_instance
    if instance_before is None and instance_after is not None:
        logger.info("X 监控已从空配置状态启动")
    elif instance_before is not None and instance_after is None:
        logger.info("X 监控目标已清空，监控已停止")

    return True


async def reload_all_monitors() -> None:
    await reload_dynamic_monitor()
    await reload_live_monitor()
    await reload_x_monitor()


async def trigger_dynamic_check(uid: Optional[str] = None) -> Dict[str, Any]:
    instance = get_dynamic_monitor_instance()
    if not instance or not instance.is_running:
        return {"success": False, "message": "Dynamic monitor is not running"}

    snap = get_config_service().get_snapshot()
    uids = [uid] if uid else list(snap.dynamic_monitor_mapping.keys())
    if not uids:
        return {"success": False, "message": "No dynamic targets configured"}

    outcome = await instance.run_manual_check(uids)
    checked = outcome["checked"]
    failed = outcome["failed"]

    if not checked and failed:
        return {
            "success": False,
            "message": f"All {len(failed)} check(s) failed",
            "result": {"checked_uids": checked, "failed_uids": failed},
        }

    message = f"Checked {len(checked)} target(s)"
    if failed:
        message += f", {len(failed)} failed"

    return {
        "success": True,
        "message": message,
        "result": {"checked_uids": checked, "failed_uids": failed},
    }


async def trigger_live_check(room_id: Optional[str] = None) -> Dict[str, Any]:
    instance = get_live_monitor_instance()
    if not instance or not instance.is_running:
        return {"success": False, "message": "Live monitor is not running"}

    snap = get_config_service().get_snapshot()
    room_ids = [room_id] if room_id else list(snap.live_monitor_mapping.keys())
    if not room_ids:
        return {"success": False, "message": "No live targets configured"}

    if room_id:
        results = []
        try:
            detail = await instance.check_room_now(room_id)
            if detail:
                results.append(detail)
        except Exception:
            logger.opt(exception=True).error("直播间 {} 手动检查失败", room_id)
            return {"success": False, "message": f"Check failed for room {room_id}"}
        return {
            "success": True,
            "message": f"Checked {len(results)} room(s)",
            "result": {"rooms": results},
        }

    outcome = await instance.run_manual_check(room_ids)
    checked = outcome["checked"]
    failed = outcome["failed"]
    results = [{"room_id": rid, "checked": True} for rid in checked]

    if not checked and failed:
        return {
            "success": False,
            "message": f"All {len(failed)} check(s) failed",
            "result": {"rooms": results, "failed_room_ids": failed},
        }

    message = f"Checked {len(checked)} room(s)"
    if failed:
        message += f", {len(failed)} failed"

    return {
        "success": True,
        "message": message,
        "result": {"rooms": results, "failed_room_ids": failed},
    }


async def trigger_x_check(username: Optional[str] = None) -> Dict[str, Any]:
    instance = get_x_monitor_instance()
    if not instance or not instance.is_running:
        return {"success": False, "message": "X monitor is not running"}

    snap = get_config_service().get_snapshot()
    if username:
        key = username.strip().lstrip("@").strip().lower()
        if key not in snap.x_monitor_mapping:
            return {
                "success": False,
                "message": f"X target not found: {username}",
            }
        usernames = [key]
    else:
        usernames = list(snap.x_monitor_mapping.keys())
    if not usernames:
        return {"success": False, "message": "No X targets configured"}

    outcome = await instance.run_manual_check(usernames)
    checked = outcome["checked"]
    failed = outcome["failed"]

    if not checked and failed:
        return {
            "success": False,
            "message": f"All {len(failed)} check(s) failed",
            "result": {"checked_usernames": checked, "failed_usernames": failed},
        }

    message = f"Checked {len(checked)} target(s)"
    if failed:
        message += f", {len(failed)} failed"

    return {
        "success": True,
        "message": message,
        "result": {"checked_usernames": checked, "failed_usernames": failed},
    }


def get_monitor_status() -> Dict[str, Any]:
    from shared.runtime import get_uptime_seconds

    dynamic = get_dynamic_monitor_instance()
    live = get_live_monitor_instance()
    x_monitor = get_x_monitor_instance()
    snap = get_config_service().get_snapshot()
    dynamic_running = bool(dynamic and dynamic.is_running)
    live_running = bool(live and live.is_running)
    x_running = bool(x_monitor and x_monitor.is_running)
    return {
        "running": True,
        "uptime_seconds": get_uptime_seconds(),
        "dynamic_running": dynamic_running,
        "live_running": live_running,
        "x_running": x_running,
        "dynamic_target_count": len(snap.dynamic_monitor_mapping),
        "live_target_count": len(snap.live_monitor_mapping),
        "x_target_count": len(snap.x_monitor_mapping),
        "dynamic_checks_total": dynamic.checks_total if dynamic else 0,
        "live_checks_total": live.checks_total if live else 0,
        "x_checks_total": x_monitor.checks_total if x_monitor else 0,
        "dynamic_new_dynamics_total": dynamic.new_dynamics_total if dynamic else 0,
        "x_new_tweets_total": x_monitor.new_tweets_total if x_monitor else 0,
    }


def build_dynamic_monitor_status() -> Dict[str, Any]:
    status = get_monitor_status()
    instance = get_dynamic_monitor_instance()
    snap = get_config_service().get_snapshot()
    target_count = len(snap.dynamic_monitor_mapping)
    poll_schedule = compute_dynamic_poll_schedule(
        target_count,
        snap.dynamic_monitor_interval,
        use_stagger=snap.dynamic_monitor_use_stagger,
    )
    return {
        "enabled": status["dynamic_running"],
        "interval_seconds": snap.dynamic_monitor_interval,
        "target_count": target_count,
        "poll_schedule": poll_schedule,
        "last_check_at": instance.last_check_at if instance else None,
        "last_fetch_at": None,
        "last_error": None,
        "checks_total": instance.checks_total if instance else 0,
        "new_dynamics_total": instance.new_dynamics_total if instance else 0,
        "targets": get_dynamic_monitor_details(),
    }


def build_live_monitor_status() -> Dict[str, Any]:
    status = get_monitor_status()
    instance = get_live_monitor_instance()
    snap = get_config_service().get_snapshot()
    targets = get_live_monitor_details()
    live_rooms = sum(1 for t in targets if t.get("is_living"))
    target_count = len(snap.live_monitor_mapping)
    poll_schedule = compute_live_poll_schedule(
        target_count,
        snap.live_monitor_interval,
        use_websocket=snap.live_monitor_use_websocket,
    )
    return {
        "enabled": status["live_running"],
        "interval_seconds": snap.live_monitor_interval,
        "use_websocket": snap.live_monitor_use_websocket,
        "target_count": target_count,
        "poll_schedule": poll_schedule,
        "last_check_at": instance.last_check_at if instance else None,
        "last_error": None,
        "live_rooms": live_rooms,
        "checks_total": instance.checks_total if instance else 0,
        "targets": targets,
    }


def get_system_monitor_status() -> Dict[str, Any]:
    from shared.monitor.system_metrics import build_system_metrics_payload

    return build_system_metrics_payload()


def get_dynamic_monitor_details() -> List[Dict[str, Any]]:
    instance = get_dynamic_monitor_instance()
    snap = get_config_service().get_snapshot()
    details = []
    for uid in snap.dynamic_monitor_mapping:
        details.append(
            {
                "uid": uid,
                "last_dynamic_id": instance.last_dynamic_ids.get(uid, 0)
                if instance
                else 0,
                "initialized": instance.initialized_uids.get(uid, False)
                if instance
                else False,
                "pinned_dynamic_id": instance.pinned_dynamic_ids.get(uid)
                if instance
                else None,
                "group_count": len(snap.dynamic_monitor_mapping.get(uid, [])),
                "user_count": len(snap.dynamic_monitor_user_mapping.get(uid, [])),
            }
        )
    return details


def get_live_monitor_details() -> List[Dict[str, Any]]:
    instance = get_live_monitor_instance()
    snap = get_config_service().get_snapshot()
    details = []
    for room_id in snap.live_monitor_mapping:
        state = instance.room_states.get(room_id) if instance else None
        is_living = None
        if state and state.room_info:
            is_living = state.room_info.is_living()
        details.append(
            {
                "room_id": room_id,
                "previous_status": state.previous_status.name
                if state and state.previous_status
                else None,
                "streamer_name": state.user_info.name
                if state and state.user_info
                else None,
                "is_living": is_living,
                "group_count": len(snap.live_monitor_mapping.get(room_id, [])),
                "user_count": len(snap.live_monitor_user_mapping.get(room_id, [])),
            }
        )
    return details


def build_x_monitor_status() -> Dict[str, Any]:
    status = get_monitor_status()
    instance = get_x_monitor_instance()
    snap = get_config_service().get_snapshot()
    target_count = len(snap.x_monitor_mapping)
    poll_schedule = compute_dynamic_poll_schedule(
        target_count,
        snap.x_monitor_interval,
        use_stagger=snap.x_monitor_use_stagger,
    )
    return {
        "enabled": status["x_running"],
        "interval_seconds": snap.x_monitor_interval,
        "target_count": target_count,
        "poll_schedule": poll_schedule,
        "last_check_at": instance.last_check_at if instance else None,
        "last_error": None,
        "checks_total": instance.checks_total if instance else 0,
        "new_tweets_total": instance.new_tweets_total if instance else 0,
        "targets": get_x_monitor_details(),
    }


def get_x_monitor_details() -> List[Dict[str, Any]]:
    instance = get_x_monitor_instance()
    snap = get_config_service().get_snapshot()
    details = []
    for username in snap.x_monitor_mapping:
        details.append(
            {
                "username": username,
                "last_tweet_id": instance.last_tweet_ids.get(username, "0")
                if instance
                else "0",
                "initialized": instance.initialized_usernames.get(username, False)
                if instance
                else False,
                "group_count": len(snap.x_monitor_mapping.get(username, [])),
                "user_count": len(snap.x_monitor_user_mapping.get(username, [])),
            }
        )
    return details


async def _execution_phases(ids: set[int], *, session=None) -> dict[int, str]:
    """Expose only the dispatch phase, never a ticket or worker credential."""
    phases = {}
    if not ids:
        return phases
    dispatcher = get_push_dispatcher()
    async with dispatcher.session() if session is None else nullcontext(session) as db:
        for chunk in batched(ids, 400):
            now = utcnow()
            rows = await db.execute(
                select(
                    PushBatch.id,
                    PushBatch.abort_requested,
                    PushDispatchJob.phase,
                    PushDispatchJob.expires_at,
                    dispatcher.awaiting_predecessor(now),
                )
                .outerjoin(PushDispatchJob, PushDispatchJob.batch_id == PushBatch.id)
                .where(PushBatch.id.in_(chunk), PushBatch.status == "running")
            )
            for bid, aborting, phase, deadline, waiting in rows:
                if aborting:
                    phases[bid] = "stopping"
                elif waiting:
                    phases[bid] = "queued"
                elif (
                    phase not in (READY, CLAIMED)
                    or not deadline
                    or ensure_utc(deadline) <= now
                ):
                    phases[bid] = "recovering"
                else:
                    phases[bid] = "queued" if phase == READY else "running"
    return phases


def _inspect_queue_media(snapshots):
    verified = {}
    return [inspect_snapshot_media(*snapshot, verified) for snapshot in snapshots]


async def _serialize_queue_items(items, *, phases=None):
    if not items:
        return []
    media = await asyncio.to_thread(
        _inspect_queue_media,
        [(item.payload_json, item.media_status, item.media_note) for item in items],
    )
    if phases is None:
        phases = await _execution_phases(
            {
                t.owner_batch_id
                for item in items
                for t in item.targets
                if t.owner_batch_id is not None
            }
        )
    dispatcher = get_push_dispatcher()
    channels = get_channel_availability_service().snapshot_all()
    return [
        _serialize_queue_item(item, phases, dispatcher, channels, current_media)
        for item, current_media in zip(items, media, strict=True)
    ]


def _serialize_queue_target(target, phases, channels) -> Dict[str, Any]:
    status = target.status
    if target.owner_batch_id is not None and status in SENDABLE_TARGET_STATUSES:
        phase = phases.get(target.owner_batch_id, "recovering")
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


def _serialize_queue_item(item, phases, dispatcher, channels, media) -> Dict[str, Any]:
    targets = [_serialize_queue_target(t, phases, channels) for t in item.targets]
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
        "source_url": item.source_url,
        "media_status": media[0],
        "media_note": media[1],
        "at_all_configured": item.at_all_configured,
        "current_batch_id": item.current_batch_id,
        "version": item.version,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "target_counts": counts,
        "targets": targets,
    }


async def _serialize_batches(batches):
    phases = await _execution_phases({b.id for b in batches if b.status == "running"})
    return [_serialize_batch(b, phases) for b in batches]


def _serialize_batch(batch, phases) -> Dict[str, Any]:
    return {
        "id": batch.id,
        "execution_phase": phases.get(batch.id, "recovering")
        if batch.status == "running"
        else "finished",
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


async def _serialize_records(rows, *, session=None):
    """A successful batch can still leave other, previously offline targets pending."""
    ids = {
        rec.queue_item_id
        for rec, status in rows
        if status == QUEUE_STATUS_PENDING and rec.queue_item_id is not None
    }
    dispatcher = get_push_dispatcher()
    available = set()
    if ids:
        online = [
            key
            for key, state in dispatcher.channel_service.snapshot_all().items()
            if state.available
        ]
        async with (
            dispatcher.session() if session is None else nullcontext(session)
        ) as db:
            available.update(
                await db.scalars(
                    select(PushQueueTarget.item_id)
                    .distinct()
                    .where(
                        PushQueueTarget.item_id.in_(ids),
                        PushQueueTarget.channel.in_(online),
                        PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
                        PushQueueTarget.owner_batch_id.is_(None),
                        PushQueueTarget.in_flight_part.is_(None),
                    )
                )
            )
    result = []
    for rec, status in rows:
        pending = (
            rec.queue_item_id in ids
            and status == QUEUE_STATUS_PENDING
            and rec.action not in (ACTION_IGNORE, ACTION_EXPIRE)
            and rec.outcome != OUTCOME_EXPIRED
        )
        blocked = None
        if pending:
            if dispatcher.get_handler(rec.source_plugin) is None:
                blocked = "来源处理器未就绪"
            elif rec.queue_item_id not in available:
                blocked = "暂无在线且可放行的目标"
        result.append(_serialize_delivery_record(rec, status, pending, blocked))
    return result


def _serialize_delivery_record(
    record, queue_item_status: Optional[str], pending: bool, blocked: str | None
) -> Dict[str, Any]:
    try:
        raw_targets = json.loads(record.targets_json or "[]")
        if not isinstance(raw_targets, list):
            raw_targets = []
    except json.JSONDecodeError:
        raw_targets = []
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
        "targets": raw_targets,
        "reason": record.reason,
        "created_at": record.created_at,
        "queue_item_status": queue_item_status,
        "can_re_release": pending and not blocked,
        "re_release_blocked_reason": blocked,
    }


def _resolve_category_filters(
    category: Optional[str],
    platform: Optional[str],
    event_types: Optional[list[str]],
) -> tuple[Optional[str], Optional[list[str]], bool]:
    """Resolve category + explicit platform/event_type filters by intersection.

    Returns ``(resolved_platform, resolved_event_types, is_empty_conflict)``.
    """
    category_spec: dict[str, tuple[str, list[str]]] = {
        "bilibili_dynamic": (
            PLATFORM_BILIBILI,
            [EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO, EVENT_TYPE_PINNED],
        ),
        "bilibili_live": (
            PLATFORM_BILIBILI,
            [EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END],
        ),
        "x_tweet": (PLATFORM_X, [EVENT_TYPE_TWEET]),
    }
    if category in category_spec:
        cat_platform, cat_types = category_spec[category]
        if platform and platform != cat_platform:
            return cat_platform, [], True
        if event_types:
            intersected = [t for t in event_types if t in cat_types]
            if not intersected:
                return cat_platform, [], True
            return cat_platform, intersected, False
        return cat_platform, cat_types, False
    return platform, event_types, False


async def get_push_summary() -> Dict[str, Any]:
    summary = await get_push_queue_store().get_pending_summary()
    channels = get_channel_availability_service().snapshot_all()
    summary["channels"] = {
        ch: {
            "channel": state.channel,
            "available": state.available,
            "epoch": state.epoch,
            "unavailable_since": state.unavailable_since,
            "recovered_at": state.recovered_at,
            "last_seen_available_at": state.last_seen_available_at,
        }
        for ch, state in channels.items()
    }
    return summary


async def list_push_queue(
    *,
    status: str = QUEUE_STATUS_PENDING,
    category: Optional[str] = None,
    platform: Optional[str] = None,
    event_types: Optional[list[str]] = None,
    source_key: Optional[str] = None,
    search: Optional[str] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    resolved_platform, resolved_types, is_empty_conflict = _resolve_category_filters(
        category, platform, event_types
    )
    store = get_push_queue_store()
    if is_empty_conflict:
        pending_total = await store.count_pending()
        return {
            "items": [],
            "total": 0,
            "pending_total": pending_total,
            "page": page,
            "page_size": page_size,
        }
    status_filter: Optional[str] = None
    statuses_filter: Optional[list[str]] = None
    if status == "active":
        statuses_filter = list(ACTIVE_QUEUE_STATUSES)
    elif status and status != "all":
        status_filter = status

    items, total, pending_total = await store.list_items(
        include_pending_total=True,
        status=status_filter,
        statuses=statuses_filter,
        platform=resolved_platform,
        event_types=resolved_types,
        source_key=source_key,
        search=search,
        start_time=start_time,
        end_time=end_time,
        page=page,
        page_size=page_size,
    )
    return {
        "items": await _serialize_queue_items(items),
        "total": total,
        "pending_total": pending_total,
        "page": page,
        "page_size": page_size,
    }


async def get_push_queue_item(item_id: int) -> Optional[Dict[str, Any]]:
    dispatcher = get_push_dispatcher()
    async with dispatcher.session() as session:
        # A part receipt can change without bumping the queue item's version.
        # SQLite legacy transaction control does not start a transaction on SELECT.
        conn = await session.connection(bind_arguments={"mapper": PushQueueItem})
        if conn.dialect.name == "sqlite":
            raw = await conn.get_raw_connection()
            if not raw.driver_connection.in_transaction:
                await conn.exec_driver_sql("BEGIN")
        elif conn.dialect.name == "postgresql":
            await conn.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
            )

        item = await get_push_queue_store().get_item(item_id, session=session)
        if item is None:
            return None
        owners = {
            t.owner_batch_id for t in item.targets if t.owner_batch_id is not None
        }
        phases = await _execution_phases(owners, session=session)
        # A cursor can pass a missing placeholder without an actual QQ confirmation.
        # Keep the attempt history scoped to this snapshot, including repeated pin cycles.
        attempts = await session.execute(
            select(
                PushAttempt.batch_id,
                PushQueueTarget.channel,
                PushQueueTarget.target_type,
                PushQueueTarget.target_id,
                PushAttempt.part_key,
                PushAttempt.status,
                PushAttempt.updated_at,
            )
            .join(PushQueueTarget, PushQueueTarget.id == PushAttempt.target_pk)
            .where(PushQueueTarget.item_id == item_id)
            .order_by(PushAttempt.id.desc())
            .limit(50)
        )
        history = [dict(row) for row in attempts.mappings()]
        records_rows, _ = await dispatcher.list_records(
            source_key=item.source_key,
            platform=item.platform,
            event_types=[item.event_type],
            queue_item_id=item.id,
            event_id=item.event_id,
            session=session,
        )
        records = await _serialize_records(records_rows, session=session)
        session.expunge_all()
    # Do not hold the database snapshot open during filesystem access.
    if owners:
        (detail,) = await _serialize_queue_items([item], phases=phases)
    else:
        (detail,) = await _serialize_queue_items([item])
    detail["delivery_attempts"] = history
    detail["records"] = records
    return detail


async def release_push_items(
    expected_versions: dict[int, int],
    *,
    actor: str,
    expected_interval_seconds: int | None = None,
    at_all: bool = False,
    command_id: str | None = None,
    allow_uncertain: bool = False,
) -> Dict[str, Any]:
    dispatcher = get_push_dispatcher()
    result = await dispatcher.release_items(
        list(expected_versions),
        expected_versions=expected_versions,
        expected_interval_seconds=expected_interval_seconds,
        actor=actor,
        at_all=at_all,
        command_id=command_id,
        allow_uncertain=allow_uncertain,
        require_handler=True,
    )
    batch_dict = None
    if result.batch_id is not None:
        batch = await dispatcher.get_batch(result.batch_id)
        if batch is not None:
            (batch_dict,) = await _serialize_batches([batch])
    return {
        "batch": batch_dict,
        "accepted_ids": result.accepted_ids,
        "results": [
            {
                "item_id": r.item_id,
                "status": r.status,
                "message": r.message,
                "current_status": r.current_status,
            }
            for r in result.results
        ],
        "interval_seconds": result.interval_seconds,
        "at_all": result.at_all,
    }


async def ignore_push_items(
    expected_versions: dict[int, int],
    *,
    actor: str,
    reason: str = "",
) -> Dict[str, Any]:
    ignored_ids, results = await get_push_queue_store().ignore_items(
        list(expected_versions),
        expected_versions=expected_versions,
        actor=actor,
        reason=reason.strip(),
    )
    return {
        "ignored_ids": ignored_ids,
        "results": [
            {
                "item_id": r.item_id,
                "status": r.status,
                "message": r.message,
                "current_status": r.current_status,
            }
            for r in results
        ],
    }


async def list_push_batches(
    *, status: Optional[str] = None, limit: int = 20, before_id: int | None = None
) -> Dict[str, Any]:
    batches = await get_push_dispatcher().list_batches(
        status=status, limit=limit, before_id=before_id
    )
    return {
        "items": await _serialize_batches(batches),
        "next_before_id": batches[-1].id if len(batches) == limit else None,
    }


async def get_push_batch(batch_id: int) -> Optional[Dict[str, Any]]:
    batch = await get_push_dispatcher().get_batch(batch_id)
    if batch is None or batch.trigger_mode != TRIGGER_MODE_MANUAL:
        return None
    return (await _serialize_batches([batch]))[0]


async def abort_push_batch(batch_id: int, *, actor: str) -> Optional[Dict[str, Any]]:
    if await get_push_batch(batch_id) is None:
        return None
    batch = await get_push_dispatcher().abort_batch(batch_id, actor=actor)
    if batch is None:
        return None
    pending_count = await get_push_queue_store().count_pending()
    return {
        "batch": (await _serialize_batches([batch]))[0],
        "pending_count": pending_count,
    }


async def list_push_records(
    *,
    trigger_mode: Optional[str] = None,
    outcome: Optional[str] = None,
    category: Optional[str] = None,
    platform: Optional[str] = None,
    event_types: Optional[list[str]] = None,
    source_key: Optional[str] = None,
    search: Optional[str] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    resolved_platform, resolved_types, is_empty_conflict = _resolve_category_filters(
        category, platform, event_types
    )
    if is_empty_conflict:
        return {
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
        }
    rows, total = await get_push_dispatcher().list_records(
        trigger_mode=trigger_mode,
        outcome=outcome,
        platform=resolved_platform,
        event_types=resolved_types,
        source_key=source_key,
        search=search,
        start_time=start_time,
        end_time=end_time,
        page=page,
        page_size=page_size,
    )
    return {
        "items": await _serialize_records(rows),
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_push_settings() -> Dict[str, Any]:
    snap = get_config_service().get_snapshot()
    return {
        "push_target_interval_seconds": snap.push_target_interval_seconds,
        "push_auto_rate_limit_enabled": snap.push_auto_rate_limit_enabled,
        "dynamic_online_push_timeout_minutes": snap.dynamic_online_push_timeout_minutes,
    }


async def update_push_settings(
    *,
    push_target_interval_seconds: Optional[int] = None,
    push_auto_rate_limit_enabled: Optional[bool] = None,
    dynamic_online_push_timeout_minutes: Optional[int] = None,
) -> Dict[str, Any]:
    updates: dict[str, str] = {}
    if push_target_interval_seconds is not None:
        validated = validate_push_target_interval(push_target_interval_seconds)
        updates["push_target_interval_seconds"] = str(validated)
    if push_auto_rate_limit_enabled is not None:
        updates["push_auto_rate_limit_enabled"] = str(
            bool(push_auto_rate_limit_enabled)
        ).lower()
    if dynamic_online_push_timeout_minutes is not None:
        validated_timeout = validate_dynamic_online_push_timeout(
            dynamic_online_push_timeout_minutes
        )
        updates["dynamic_online_push_timeout_minutes"] = str(validated_timeout)

    svc = get_config_service()
    if updates:
        await svc.set_settings(updates)
        await svc.reload()
    return get_push_settings()
