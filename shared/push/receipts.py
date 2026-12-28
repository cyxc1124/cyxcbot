"""Transport facts and the resumable cursor share the caller's short transaction."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from itertools import batched

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.channel_state import ChannelAvailabilityService
from shared.push.outbox import active_claim, claim_is_current, lock_claim
from shared.push.permit import LocalReservation, invalidate, live_recipient
from shared.push.stops import record_stop
from shared.push.tasks import finish_handoff
from shared.push.types import (
    PLUGIN_LIVE_MONITOR,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_SKIPPED,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    ensure_utc,
)


class StaleReceiptError(ValueError):
    """Reject the whole receipt transaction, including its recipient clock."""


async def interrupt_attempts(
    db: AsyncSession, batch_id: int, target_pks: Collection[int]
) -> dict[int, str]:
    """Resolve outstanding attempts under the job lock, including clock-only repairs."""
    facts = {}
    a = PushAttempt
    for page in batched(target_pks, 400):
        latest = (
            select(func.max(a.id))
            .where(a.batch_id == batch_id, a.target_pk.in_(page))
            .group_by(a.target_pk)
        )
        for attempt in await db.scalars(
            select(a)
            .where(a.id.in_(latest))
            .with_for_update()
            .execution_options(populate_existing=True)
        ):
            if attempt.status == "reserved":
                unused = (
                    attempt.claim_token
                    and LocalReservation(
                        batch_id, attempt.target_pk, attempt.claim_token, attempt.id
                    ).pending()
                )
                attempt.status = "not_sent" if unused else "unknown"
            facts[attempt.target_pk] = attempt.status
    return facts


def reservation(batch_id: int, attempt_id: int):
    return exists(
        select(PushAttempt.id).where(
            PushAttempt.id == attempt_id,
            PushAttempt.target_pk == PushQueueTarget.id,
            PushAttempt.batch_id == batch_id,
            PushAttempt.claim_token == active_claim(batch_id),
            PushAttempt.status == "reserved",
        )
    )


async def recorded_receipt(
    db: AsyncSession,
    batch_id: int,
    target_pk: int,
    attempt_id: int,
    part_key: str,
    result: str,
) -> bool:
    """Verify the outcome of a specific transaction whose COMMIT reply was lost."""
    a, t = PushAttempt, PushQueueTarget
    # Only the current worker can resume. Never let a previous attempt stand
    # in for a new reservation, even if both used the same body part.
    latest = (
        select(func.max(a.id))
        .where(a.target_pk == target_pk)
        .correlate(None)
        .scalar_subquery()
    )
    return (
        await db.scalar(
            select(a.id)
            .join(t, t.id == a.target_pk)
            .where(
                a.id == attempt_id,
                a.id == latest,
                a.target_pk == target_pk,
                a.batch_id == batch_id,
                a.claim_token == active_claim(batch_id),
                a.part_key == part_key,
                a.status == result,
                t.owner_batch_id == batch_id,
                t.in_flight_part.is_(None),
                claim_is_current(batch_id, allow_legacy=False),
            )
        )
        is not None
    )


async def _lock_target(
    db,
    item_id,
    target_type,
    target_id,
    batch_id,
    *,
    strict,
    allow_unsubscribed=False,
    observed_stop=None,
):
    """Serialize with settlement even on SQLite, where SELECT FOR UPDATE is ignored."""
    t = PushQueueTarget
    filters = [
        t.item_id == item_id,
        t.target_type == target_type,
        t.target_id == target_id,
    ]
    if batch_id is not None:
        if active_claim(batch_id):
            lock = lock_claim(db, batch_id)
            if db.get_bind().dialect.name == "sqlite":
                # aiosqlite cannot interrupt a queued writer. Let it acquire or
                # time out before cancellation rolls this transaction back.
                lock = finish_handoff(lock)
            if not await lock:
                raise StaleReceiptError("执行权已失效")
        filters.extend([t.owner_batch_id == batch_id, claim_is_current(batch_id)])
    else:
        # Lock in the same order as approval (item before target). SQLite
        # serializes writers with the UPDATE below.
        if db.get_bind().dialect.name != "sqlite":
            await db.scalar(
                select(PushQueueItem.id)
                .where(PushQueueItem.id == item_id)
                .with_for_update()
            )
        # Local legacy imports may only touch rows outside the durable dispatcher.
        filters.append(
            ~exists(
                select(PushDispatchJob.batch_id).where(
                    PushDispatchJob.batch_id == t.owner_batch_id
                )
            )
        )
    if db.get_bind().dialect.name == "sqlite" and (
        batch_id is None or active_claim(batch_id) is None
    ):
        # Managed jobs already hold the SQLite writer lock through lock_claim.
        await db.execute(
            update(t)
            .where(*filters)
            .values(updated_at=t.updated_at)
            .execution_options(synchronize_session=False)
        )
    target = await db.scalar(
        select(t)
        .where(*filters)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target is None and strict:
        raise StaleReceiptError("目标已不属于本次执行")
    if (
        target is not None
        and target.status not in SENDABLE_TARGET_STATUSES
        and not (allow_unsubscribed and target.status == TARGET_STATUS_UNSUBSCRIBED)
        and not (
            observed_stop is not None
            and (
                (
                    target.status == TARGET_STATUS_SENT
                    and target.sent_at is not None
                    and ensure_utc(target.sent_at) >= observed_stop
                )
                or (
                    target.status == TARGET_STATUS_REJECTED
                    and ensure_utc(target.updated_at) >= observed_stop
                )
            )
        )
        and not (
            target.status
            in (TARGET_STATUS_UNSUBSCRIBED, TARGET_STATUS_SKIPPED, TARGET_STATUS_SENT)
            and target.in_flight_part is not None
        )
    ):
        return None
    # Managed writes already own a frozen member. Standalone imports do not
    # have a claim to retire a concurrently prepared legacy live handoff.
    if target is not None and target.owner_batch_id is None:
        item = await db.get(PushQueueItem, item_id)
        if item is not None and item.source_plugin == PLUGIN_LIVE_MONITOR:
            invalidate(
                db,
                live_member=live_recipient(
                    item.source_key,
                    item.event_type,
                    item.event_id,
                    f"{target_type}:{target_id}",
                ),
            )
    return target


async def _invalidate_stale_confirmation(db, target):
    if target.owner_batch_id is None and db.is_modified(target):
        await db.execute(
            update(PushQueueItem)
            .where(PushQueueItem.id == target.item_id)
            .values(version=PushQueueItem.version + 1, updated_at=utcnow())
        )


def _body_key(t):
    return f"body:{t.part_progress - int(t.had_at_all_prefix and t.part_progress > 0)}"


async def mark_import_conflict(db: AsyncSession, target: PushQueueTarget) -> None:
    attempt = await db.scalar(
        select(PushAttempt.id).where(
            PushAttempt.target_pk == target.id,
            PushAttempt.batch_id == target.owner_batch_id,
            PushAttempt.status == "reserved",
        )
    )
    if attempt is None:
        return
    key = f"reservation:{attempt}"
    if not await db.scalar(
        select(PushAttempt.id).where(
            PushAttempt.target_pk == target.id,
            PushAttempt.batch_id == 0,
            PushAttempt.part_key == key,
        )
    ):
        db.add(
            PushAttempt(
                batch_id=0, target_pk=target.id, part_key=key, status="legacy_conflict"
            )
        )


async def bind_legacy_unknown(
    db: AsyncSession, batch_id: int, targets: list[PushQueueTarget]
) -> None:
    for page in batched(targets, 400):
        tracked = set(
            await db.scalars(
                select(PushAttempt.target_pk)
                .where(
                    PushAttempt.target_pk.in_([t.id for t in page]),
                    PushAttempt.status.in_(("unknown", "legacy_unknown")),
                )
                .distinct()
            )
        )
        for target in page:
            if target.id not in tracked:
                db.add(
                    PushAttempt(
                        target_pk=target.id,
                        # No dispatch batch exists for imported evidence. Do
                        # not attribute it to the approval that first bound it.
                        batch_id=0,
                        part_key=_body_key(target),
                        status="legacy_unknown",
                    )
                )


async def _finish_attempt(db, target, batch_id, attempt_id, result):
    """Only the worker that reserved this exact request may record a response."""
    token = active_claim(batch_id)
    filters = [
        PushAttempt.target_pk == target.id,
        PushAttempt.batch_id == batch_id,
        PushAttempt.claim_token == token,
        PushAttempt.status == "reserved",
    ]
    if attempt_id is not None:
        filters.append(PushAttempt.id == attempt_id)
    elif token is not None:
        raise StaleReceiptError("回执缺少尝试编号")
    attempt = await db.scalar(
        select(PushAttempt)
        .where(*filters)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if attempt is None:
        raise StaleReceiptError("尝试已结算或执行权已变更")
    attempt.status = result
    return attempt.part_key


async def discard_unsubmitted(
    db: AsyncSession, batch_id: int, target: PushQueueTarget, attempt_id: int
) -> None:
    """Reconcile an interrupted reservation before it has issued a send permit."""
    current = await _lock_target(
        db, target.item_id, target.target_type, target.target_id, batch_id, strict=True
    )
    if current is None or current.in_flight_part is None:
        # The transaction rolled back, or a previous cleanup already committed.
        return
    await _finish_attempt(db, current, batch_id, attempt_id, "not_sent")
    current.in_flight_part = None


async def _unknown_parts(db, target):
    # Rejections, local cancellation and missing media never resolve an earlier
    # ambiguous post. Only a confirmation for the same stable key may do so.
    facts = await db.execute(
        select(PushAttempt.part_key, PushAttempt.status)
        .where(
            PushAttempt.target_pk == target.id,
            PushAttempt.status.in_(("unknown", "legacy_unknown", "confirmed")),
        )
        .order_by(PushAttempt.id)
    )
    unknown = set()
    for key, status in facts:
        if status in ("unknown", "legacy_unknown"):
            unknown.add(key)
        else:
            unknown.discard(key)
    return unknown


def _set_plan(t, total_parts, fingerprint, prefix):
    if total_parts is not None:
        t.total_parts = total_parts
    if fingerprint is not None:
        if t.plan_fingerprint and t.plan_fingerprint != fingerprint:
            raise StaleReceiptError("分段计划已变化")
        t.plan_fingerprint = fingerprint
    if prefix is not None:
        t.had_at_all_prefix = prefix


async def checkpoint(
    db: AsyncSession,
    item_id: int,
    target_type: str,
    target_id: str,
    *,
    batch_id: int | None,
    attempt_id: int | None,
    receipt: str | None,
    part_key: str | None,
    part_progress: int,
    total_parts: int | None,
    plan_fingerprint: str | None,
    had_at_all_prefix: bool | None,
    keep_in_flight: bool,
    body_acknowledged: bool,
    rejection_reason: str | None = None,
    terminal_rejected: bool = False,
) -> int | None:
    """Return the new attempt id for a missing part, which has no reservation."""
    missing_id = None
    token = active_claim(batch_id) if batch_id is not None else None
    strict = attempt_id is not None or receipt is not None or token is not None
    t = await _lock_target(db, item_id, target_type, target_id, batch_id, strict=strict)
    if t is None:
        if attempt_id is not None:
            raise StaleReceiptError("目标已结算")
        return
    if receipt is None:
        if strict:
            raise StaleReceiptError("分段回执缺少结果")
        if t.part_progress > part_progress:
            return
        if t.in_flight_part is not None:
            receipt = "confirmed" if part_progress > t.part_progress else "not_sent"
        else:
            receipt = "standalone"
    if receipt not in ("confirmed", "rejected", "not_sent", "missing", "standalone"):
        raise ValueError("无效的分段结果")
    if token and receipt == "standalone":
        raise StaleReceiptError("受管投递必须提供分段回执")
    if keep_in_flight and not (
        batch_id
        and (
            (receipt == "confirmed" and part_progress >= 1)
            or (receipt == "rejected" and part_progress == t.part_progress)
        )
    ):
        raise ValueError("保留在途标记需要有效批次和明确的分段回执")
    was_unknown = t.status == TARGET_STATUS_UNCERTAIN
    if receipt in ("confirmed", "rejected", "not_sent"):
        if (
            t.in_flight_part is None
            or batch_id is None
            or (strict and attempt_id is None)
        ):
            raise StaleReceiptError("找不到对应的在途请求")
        unknown = (
            await _unknown_parts(db, t)
            if was_unknown and receipt == "confirmed"
            else set()
        )
        key = await _finish_attempt(db, t, batch_id, attempt_id, receipt)
        if part_key is not None and key != part_key:
            raise StaleReceiptError("回执分段不匹配")
        if receipt == "rejected":
            # Persist the refusal even before the handler returns. A previous
            # unknown or imported success keeps its independent queue status.
            if not keep_in_flight:
                t.in_flight_part = None
            await db.execute(
                update(PushPlanTarget)
                .where(
                    PushPlanTarget.batch_id == batch_id,
                    PushPlanTarget.target_pk == t.id,
                )
                .values(
                    failure_reason=rejection_reason,
                    terminal_rejected=terminal_rejected,
                )
            )
            if t.status in SENDABLE_TARGET_STATUSES and not was_unknown:
                # The source coroutine may be cancelled during COMMIT. Persist
                # the protocol's final decision with the attempt and clock.
                t.status = (
                    TARGET_STATUS_REJECTED
                    if terminal_rejected
                    else TARGET_STATUS_FAILED
                )
                t.last_error = rejection_reason or "平台已拒绝本次发送"
            return
        t.in_flight_part = part_progress - 1 if keep_in_flight else None
        if receipt != "confirmed":
            return
        body_acknowledged = key != "prefix"
        # A newly approved retry without an optional mention settles the body
        # independently. Its earlier unknown prefix stays in the attempt log.
        if was_unknown and body_acknowledged and had_at_all_prefix is False:
            unknown.discard("prefix")
        # Old databases have a cursor but no attempts. Only the body at
        # that cursor can resolve the legacy unknown, never a new prefix.
        # A late intermediate checkpoint cannot clear a conflicting offset.
        # A real final body confirmation leaves no remaining offset to protect.
        final_body = body_acknowledged and total_parts and part_progress == total_parts
        independent_conflict = (
            not final_body
            and was_unknown
            and attempt_id is not None
            and await db.scalar(
                select(PushAttempt.id).where(
                    PushAttempt.target_pk == t.id,
                    PushAttempt.batch_id == 0,
                    PushAttempt.part_key == f"reservation:{attempt_id}",
                    PushAttempt.status == "legacy_conflict",
                )
            )
        )
        if (
            was_unknown
            and not independent_conflict
            and (unknown == {key} or (not unknown and key == _body_key(t)))
        ):
            t.status = TARGET_STATUS_PENDING
            t.last_error = None
        if strict:
            prefix = (
                t.had_at_all_prefix if had_at_all_prefix is None else had_at_all_prefix
            )
            if key == "prefix":
                if not prefix or part_progress != 1:
                    raise StaleReceiptError("提醒前缀回执不匹配")
            elif key != f"body:{part_progress - 1 - int(prefix)}":
                raise StaleReceiptError("正文回执不匹配")
    else:
        if attempt_id is not None or t.in_flight_part is not None:
            raise StaleReceiptError("不能以进度覆盖在途请求")
        if receipt == "missing":
            prefix = (
                t.had_at_all_prefix if had_at_all_prefix is None else had_at_all_prefix
            )
            if (
                batch_id is None
                or part_key != _body_key(t)
                or part_key != f"body:{part_progress - 1 - int(prefix)}"
            ):
                raise StaleReceiptError("缺失素材与当前分段不匹配")
            missing = PushAttempt(
                target_pk=t.id,
                batch_id=batch_id,
                claim_token=token,
                part_key=part_key,
                status="missing",
            )
            db.add(missing)
            await db.flush()
            missing_id = missing.id
            # Do not skip an unknown post. A later manual retry must still be
            # able to reach it after the source media becomes available again.
            bound = total_parts
            if bound is None and t.total_parts is not None:
                shift = int(prefix) - int(t.had_at_all_prefix) if t.part_progress else 0
                bound = t.total_parts + shift
            if was_unknown or bound is None or part_progress >= bound:
                # Nothing follows a missing tail. Leave it reachable when the
                # original media is restored, even if the caption was received.
                return missing_id
        elif was_unknown:
            return
    _set_plan(t, total_parts, plan_fingerprint, had_at_all_prefix)
    t.part_progress = part_progress
    if (
        receipt == "confirmed"
        and t.status == TARGET_STATUS_FAILED
        and part_progress != total_parts
    ):
        # An automatic retry can advance past a failed part within one plan.
        # A later interruption then concerns the remaining body.
        await db.execute(
            update(PushPlanTarget)
            .where(
                PushPlanTarget.batch_id == batch_id,
                PushPlanTarget.target_pk == t.id,
                PushPlanTarget.failure_recorded.is_(True),
            )
            .values(failure_recorded=False, failure_reason=None, terminal_rejected=None)
        )
    if (
        receipt == "confirmed"
        and body_acknowledged
        and total_parts
        and part_progress == total_parts
        and t.status != TARGET_STATUS_UNCERTAIN
    ):
        t.status = TARGET_STATUS_SENT
        t.sent_at = utcnow()
        t.last_error = None
    if batch_id is None:
        await _invalidate_stale_confirmation(db, t)
    return missing_id


async def outcome(
    db: AsyncSession,
    item_id: int,
    target_type: str,
    target_id: str,
    *,
    status: str,
    batch_id: int | None,
    attempt_id: int | None,
    part_progress: int | None,
    total_parts: int | None,
    plan_fingerprint: str | None,
    had_at_all_prefix: bool | None,
    error: str | None,
    sent_at: datetime | None,
    standalone: bool,
    observed_at: datetime | None = None,
    channel_service: ChannelAvailabilityService | None = None,
) -> None:
    if status == TARGET_STATUS_UNSUBSCRIBED and observed_at is None:
        observed_at = utcnow()
    token = active_claim(batch_id) if batch_id is not None else None
    strict = attempt_id is not None or token is not None
    source_stop = (
        token is not None
        and status == TARGET_STATUS_UNSUBSCRIBED
        and attempt_id is None
    )
    t = await _lock_target(
        db,
        item_id,
        target_type,
        target_id,
        batch_id,
        strict=strict and not source_stop,
        observed_stop=observed_at if source_stop else None,
        allow_unsubscribed=token is not None
        and status in (TARGET_STATUS_REJECTED, TARGET_STATUS_UNSUBSCRIBED),
    )
    if t is None:
        if attempt_id is not None:
            raise StaleReceiptError("目标已结算")
        return
    # A sibling's roster check can stop this recipient while it owns a
    # reservation. Only that reservation's sender may settle its receipt.
    if attempt_id is not None or (t.in_flight_part is not None and not source_stop):
        if batch_id is None or t.in_flight_part is None:
            raise StaleReceiptError("找不到对应的在途请求")
        await _finish_attempt(db, t, batch_id, attempt_id, "unknown")
        t.in_flight_part = None
        if t.status in (TARGET_STATUS_UNSUBSCRIBED, TARGET_STATUS_SKIPPED):
            t.last_error = "在途请求送达情况未知，不能重发"
        elif t.status != TARGET_STATUS_SENT:
            t.last_error = "送达待核实，重发可能重复"
            t.status = TARGET_STATUS_UNCERTAIN
        return
    if part_progress is not None and t.part_progress > part_progress:
        return
    if status == TARGET_STATUS_SENT and strict:
        # Managed completion is written only by the last confirmed body checkpoint.
        # A handler's aggregate success cannot overrule a missing or rejected part.
        status, error = TARGET_STATUS_FAILED, "缺少完整的正文送达回执"
    if batch_id is not None and status == TARGET_STATUS_UNSUBSCRIBED:
        await record_stop(
            db,
            batch_id,
            "unsubscribed",
            target_pk=t.id,
            now=observed_at,
            channel_service=channel_service,
        )
        if t.status not in SENDABLE_TARGET_STATUSES:
            return
    if batch_id is not None and status in (
        TARGET_STATUS_FAILED,
        TARGET_STATUS_REJECTED,
        TARGET_STATUS_UNCERTAIN,
    ):
        # A local failure may leave the target identical to the previous approval,
        # including an unresolved unknown. It need not have a transport attempt.
        plan = update(PushPlanTarget).where(
            PushPlanTarget.batch_id == batch_id,
            PushPlanTarget.target_pk == t.id,
        )
        if status == TARGET_STATUS_REJECTED:
            plan = plan.values(terminal_rejected=True)
            if t.status == TARGET_STATUS_UNSUBSCRIBED:
                # A handler can finalize a refusal after the protocol callback.
                # Only refine an existing refusal, never reinstate the target.
                await db.execute(
                    plan.where(PushPlanTarget.terminal_rejected.is_(False))
                )
                return
        await db.execute(plan.values(failure_recorded=True, failure_reason=error))
    if t.status == TARGET_STATUS_UNCERTAIN and status != TARGET_STATUS_UNSUBSCRIBED:
        return
    if not strict:
        if part_progress is not None:
            t.part_progress = part_progress
        _set_plan(t, total_parts, plan_fingerprint, had_at_all_prefix)
    t.status, t.last_error = status, error
    if status == TARGET_STATUS_SENT:
        t.sent_at, t.last_error = ensure_utc(sent_at) or utcnow(), None
    if batch_id is None:
        await _invalidate_stale_confirmation(db, t)
