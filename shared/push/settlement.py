"""Shared projections for delivery completion, lease loss and startup recovery."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import insert, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from shared.adapter.ids import normalize_target_id
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    PushTargetClock,
)
from shared.push.channel_state import (
    ChannelAvailabilityService,
    get_channel_availability_service,
)
from shared.push.outbox import lock_claim
from shared.push.plan_store import active_status
from shared.push.policy import observe_job_deadline
from shared.push.receipts import interrupt_attempts
from shared.push.settlement_rules import (
    MemberResult,
    PlanResult,
    classify_member,
    classify_plan,
)
from shared.push.stops import record_stop as record_stop
from shared.push.stops import remember_stop
from shared.push.types import (
    ACTION_PUSH,
    ACTION_RELEASE,
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_RUNNING,
    OUTCOME_ABORTED,
    OUTCOME_EXPIRED,
    OUTCOME_FAILED,
    OUTCOME_PARTIAL,
    OUTCOME_SUCCESS,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_SENDING,
    REASON_CHANNEL_OFFLINE,
    REASON_OFFLINE_BACKLOG,
    REASON_ONLINE_TIMEOUT,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_QUEUE_STATUSES,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
    TargetRecordSnapshot,
    ensure_utc,
    settled_batch_status,
)

if TYPE_CHECKING:
    from shared.push.queue_store import PushQueueStore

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
    # Only active snapshots reach settlement. Ending the last recipient
    # (including a partial ignore) cannot invalidate the event or its siblings.
    # Explicit source expiry is recorded separately by the store.
    item.recipients_retired = item.status == QUEUE_STATUS_EXPIRED


def settle_batch(
    batch: PushBatch,
    results: Collection[str],
    now: datetime,
    *,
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

    # Runtime interruption is counted only for affected plans. A late
    # shutdown cannot undo an already resolved rejection or success.
    batch.status = settled_batch_status(
        batch.total_items,
        completed,
        batch.aborted_items,
        interrupted=batch.abort_requested or not batch.total_items,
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


@dataclass
class _Evidence:
    plan: PushPlanTarget
    target: PushQueueTarget
    managed: bool
    deadline: datetime | None
    receipts: list[tuple[str, str]]


async def _load_members(
    db: AsyncSession,
    items: Collection[PushQueueItem],
    batch_ids: Collection[int],
) -> dict[tuple[int, int], list[_Evidence]]:
    """Read fixed membership first. Ownership is only a gate for writes."""
    members = defaultdict(list)
    if not batch_ids:
        return members
    targets = {t.id: t for row in items for t in row.targets}
    item_ids = [row.id for row in items]
    indexed = {}
    p, t, a = PushPlanTarget, PushQueueTarget, PushAttempt
    for bids in batched(batch_ids, 400):
        plans = await db.execute(
            select(p, PushDispatchJob.batch_id, PushDispatchJob.auto_deadline_at)
            .join(t, t.id == p.target_pk)
            .outerjoin(PushDispatchJob, PushDispatchJob.batch_id == p.batch_id)
            .where(t.item_id.in_(item_ids), p.batch_id.in_(bids))
            .order_by(p.batch_id, p.target_pk)
            .with_for_update(of=p)
            .execution_options(populate_existing=True)
        )
        for plan, job, deadline in plans:
            target = targets[plan.target_pk]
            observed = observe_job_deadline(db.sync_session, plan.batch_id, deadline)
            member = _Evidence(plan, target, job is not None, observed, [])
            indexed[plan.batch_id, plan.target_pk] = member
            members[plan.batch_id, target.item_id].append(member)
        receipts = await db.execute(
            select(a.batch_id, a.target_pk, a.part_key, a.status)
            .join(t, t.id == a.target_pk)
            .where(
                t.item_id.in_(item_ids),
                a.batch_id.in_(bids),
                a.status.in_(("confirmed", "rejected", "unknown")),
            )
            .order_by(a.id)
        )
        for bid, tid, key, status in receipts:
            member = indexed.get((bid, tid))
            if member is not None:
                member.receipts.append((key, status))
    return members


async def expire_members(
    db: AsyncSession,
    row: PushQueueItem,
    batch_id: int | None,
    now: datetime,
) -> tuple[TargetRecordSnapshot, ...]:
    """Record source revocation without interrupting outstanding submissions."""
    owners = {t.owner_batch_id for t in row.targets if t.owner_batch_id is not None}
    if batch_id is not None:
        owners.add(batch_id)
    plans = await _load_members(db, [row], owners)
    snapshots = {}
    for (bid, _), members in plans.items():
        for member in members:
            plan, target = member.plan, member.target
            if target.owner_batch_id == bid:
                remember_stop(
                    plan,
                    "source_expired",
                    now,
                    deadline=member.deadline,
                    lost_at=get_channel_availability_service().lost_at(
                        target.channel, plan.epoch
                    ),
                )
            if (batch_id if batch_id is not None else target.owner_batch_id) == bid:
                snapshots[target.id] = classify_member(
                    target, plan, member.receipts, managed=member.managed, expired=True
                ).snapshot
    if batch_id is None:
        for t in row.targets:
            # Unowned members have no current attempt to attach to this operation.
            if t.id not in snapshots:
                snapshots[t.id] = TargetRecordSnapshot(
                    t.channel, t.target_type, t.target_id, TARGET_STATUS_PENDING
                )
    return tuple(snapshots[t.id] for t in row.targets if t.id in snapshots)


def _member_result(
    member: _Evidence,
    batch: PushBatch,
    *,
    expired: bool,
    stop: str | None,
    ambiguous: bool,
    now: datetime,
) -> MemberResult:
    plan, target = member.plan, member.target
    result = classify_member(
        target,
        plan,
        member.receipts,
        managed=member.managed,
        ambiguous=ambiguous,
        expired=expired,
        stop=stop,
    )
    if target.owner_batch_id == batch.id:
        if result.stop and not plan.stop_reason:
            plan.stop_reason, plan.stopped_at = result.stop, now
        if result.snapshot.status == TARGET_STATUS_FAILED and target.status in (
            TARGET_STATUS_PENDING,
            TARGET_STATUS_FAILED,
        ):
            # The receipt can commit before the handler's aggregate result.
            target.status = TARGET_STATUS_FAILED
            target.last_error = result.snapshot.error
    return result


@dataclass(frozen=True)
class FinalizedItem:
    item: PushQueueItem
    outcome: str
    counted_as_aborted: bool = False


def _project_item(row: PushQueueItem, results: list[PlanResult], now: datetime) -> bool:
    if row.status in TERMINAL_QUEUE_STATUSES:
        if not any(t.owner_batch_id is not None for t in row.targets):
            row.current_batch_id = None
        return False
    project_status(row, now)
    row.version += 1
    row.updated_at = now
    if results:
        row.last_outcome = results[-1].outcome
        row.status_reason = (
            "；".join(dict.fromkeys(r.reason for r in results if r.reason)) or None
        )
        stops = set().union(*(r.stops for r in results))
        if row.status == QUEUE_STATUS_PENDING and not row.enqueue_reason:
            if REASON_OFFLINE_BACKLOG in stops:
                row.enqueue_reason = REASON_OFFLINE_BACKLOG
            elif "deadline" in stops:
                row.enqueue_reason = REASON_ONLINE_TIMEOUT
            elif "channel_lost" in stops:
                row.enqueue_reason = REASON_CHANNEL_OFFLINE
    else:
        row.last_outcome = attempt_outcome(row.targets, aborted=True)
    return row.status == QUEUE_STATUS_PENDING


async def settle_page(
    store: PushQueueStore | None,
    db: AsyncSession,
    items: list[PushQueueItem],
    batches: dict[int, PushBatch],
    outcomes: dict[int, dict[int, str | None]],
    now: datetime,
    *,
    stop: str | None = None,
    reason: str | None = None,
    recovery: bool = False,
    startup: bool = False,
    channel_service: ChannelAvailabilityService | None = None,
) -> int:
    """Apply plan facts, clocks, ownership and audit in the caller's locked transaction."""
    rows_by_id = {row.id: row for row in items}
    pending = defaultdict(list)
    owned = []
    for row in items:
        for target in row.targets:
            bid = target.owner_batch_id
            if bid in batches or (
                startup and (bid is not None or target.in_flight_part is not None)
            ):
                owned.append(target)
                if target.in_flight_part is not None and bid is not None:
                    pending[bid].append(target.id)
    interrupted = {}
    for bid, ids in pending.items():
        interrupted.update(await interrupt_attempts(db, bid, ids))
    intervals = {}
    ambiguous = set()
    for target in owned:
        if target.in_flight_part is not None and interrupt_target(
            target,
            batches.get(target.owner_batch_id),
            intervals,
            interrupted.get(target.id),
        ):
            ambiguous.add(target.id)
            if target.status == TARGET_STATUS_UNCERTAIN:
                target.last_error = "送达待核实，重发可能重复"
    members = await _load_members(db, items, batches.keys())
    by_item = defaultdict(list)
    history = []
    for (bid, item_id), approved in members.items():
        if outcomes[bid].get(item_id) is not None:
            continue
        batch = batches[bid]
        row = rows_by_id[item_id]
        expired = row.status == QUEUE_STATUS_EXPIRED
        results = []
        for member in approved:
            target = member.target
            # Restart is a cause only for work without a final receipt. Never
            # infer a deadline or a pre-crash channel loss from the current time.
            fallback = "aborted" if batch.abort_requested else stop
            if (
                recovery
                and (
                    member.plan.failure_recorded
                    or (
                        member.receipts
                        and member.receipts[-1][1] in ("unknown", "rejected")
                    )
                    or target.status in (TARGET_STATUS_SENT, TARGET_STATUS_REJECTED)
                )
                and target.id not in ambiguous
            ):
                fallback = None
            if not startup and target.owner_batch_id == bid:
                channels = channel_service or get_channel_availability_service()
                remember_stop(
                    member.plan,
                    fallback,
                    now,
                    deadline=member.deadline
                    if not recovery or fallback in ("deadline", "channel_lost")
                    else None,
                    lost_at=channels.lost_at(target.channel, member.plan.epoch),
                )
            result = _member_result(
                member,
                batch,
                expired=expired,
                ambiguous=target.id in ambiguous,
                stop=fallback,
                now=now,
            )
            if (
                expired
                and target.id in ambiguous
                and target.status == TARGET_STATUS_UNCERTAIN
            ):
                target.last_error = result.snapshot.error
            results.append(result)
        result = classify_plan(
            results,
            expired=expired,
            requested=batch.abort_requested,
            reason=reason,
        )
        by_item[item_id].append(result)
        outcomes[bid][item_id] = counted_outcome(
            result.outcome, result.counted_as_aborted
        )
        if store is not None and result.audit:
            entry = store._item_record(
                row,
                [],
                snapshots=result.snapshots,
                trigger_mode=batch.trigger_mode,
                action=ACTION_PUSH
                if batch.trigger_mode == TRIGGER_MODE_AUTO
                else ACTION_RELEASE,
                outcome=result.outcome,
                counted_as_aborted=result.counted_as_aborted,
                actor=batch.created_by or "system",
                batch_id=bid,
                reason=result.reason,
            )
            if recovery:
                history.append(store._record_values(entry, now))
            else:
                await store.record_delivery(entry, session=db)
    changed = {target.item_id for target in owned}
    for target in owned:
        target.owner_batch_id = None
    reverted = 0
    for row in items:
        if row.id in changed or (
            startup and row.status in (QUEUE_STATUS_QUEUED, QUEUE_STATUS_SENDING)
        ):
            reverted += _project_item(row, by_item[row.id], now)
    if history:
        await db.execute(insert(PushDeliveryRecord.__table__), history)
    await restore_interrupted_clocks(db, now, intervals)
    await db.flush()
    return reverted


async def _locked_item(db: AsyncSession, item_id: int) -> PushQueueItem | None:
    return await db.scalar(
        select(PushQueueItem)
        .options(defer(PushQueueItem.payload_json), selectinload(PushQueueItem.targets))
        .where(PushQueueItem.id == item_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def settle_execution(
    store: PushQueueStore,
    db: AsyncSession,
    batch: PushBatch,
    item_id: int,
    now: datetime,
    *,
    stop: str | None = None,
    reason: str | None = None,
    channel_service: ChannelAvailabilityService | None = None,
) -> str | None:
    """The caller holds the worker and batch locks. Retry only the local commit."""
    audit = PushDeliveryRecord
    prior = (
        await db.execute(
            select(audit.outcome, audit.counted_as_aborted)
            # Only a live worker can enter this path. Pre-upgrade records
            # without a key are reconciled by the startup recovery scan.
            .where(audit.execution_key == f"{batch.id}:{item_id}")
        )
    ).first()
    if prior:
        return counted_outcome(*prior)
    item = await _locked_item(db, item_id)
    if item is None:
        return None
    outcomes = {batch.id: {}}
    await settle_page(
        store,
        db,
        [item],
        {batch.id: batch},
        outcomes,
        now,
        stop=stop,
        reason=reason,
        channel_service=channel_service,
    )
    return outcomes[batch.id].get(item_id)


async def finalize_item(
    db: AsyncSession,
    item_id: int,
    now: datetime,
    *,
    aborted: bool,
    reason: str | None,
    batch_id: int | None,
    claim_token: str | None,
) -> FinalizedItem | None:
    """Compatibility projection for callers that append their own audit."""
    if batch_id is not None and not await lock_claim(db, batch_id, claim_token):
        return None
    if db.get_bind().dialect.name == "sqlite" and claim_token is None:
        await db.execute(
            update(PushQueueItem)
            .where(PushQueueItem.id == item_id)
            .values(updated_at=PushQueueItem.updated_at)
        )
    item = await _locked_item(db, item_id)
    if item is None:
        return None
    if item.status in TERMINAL_QUEUE_STATUSES:
        return (
            None
            if batch_id is not None
            else FinalizedItem(item, item.last_outcome or OUTCOME_EXPIRED)
        )
    owned = [t for t in item.targets if t.owner_batch_id == batch_id]
    if batch_id is None:
        outcome = attempt_outcome(owned, aborted)
        project_status(item, now)
        item.version += 1
        item.updated_at, item.status_reason, item.last_outcome = now, reason, outcome
        return FinalizedItem(item, outcome)
    if not owned:
        return None
    batch = await db.get(PushBatch, batch_id)
    if batch is None:
        # Pre-dispatcher callers supplied an opaque plan id without a batch row.
        batch = PushBatch(id=batch_id, abort_requested=False, interval_seconds=15)
    outcomes = {batch_id: {}}
    await settle_page(
        None,
        db,
        [item],
        {batch_id: batch},
        outcomes,
        now,
        stop="interrupted" if aborted else None,
        reason=reason,
    )
    return FinalizedItem(
        item, item.last_outcome, outcomes[batch_id].get(item_id) == OUTCOME_ABORTED
    )
