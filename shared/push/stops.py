"""First witnessed stop of each fixed plan member."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import ColumnElement, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueTarget,
)
from shared.push.channel_state import (
    ChannelAvailabilityService,
    get_channel_availability_service,
)
from shared.push.policy import effective_deadline
from shared.push.types import BATCH_STATUS_RUNNING, ensure_utc


def remember_stop(
    plan: PushPlanTarget,
    reason: str | None,
    at: datetime,
    *,
    deadline: datetime | None,
    lost_at: datetime | None,
) -> None:
    """Compare event times under the plan lock, including a still-committing disconnect."""
    if deadline is not None:
        deadline = effective_deadline(plan.batch_id, deadline)
        if reason == "deadline":
            at = deadline
    if lost_at is not None and (reason is None or lost_at <= at):
        reason, at = "channel_lost", lost_at
    if deadline is not None and deadline <= at:
        reason, at = "deadline", deadline
    if reason and (
        not plan.stop_reason
        or (plan.stopped_at is not None and at < ensure_utc(plan.stopped_at))
    ):
        plan.stop_reason, plan.stopped_at = reason, at


async def record_stop(
    db: AsyncSession,
    batch_id: int | None,
    reason: str,
    *,
    item_id: int | None = None,
    target_pk: int | None = None,
    target_pks: Collection[int] | None = None,
    disconnected: tuple[str, int] | None = None,
    now: datetime | None = None,
    channel_service: ChannelAvailabilityService | None = None,
) -> None:
    """Never treat an earlier plan for the same target as its current owner."""
    at = ensure_utc(now) or utcnow()
    p, t = PushPlanTarget, PushQueueTarget
    owners = (
        select(t.owner_batch_id, t.id)
        .where(t.owner_batch_id.is_not(None))
        .correlate(None)
    )
    if batch_id is not None:
        owners = owners.where(t.owner_batch_id == batch_id)
    elif target_pks is None and disconnected is None:
        raise ValueError("缺少推送停止范围")
    if item_id is not None:
        owners = owners.where(t.item_id == item_id)
    if target_pk is not None:
        owners = owners.where(t.id == target_pk)
    if target_pks is not None:
        owners = owners.where(t.id.in_(target_pks))
    if disconnected is not None:
        channel, epoch = disconnected
        owners = owners.where(
            t.channel == channel,
            t.owner_batch_id.in_(
                select(PushBatch.id).where(PushBatch.status == BATCH_STATUS_RUNNING)
            ),
        )
    keys = tuple_(p.batch_id, p.target_pk).in_(owners)
    if disconnected is not None:
        keys &= p.epoch == epoch
    await _record_matching(db, keys, reason, at, channel_service)


async def record_batch_abort(
    db: AsyncSession,
    batch_id: int,
    requested_at: datetime,
    *,
    channel_service: ChannelAvailabilityService,
) -> None:
    """Called only after accepting an abort, in that same transaction."""
    p, t = PushPlanTarget, PushQueueTarget
    owned = select(t.id).where(t.owner_batch_id == batch_id).correlate(None)
    # Expiry can release the target while the abort waits for its first lock.
    # A later stop in this plan proves it was still owned at request time.
    # Only correct that fixed plan, never the target or a subsequent plan.
    keys = (p.batch_id == batch_id) & (
        p.target_pk.in_(owned) | (p.stopped_at > requested_at)
    )
    await _record_matching(db, keys, "aborted", requested_at, channel_service)


async def _record_matching(
    db: AsyncSession,
    keys: ColumnElement[bool],
    reason: str,
    at: datetime,
    channel_service: ChannelAvailabilityService | None,
) -> None:
    p, t, job = PushPlanTarget, PushQueueTarget, PushDispatchJob
    if db.get_bind().dialect.name == "postgresql":
        # A concurrent settlement can clear ownership while this statement
        # waits for a member lock. Recheck it in a fresh READ COMMITTED snapshot.
        await db.execute(
            select(p.batch_id, p.target_pk)
            .where(keys)
            .order_by(p.batch_id, p.target_pk)
            .with_for_update()
        )
    members = await db.execute(
        select(p, t.channel, job.auto_deadline_at)
        .join(t, t.id == p.target_pk)
        .outerjoin(job, job.batch_id == p.batch_id)
        .where(keys)
        .order_by(p.batch_id, p.target_pk)
        .with_for_update(of=p)
        .execution_options(populate_existing=True)
    )
    channels = channel_service or get_channel_availability_service()
    for plan, name, deadline in members:
        remember_stop(
            plan,
            reason,
            at,
            deadline=ensure_utc(deadline),
            lost_at=channels.lost_at(name, plan.epoch),
        )
