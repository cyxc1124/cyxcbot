"""Bind each event's eligible recipients to the snapshot they actually observed."""

from __future__ import annotations

import json
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushPlanTarget, PushQueueItem, PushQueueTarget
from shared.push.decisions import (
    pin_transition,
    preserve_observation,
    preserve_retired_receipts,
    read_decisions,
    remember_pin_round,
    resolve_original_scope,
)
from shared.push.live_sources import _event_ids, live_room_variants
from shared.push.plan_store import active_status, can_submit
from shared.push.subscriptions import capture_subscriptions
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    EVENT_TYPE_VIDEO,
    PLUGIN_LIVE_MONITOR,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    QUEUE_STATUS_PENDING,
    REASON_LEGACY_PENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_QUEUE_STATUSES,
    EnqueueOutcome,
    PlannedTarget,
    PushEnqueueRequest,
    ensure_utc,
)


def _name(target: PlannedTarget | PushQueueTarget) -> str:
    return f"{target.target_type}:{target.target_id}"


def _cutoff(event: PushEnqueueRequest | PushQueueItem, observed: datetime) -> datetime:
    if (
        event.event_type != EVENT_TYPE_PINNED
        and event.event_time_reliable
        and event.event_time
    ):
        return min(observed, ensure_utc(event.event_time))
    return observed


def _payload(raw: str) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except ValueError, TypeError:
        return None
    return data if isinstance(data, dict) else None


def _signature(payload: dict[str, Any]) -> str:
    # Legacy PendingDelivery timestamps describe capture, not message contents.
    if payload.get("snapshot_kind") == "pending_delivery" and payload.get("segments"):
        payload = {k: v for k, v in payload.items() if k != "snapshot_created_at"}
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(encoded.encode()).hexdigest()


def _matches(item: PushQueueItem, request: PushEnqueueRequest, signature: str) -> bool:
    saved = _payload(item.payload_json)
    if saved is None or item.at_all_configured != request.at_all_configured:
        return False
    if not request.payload and (
        item.summary != request.summary or item.source_name != request.source_name
    ):
        return False
    if _signature(saved) == signature:
        return True
    # A second channel may still have the original deferred request after
    # another batch froze its rendering. Never infer this link from event ID.
    return bool(saved.get("segments")) and saved.get("_rendered_from") == signature


def same_event(model, request: PushEnqueueRequest | PushQueueItem):
    """Match an event across legacy spellings in both the queue and its audit log."""
    kinds = (EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO)
    source = str(request.source_key)
    sources = [source]
    events = [str(request.event_id)]
    if request.source_plugin == PLUGIN_LIVE_MONITOR:
        sources = live_room_variants(source)
        events = _event_ids(source, str(request.event_id))
    return and_(
        model.source_plugin == request.source_plugin,
        model.source_key.in_(sources),
        model.event_id.in_(events),
        model.platform == request.platform,
        model.event_type.in_(
            kinds if request.event_type in kinds else (request.event_type,)
        ),
    )


async def _event_rows(
    db: AsyncSession, request: PushEnqueueRequest
) -> list[PushQueueItem]:
    # The archived prefix is only used for an explicitly superseded pin cycle.
    rows = await db.scalars(
        select(PushQueueItem)
        .options(selectinload(PushQueueItem.targets))
        .where(
            same_event(PushQueueItem, request),
            ~PushQueueItem.dedupe_key.startswith("archived:"),
        )
        .order_by(PushQueueItem.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows)


def _target(planned: PlannedTarget, identity: str, now: datetime) -> PushQueueTarget:
    return PushQueueTarget(
        channel=planned.resolved_channel(),
        target_type=planned.target_type,
        target_id=planned.target_id,
        subscription_id=identity,
        status=planned.status,
        part_progress=max(0, int(planned.part_progress or 0)),
        total_parts=planned.total_parts,
        plan_fingerprint=planned.plan_fingerprint,
        had_at_all_prefix=bool(planned.had_at_all_prefix),
        last_error=planned.last_error,
        sent_at=ensure_utc(planned.sent_at),
        updated_at=now,
    )


def _merge_progress(
    current: PushQueueTarget, planned: PlannedTarget, now: datetime
) -> None:
    """Only backfill a compatible legacy plan before the first approval."""
    if (
        current.status != TARGET_STATUS_PENDING
        or current.owner_batch_id is not None
        or current.in_flight_part is not None
        or current.channel != planned.resolved_channel()
        or (
            current.plan_fingerprint
            and current.plan_fingerprint != planned.plan_fingerprint
        )
        or (
            current.total_parts is not None
            and planned.total_parts not in (None, current.total_parts)
        )
        or (
            current.part_progress
            and planned.part_progress
            and current.had_at_all_prefix != planned.had_at_all_prefix
        )
    ):
        return
    if planned.status == TARGET_STATUS_SENT:
        current.status = TARGET_STATUS_SENT
        current.sent_at = ensure_utc(planned.sent_at) or now
    if planned.part_progress > current.part_progress:
        current.part_progress = planned.part_progress
        current.had_at_all_prefix = (
            current.had_at_all_prefix or planned.had_at_all_prefix
        )
    if current.total_parts is None and planned.total_parts is not None:
        current.total_parts = planned.total_parts
    if planned.plan_fingerprint and not current.plan_fingerprint:
        current.plan_fingerprint = planned.plan_fingerprint


def _allows_late_recipients(item: PushQueueItem) -> bool:
    return item.recipients_retired and item.event_type in (
        EVENT_TYPE_LIVE_END,
        EVENT_TYPE_PINNED,
    )


async def _merge(
    db: AsyncSession,
    item: PushQueueItem,
    request: PushEnqueueRequest,
    plans: dict[str, PlannedTarget],
    scope: dict[str, str],
    now: datetime,
) -> EnqueueOutcome:
    existing = {_name(t): t for t in item.targets}
    additions = [plan for name, plan in plans.items() if name not in existing]
    new_pending = any(t.status in SENDABLE_TARGET_STATUSES for t in additions)
    previous = item.status
    if previous == QUEUE_STATUS_COMPLETED and not additions:
        return EnqueueOutcome("already_completed", item.id, item.dedupe_key)
    if previous == QUEUE_STATUS_EXPIRED:
        # The last original recipient may have left before another channel
        # supplied a confirmed receipt. Keep that fact without requiring a retry.
        receipts_only = (
            item.recipients_retired
            and bool(additions)
            and all(t.status == TARGET_STATUS_SENT for t in additions)
        )
        if not (new_pending or receipts_only):
            return EnqueueOutcome("already_expired", item.id, item.dedupe_key)

    if previous in ACTIVE_QUEUE_STATUSES and plans.keys() & existing.keys():
        # Even if the owner has since been cleared, collection cannot amend
        # delivery facts or reinterpret the offsets of an approved plan.
        protected = set(
            await db.scalars(
                select(PushQueueTarget.id).where(
                    PushQueueTarget.item_id == item.id,
                    or_(
                        exists().where(PushPlanTarget.target_pk == PushQueueTarget.id),
                        exists().where(PushAttempt.target_pk == PushQueueTarget.id),
                    ),
                )
            )
        )
        for name in plans.keys() & existing.keys():
            target = existing[name]
            if target.subscription_id != scope[name] or target.id in protected:
                continue
            _merge_progress(target, plans[name], now)
            if db.is_modified(target):
                target.updated_at = now

    changed = any(db.is_modified(t) for t in item.targets)
    if not additions and not changed:
        return EnqueueOutcome("merged", item.id, item.dedupe_key)
    item.targets.extend(_target(t, scope[_name(t)], now) for t in additions)
    if new_pending:
        item.status = QUEUE_STATUS_PENDING
        if previous in TERMINAL_QUEUE_STATUSES:
            item.recipients_retired = False
            item.current_batch_id = None
            item.resolved_at = None
            item.status_reason = None
            item.last_outcome = None
            item.enqueue_reason = request.enqueue_reason
    elif previous == QUEUE_STATUS_PENDING and (active := active_status(item.targets)):
        item.status = active
    elif previous != QUEUE_STATUS_COMPLETED and all(
        t.status not in SENDABLE_TARGET_STATUSES and t.owner_batch_id is None
        for t in item.targets
    ):
        item.status = QUEUE_STATUS_COMPLETED
        if previous == QUEUE_STATUS_EXPIRED:
            item.recipients_retired = False
            item.status_reason = None
            item.last_outcome = None
        item.resolved_at = now
    item.version += 1
    item.updated_at = now
    await db.flush()
    # A late all-confirmed channel extends the ledger without reopening delivery.
    action = (
        "already_completed"
        if previous == QUEUE_STATUS_COMPLETED and not new_pending
        else "merged"
    )
    return EnqueueOutcome(action, item.id, item.dedupe_key, len(additions))


async def ingest(
    db: AsyncSession,
    request: PushEnqueueRequest,
    *,
    allow_reopen_expired: bool,
    reopen_terminal: bool,
) -> EnqueueOutcome:
    """Run under the caller's transaction and the same source lock as subscription edits."""
    key = request.resolved_dedupe_key()
    now = utcnow()
    observed = ensure_utc(request.observed_at) or now
    cutoff = _cutoff(request, observed)
    payload_json = json.dumps(request.payload or {}, ensure_ascii=False)
    plans: dict[str, PlannedTarget] = {}
    legacy = (
        request.enqueue_reason == REASON_LEGACY_PENDING
        or "legacy_fingerprint" in (request.payload or {})
    )
    for target in request.targets:
        name = _name(target)
        current = plans.get(name)
        # A legacy roster may list numeric aliases in either order. Completion
        # dominates retry offsets. Only compare offsets from the same plan.
        if current is None or (
            legacy
            and current.status == TARGET_STATUS_PENDING
            and (
                target.status == TARGET_STATUS_SENT
                or (
                    target.status == TARGET_STATUS_PENDING
                    and current.plan_fingerprint == target.plan_fingerprint
                    and current.part_progress < target.part_progress
                )
            )
        ):
            plans[name] = target

    captured = request.subscription_scope
    original_scope = None
    pinned = request.event_type == EVENT_TYPE_PINNED
    # Live ends are built incrementally from confirmed start receipts.
    freeze_scope = request.event_type in (
        EVENT_TYPE_PINNED,
        EVENT_TYPE_DYNAMIC,
        EVENT_TYPE_VIDEO,
        EVENT_TYPE_TWEET,
        EVENT_TYPE_LIVE_START,
    )

    async def subscriptions(at: datetime, *, lock: bool) -> dict[str, str]:
        names = plans.keys()
        return await capture_subscriptions(
            request.source_plugin,
            str(request.source_key),
            (
                name.removeprefix("group:")
                for name in names
                if name.startswith("group:")
            ),
            (name.removeprefix("user:") for name in names if name.startswith("user:")),
            session=db,
            lock=lock,
            event_time=at,
        )

    scope = await subscriptions(cutoff, lock=True)
    replaced = {
        name: identity
        for name, identity in (captured or {}).items()
        if name in scope and scope[name] != identity
    }
    plans = {
        k: v
        for k, v in plans.items()
        if k in scope and (captured is None or captured.get(k) == scope[k])
    }
    # A pin transition belongs to the event, even if the first channel lost
    # all its recipients. Rotate the old decisions before recording the cutoff.
    if plans or pinned or (freeze_scope and captured is not None):
        event_rows = await _event_rows(db, request)
        new_cycle = reopen_terminal and all(
            row.status in TERMINAL_QUEUE_STATUSES for row in event_rows
        )
        if pinned:
            transition = await pin_transition(db, request, observed, may_open=new_cycle)
            if transition is None:
                return EnqueueOutcome("skipped", 0, key)
            new_cycle = transition
        decisions, original_cutoff = await read_decisions(
            db, request, reopen_terminal=new_cycle, scope=scope
        )
        if new_cycle and not decisions and (pinned or original_cutoff is None):
            if pinned:
                await remember_pin_round(db, request, observed)
            for row in event_rows:
                row.dedupe_key = f"archived:{row.id}"
                row.version += 1
            await db.flush()
            event_rows = []

        if pinned:
            if decisions.get("*") == QUEUE_STATUS_EXPIRED or any(
                row.status == QUEUE_STATUS_EXPIRED and not row.recipients_retired
                for row in event_rows
            ):
                return EnqueueOutcome(
                    "already_expired", event_rows[0].id if event_rows else 0, key
                )

        # Only the observation boundary is shared across live aliases.
        rows = [row for row in event_rows if row.source_key == str(request.source_key)]
        if freeze_scope:
            original_scope = await resolve_original_scope(
                db,
                request,
                cutoff,
                has_snapshot=bool(rows),
                has_decisions=original_cutoff is not None,
            )
            if original_scope is not None:
                plans = {
                    name: plan
                    for name, plan in plans.items()
                    if original_scope.get(name) == scope[name]
                }
                if not plans:
                    return EnqueueOutcome("skipped", 0, key)
                replaced = {}

    if not plans or replaced:
        await preserve_observation(db, request, cutoff, replaced)
    if not plans:
        return EnqueueOutcome("skipped", 0, key)

    signature = _signature(json.loads(payload_json))
    match = next((row for row in rows if _matches(row, request, signature)), None)
    original = match or (rows[0] if rows else None)
    original_id = original.id if original else 0
    # A retired first channel does not close the event for a proven original member.
    if original_scope is not None and original and original.recipients_retired:
        allow_reopen_expired = True
    ignored = next((row for row in rows if row.status == QUEUE_STATUS_IGNORED), None)
    if ignored or "*" in decisions:
        return EnqueueOutcome("ignored", ignored.id if ignored else original_id, key)

    first = min(
        [
            cutoff,
            original_cutoff or cutoff,
            *(_cutoff(row, ensure_utc(row.observed_at)) for row in event_rows),
        ]
    )
    if first < cutoff:
        scope = await subscriptions(first, lock=False)
        plans = {k: v for k, v in plans.items() if k in scope}
        if not plans:
            return EnqueueOutcome("skipped", original_id, key)

    if plans.keys() <= decisions.keys():
        statuses = {decisions[k] for k in plans}
        action = "already_completed"
        if statuses == {TARGET_STATUS_UNSUBSCRIBED}:
            action = "skipped"
        elif QUEUE_STATUS_IGNORED in statuses:
            action = "ignored"
        elif statuses & {QUEUE_STATUS_EXPIRED, TARGET_STATUS_UNCERTAIN}:
            action = "already_expired"
        return EnqueueOutcome(action, original_id, key)
    # One event/recipient has only one original snapshot. Split *new* recipients
    # with different contents; never graft them onto another recipient's body.
    occupied = {_name(t) for row in rows if row is not match for t in row.targets}
    plans = {k: v for k, v in plans.items() if k not in occupied and k not in decisions}
    if (
        original
        and original.status == QUEUE_STATUS_EXPIRED
        and not (allow_reopen_expired or _allows_late_recipients(original))
    ):
        if original.recipients_retired:
            receipts = {
                k: scope[k] for k, v in plans.items() if v.status == TARGET_STATUS_SENT
            }
            if receipts:
                await preserve_retired_receipts(db, request, first, receipts)
        return EnqueueOutcome("already_expired", original_id, key)
    if match:
        return await _merge(db, match, request, plans, scope, now)
    if not plans:
        action = (
            "already_completed"
            if original.status == QUEUE_STATUS_COMPLETED
            else "merged"
        )
        return EnqueueOutcome(action, original_id, key)

    pending = any(t.status in SENDABLE_TARGET_STATUSES for t in plans.values())
    item = PushQueueItem(
        dedupe_key=key if not rows else f"snapshot:{uuid4().hex}",
        platform=request.platform,
        source_plugin=request.source_plugin,
        event_type=request.event_type,
        source_key=str(request.source_key),
        source_name=request.source_name or "",
        event_id=str(request.event_id),
        event_time=ensure_utc(request.event_time),
        event_time_reliable=bool(request.event_time_reliable),
        observed_at=observed,
        enqueue_reason=request.enqueue_reason,
        status=QUEUE_STATUS_PENDING if pending else QUEUE_STATUS_COMPLETED,
        resolved_at=None if pending else now,
        summary=request.summary or "",
        source_url=request.source_url or "",
        media_status=request.media_status,
        media_note=request.media_note,
        payload_json=payload_json,
        at_all_configured=bool(request.at_all_configured),
        version=1,
        created_at=now,
        updated_at=now,
        targets=[_target(t, scope[name], now) for name, t in plans.items()],
    )
    db.add(item)
    await db.flush()
    # stage_event may only auto-approve the first capture of this event.
    action = "merged" if event_rows or original_cutoff is not None else "created"
    return EnqueueOutcome(action, item.id, item.dedupe_key, len(plans))


async def freeze_segments(
    db: AsyncSession,
    item_id: int,
    segments: list[dict[str, Any]],
    *,
    snapshot_kind: str | None,
    batch_id: int | None,
) -> bool:
    """Freeze the first rendering only; stale, corrupt and unowned snapshots cannot change."""
    if not segments:
        return False
    conditions = [
        PushQueueItem.id == item_id,
        PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
    ]
    if batch_id is not None:
        conditions.append(PushQueueItem.targets.any(can_submit(batch_id)))
    else:
        conditions.append(
            ~PushQueueItem.targets.any(PushQueueTarget.owner_batch_id.is_not(None))
        )
    row = (
        await db.execute(
            select(PushQueueItem.version, PushQueueItem.payload_json).where(*conditions)
        )
    ).one_or_none()
    if row is None:
        return False
    payload = _payload(row.payload_json)
    if (
        payload is None
        or payload.get("missing_legacy_body")
        or payload.get("segments") not in (None, [])
    ):
        return False
    payload["_rendered_from"] = _signature(payload)
    payload["segments"] = segments
    if snapshot_kind is not None:
        payload["snapshot_kind"] = snapshot_kind
    res = await db.execute(
        update(PushQueueItem)
        .where(
            *conditions,
            PushQueueItem.version == row.version,
            PushQueueItem.payload_json == row.payload_json,
        )
        .values(
            payload_json=json.dumps(payload, ensure_ascii=False),
            updated_at=utcnow(),
            version=PushQueueItem.version + 1,
        )
        .execution_options(synchronize_session=False)
    )
    return res.rowcount == 1
