"""Separate evidence about a captured recipient from admission to a snapshot."""

from __future__ import annotations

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
    TARGET_STATUS_PENDING,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    PlannedTarget,
    PushEnqueueRequest,
)


def member_name(target: PlannedTarget | PushQueueTarget) -> str:
    return f"{target.target_type}:{normalize_target_id(target.target_id)}"


def legacy_request(request: PushEnqueueRequest) -> bool:
    return request.enqueue_reason == REASON_LEGACY_PENDING or "legacy_fingerprint" in (
        request.payload or {}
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


def index_targets(request: PushEnqueueRequest) -> dict[str, PlannedTarget]:
    plans: dict[str, PlannedTarget] = {}
    legacy = legacy_request(request)
    for target in request.targets:
        name = member_name(target)
        current = plans.get(name)
        # A proven body receipt wins over an alias with the same pending body.
        # Bare duplicate rows from old callers have no such evidence.
        if (
            current is not None
            and current.status == TARGET_STATUS_PENDING
            and target.status == TARGET_STATUS_SENT
            and target.sent_at is not None
            and target.total_parts
            and not _invalid_completion(target)
            and target.plan_fingerprint
            and target.plan_fingerprint == current.plan_fingerprint
        ):
            plans[name] = target
            continue
        # Legacy pending lists may include multiple spellings of the same ID.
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
    return plans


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
        statuses = {decisions[name] for name in plans}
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
) -> Literal["skip", "confirm", "advance", "conflict", "metadata"]:
    """A full receipt proves the body independently of a later renderer's cursor."""
    if member.status not in SENDABLE_TARGET_STATUSES:
        return "skip"
    confirmed = plan.status == TARGET_STATUS_SENT
    advances = plan.part_progress > member.part_progress
    # Ordinary collection cannot rewrite a fixed plan. An imported receipt
    # needs both its original subscription and independently identifiable content.
    if request.subscription_scope is None and member.subscription_id:
        return "skip"
    payload = request.payload or {}
    kind = payload.get("snapshot_kind")
    if (
        payload.get("missing_legacy_body")
        or (kind == "pending_delivery" and not payload.get("segments"))
        or (kind == "x_legacy_pending" and not payload.get("plan_fingerprint"))
    ):
        return "skip"
    trusted = bool(payload) and (
        request.subscription_scope is not None or legacy_request(request)
    )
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
                or (member.plan_fingerprint and not plan.plan_fingerprint)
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
