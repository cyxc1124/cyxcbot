"""Bind each event's eligible recipients to the snapshot they actually observed."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    PushSubscriptionState,
)
from shared.push.decisions import (
    pin_transition,
    preserve_imported_decisions,
    preserve_observation,
    read_decisions,
    remember_pin_round,
    resolve_original_scope,
)
from shared.push.legacy_compat import X_ROSTER_PREFIX
from shared.push.live_sources import _event_ids, live_room_variants
from shared.push.media import retain_snapshot_media
from shared.push.permit import invalidate, live_recipient
from shared.push.plan_store import active_status, can_submit
from shared.push.roster import (
    STOP_STATUSES,
    Roster,
    bound_stops,
    evidence_for,
    index_targets,
    legacy_request,
    member_name,
    resolve_roster,
)
from shared.push.settlement import record_stop
from shared.push.subscriptions import canonical_scope, capture_subscriptions, members_at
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
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_QUEUE_STATUSES,
    TERMINAL_TARGET_STATUSES,
    EnqueueOutcome,
    PlannedTarget,
    PushEnqueueRequest,
    ensure_utc,
)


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
    # The event and subscription are checked separately. With frozen segments,
    # a later poll may refresh room, author or capture metadata without changing
    # the delivery. Never transfer evidence to a different body or reminder.
    if (
        payload.get("snapshot_kind") == "pending_delivery"
        and payload.get("segments")
        and not payload.get("missing_legacy_body")
    ):
        payload = {
            key: payload[key]
            for key in (
                "snapshot_kind",
                "segments",
                "at_all",
                "media_refs",
                "media_items",
            )
            if key in payload
        }
    raw_fp = payload.get("legacy_fingerprint")
    if payload.get("snapshot_kind") in ("x_legacy_pending", "x_tweet") and isinstance(
        raw_fp, str
    ):
        # The legacy roster flag describes the target list, not the body plan.
        payload = {
            **payload,
            "legacy_fingerprint": raw_fp.removeprefix(X_ROSTER_PREFIX).strip(),
        }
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


async def _merge_evidence(
    db: AsyncSession,
    item: PushQueueItem,
    request: PushEnqueueRequest,
    observations: dict[str, PlannedTarget],
    now: datetime,
) -> None:
    if not observations:
        return
    t = PushQueueTarget
    # The item lock serializes approvals. The target lock also serializes a
    # concurrent reservation, renderer freeze or protocol checkpoint.
    rows = await db.execute(
        select(
            t,
            or_(
                exists().where(PushPlanTarget.target_pk == t.id),
                exists().where(PushAttempt.target_pk == t.id),
            ),
        )
        .where(t.item_id == item.id)
        .order_by(t.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for current, sealed in rows:
        plan = observations.get(member_name(current))
        if plan is None:
            continue
        sealed = (
            sealed
            or current.owner_batch_id is not None
            or current.in_flight_part is not None
        )
        action = evidence_for(current, plan, request, sealed=sealed)
        if action == "skip":
            continue
        if current.owner_batch_id is not None:
            invalidate(db, target_pk=current.id)
            with db.no_autoflush:
                await record_stop(
                    db,
                    current.owner_batch_id,
                    {
                        "confirm": "legacy_confirmed",
                        "reject": "legacy_rejected",
                        "retire": "unsubscribed"
                        if plan.status == TARGET_STATUS_UNSUBSCRIBED
                        else "legacy_skipped",
                        "advance": "legacy_progress",
                        "partial_unknown": "legacy_conflict",
                        "metadata": "legacy_progress",
                        "conflict": "legacy_conflict",
                    }[action],
                    target_pk=current.id,
                    now=now,
                )
        if action == "conflict":
            if (
                current.in_flight_part is not None
                and current.owner_batch_id is not None
            ):
                # A checkpoint from the already reserved part cannot resolve
                # a newer, independent conflict about a different offset.
                from shared.push.receipts import mark_import_conflict

                await mark_import_conflict(db, current)
            current.status = TARGET_STATUS_UNCERTAIN
            current.last_error = "历史回执与原分段计划冲突，送达待核实"
        elif action == "partial_unknown":
            current.status = TARGET_STATUS_UNCERTAIN
            current.last_error = plan.last_error or "后续分段送达待核实"
        elif action == "retire":
            current.status = plan.status
            current.last_error = plan.last_error
        elif action == "reject":
            current.status = TARGET_STATUS_REJECTED
            current.last_error = plan.last_error or "历史投递已被明确拒绝"
        elif action == "confirm":
            current.status = TARGET_STATUS_SENT
            current.sent_at = ensure_utc(plan.sent_at) or now
            current.last_error = None
        # The approved cursor and any reservation still describe the actual
        # transport. Importing a completion must never advance either of them.
        if action in ("advance", "partial_unknown", "metadata") or (
            action == "confirm" and not sealed
        ):
            if plan.part_progress > current.part_progress:
                current.part_progress = plan.part_progress
                current.had_at_all_prefix = plan.had_at_all_prefix
            if current.total_parts is None:
                current.total_parts = plan.total_parts
            if not current.plan_fingerprint and (
                not current.part_progress or action in ("advance", "partial_unknown")
            ):
                current.plan_fingerprint = plan.plan_fingerprint
        if db.is_modified(current):
            current.updated_at = now


def _allows_late_recipients(item: PushQueueItem) -> bool:
    return item.recipients_retired and item.event_type in (
        EVENT_TYPE_LIVE_END,
        EVENT_TYPE_PINNED,
    )


async def _merge(
    db: AsyncSession,
    item: PushQueueItem,
    request: PushEnqueueRequest,
    roster: Roster,
    scope: dict[str, str],
    now: datetime,
) -> EnqueueOutcome:
    additions = list(roster.additions.values())
    new_pending = any(t.status in SENDABLE_TARGET_STATUSES for t in additions)
    previous = item.status
    if previous == QUEUE_STATUS_COMPLETED and not additions:
        return EnqueueOutcome("already_completed", item.id, item.dedupe_key)
    if previous == QUEUE_STATUS_EXPIRED:
        # A different channel can supply a terminal decision even if the
        # last active member of the first channel has left.
        terminal_only = (
            item.recipients_retired
            and bool(additions)
            and all(t.status in TERMINAL_TARGET_STATUSES for t in additions)
        )
        if not (new_pending or terminal_only):
            return EnqueueOutcome("already_expired", item.id, item.dedupe_key)

    await _merge_evidence(db, item, request, roster.observations, now)
    changed = any(db.is_modified(t) for t in item.targets)
    if not additions and not changed:
        return EnqueueOutcome("merged", item.id, item.dedupe_key)
    item.targets.extend(_target(t, scope[member_name(t)], now) for t in additions)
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


async def _apply_publication_time(
    db: AsyncSession,
    request: PushEnqueueRequest,
    rows: list[PushQueueItem],
    published: datetime,
    now: datetime,
) -> None:
    earlier = [
        row
        for row in rows
        if row.status in ACTIVE_QUEUE_STATUSES
        and published < _cutoff(row, ensure_utc(row.observed_at))
    ]
    if not earlier:
        return
    # Room aliases share the publication time and the source lock, but each
    # alias owns its own subscription identities.
    states = await db.scalars(
        select(PushSubscriptionState)
        .where(
            PushSubscriptionState.source_plugin == request.source_plugin,
            PushSubscriptionState.source_key.in_({row.source_key for row in earlier}),
        )
        .execution_options(populate_existing=True)
    )
    by_source = {state.source_key: state for state in states}
    for row in earlier:
        # The queue clock drives filtering, approval and outbox ordering.
        # Keep the first body and its original automatic decision intact.
        row.event_time = published
        row.event_time_reliable = True
        row.updated_at = now
        row.version += 1
        eligible = members_at(
            by_source.get(row.source_key),
            (member_name(t) for t in row.targets),
            published,
        )
        stops = {
            member_name(t): PlannedTarget(
                t.target_type,
                t.target_id,
                status=TARGET_STATUS_UNSUBSCRIBED,
                last_error="发布时间早于订阅生效时间或原订阅已失效",
            )
            for t in row.targets
            if eligible.get(member_name(t)) != t.subscription_id
        }
        if not stops:
            continue
        # Use the ordinary stop path so outstanding reservations can still settle.
        await _merge(db, row, request, Roster(observations=stops), eligible, now)
        if row.status == QUEUE_STATUS_COMPLETED and all(
            t.status == TARGET_STATUS_UNSUBSCRIBED for t in row.targets
        ):
            row.status = QUEUE_STATUS_EXPIRED
            row.recipients_retired = True
    await preserve_observation(db, request, published, {})


def _full_x_roster(payload: dict | None) -> bool:
    return str((payload or {}).get("legacy_fingerprint") or "").startswith(
        X_ROSTER_PREFIX
    )


async def _hold_legacy_x_replays(
    db, request, plans, scope, rows, match, now, *, scoped: bool
):
    """A deferred X roster can predate rendering and even a template change.

    A later stop belongs to the same original recipient. It can withdraw
    ordinary replay, never attest a different snapshot's cursor or success.
    """
    stops = {
        name: replace(plan, status=TARGET_STATUS_UNCERTAIN, evidence_kind="conflict")
        for name, plan in plans.items()
        if plan.status in STOP_STATUSES or plan.part_progress
    }
    if not stops:
        return
    for row in rows:
        if row is match or row.status not in ACTIVE_QUEUE_STATUSES:
            continue
        payload = _payload(row.payload_json) or {}
        if "legacy_fingerprint" not in payload and not _full_x_roster(request.payload):
            continue
        # The old full roster owns the event even if preparing the tweet
        # changed its fingerprint. Explicitly scoped, separate snapshots
        # without this roster flag can only attest their own exact body.
        if scoped and not (_full_x_roster(payload) or _full_x_roster(request.payload)):
            continue
        observations = {}
        for target in row.targets:
            name = member_name(target)
            if (
                name not in stops
                or target.subscription_id != scope[name]
                or target.channel != stops[name].resolved_channel()
            ):
                continue
            observations[name] = stops[name]
        if observations:
            await _merge(
                db, row, request, Roster(observations=observations), scope, now
            )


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
    retain_snapshot_media(db, request.payload, payload_json)
    if request.subscription_scope is not None:
        request = replace(
            request,
            subscription_scope=canonical_scope(request.subscription_scope.items()),
        )
    names = set()
    for plan in request.targets:
        name = member_name(plan)
        names.add(name)
        if request.source_plugin == PLUGIN_LIVE_MONITOR:
            # A plain pending alias also competes, but only for this session.
            if not db.in_transaction():
                await db.begin()
            invalidate(
                db,
                live_member=live_recipient(
                    str(request.source_key),
                    request.event_type,
                    str(request.event_id),
                    name,
                ),
            )
        elif (
            plan.status in STOP_STATUSES
            or plan.part_progress
            or plan.total_parts is not None
            or plan.plan_fingerprint
        ):
            # Fence a concurrent handoff before even waiting for the SQLite
            # writer. A rollback will require a fresh read of this membership.
            if not db.in_transaction():
                await db.begin()
            invalidate(
                db, membership=(request.source_plugin, str(request.source_key), name)
            )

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
    if (
        captured is None
        and legacy_request(request)
        and request.observed_at is None
        and (pinned or not request.event_time_reliable or request.event_time is None)
    ):
        # A nonempty identity started after legacy tracking. Without an
        # original timestamp or scope there is no proof this was its delivery.
        scope = {name: identity for name, identity in scope.items() if not identity}
    replaced = {
        name: identity
        for name, identity in (captured or {}).items()
        if name in scope and scope[name] != identity
    }
    plans = index_targets(request, scope)
    plans = {
        k: v
        for k, v in plans.items()
        if k in scope and (captured is None or captured.get(k) == scope[k])
    }
    # A pin transition belongs to the event, even if the first channel lost
    # all its recipients. Rotate the old decisions before recording the cutoff.
    published = (
        ensure_utc(request.event_time)
        if freeze_scope and not pinned and request.event_time_reliable
        else None
    )
    if (
        plans
        or pinned
        or published is not None
        or (freeze_scope and captured is not None)
    ):
        event_rows = await _event_rows(db, request)
        # Old pre-pin callers explicitly rotated an unscoped dynamic while
        # the original item was still present. No room session can be rotated.
        legacy_cycle = (
            request.event_type == EVENT_TYPE_DYNAMIC
            and captured is None
            and bool(event_rows)
            and (request.payload or {}).get("is_pinned") is not False
            and all(
                row.status == QUEUE_STATUS_EXPIRED
                and not row.recipients_retired
                and (_payload(row.payload_json) or {}).get("is_pinned") is not False
                for row in event_rows
            )
        )
        new_cycle = (
            reopen_terminal
            and (pinned or legacy_cycle)
            and all(row.status in TERMINAL_QUEUE_STATUSES for row in event_rows)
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

        if decisions.get("*") == QUEUE_STATUS_EXPIRED or any(
            row.status == QUEUE_STATUS_EXPIRED and not row.recipients_retired
            for row in event_rows
        ):
            return EnqueueOutcome(
                "already_expired", event_rows[0].id if event_rows else 0, key
            )

        # Aliases share a room but each subscription source owns its original body.
        rows = [row for row in event_rows if row.source_key == str(request.source_key)]
        if published is not None:
            # This channel may bring evidence without adding any new recipients.
            await _apply_publication_time(db, request, event_rows, published, now)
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

    # Old queue rows may have no original roster. A modern capture can
    # substantiate a receipt for a known member, never reconstruct an old list.
    if request.event_type == EVENT_TYPE_TWEET and legacy_request(request):
        await _hold_legacy_x_replays(
            db,
            request,
            plans,
            scope,
            rows,
            match,
            now,
            scoped=captured is not None or original_scope is not None,
        )
    # Event-level stops survive even when no member can join this snapshot.
    evidence = plans
    if original_scope is not None and captured is None:
        plans = bound_stops(evidence, scope, match)
        # A second channel may not have submitted its zero cursor yet. Its
        # member is already in the frozen roster. Store the stop without
        # manufacturing a target, a delivery receipt or an approval.
        missing = {
            name: (scope[name], evidence[name].status)
            for name in evidence.keys() - plans.keys() - decisions.keys()
            if evidence[name].status in STOP_STATUSES
        }
        if missing and (
            match is not None
            or not rows
            or request.source_plugin == PLUGIN_LIVE_MONITOR
            or (
                request.event_type == EVENT_TYPE_TWEET
                and (
                    _full_x_roster(request.payload)
                    or any(_full_x_roster(_payload(row.payload_json)) for row in rows)
                )
            )
        ):
            for row in rows:
                for target in row.targets:
                    missing.pop(member_name(target), None)
            if missing:
                await preserve_imported_decisions(db, request, first, missing)
    roster = resolve_roster(
        plans,
        scope,
        decisions,
        # Modern captures bind a room recipient only once. Legacy snapshots
        # with no roster retain their original owners for live conflict review.
        event_rows if captured is not None else rows,
        match,
        missing_roster=freeze_scope and captured is not None and original_scope is None,
    )
    if request.source_plugin == PLUGIN_LIVE_MONITOR:
        # A modern capture cannot create a second owner. Its late receipt
        # must still veto a competing approval, without proving that body's success.
        held = {
            member_name(t)
            for row in event_rows
            if row is not match
            for t in row.targets
            if t.status in SENDABLE_TARGET_STATUSES
        }
        holds = {
            name: (scope[name], TARGET_STATUS_UNCERTAIN)
            for name in held & evidence.keys()
            if name not in roster.additions
            and name not in roster.observations
            and evidence[name].status in STOP_STATUSES
        }
        if holds:
            await preserve_imported_decisions(db, request, first, holds)
    if not plans:
        return EnqueueOutcome("skipped", 0, key)
    if roster.blocked:
        if roster.blocked == "ignored":
            original_id = next(
                (row.id for row in rows if row.status == QUEUE_STATUS_IGNORED),
                original_id,
            )
        return EnqueueOutcome(roster.blocked, original_id, key)
    plans = roster.additions
    if (
        original
        and original.status == QUEUE_STATUS_EXPIRED
        and not (allow_reopen_expired or _allows_late_recipients(original))
    ):
        if original.recipients_retired:
            # No snapshot can be reopened here. Remember the stop independently
            # so cleanup cannot turn a later zero cursor into an ordinary retry.
            stops = {
                name: (
                    scope[name],
                    plan.status
                    if plan.status in STOP_STATUSES
                    else TARGET_STATUS_UNCERTAIN,
                )
                for name, plan in plans.items()
                if plan.status in STOP_STATUSES or plan.part_progress
            }
            if stops:
                await preserve_imported_decisions(db, request, first, stops)
        return EnqueueOutcome("already_expired", original_id, key)
    # Unlike a local removal, an imported unsubscribe need not have changed
    # the live subscription. Keep it when cleanup drops zero-attempt targets.
    unsubscribed = {
        name: (scope[name], plan.status)
        for targets in (roster.observations, roster.additions)
        for name, plan in targets.items()
        if plan.status == TARGET_STATUS_UNSUBSCRIBED
    }
    if unsubscribed:
        await preserve_imported_decisions(db, request, first, unsubscribed)
    if match:
        return await _merge(db, match, request, roster, scope, now)
    if not plans:
        if original is None:
            return EnqueueOutcome("skipped", 0, key)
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
    retain_snapshot_media(db, segments)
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
