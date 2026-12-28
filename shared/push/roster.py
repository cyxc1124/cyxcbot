"""Separate evidence about a captured recipient from admission to a snapshot."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Literal

from shared.adapter.ids import normalize_target_id
from shared.db.models import PushQueueItem, PushQueueTarget
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    REASON_LEGACY_PENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_SKIPPED,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_TARGET_STATUSES,
    PlannedTarget,
    PushEnqueueRequest,
    ensure_utc,
)

STOP_STATUSES = TERMINAL_TARGET_STATUSES | {TARGET_STATUS_UNCERTAIN}


def member_name(target: PlannedTarget | PushQueueTarget) -> str:
    return f"{target.target_type}:{normalize_target_id(target.target_id)}"


def legacy_request(request: PushEnqueueRequest) -> bool:
    payload = request.payload or {}
    return (
        request.imported_pending
        or request.enqueue_reason == REASON_LEGACY_PENDING
        or "legacy_fingerprint" in payload
        or payload.get("snapshot_kind") in ("pending_delivery", "x_legacy_pending")
    )


def _time_bound_plan(plan: PlannedTarget) -> PlannedTarget:
    """Time proves eligibility, not the subscription that received an old body."""
    if plan.status != TARGET_STATUS_SENT and not plan.part_progress:
        return plan
    if plan.status in TERMINAL_TARGET_STATUSES and plan.status != TARGET_STATUS_SENT:
        return PlannedTarget(
            plan.target_type,
            plan.target_id,
            status=plan.status,
            last_error=plan.last_error,
        )
    return PlannedTarget(
        plan.target_type,
        plan.target_id,
        status=TARGET_STATUS_UNCERTAIN,
        evidence_kind="conflict",
        last_error="缺少历史投递的原订阅身份，送达待核实",
    )


def _whole_receipt(plan: PlannedTarget) -> bool:
    return (
        plan.status == TARGET_STATUS_SENT
        and plan.evidence_kind == "whole"
        and not plan.part_progress
        and plan.total_parts is None
        and not plan.had_at_all_prefix
    )


def _invalid_completion(plan: PlannedTarget) -> bool:
    return plan.status == TARGET_STATUS_SENT and (
        (
            plan.total_parts is not None
            and (plan.total_parts < 1 or plan.part_progress != plan.total_parts)
        )
        or (plan.had_at_all_prefix and plan.part_progress <= 1)
    )


def _admit(plan: PlannedTarget) -> PlannedTarget:
    if _invalid_completion(plan):
        return replace(
            plan,
            status=TARGET_STATUS_UNCERTAIN,
            part_progress=0,
            sent_at=None,
            last_error="历史完成记录缺少一致的正文回执，等待核实",
        )
    return plan


def _merge_aliases(rows: list[PlannedTarget]) -> PlannedTarget:
    """Resolve one original recipient from the entire set, independent of order."""
    if len(rows) == 1:
        return rows[0]
    fingerprints = {r.plan_fingerprint for r in rows if r.plan_fingerprint}
    totals = {r.total_parts for r in rows if r.total_parts is not None}
    layouts = {r.had_at_all_prefix for r in rows if r.part_progress}
    total = next(iter(totals)) if len(totals) == 1 else None
    fingerprint = next(iter(fingerprints)) if len(fingerprints) == 1 else ""
    # An offset cannot cross a body/layout change. A terminal subscription
    # decision never grants an ordinary retry, even with duplicate entries.
    statuses = {r.status for r in rows}
    priority = (
        TARGET_STATUS_SENT,
        TARGET_STATUS_UNSUBSCRIBED,
        TARGET_STATUS_REJECTED,
        TARGET_STATUS_SKIPPED,
        TARGET_STATUS_UNCERTAIN,
        TARGET_STATUS_FAILED,
        TARGET_STATUS_PENDING,
    )
    status = next((kind for kind in priority if kind in statuses), None)
    if status is None:
        raise ValueError("无效的推送目标状态")
    winner = max(
        (r for r in rows if r.status == status),
        key=lambda r: (
            r.part_progress,
            ensure_utc(r.sent_at).isoformat() if r.sent_at else "",
            r.plan_fingerprint,
            r.had_at_all_prefix,
            r.last_error or "",
        ),
    )
    if status in (
        TARGET_STATUS_REJECTED,
        TARGET_STATUS_SKIPPED,
        TARGET_STATUS_UNSUBSCRIBED,
    ):
        return winner
    # Never manufacture proof for a cursor using an unrelated renderer hint.
    # A complete, independent receipt does not rely on an earlier offset.
    if (
        (
            status != TARGET_STATUS_SENT
            and fingerprints
            and any(r.part_progress and not r.plan_fingerprint for r in rows)
        )
        or any(r.evidence_kind == "conflict" for r in rows)
        or len(fingerprints) > 1
        or len(totals) > 1
        or len(layouts) > 1
        or any(
            _invalid_completion(r)
            or r.part_progress < 0
            or (
                total is not None
                and (
                    r.part_progress > total
                    or (r.status != TARGET_STATUS_SENT and r.part_progress >= total)
                )
            )
            for r in rows
        )
        or any(
            _invalid_completion(replace(r, total_parts=total))
            for r in rows
            if not _whole_receipt(r)
        )
    ):
        return PlannedTarget(
            winner.target_type,
            winner.target_id,
            status=TARGET_STATUS_UNCERTAIN,
            evidence_kind="conflict",
            last_error="同一接收人的正文或分段证据冲突，等待核实",
        )
    if status == TARGET_STATUS_SENT:
        return replace(
            winner,
            total_parts=None if _whole_receipt(winner) else total,
            plan_fingerprint=fingerprint,
        )
    cursor = max(rows, key=lambda row: row.part_progress)
    return replace(
        winner,
        total_parts=total,
        plan_fingerprint=cursor.plan_fingerprint
        if cursor.part_progress
        else fingerprint,
        part_progress=cursor.part_progress,
        had_at_all_prefix=bool(cursor.part_progress and cursor.had_at_all_prefix),
    )


def index_targets(
    request: PushEnqueueRequest, scope: dict[str, str] | None = None
) -> dict[str, PlannedTarget]:
    grouped = defaultdict(list)
    for target in request.targets:
        name = member_name(target)
        # Resolve trust before comparing aliases. An unproven confirmation
        # cannot overrule a separate decision to skip this recipient.
        if request.subscription_scope is None and scope and scope.get(name):
            target = _time_bound_plan(target)
        grouped[name].append(target)
    return {name: _merge_aliases(rows) for name, rows in grouped.items()}


def bound_stops(
    plans: dict[str, PlannedTarget],
    scope: dict[str, str],
    match: PushQueueItem | None,
) -> dict[str, PlannedTarget]:
    """A late unscoped receipt cannot open a snapshot, even for an original member."""
    existing = {member_name(t) for t in match.targets} if match else set()
    # index_targets has reduced time-only evidence to a stop. resolve_roster
    # verifies the specific member's channel and subscription before merging.
    return {
        name: plan
        for name, plan in plans.items()
        if not scope[name] or (name in existing and plan.status in STOP_STATUSES)
    }


@dataclass
class Roster:
    observations: dict[str, PlannedTarget] = field(default_factory=dict)
    additions: dict[str, PlannedTarget] = field(default_factory=dict)
    blocked: (
        Literal["ignored", "skipped", "already_expired", "already_completed"] | None
    ) = None


def resolve_roster(
    plans: dict[str, PlannedTarget],
    scope: dict[str, str],
    decisions: dict[str, str],
    rows: list[PushQueueItem],
    match: PushQueueItem | None,
    *,
    missing_roster: bool,
) -> Roster:
    """A wildcard closes admission. Only a matching member can receive evidence."""
    existing = {member_name(t): t for t in match.targets} if match else {}
    occupied = {member_name(t) for row in rows if row is not match for t in row.targets}
    ignored = decisions.get("*") == QUEUE_STATUS_IGNORED or any(
        row.status == QUEUE_STATUS_IGNORED for row in rows
    )
    roster = Roster()
    for name, plan in plans.items():
        member = existing.get(name)
        if member is not None:
            if match.status == QUEUE_STATUS_IGNORED:
                roster.blocked = "ignored"
            elif (
                match.status in ACTIVE_QUEUE_STATUSES
                and member.status in SENDABLE_TARGET_STATUSES
            ):
                if (
                    member.subscription_id == scope[name]
                    and member.channel == plan.resolved_channel()
                ):
                    roster.observations[name] = plan
                else:
                    roster.blocked = "skipped"
        elif name in decisions:
            continue
        elif ignored:
            roster.blocked = "ignored"
        elif name not in occupied:
            if missing_roster:
                roster.blocked = "skipped"
            else:
                roster.additions[name] = _admit(plan)

    if roster.additions or roster.observations:
        roster.blocked = None
    elif plans.keys() <= decisions.keys():
        # A room-level hold blocks other bodies. A later verified receipt
        # for this exact body still determines the idempotent response.
        statuses = {
            TARGET_STATUS_SENT
            if name in existing and existing[name].status == TARGET_STATUS_SENT
            else decisions[name]
            for name in plans
        }
        if statuses == {TARGET_STATUS_UNSUBSCRIBED}:
            roster.blocked = "skipped"
        elif QUEUE_STATUS_IGNORED in statuses:
            roster.blocked = "ignored"
        elif statuses & {QUEUE_STATUS_EXPIRED, TARGET_STATUS_UNCERTAIN}:
            roster.blocked = "already_expired"
        else:
            roster.blocked = "already_completed"
    return roster


def evidence_for(
    member: PushQueueTarget,
    plan: PlannedTarget,
    request: PushEnqueueRequest,
    *,
    sealed: bool,
) -> Literal[
    "skip",
    "confirm",
    "reject",
    "retire",
    "advance",
    "partial_unknown",
    "conflict",
    "metadata",
]:
    """A full receipt proves the body independently of a later renderer's cursor."""
    if member.status not in SENDABLE_TARGET_STATUSES:
        return "skip"
    # An explicit stop can withdraw a retry even without a usable body.
    # It never establishes a successful delivery or a new offset.
    if plan.status in (TARGET_STATUS_SKIPPED, TARGET_STATUS_UNSUBSCRIBED):
        return "retire"
    if plan.status == TARGET_STATUS_REJECTED:
        if (
            member.in_flight_part is not None
            or member.status == TARGET_STATUS_UNCERTAIN
        ):
            return "conflict"
        return "reject"
    confirmed = plan.status == TARGET_STATUS_SENT
    advances = plan.part_progress > member.part_progress
    # With time alone ingestion has already reduced receipts to stops.
    # Ordinary observations cannot overwrite an identified subscription.
    if request.subscription_scope is None and member.subscription_id:
        if plan.evidence_kind == "conflict" or confirmed:
            return "conflict"
        if (
            plan.status == TARGET_STATUS_UNCERTAIN
            and member.status != TARGET_STATUS_UNCERTAIN
        ):
            return "conflict"
        return "skip"
    payload = request.payload or {}
    kind = payload.get("snapshot_kind")
    uncertain = plan.status == TARGET_STATUS_UNCERTAIN
    if plan.evidence_kind == "conflict":
        return "conflict"
    if (
        payload.get("missing_legacy_body")
        or (kind == "pending_delivery" and not payload.get("segments"))
        or (kind == "x_legacy_pending" and not payload.get("plan_fingerprint"))
    ):
        if (uncertain or confirmed) and member.status != TARGET_STATUS_UNCERTAIN:
            return "conflict"
        return "skip"
    trusted = bool(payload) and (
        request.subscription_scope is not None or legacy_request(request)
    )
    # Approval freezes the send cursor, not the admission of contradictory
    # evidence. Compare even equal or lower offsets before the sealed gate.
    if not confirmed and (
        (plan.part_progress and not plan.plan_fingerprint and member.plan_fingerprint)
        or (
            member.part_progress
            and not member.plan_fingerprint
            and plan.plan_fingerprint
        )
    ):
        return "conflict"
    if trusted or uncertain:
        prior = PlannedTarget(
            member.target_type,
            member.target_id,
            part_progress=member.part_progress,
            total_parts=member.total_parts,
            plan_fingerprint=member.plan_fingerprint,
            had_at_all_prefix=member.had_at_all_prefix,
        )
        if _merge_aliases([prior, plan]).evidence_kind == "conflict":
            return "conflict"
    if uncertain:
        if member.status != TARGET_STATUS_UNCERTAIN:
            # An unresolved next segment does not invalidate the preceding
            # receipts from the very same layout. Never skip a local reservation.
            if (
                trusted
                and advances
                and plan.plan_fingerprint
                and member.in_flight_part is None
            ):
                return "partial_unknown"
            return "conflict"
        if advances:
            return "conflict"
    # An approval freezes the starting position. A newly discovered bound
    # can still disprove a later render, including after recovery or failure.
    if (
        trusted
        and not confirmed
        and not advances
        and (
            (member.total_parts is None and plan.total_parts is not None)
            or (
                not member.part_progress
                and not member.plan_fingerprint
                and plan.plan_fingerprint
            )
        )
    ):
        return "metadata"
    if uncertain:
        # Reobserving the same unknown is not new evidence against an
        # explicit retry. Incompatible layouts were fenced above.
        return "skip"
    if sealed and (not trusted or not (confirmed or advances)):
        return "skip"
    if not (confirmed or advances) and member.status != TARGET_STATUS_PENDING:
        return "skip"

    explicitly_different = (
        member.plan_fingerprint
        and plan.plan_fingerprint
        and member.plan_fingerprint != plan.plan_fingerprint
    )
    ambiguous_offset = (
        (
            member.total_parts is not None
            and plan.total_parts not in (None, member.total_parts)
        )
        or (
            member.part_progress
            and plan.part_progress
            and member.had_at_all_prefix != plan.had_at_all_prefix
        )
        or (
            not confirmed
            and advances
            and (
                member.in_flight_part is not None
                or member.status == TARGET_STATUS_UNCERTAIN
                or (
                    member.total_parts is not None
                    and plan.part_progress >= member.total_parts
                )
            )
        )
    )
    if _invalid_completion(plan) or explicitly_different or ambiguous_offset:
        return "conflict" if trusted and (confirmed or advances) else "skip"
    if confirmed:
        return "confirm"
    if advances:
        return "advance"
    return "metadata"
