"""Reconcile interrupted plans in one transaction, never resuming delivery."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import and_, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.lifecycle import TIMEOUT_REASON
from shared.push.outbox import SETTLING, close_jobs, lock_claim
from shared.push.receipts import interrupt_attempts
from shared.push.settlement import (
    attempt_outcome,
    counted_outcome,
    interrupt_target,
    project_status,
    restore_interrupted_clocks,
    settle_batch,
)
from shared.push.types import (
    ACTION_EXPIRE,
    ACTION_PUSH,
    ACTION_RELEASE,
    BATCH_STATUS_RUNNING,
    OUTCOME_ABORTED,
    OUTCOME_EXPIRED,
    OUTCOME_PARTIAL,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_SENDING,
    REASON_CHANNEL_OFFLINE,
    REASON_ONLINE_TIMEOUT,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TERMINAL_QUEUE_STATUSES,
    TRIGGER_MODE_AUTO,
)

if TYPE_CHECKING:
    from shared.push.queue_store import PushQueueStore


async def _load_batches(db: AsyncSession, batch_id: int | None):
    affected = (
        PushBatch.id == batch_id
        if batch_id is not None
        else or_(
            PushBatch.status == BATCH_STATUS_RUNNING,
            PushBatch.id.in_(
                select(PushQueueTarget.owner_batch_id).where(
                    PushQueueTarget.owner_batch_id.is_not(None)
                )
            ),
        )
    )
    batches = {
        b.id: b
        for b in await db.scalars(
            select(PushBatch)
            .options(defer(PushBatch.result_json))
            .where(affected)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    # A receipt audit may have committed just before the batch counters. Only
    # the latest result for the same batch and item counts, including late receipts.
    outcomes = defaultdict(dict)
    if batches:
        audit = PushDeliveryRecord
        prior = await db.execute(
            select(
                audit.batch_id,
                audit.queue_item_id,
                audit.action,
                audit.outcome,
                audit.counted_as_aborted,
            )
            .join(PushBatch, PushBatch.id == audit.batch_id)
            .where(
                affected,
                audit.queue_item_id.is_not(None),
                audit.action.in_((ACTION_PUSH, ACTION_RELEASE, ACTION_EXPIRE)),
            )
            .order_by(audit.id)
        )
        for bid, item_id, action, outcome, counted in prior:
            if action == ACTION_EXPIRE:
                # Only a push/release entry proves that the plan was audited.
                # Retain a fallback for legacy expirations without plan rows.
                outcomes[bid].setdefault(item_id, None)
            else:
                outcomes[bid][item_id] = counted_outcome(outcome, counted)
    return batches, outcomes


async def _expired_receipts(
    db: AsyncSession, item_ids: list[int], batch_id: int | None
) -> dict[tuple[int, int], set[str]]:
    """Expiration clears ownership, but attempts still belong to one fixed plan."""
    facts = defaultdict(set)
    attempts = (
        select(
            PushAttempt.batch_id,
            PushAttempt.target_pk,
            PushAttempt.status,
            PushAttempt.part_key.like("body:%"),
        )
        .join(PushQueueTarget, PushQueueTarget.id == PushAttempt.target_pk)
        .where(
            PushQueueTarget.item_id.in_(item_ids),
            PushAttempt.status.in_(("confirmed", "rejected", "unknown")),
        )
        .distinct()
    )
    if batch_id is not None:
        attempts = attempts.where(PushAttempt.batch_id == batch_id)
    for bid, target_id, status, body in await db.execute(attempts):
        # A confirmed mention can advance the cursor but is not a body receipt.
        facts[bid, target_id].add(
            "confirmed_body" if body and status == "confirmed" else status
        )
    return facts


async def _current_failures(
    db: AsyncSession, item_ids: list[int], batch_id: int | None
) -> set[int]:
    """A handler result or the last submitted part can prove a failure before audit."""
    t, plan, attempt = PushQueueTarget, PushPlanTarget, PushAttempt
    last_receipt = (
        select(attempt.status)
        .where(
            attempt.target_pk == t.id,
            attempt.batch_id == t.owner_batch_id,
            attempt.status.in_(("confirmed", "rejected", "unknown")),
        )
        .order_by(attempt.id.desc())
        .limit(1)
        .correlate(t)
        .scalar_subquery()
    )
    failures = (
        select(t.id)
        .outerjoin(
            plan, and_(plan.target_pk == t.id, plan.batch_id == t.owner_batch_id)
        )
        .where(
            t.item_id.in_(item_ids),
            t.owner_batch_id.is_not(None),
            t.status.in_(SENDABLE_TARGET_STATUSES),
            or_(
                plan.failure_recorded.is_(True),
                last_receipt.in_(("rejected", "unknown")),
            ),
        )
    )
    if batch_id is not None:
        failures = failures.where(t.owner_batch_id == batch_id)
    return set(await db.scalars(failures))


async def _item_pages(db: AsyncSession, batch_id: int | None, page_size: int):
    # Expiration can release non-flight members before their batch is audited.
    plans = (
        select(PushPlanTarget.target_pk, PushPlanTarget.batch_id)
        .join(PushBatch, PushBatch.id == PushPlanTarget.batch_id)
        .join(PushQueueTarget, PushQueueTarget.id == PushPlanTarget.target_pk)
        .where(PushBatch.status == BATCH_STATUS_RUNNING)
    )
    if batch_id is not None:
        plans = plans.where(PushPlanTarget.batch_id == batch_id)
        owned = PushQueueItem.targets.any(PushQueueTarget.owner_batch_id == batch_id)
    else:
        owned = or_(
            PushQueueItem.status.in_((QUEUE_STATUS_QUEUED, QUEUE_STATUS_SENDING)),
            PushQueueItem.targets.any(
                or_(
                    PushQueueTarget.owner_batch_id.is_not(None),
                    PushQueueTarget.in_flight_part.is_not(None),
                )
            ),
        )
    outstanding = or_(
        owned,
        and_(
            PushQueueItem.status == QUEUE_STATUS_EXPIRED,
            PushQueueItem.id.in_(plans.with_only_columns(PushQueueTarget.item_id)),
        ),
    )
    last_id = 0
    while True:
        items = (
            await db.scalars(
                select(PushQueueItem)
                .options(
                    defer(PushQueueItem.payload_json),
                    selectinload(PushQueueItem.targets),
                )
                .where(PushQueueItem.id > last_id, outstanding)
                .order_by(PushQueueItem.id)
                .limit(page_size)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        if not items:
            return
        last_id = items[-1].id
        membership = defaultdict(set)
        expired = [r.id for r in items if r.status == QUEUE_STATUS_EXPIRED]
        receipts = await _expired_receipts(db, expired, batch_id) if expired else {}
        if expired:
            for target_pk, bid in await db.execute(
                plans.where(PushQueueTarget.item_id.in_(expired))
            ):
                membership[target_pk].add(bid)
        active = [r.id for r in items if r.status not in TERMINAL_QUEUE_STATUSES]
        failures = await _current_failures(db, active, batch_id) if active else set()
        pending = defaultdict(list)
        for row in items:
            for target in row.targets:
                owner = target.owner_batch_id
                if owner is None or (batch_id is not None and owner != batch_id):
                    continue
                membership[target.id].add(owner)
                if target.in_flight_part is not None:
                    pending[owner].append(target.id)
        interrupted = {}
        for bid, target_ids in pending.items():
            interrupted.update(await interrupt_attempts(db, bid, target_ids))
        yield items, membership, receipts, interrupted, failures


def _audit_result(
    members: list[PushQueueTarget],
    batch: PushBatch,
    terminal: bool,
    in_flight: bool,
    prior: str | None,
    receipts: dict[tuple[int, int], set[str]],
    *,
    unfinished: bool = False,
    timed_out: bool = False,
    channels_lost: bool = False,
) -> tuple[str, bool, str | None] | None:
    """Return the delivery facts and the durable classification for batch counters."""
    if prior is not None:
        return None
    late = False
    reason = None
    if terminal:
        facts = set()
        for target in members:
            facts.update(receipts.get((batch.id, target.id), ()))
            if (
                target.owner_batch_id == batch.id
                and target.status == TARGET_STATUS_SENT
            ):
                facts.add("confirmed_body")
        if not in_flight and not facts:
            # Expiration already has its own record. Releasing an unsubmitted
            # reservation affects batch counters only.
            return None
        late = "confirmed_body" in facts
        reason = (
            "事件失效前已发出的请求送达情况待核实，不能重发"
            if in_flight or "unknown" in facts
            else "事件失效前已发出的请求收到回执"
        )
    unfinished = in_flight or (unfinished and not timed_out)
    # Initial channel loss interrupts the current approval. A failed or
    # uncertain target can still carry the result of an earlier approval.
    outcome = attempt_outcome(
        members, aborted=unfinished or batch.abort_requested or channels_lost
    )
    if late:
        outcome = OUTCOME_PARTIAL
    elif terminal and not in_flight:
        outcome = OUTCOME_EXPIRED
    # Expiration keeps its own audit. A requested abort still classifies
    # the late receipt for the batch, including on recovery after this commit.
    counted = (
        unfinished
        or outcome == OUTCOME_ABORTED
        or (batch.abort_requested and (terminal or outcome == OUTCOME_PARTIAL))
    )
    return outcome, counted, reason


async def recover_interrupted(
    store: PushQueueStore,
    db: AsyncSession,
    now: datetime,
    *,
    batch_id: int | None,
    claim_token: str | None,
    page_size: int,
    channels_lost: bool = False,
) -> tuple[int, int]:
    """Startup closes every job. A lease reaper must own just the specified settling job."""
    deadline_reached = False
    if batch_id is not None:
        if not await lock_claim(
            db, batch_id, claim_token, phase=SETTLING, allow_legacy=False
        ):
            return 0, 0
        # updated_at was sampled under the job lock when taking SETTLING.
        deadline_reached = await db.scalar(
            select(
                PushDispatchJob.auto_deadline_at <= PushDispatchJob.updated_at
            ).where(PushDispatchJob.batch_id == batch_id)
        )
        await close_jobs(db, [batch_id])
        cause = "通道离线或连接已变化" if channels_lost else "批次执行权已失效"
    else:
        if claim_token is not None:
            raise ValueError("指定执行凭证时必须提供批次")
        # This write serializes SQLite recovery without changing abort_requested.
        await close_jobs(db)
        cause = "进程重启"

    batches, outcomes = await _load_batches(db, batch_id)
    offline_auto = False
    if batch_id in batches:
        batch = batches[batch_id]
        if batch.abort_requested:
            cause = "管理员请求中止"
        elif channels_lost and batch.trigger_mode == TRIGGER_MODE_AUTO:
            offline_auto = True
    reverted = 0
    intervals = {}
    async for items, membership, receipts, interrupted, failures in _item_pages(
        db, batch_id, page_size
    ):
        history = []
        for row in items:
            terminal = row.status in TERMINAL_QUEUE_STATUSES
            by_batch = defaultdict(list)
            in_flight = set()
            released = []
            ambiguous = set()
            for target in row.targets:
                owner = target.owner_batch_id
                if batch_id is not None and owner not in (None, batch_id):
                    continue
                for bid in membership[target.id]:
                    if bid in batches:
                        by_batch[bid].append(target)
                if batch_id is not None and owner != batch_id:
                    continue
                released.append(target)
                if target.in_flight_part is not None:
                    if interrupt_target(
                        target,
                        batches.get(owner),
                        intervals,
                        interrupted.get(target.id),
                    ):
                        in_flight.add(owner)
                        ambiguous.add(target.id)
                        if terminal and target.status == TARGET_STATUS_UNCERTAIN:
                            target.last_error = (
                                "提醒已失效，在途请求送达情况未知，不能重发"
                            )

            item_outcomes = []
            timed_out = False
            for bid, members in by_batch.items():
                batch = batches[bid]
                unfinished = set()
                if not terminal:
                    for t in members:
                        if t.id in failures:
                            if t.status == TARGET_STATUS_PENDING:
                                # Rejection committed before the handler's aggregate result.
                                t.status = TARGET_STATUS_FAILED
                                t.last_error = "平台已拒绝本次发送"
                        elif (
                            t.status in SENDABLE_TARGET_STATUSES
                            and t.id not in ambiguous
                        ):
                            unfinished.add(t.id)
                timed_out = bool(
                    deadline_reached
                    and not terminal
                    and not batch.abort_requested
                    and batch.trigger_mode == TRIGGER_MODE_AUTO
                    and unfinished
                )
                result = _audit_result(
                    members,
                    batch,
                    terminal,
                    bid in in_flight,
                    outcomes[bid].get(row.id),
                    receipts,
                    unfinished=bool(unfinished),
                    timed_out=timed_out,
                    channels_lost=channels_lost and not timed_out,
                )
                if result is None:
                    if terminal and outcomes[bid].get(row.id) is None:
                        outcomes[bid][row.id] = counted_outcome(
                            OUTCOME_EXPIRED, batch.abort_requested
                        )
                    continue
                outcome, counted, reason = result
                item_outcomes.append(outcome)
                entry = store._item_record(
                    row,
                    members,
                    trigger_mode=batch.trigger_mode,
                    action=ACTION_PUSH
                    if batch.trigger_mode == TRIGGER_MODE_AUTO
                    else ACTION_RELEASE,
                    outcome=outcome,
                    counted_as_aborted=counted,
                    actor=batch.created_by or "system",
                    batch_id=bid,
                    reason=reason
                    or (
                        TIMEOUT_REASON
                        if timed_out
                        else f"{cause}，按已确认的投递进度结算"
                    ),
                )
                if unfinished:
                    # Keep the old error and verification requirement on the queue,
                    # but do not charge a previous attempt to this approval's audit.
                    entry = replace(
                        entry,
                        targets=tuple(
                            replace(snapshot, status=TARGET_STATUS_PENDING, error=None)
                            if t.id in unfinished
                            else snapshot
                            for t, snapshot in zip(members, entry.targets, strict=True)
                        ),
                    )
                history.append(store._record_values(entry, now))
                outcomes[bid][row.id] = counted_outcome(outcome, counted)

            for target in released:
                target.owner_batch_id = None
            if terminal:
                if batch_id is None or row.current_batch_id == batch_id:
                    row.current_batch_id = None
                continue
            project_status(row, now)
            row.last_outcome = (
                item_outcomes[0]
                if len(item_outcomes) == 1
                else attempt_outcome(released, aborted=True)
            )
            if row.status == QUEUE_STATUS_PENDING:
                if timed_out:
                    row.enqueue_reason = row.enqueue_reason or REASON_ONLINE_TIMEOUT
                    row.status_reason = TIMEOUT_REASON
                else:
                    if offline_auto:
                        row.enqueue_reason = (
                            row.enqueue_reason or REASON_CHANNEL_OFFLINE
                        )
                    row.status_reason = f"{cause}，已回到待发送等待人工决定"
                reverted += 1
            else:
                row.status_reason = f"{cause}，已结算中断的投递"
            row.version += 1
            row.updated_at = now
        if history:
            await db.execute(insert(PushDeliveryRecord.__table__), history)
        await db.flush()

    await restore_interrupted_clocks(db, now, intervals)
    aborted = 0
    for bid, batch in batches.items():
        if settle_batch(
            batch,
            [outcome or OUTCOME_EXPIRED for outcome in outcomes[bid].values()],
            now,
            interrupted=False,
            reason=f"{cause}，未完成且仍有效的项目已回到待发送队列",
        ):
            aborted += 1
    await db.flush()
    return reverted, aborted
