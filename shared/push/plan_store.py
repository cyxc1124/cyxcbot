"""Fixed plan membership. All writes use the caller's short transaction."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushChannelState,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    SystemSetting,
)
from shared.push.outbox import active_claim, claim_is_current
from shared.push.permit import invalidate, live_recipient
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    BATCH_STATUS_RUNNING,
    CHANNEL_ONEBOT,
    PLUGIN_LIVE_MONITOR,
    PLUGIN_X_MONITOR,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_SENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_UNCERTAIN,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
)


def owns_item(batch_id: int):
    return and_(
        claim_is_current(batch_id),
        exists(
            select(PushQueueTarget.id).where(
                PushQueueTarget.item_id == PushQueueItem.id,
                PushQueueTarget.owner_batch_id == batch_id,
            )
        ),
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
    epochs: dict[str, int],
    recipients: set[tuple[str, str]] | None,
    *,
    allow_uncertain: bool,
) -> bool:
    """Never expand a committed batch when another channel queues the same event."""
    selected = [
        t
        for t in item.targets
        if pending_for_admin(t)
        and t.channel in epochs
        and (recipients is None or (t.target_type, t.target_id) in recipients)
        and (allow_uncertain or t.status != TARGET_STATUS_UNCERTAIN)
    ]
    if not selected:
        return False
    if item.source_plugin == PLUGIN_LIVE_MONITOR:
        for target in selected:
            member = f"{target.target_type}:{target.target_id}"
            invalidate(
                db,
                live_member=live_recipient(
                    item.source_key, item.event_type, item.event_id, member
                ),
            )
    uncertain = [t for t in selected if t.status == TARGET_STATUS_UNCERTAIN]
    if uncertain:
        # Import the unresolved legacy body before a prefix attempt can hide it.
        from shared.push.receipts import bind_legacy_unknown

        await bind_legacy_unknown(db, batch_id, uncertain)
    # Old X snapshots carry a renderer hint even for recipients never
    # attempted. Keep it for partial/unknown deliveries and all fixed plans.
    legacy = {
        t.id
        for t in selected
        if item.source_plugin == PLUGIN_X_MONITOR
        and t.plan_fingerprint
        and not t.plan_fingerprint.startswith("ob:")
        and not t.part_progress
        and t.status != TARGET_STATUS_UNCERTAIN
    }
    if legacy:
        sealed = set(
            await db.scalars(
                select(PushPlanTarget.target_pk).where(
                    PushPlanTarget.target_pk.in_(legacy)
                )
            )
        )
        for t in selected:
            if t.id in legacy and t.id not in sealed:
                t.plan_fingerprint = ""
    for t in selected:
        db.add(
            PushPlanTarget(
                batch_id=batch_id,
                target_pk=t.id,
                epoch=epochs[t.channel],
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


def can_restore_onebot(batch_id: int, previous: str):
    """Only a new manual plan can replace a never-delivered OneBot body."""
    t = PushQueueTarget
    return and_(
        t.channel == CHANNEL_ONEBOT,
        t.plan_fingerprint == previous,
        t.status != TARGET_STATUS_UNCERTAIN,
        t.part_progress == 0,
        t.sent_at.is_(None),
        exists(
            select(PushBatch.id).where(
                PushBatch.id == batch_id, PushBatch.trigger_mode == TRIGGER_MODE_MANUAL
            )
        ),
        exists(
            select(PushPlanTarget.target_pk).where(
                PushPlanTarget.target_pk == t.id,
                PushPlanTarget.batch_id != batch_id,
                PushPlanTarget.plan_fingerprint == previous,
                PushPlanTarget.start_part == 0,
            )
        ),
        ~exists(
            select(PushAttempt.id).where(
                PushAttempt.target_pk == t.id,
                or_(
                    PushAttempt.batch_id == batch_id,
                    PushAttempt.status.not_in(("not_sent", "rejected")),
                ),
            )
        ),
    )


def can_submit(batch_id: int, epoch: int | None = None):
    """Re-read the same rights on reservation and at the last pre-transport check."""
    t = PushQueueTarget
    from shared.config.service import get_config_service
    from shared.push.policy import VERSION_KEY

    # The DB may have committed a setting that the driver never acknowledged.
    # The final SELECT must fence even previously claimed plans in that case.
    # During reload we already enforce the strictest observed interval
    # and the persisted cutoff. Only an unseen commit blocks dispatch.
    effective = get_config_service().push_observed_version
    unapplied = (
        exists()
        .where(SystemSetting.key == VERSION_KEY, SystemSetting.value != str(effective))
        .correlate(None)
    )
    plan = PushPlanTarget
    member = (
        select(plan.target_pk)
        .join(PushBatch, PushBatch.id == plan.batch_id)
        .join(PushChannelState, PushChannelState.channel == t.channel)
        .join(PushQueueItem, PushQueueItem.id == t.item_id)
        .where(
            plan.target_pk == t.id,
            plan.batch_id == batch_id,
            plan.stop_reason.is_(None),
            plan.plan_fingerprint == t.plan_fingerprint,
            plan.epoch == PushChannelState.epoch,
            PushChannelState.available.is_(True),
            PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
            PushBatch.status == BATCH_STATUS_RUNNING,
            PushBatch.abort_requested.is_(False),
            or_(PushBatch.trigger_mode != TRIGGER_MODE_AUTO, ~unapplied),
            or_(
                PushBatch.trigger_mode != TRIGGER_MODE_AUTO,
                t.status != TARGET_STATUS_UNCERTAIN,
            ),
        )
        .correlate(t)
    )
    if epoch is not None:
        member = member.where(plan.epoch == epoch)
    return and_(
        t.owner_batch_id == batch_id,
        t.status.in_(SENDABLE_TARGET_STATUSES),
        member.exists(),
        # One approval never authorizes retrying an ambiguous post of its own.
        ~exists(
            select(PushAttempt.id).where(
                PushAttempt.target_pk == t.id,
                PushAttempt.batch_id == batch_id,
                PushAttempt.status == "unknown",
            )
        ),
        claim_is_current(batch_id, for_submission=True),
    )


async def reserve_part(
    db: AsyncSession,
    batch_id: int,
    target_pk: int,
    part: int,
    epoch: int,
    *,
    part_key: str | None = None,
) -> int | None:
    """Persist a single reservation. The caller must return its id with the receipt."""
    t = PushQueueTarget
    filters = [
        can_submit(batch_id, epoch),
        t.id == target_pk,
        t.in_flight_part.is_(None),
        t.part_progress == part,
    ]
    if part_key == "prefix":
        if part != 0:
            return None
        filters.extend(
            [
                t.target_type == "group",
                # X also sends a dedicated OneBot mention before its body.
                exists(
                    select(PushBatch.id).where(
                        PushBatch.id == batch_id, PushBatch.at_all.is_(True)
                    )
                ),
            ]
        )
    else:
        # Old callers did not have a distinct prefix. A dropped prefix shifts
        # the transport cursor only; it never renumbers stored body keys.
        part_key = part_key or f"body:{part}"
        if part > 0 and part_key == f"body:{part - 1}":
            filters.append(t.had_at_all_prefix.is_(True))
        elif part_key == f"body:{part}" and part >= 0:
            if part > 0:
                filters.append(t.had_at_all_prefix.is_(False))
        else:
            return None
    filters.append(
        ~exists(
            select(PushAttempt.id).where(
                PushAttempt.target_pk == target_pk,
                PushAttempt.part_key == part_key,
                PushAttempt.status == "confirmed",
            )
        )
    )
    res = await db.execute(
        update(t)
        .where(*filters)
        .values(in_flight_part=part)
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        return None
    attempt = PushAttempt(
        target_pk=target_pk,
        batch_id=batch_id,
        claim_token=active_claim(batch_id),
        part_key=part_key,
        status="reserved",
    )
    db.add(attempt)
    await db.flush()
    return attempt.id
