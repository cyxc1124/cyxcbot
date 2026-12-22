"""Shared projections for delivery completion, lease loss and startup recovery."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta
from itertools import batched

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.adapter.ids import normalize_target_id
from shared.db.models import PushBatch, PushQueueItem, PushQueueTarget, PushTargetClock
from shared.push.outbox import lock_claim
from shared.push.plan_store import active_status
from shared.push.receipts import interrupt_attempts
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_RUNNING,
    OUTCOME_ABORTED,
    OUTCOME_EXPIRED,
    OUTCOME_FAILED,
    OUTCOME_PARTIAL,
    OUTCOME_SUCCESS,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_QUEUE_STATUSES,
    TRIGGER_MODE_MANUAL,
    ensure_utc,
    settled_batch_status,
)

type ClockIntervals = dict[tuple[str, str, str], int]


def settle_interrupted(target: PushQueueTarget) -> None:
    """Clear a reservation without treating a prefix checkpoint as a body receipt."""
    if target.in_flight_part is None:
        return
    acknowledged = target.in_flight_part < target.part_progress
    target.in_flight_part = None
    if acknowledged:
        return
    if target.status in SENDABLE_TARGET_STATUSES:
        target.status = TARGET_STATUS_UNCERTAIN
        target.last_error = "送达待核实，请确认后再放行"
    elif target.status == TARGET_STATUS_UNSUBSCRIBED:
        target.last_error = "原订阅已取消，在途请求送达情况未知，不能重发"


def attempt_outcome(members: Collection[PushQueueTarget], aborted: bool) -> str:
    statuses = {t.status for t in members}
    sent = TARGET_STATUS_SENT in statuses
    rejected = TARGET_STATUS_REJECTED in statuses
    if statuses & SENDABLE_TARGET_STATUSES:
        if sent:
            return OUTCOME_PARTIAL
        return OUTCOME_ABORTED if aborted else OUTCOME_FAILED
    if sent:
        return OUTCOME_PARTIAL if rejected else OUTCOME_SUCCESS
    return OUTCOME_FAILED if rejected else OUTCOME_EXPIRED


def counted_outcome(outcome: str, counted_as_aborted: bool | None) -> str:
    return OUTCOME_ABORTED if counted_as_aborted else outcome


def project_status(item: PushQueueItem, now: datetime) -> None:
    owners = {t.owner_batch_id for t in item.targets if t.owner_batch_id is not None}
    item.current_batch_id = next(iter(owners)) if len(owners) == 1 else None
    item.status = active_status(item.targets) or (
        QUEUE_STATUS_COMPLETED
        if any(
            t.status in (TARGET_STATUS_SENT, TARGET_STATUS_REJECTED)
            for t in item.targets
        )
        else QUEUE_STATUS_EXPIRED
    )
    item.resolved_at = now if item.status in TERMINAL_QUEUE_STATUSES else None
    # A different late-confirmed live end recipient can still be eligible.
    item.recipients_retired = (
        item.status == QUEUE_STATUS_EXPIRED
        and bool(item.targets)
        and all(t.status == TARGET_STATUS_UNSUBSCRIBED for t in item.targets)
    )


def settle_batch(
    batch: PushBatch,
    results: Collection[str],
    now: datetime,
    *,
    interrupted: bool,
    reason: str,
) -> bool:
    """Replay one count per audited item. Never infer an operator's abort request."""
    batch.total_items = max(batch.total_items, len(results))
    completed = sum(o == OUTCOME_SUCCESS for o in results)
    aborted = sum(o == OUTCOME_ABORTED for o in results)
    failed = len(results) - completed - aborted
    # A legacy batch may have counters but no surviving item references.
    missing = batch.total_items - len(results)
    completed += min(missing, max(0, batch.completed_items - completed))
    missing = batch.total_items - completed - failed - aborted
    failed += min(missing, max(0, batch.failed_items - failed))
    batch.completed_items = completed
    batch.failed_items = failed
    batch.aborted_items = batch.total_items - completed - failed
    if batch.status != BATCH_STATUS_RUNNING:
        return False

    batch.status = settled_batch_status(
        batch.total_items,
        completed,
        batch.aborted_items,
        interrupted=batch.abort_requested or interrupted or not batch.total_items,
    )
    batch.finished_at = batch.updated_at = now
    if batch.status == BATCH_STATUS_ABORTED:
        batch.error = batch.error or reason
        return True
    return False


def interrupt_target(
    target: PushQueueTarget,
    batch: PushBatch | None,
    intervals: ClockIntervals,
    receipt: str | None,
) -> bool:
    """Restore clocks only after a possible handoff. Return whether it is ambiguous."""
    if receipt == "not_sent":
        target.in_flight_part = None
        return False
    key = target.channel, target.target_type, normalize_target_id(target.target_id)
    seconds = (
        max(1, batch.interval_seconds)
        if batch and batch.trigger_mode == TRIGGER_MODE_MANUAL
        else 0
    )
    intervals[key] = max(intervals.get(key, 0), seconds)
    if receipt == "rejected":
        target.in_flight_part = None
        return False
    unknown = target.in_flight_part >= target.part_progress
    settle_interrupted(target)
    return unknown


async def restore_interrupted_clocks(
    db: AsyncSession, now: datetime, intervals: ClockIntervals
) -> None:
    """A process can die after transport submission but before saving the send time."""
    clock = PushTargetClock
    for keys in batched(sorted(intervals), 200):
        existing = await db.scalars(
            select(clock)
            .where(tuple_(clock.channel, clock.target_type, clock.target_id).in_(keys))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        by_key = {(c.channel, c.target_type, c.target_id): c for c in existing}
        for key in keys:
            row = by_key.get(key)
            if row is None:
                row = clock(
                    channel=key[0],
                    target_type=key[1],
                    target_id=key[2],
                    last_sent_at=now,
                )
                db.add(row)
            else:
                row.last_sent_at = max(ensure_utc(row.last_sent_at), now)
            if intervals[key]:
                deadline = now + timedelta(seconds=intervals[key])
                row.manual_deadline = max(
                    ensure_utc(row.manual_deadline) or deadline, deadline
                )


async def finalize_item(
    db: AsyncSession,
    item_id: int,
    now: datetime,
    *,
    aborted: bool,
    reason: str | None,
    batch_id: int | None,
    claim_token: str | None,
) -> tuple[str, str] | None:
    """Release only this job's recipients and serialize with enqueue and expiration."""
    if batch_id is not None and not await lock_claim(db, batch_id, claim_token):
        return None
    for _ in range(5):
        item = await db.scalar(
            select(PushQueueItem)
            .options(selectinload(PushQueueItem.targets))
            .where(PushQueueItem.id == item_id)
            .execution_options(populate_existing=True)
        )
        if item is None:
            return (
                None
                if batch_id is not None
                else (QUEUE_STATUS_COMPLETED, OUTCOME_FAILED)
            )
        if item.status in TERMINAL_QUEUE_STATUSES:
            return (
                None
                if batch_id is not None
                else (item.status, item.last_outcome or OUTCOME_EXPIRED)
            )
        members = [t for t in item.targets if t.owner_batch_id == batch_id]
        if batch_id is not None and not members:
            return None
        changed = await db.execute(
            update(PushQueueItem)
            .where(
                PushQueueItem.id == item_id,
                PushQueueItem.version == item.version,
                PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
            )
            .values(version=PushQueueItem.version + 1, updated_at=now)
        )
        if not changed.rowcount:
            continue
        pending = [t for t in members if t.in_flight_part is not None]
        if pending:
            batch = None
            facts = {}
            if batch_id is not None:
                facts = await interrupt_attempts(db, batch_id, [t.id for t in pending])
                batch = await db.get(PushBatch, batch_id)
            intervals = {}
            for target in pending:
                interrupt_target(target, batch, intervals, facts.get(target.id))
            await restore_interrupted_clocks(db, now, intervals)
        for target in members:
            target.owner_batch_id = None
        project_status(item, now)
        outcome = attempt_outcome(members, aborted)
        item.last_outcome = outcome
        item.status_reason = reason
        return item.status, outcome
    raise RuntimeError(f"消息 {item_id} 并发更新，未能结束投递")
