"""Reconcile interrupted plans in one transaction, never resuming delivery."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from shared.db.models import (
    PushBatch,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.outbox import SETTLING, close_jobs, lock_claim
from shared.push.settlement import counted_outcome, settle_batch, settle_page
from shared.push.types import (
    ACTION_EXPIRE,
    ACTION_PUSH,
    ACTION_RELEASE,
    BATCH_STATUS_RUNNING,
    OUTCOME_EXPIRED,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_SENDING,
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
        owned, PushQueueItem.id.in_(plans.with_only_columns(PushQueueTarget.item_id))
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
        yield items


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
    stop = "channel_lost" if channels_lost else "interrupted"
    if deadline_reached and not channels_lost:
        stop = "deadline"
    reverted = 0
    async for items in _item_pages(db, batch_id, page_size):
        reverted += await settle_page(
            store,
            db,
            items,
            batches,
            outcomes,
            now,
            stop=stop,
            recovery=True,
            startup=batch_id is None,
        )
    aborted = 0
    for bid, batch in batches.items():
        if settle_batch(
            batch,
            [outcome or OUTCOME_EXPIRED for outcome in outcomes[bid].values()],
            now,
            reason=f"{cause}，未完成且仍有效的项目已回到待发送队列",
        ):
            aborted += 1
    await db.flush()
    return reverted, aborted
