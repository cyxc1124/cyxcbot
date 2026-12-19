"""Fixed plan membership. All writes use the caller's short transaction."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    PushBatch,
    PushChannelState,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    BATCH_STATUS_RUNNING,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_SENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_UNCERTAIN,
)


def owns_item(batch_id: int):
    return exists(
        select(PushQueueTarget.id).where(
            PushQueueTarget.item_id == PushQueueItem.id,
            PushQueueTarget.owner_batch_id == batch_id,
        )
    )


def pending_for_admin(target: PushQueueTarget) -> bool:
    return target.owner_batch_id is None and target.status in SENDABLE_TARGET_STATUSES


def active_status(targets: Collection[PushQueueTarget]) -> str | None:
    if any(pending_for_admin(t) for t in targets):
        return QUEUE_STATUS_PENDING
    if any(t.owner_batch_id is not None for t in targets):
        return QUEUE_STATUS_SENDING
    return None


async def freeze_members(
    db: AsyncSession,
    item: PushQueueItem,
    batch_id: int,
    epochs: dict[str, int] | None,
    recipients: set[tuple[str, str]] | None,
    *,
    allow_uncertain: bool,
) -> bool:
    """Never expand a committed batch when another channel queues the same event."""
    selected = [
        t
        for t in item.targets
        if pending_for_admin(t)
        and (recipients is None or (t.target_type, t.target_id) in recipients)
        and (allow_uncertain or t.status != TARGET_STATUS_UNCERTAIN)
    ]
    if not selected:
        return False
    if epochs is None:
        epochs = {
            r.channel: r.epoch
            for r in (await db.scalars(select(PushChannelState))).all()
            if r.available
        }
    for t in selected:
        db.add(
            PushPlanTarget(
                batch_id=batch_id,
                target_pk=t.id,
                epoch=epochs.get(t.channel, -1),
                start_part=t.part_progress,
                approved_version=item.version - 1,
                plan_fingerprint=t.plan_fingerprint,
            )
        )
        t.owner_batch_id = batch_id
    item.status = (
        QUEUE_STATUS_PENDING
        if any(pending_for_admin(t) for t in item.targets)
        else QUEUE_STATUS_QUEUED
    )
    # Kept for older readers only. Ownership is checked per target.
    owners = {t.owner_batch_id for t in item.targets if t.owner_batch_id is not None}
    item.current_batch_id = batch_id if len(owners) == 1 else None
    return True


async def reserve_part(
    db: AsyncSession, batch_id: int, target_pk: int, part: int, epoch: int
) -> bool:
    """Durable pre-send boundary. A crash after this point leaves an unknown receipt."""
    member = exists(
        select(PushPlanTarget.target_pk)
        .join(PushBatch, PushBatch.id == PushPlanTarget.batch_id)
        .join(PushChannelState, PushChannelState.channel == PushQueueTarget.channel)
        .join(PushQueueItem, PushQueueItem.id == PushQueueTarget.item_id)
        .where(
            PushPlanTarget.target_pk == PushQueueTarget.id,
            PushPlanTarget.batch_id == batch_id,
            PushPlanTarget.epoch == epoch,
            PushChannelState.epoch == epoch,
            PushChannelState.available.is_(True),
            PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
            PushBatch.status == BATCH_STATUS_RUNNING,
            PushBatch.abort_requested.is_(False),
        )
        .correlate(PushQueueTarget)
    )
    res = await db.execute(
        update(PushQueueTarget)
        .where(
            PushQueueTarget.id == target_pk,
            PushQueueTarget.owner_batch_id == batch_id,
            PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
            PushQueueTarget.in_flight_part.is_(None),
            PushQueueTarget.part_progress == part,
            member,
        )
        .values(in_flight_part=part)
        .execution_options(synchronize_session=False)
    )
    return res.rowcount == 1
