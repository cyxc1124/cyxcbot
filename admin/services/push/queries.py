"""One statement per page, one bounded read transaction for a full detail."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import case, or_, select

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDispatchJob,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push import (
    ACTIVE_QUEUE_STATUSES,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    EVENT_TYPE_VIDEO,
    PLATFORM_BILIBILI,
    PLATFORM_X,
    QUEUE_STATUS_PENDING,
    SENDABLE_TARGET_STATUSES,
    TRIGGER_MODE_MANUAL,
    get_channel_availability_service,
    get_push_dispatcher,
    get_push_queue_store,
)
from shared.push.lifecycle import recovery_deadline
from shared.push.outbox import CLAIMED, READY

from .presenters import (
    _serialize_batch,
    _serialize_queue_items,
    _serialize_record_page,
    _serialize_records,
)


def _execution_phase():
    now = utcnow()
    job = PushDispatchJob
    deadline = recovery_deadline()
    return case(
        (PushBatch.abort_requested, "stopping"),
        (get_push_dispatcher().awaiting_predecessor(now), "queued"),
        (
            or_(
                job.phase.not_in((READY, CLAIMED)), deadline.is_(None), deadline <= now
            ),
            "recovering",
        ),
        (job.phase == READY, "queued"),
        else_="running",
    )


def _target_phase():
    return (
        select(_execution_phase())
        .select_from(PushBatch)
        .outerjoin(PushDispatchJob, PushDispatchJob.batch_id == PushBatch.id)
        .where(
            PushBatch.id == PushQueueTarget.owner_batch_id,
            PushBatch.status == "running",
        )
        .correlate(PushQueueTarget)
        .scalar_subquery()
    )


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
        target_phase=_target_phase(),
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

        item = await get_push_queue_store().get_item(
            item_id, session=session, target_phase=_target_phase()
        )
        if item is None:
            return None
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
            queue_item_id=item.id,
            event_id=item.event_id,
            session=session,
        )
        session.expunge_all()
    # Do not hold the database snapshot open during filesystem access.
    (detail,) = await _serialize_queue_items([item])
    detail["delivery_attempts"] = history
    # Media verification can yield across a reconnect. Reuse the snapshot of
    # the actual recipients just projected above for this item's history.
    available = any(
        t["status"] in SENDABLE_TARGET_STATUSES
        and t["owner_batch_id"] is None
        and t["channel_available"]
        for t in detail["targets"]
    )
    for rec, _ in records_rows:
        if rec.queue_item_id == item.id:
            rec.has_available_target = available
    reason = detail["release_blocked_reason"]
    detail["records"] = _serialize_records(
        records_rows, {item.id: reason} if reason else {}
    )
    return detail


def _manual_batches():
    return (
        select(PushBatch, _execution_phase())
        .outerjoin(PushDispatchJob, PushDispatchJob.batch_id == PushBatch.id)
        .where(PushBatch.trigger_mode == TRIGGER_MODE_MANUAL)
    )


async def list_push_batches(
    *, status: Optional[str] = None, limit: int = 20, before_id: int | None = None
) -> Dict[str, Any]:
    stmt = _manual_batches().order_by(PushBatch.id.desc()).limit(limit)
    if status:
        stmt = stmt.where(PushBatch.status == status)
    if before_id is not None:
        stmt = stmt.where(PushBatch.id < before_id)
    async with get_push_dispatcher().session() as db:
        batches = [_serialize_batch(*row) for row in await db.execute(stmt)]
    return {
        "items": batches,
        "next_before_id": batches[-1]["id"] if len(batches) == limit else None,
    }


async def get_push_batch(batch_id: int) -> Optional[Dict[str, Any]]:
    async with get_push_dispatcher().session() as db:
        row = (
            await db.execute(_manual_batches().where(PushBatch.id == batch_id))
        ).one_or_none()
        return _serialize_batch(*row) if row else None


async def get_push_abort_status(batch_id: int) -> Optional[Dict[str, Any]]:
    stmt = (
        _manual_batches()
        .where(PushBatch.id == batch_id)
        .add_columns(get_push_queue_store()._pending_count().scalar_subquery())
    )
    async with get_push_dispatcher().session() as db:
        row = (await db.execute(stmt)).one_or_none()
        if row is None:
            return None
        batch, phase, count = row
        return {"batch": _serialize_batch(batch, phase), "pending_count": count}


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
        "items": await _serialize_record_page(rows),
        "total": total,
        "page": page,
        "page_size": page_size,
    }
