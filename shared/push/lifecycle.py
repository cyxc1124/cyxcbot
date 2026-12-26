"""Automatic submission stops at the UTC deadline. Receipts retain their own lease."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, case, exists, or_, select

from shared.db.models import PushDispatchJob as Job
from shared.db.models import PushQueueTarget

READY = "ready"
CLAIMED = "claimed"
SETTLING = "settling"
CLOSED = "closed"
TIMEOUT_REASON = "已达到在线自动推送时限，剩余目标等待管理员处理"


def before_deadline(now: datetime):
    return or_(Job.auto_deadline_at.is_(None), Job.auto_deadline_at > now)


def pending_receipt(job=Job):
    return exists(
        select(PushQueueTarget.id)
        .where(
            PushQueueTarget.owner_batch_id == job.batch_id,
            PushQueueTarget.in_flight_part.is_not(None),
        )
        .correlate(job)
    )


def recovery_deadline(job=Job):
    """Recover overdue work independently of handoff and worker lease extensions."""
    return case(
        (
            and_(
                job.auto_deadline_at < job.expires_at,
                or_(
                    job.phase == READY,
                    and_(job.phase == CLAIMED, ~pending_receipt(job)),
                ),
            ),
            job.auto_deadline_at,
        ),
        else_=job.expires_at,
    )
