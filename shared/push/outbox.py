"""Durable, single-use dispatch plans. All writes join the caller's transaction."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, case, exists, false, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushChannelState,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
)
from shared.db.models import (
    PushDispatchJob as Job,
)
from shared.push.lifecycle import (
    CLAIMED,
    CLOSED,
    READY,
    SETTLING,
    before_deadline,
    pending_receipt,
    recovery_deadline,
)
from shared.push.permit import retire_reservations
from shared.push.policy import observe_job_deadline
from shared.push.types import (
    BATCH_STATUS_RUNNING,
    EVENT_TYPE_PINNED,
    SENDABLE_TARGET_STATUSES,
    TRIGGER_MODE_AUTO,
    ensure_utc,
)

# A task which has lost its worker can only be reconciled, never redelivered.
LEASE = timedelta(seconds=45)
HANDOFF = timedelta(seconds=15)


@dataclass(frozen=True, slots=True)
class Claim:
    batch_id: int
    token: str
    owner_id: str
    phase: str
    expires_at: datetime
    auto_deadline_at: datetime | None = None

    def permits_send(self) -> bool:
        # Called after the last await, before handing the packet to transport.
        now = utcnow()
        return (
            self.phase == CLAIMED
            and now < self.expires_at
            and (self.auto_deadline_at is None or now < self.auto_deadline_at)
        )


_current: ContextVar[Claim | None] = ContextVar("push_claim", default=None)


@contextmanager
def executing(claim: Claim) -> Iterator[None]:
    """Child tasks inherit only this particular batch's execution capability."""
    reset = _current.set(claim)
    try:
        yield
    finally:
        _current.reset(reset)


def active_claim(batch_id: int) -> str | None:
    claim = _current.get()
    return claim.token if claim and claim.batch_id == batch_id else None


def _owned(batch_id: int, token: str | None, phase: str, now: datetime):
    if not token:
        return false()
    return and_(
        Job.batch_id == batch_id,
        Job.phase == phase,
        Job.claim_token == token,
        Job.expires_at > now,
    )


def claim_is_current(
    batch_id: int,
    token: str | None = None,
    *,
    phase: str = CLAIMED,
    allow_legacy: bool = True,
    for_submission: bool = False,
):
    """A closed job stays present so a stale worker can never fall back to legacy mode."""
    token = token or active_claim(batch_id)
    if token:
        now = utcnow()
        stmt = select(Job.batch_id).where(_owned(batch_id, token, phase, now))
        if for_submission:
            stmt = stmt.where(before_deadline(now))
        return exists(stmt)
    return (
        ~exists(select(Job.batch_id).where(Job.batch_id == batch_id))
        if allow_legacy
        else false()
    )


async def _lock_job(db: AsyncSession, batch_id: int) -> datetime | None:
    """Take the write lock before sampling the deadline, including on SQLite."""
    if db.get_bind().dialect.name == "sqlite":
        deadline = await db.scalar(
            update(Job)
            .where(Job.batch_id == batch_id)
            .values(updated_at=Job.updated_at)
            .returning(Job.auto_deadline_at)
            .execution_options(synchronize_session=False)
        )
    else:
        deadline = await db.scalar(
            select(Job.auto_deadline_at)
            .where(Job.batch_id == batch_id)
            .with_for_update()
        )
    return observe_job_deadline(db.sync_session, batch_id, deadline)


async def lock_claim(
    db: AsyncSession,
    batch_id: int,
    token: str | None = None,
    *,
    phase: str = CLAIMED,
    allow_legacy: bool = True,
) -> bool:
    """Serialize settlement with the expiry sweep, including on SQLite."""
    token = token or active_claim(batch_id)
    if not token:
        return (
            allow_legacy
            and await db.scalar(select(Job.batch_id).where(Job.batch_id == batch_id))
            is None
        )
    await _lock_job(db, batch_id)
    deadline = await db.scalar(
        select(Job.expires_at).where(
            Job.batch_id == batch_id, Job.claim_token == token, Job.phase == phase
        )
    )
    return deadline is not None and ensure_utc(deadline) > utcnow()


def stage_job(
    db: AsyncSession,
    batch_id: int,
    run_id: str,
    *,
    auto_rate_limit_enabled: bool = False,
    auto_deadline_at: datetime | None = None,
) -> str:
    """Stage once in the same transaction as the approval, members and optional cursor."""
    ticket = uuid4().hex
    handoff = utcnow() + HANDOFF
    auto_deadline_at = ensure_utc(auto_deadline_at)
    db.add(
        Job(
            batch_id=batch_id,
            run_id=run_id,
            phase=READY,
            claim_token=ticket,
            expires_at=min(handoff, auto_deadline_at) if auto_deadline_at else handoff,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
            auto_deadline_at=auto_deadline_at,
        )
    )
    return ticket


def _running(*, allow_abort: bool):
    filters = [PushBatch.id == Job.batch_id, PushBatch.status == BATCH_STATUS_RUNNING]
    if not allow_abort:
        filters.append(PushBatch.abort_requested.is_(False))
    return exists(select(PushBatch.id).where(*filters).correlate(Job))


def predecessor_query(bid, now: datetime, *, run_id: str | None = None):
    """The most recent overlapping automatic plan, if this ticket may wait."""
    batch = aliased(PushBatch)
    parent = aliased(Job)
    source = aliased(PushQueueItem)
    member = aliased(PushPlanTarget)
    target = aliased(PushQueueTarget)
    predecessor = aliased(PushBatch)
    same_source = (
        select(predecessor.finished_at)
        .select_from(Job)
        .join(batch, batch.id == Job.batch_id)
        .join(PushPlanTarget, PushPlanTarget.batch_id == Job.batch_id)
        .join(PushQueueTarget, PushQueueTarget.id == PushPlanTarget.target_pk)
        .join(PushQueueItem, PushQueueItem.id == PushQueueTarget.item_id)
        .join(
            source,
            and_(
                source.source_plugin == PushQueueItem.source_plugin,
                source.source_key == PushQueueItem.source_key,
            ),
        )
        .join(target, target.item_id == source.id)
        .join(member, member.target_pk == target.id)
        .join(parent, parent.batch_id == member.batch_id)
        .join(predecessor, predecessor.id == parent.batch_id)
        .where(
            Job.batch_id == bid,
            Job.phase == READY,
            before_deadline(now),
            Job.expires_at <= now,
            batch.trigger_mode == TRIGGER_MODE_AUTO,
            batch.abort_requested.is_(False),
            parent.run_id == Job.run_id,
            parent.batch_id < Job.batch_id,
            predecessor.trigger_mode == TRIGGER_MODE_AUTO,
            predecessor.started_at.is_not(None),
            or_(
                and_(parent.phase == CLAIMED, recovery_deadline(parent) > now),
                and_(
                    parent.phase == CLOSED,
                    predecessor.finished_at >= Job.created_at,
                    predecessor.finished_at > now - HANDOFF,
                ),
            ),
        )
        .order_by(parent.batch_id.desc())
        .limit(1)
    )
    if run_id:
        same_source = same_source.where(Job.run_id == run_id)
    return same_source


async def _awaiting_predecessor(
    db: AsyncSession, bid: int, now: datetime, *, run_id: str | None = None
) -> bool:
    """An ordered producer can hand off only after its previous worker returns.

    Extend an expired ready ticket only on durable evidence of an overlapping
    earlier automatic job for this exact source. Never revive a claimed job.
    """
    row = (await db.execute(predecessor_query(bid, now, run_id=run_id))).first()
    if not row:
        return False
    until = (ensure_utc(row[0]) or now) + HANDOFF
    result = await db.execute(
        update(Job)
        .where(
            Job.batch_id == bid,
            Job.phase == READY,
            Job.expires_at <= now,
            before_deadline(now),
        )
        .values(
            expires_at=case(
                (Job.auto_deadline_at < until, Job.auto_deadline_at), else_=until
            ),
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def take_job(
    db: AsyncSession,
    batch_id: int,
    run_id: str,
    owner_id: str,
    *,
    ticket: str | None = None,
) -> Claim | None:
    """Only an unstarted job from this process can become sendable."""
    deadline = await _lock_job(db, batch_id)
    now = utcnow()
    claim = Claim(batch_id, uuid4().hex, owner_id, CLAIMED, now + LEASE, deadline)
    filters = [
        Job.batch_id == batch_id,
        Job.run_id == run_id,
        Job.phase == READY,
        before_deadline(now),
        Job.expires_at > now,
        _running(allow_abort=False),
    ]
    if ticket is not None:
        filters.append(Job.claim_token == ticket)
    take = (
        update(Job)
        .where(*filters)
        .values(
            phase=CLAIMED,
            owner_id=owner_id,
            claim_token=claim.token,
            expires_at=now + LEASE,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if (await db.execute(take)).rowcount != 1:
        if (
            not await _awaiting_predecessor(db, batch_id, now, run_id=run_id)
            or (await db.execute(take)).rowcount != 1
        ):
            return None
    updated = await db.execute(
        update(PushBatch)
        .where(
            PushBatch.id == batch_id,
            PushBatch.status == BATCH_STATUS_RUNNING,
            PushBatch.started_at.is_(None),
            PushBatch.abort_requested.is_(False),
        )
        .values(started_at=now, updated_at=now)
    )
    if updated.rowcount != 1:
        # An abort racing the claim may only produce a reconciliation candidate.
        await retire_claim(db, claim)
        return None
    return claim


def plan_channels(batch_id):
    """Only approved, still-owned recipients can keep a channel in the plan."""
    return (
        select(PushQueueTarget.channel, PushPlanTarget.epoch)
        .select_from(PushPlanTarget)
        .join(PushQueueTarget, PushQueueTarget.id == PushPlanTarget.target_pk)
        .where(
            PushPlanTarget.batch_id == batch_id,
            PushQueueTarget.owner_batch_id == batch_id,
            PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
        )
    )


async def renew(db: AsyncSession, claim: Claim) -> Claim | None:
    """Publish the new local deadline only after the caller commits."""
    deadline = await _lock_job(db, claim.batch_id)
    online = (
        plan_channels(Job.batch_id)
        .join(PushChannelState, PushChannelState.channel == PushQueueTarget.channel)
        .where(
            PushChannelState.available.is_(True),
            PushChannelState.epoch == PushPlanTarget.epoch,
        )
        .correlate(Job)
        .exists()
    )
    now = utcnow()
    result = await db.execute(
        update(Job)
        .where(
            _owned(claim.batch_id, claim.token, claim.phase, now),
            recovery_deadline() > now,
            # A stopped worker may only extend the lease to drain a reservation.
            or_(and_(_running(allow_abort=False), online), pending_receipt()),
            Job.owner_id == claim.owner_id,
        )
        .values(expires_at=now + LEASE, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    return (
        replace(claim, expires_at=now + LEASE, auto_deadline_at=deadline)
        if result.rowcount == 1
        else None
    )


async def retire_claim(db: AsyncSession, claim: Claim) -> None:
    """The owner has stopped. Expose the job for settlement without permitting sends."""
    await db.execute(
        update(Job)
        .where(
            Job.batch_id == claim.batch_id,
            Job.claim_token == claim.token,
            Job.owner_id == claim.owner_id,
            Job.phase == claim.phase,
        )
        .values(expires_at=utcnow())
    )


async def take_for_recovery(
    db: AsyncSession,
    batch_id: int,
    owner_id: str,
    *,
    cancel_ready: bool = False,
    live_token: str | None = None,
    run_id: str | None = None,
) -> Claim | None:
    """Atomically fence the old worker. An unexpired running job cannot be taken."""
    await _lock_job(db, batch_id)
    now = utcnow()
    claim = Claim(batch_id, uuid4().hex, owner_id, SETTLING, now + LEASE)
    if not cancel_ready and await _awaiting_predecessor(
        db, batch_id, now, run_id=run_id
    ):
        return None
    # A local handler may already have written the part receipt but still
    # owe its final disposition. Only expiry of its lease allows a takeover.
    due = recovery_deadline() <= now
    if live_token is not None:
        due = and_(
            due,
            or_(
                Job.phase != CLAIMED,
                Job.claim_token != live_token,
                Job.expires_at <= now,
            ),
        )
    allowed = [due]
    if cancel_ready:
        ready = Job.phase == READY
        if run_id is not None:
            ready = and_(ready, Job.run_id == run_id)
        allowed.append(ready)
    result = await db.execute(
        update(Job)
        .where(
            Job.batch_id == batch_id,
            Job.phase.in_((READY, CLAIMED, SETTLING)),
            or_(*allowed),
            _running(allow_abort=True),
        )
        .values(
            phase=SETTLING,
            owner_id=owner_id,
            claim_token=claim.token,
            expires_at=now + LEASE,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    return claim if result.rowcount == 1 else None


async def close_jobs(db: AsyncSession, batch_ids: Iterable[int] | None = None) -> None:
    stmt = update(Job).where(Job.phase != CLOSED)
    if batch_ids is not None:
        batch_ids = tuple(batch_ids)
        stmt = stmt.where(Job.batch_id.in_(batch_ids))
    await db.execute(
        stmt.values(
            phase=CLOSED,
            owner_id=None,
            claim_token=None,
            expires_at=None,
            updated_at=utcnow(),
        )
    )
    retire_reservations(db, batch_ids)


async def due_jobs(
    db: AsyncSession,
    run_id: str,
    *,
    shutdown: bool = False,
    limit: int = 100,
    after_id: int = 0,
) -> list[int]:
    """Inspect the bounded, indexed recovery queue. No timeout grants a new send."""
    due = [recovery_deadline() <= utcnow()]
    if shutdown:
        due.append(and_(Job.phase == READY, Job.run_id == run_id))
    return list(
        await db.scalars(
            select(Job.batch_id)
            .where(
                Job.phase.in_((READY, CLAIMED, SETTLING)),
                Job.batch_id > after_id,
                or_(*due),
                _running(allow_abort=True),
            )
            .order_by(Job.batch_id)
            .limit(limit)
        )
    )


def queue_clock():
    """The source clock for filtering, approval and execution of a queue item."""
    item = PushQueueItem
    return case(
        (item.event_type == EVENT_TYPE_PINNED, item.observed_at),
        else_=item.event_time,
    )


async def plan_items(db: AsyncSession, batch_id: int) -> list[int]:
    """Only members explicitly approved in the persisted plan, never a caller's list."""
    clock = queue_clock()

    ids = (
        select(PushQueueTarget.item_id)
        .join(PushPlanTarget, PushPlanTarget.target_pk == PushQueueTarget.id)
        .where(PushPlanTarget.batch_id == batch_id)
    )
    return list(
        await db.scalars(
            select(PushQueueItem.id)
            .where(PushQueueItem.id.in_(ids))
            .order_by(
                clock.is_not(None),
                func.coalesce(clock, PushQueueItem.observed_at),
                PushQueueItem.id,
            )
        )
    )
