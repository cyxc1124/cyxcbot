"""One read-only interpretation of an approved member and this plan's receipts."""

from __future__ import annotations

from dataclasses import dataclass

from shared.db.models import PushPlanTarget, PushQueueTarget
from shared.push.lifecycle import TIMEOUT_REASON
from shared.push.types import (
    OUTCOME_ABORTED,
    OUTCOME_EXPIRED,
    OUTCOME_FAILED,
    OUTCOME_PARTIAL,
    OUTCOME_SUCCESS,
    REASON_OFFLINE_BACKLOG,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_SKIPPED,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TargetRecordSnapshot,
)

STOP_REASONS = {
    "aborted": "管理员请求中止",
    "interrupted": "批次执行中断",
    REASON_OFFLINE_BACKLOG: "更正后的发布时间早于通道恢复时间，等待人工放行",
    "channel_lost": "通道离线或连接已变化",
    "deadline": TIMEOUT_REASON,
    "source_expired": "来源已失效",
    "unverifiable": "当前状态无法核实",
    "not_sent": "本次未提交",
    "unsubscribed": "目标已取消订阅或停用",
    "legacy_skipped": "历史投递已跳过该接收人",
    "legacy_rejected": "历史投递已被明确拒绝",
    "legacy_confirmed": "已补录同一正文的送达记录",
    "legacy_progress": "已补录同一正文的分段进度",
    "legacy_conflict": "补录进度与原计划冲突，等待核实",
}


@dataclass(frozen=True)
class MemberResult:
    snapshot: TargetRecordSnapshot
    confirmed_body: bool
    attempted: bool
    interrupted: bool
    stop: str | None


def classify_member(
    target: PushQueueTarget,
    plan: PushPlanTarget,
    receipts: list[tuple[str, str]],
    *,
    managed: bool,
    ambiguous: bool = False,
    expired: bool = False,
    stop: str | None = None,
) -> MemberResult:
    """Queue risk can outlive an approval. Never copy it into a later audit."""
    submitted = [
        (key, status)
        for key, status in receipts
        if status in ("confirmed", "unknown", "rejected")
    ]
    last = submitted[-1][1] if submitted else None
    confirmed = {key for key, status in submitted if status == "confirmed"}
    body = {key for key in confirmed if key.startswith("body:")}
    stop = plan.stop_reason or stop
    # Old local callers without a dispatcher job wrote terminal handler results
    # directly. A managed plan always needs the final body checkpoint.
    legacy_result = not managed and target.owner_batch_id == plan.batch_id and not stop
    final_key = (
        f"body:{target.total_parts - int(target.had_at_all_prefix) - 1}"
        if target.total_parts
        else None
    )
    completed = target.status == TARGET_STATUS_SENT and (
        final_key in body or (legacy_result and not submitted)
    )
    # Earlier approvals have no independent refusal classification.
    terminal_rejected = plan.terminal_rejected
    if terminal_rejected is None:
        terminal_rejected = target.status == TARGET_STATUS_REJECTED
    status, error = TARGET_STATUS_PENDING, None
    if completed:
        status = TARGET_STATUS_SENT
    elif last == "unknown" or ambiguous:
        status = TARGET_STATUS_UNCERTAIN
        error = (
            "提醒已失效，在途请求送达情况待核实，不能重发"
            if expired
            or target.status in (TARGET_STATUS_UNSUBSCRIBED, TARGET_STATUS_SKIPPED)
            else "送达待核实，重发可能重复"
        )
    elif terminal_rejected and (
        last == "rejected" or plan.failure_recorded or legacy_result
    ):
        status = TARGET_STATUS_REJECTED
        error = plan.failure_reason or "平台已拒绝本次发送"
    elif last == "rejected" or plan.failure_recorded:
        status = TARGET_STATUS_FAILED
        error = plan.failure_reason or (
            "平台已拒绝本次发送" if last == "rejected" else "本次发送失败"
        )
    elif target.status == TARGET_STATUS_UNSUBSCRIBED:
        status = TARGET_STATUS_UNSUBSCRIBED
        stop = plan.stop_reason or "unsubscribed"
        error = STOP_REASONS["unsubscribed"]
    elif expired:
        stop = plan.stop_reason or "source_expired"
    return MemberResult(
        TargetRecordSnapshot(
            channel=target.channel,
            target_type=target.target_type,
            target_id=target.target_id,
            status=status,
            part_progress=len(confirmed),
            total_parts=target.total_parts,
            error=error,
        ),
        confirmed_body=bool(body),
        attempted=bool(submitted or ambiguous or plan.failure_recorded or completed),
        interrupted=ambiguous
        or (
            status == TARGET_STATUS_PENDING
            and stop
            in ("aborted", "interrupted", "channel_lost", REASON_OFFLINE_BACKLOG)
        ),
        stop=stop,
    )


@dataclass(frozen=True)
class PlanResult:
    outcome: str
    counted_as_aborted: bool
    reason: str | None
    snapshots: tuple[TargetRecordSnapshot, ...]
    stops: frozenset[str]
    audit: bool


def classify_plan(
    members: list[MemberResult],
    *,
    expired: bool,
    requested: bool,
    reason: str | None,
) -> PlanResult:
    """Count a plan once. A stop cannot turn a final receipt into unexecuted work."""
    snapshots = tuple(m.snapshot for m in members)
    statuses = {t.status for t in snapshots}
    interrupted = any(m.interrupted for m in members)
    pending = TARGET_STATUS_PENDING in statuses
    stops = tuple(dict.fromkeys(m.stop for m in members if m.stop))
    if statuses == {TARGET_STATUS_SENT}:
        outcome = OUTCOME_SUCCESS
    elif TARGET_STATUS_SENT in statuses or any(m.confirmed_body for m in members):
        outcome = OUTCOME_PARTIAL
    elif statuses & {TARGET_STATUS_FAILED, TARGET_STATUS_REJECTED}:
        outcome = OUTCOME_FAILED
    elif interrupted:
        outcome = OUTCOME_ABORTED
    elif expired or statuses == {TARGET_STATUS_UNSUBSCRIBED}:
        outcome = OUTCOME_EXPIRED
    elif requested and pending:
        outcome = OUTCOME_ABORTED
    else:
        outcome = OUTCOME_FAILED
    # A no-attempt expiration has only an operation record. Recovery must
    # not convert it to an abort requested later for a different sibling.
    audit = not expired or any(m.attempted for m in members)
    counted = interrupted or (
        requested and audit and (pending or outcome == OUTCOME_PARTIAL)
    )
    reasons = [STOP_REASONS[s] for s in stops if s in STOP_REASONS]
    reasons.extend(t.error for t in snapshots if t.error)
    # Prefer stable plan facts over transient worker diagnostics. A later
    # successful retry must not display its earlier rejection as a failure.
    if reason and not reasons and outcome != OUTCOME_SUCCESS:
        reasons.append(reason)
    return PlanResult(
        outcome=outcome,
        counted_as_aborted=counted,
        reason="；".join(dict.fromkeys(reasons)) or None,
        snapshots=snapshots,
        stops=frozenset(stops),
        # An unsubmitted expiration already has an operation record. Its
        # immutable stop still contributes to the batch exactly once.
        audit=audit,
    )
