"""Serialize approval and policy changes on the persisted push settings version."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping

from sqlalchemy import and_, bindparam, case, event, func, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    SystemSetting,
)
from shared.db.models import (
    PushDispatchJob as Job,
)
from shared.db.setting_lock import lock_setting
from shared.push.after_commit import on_commit
from shared.push.decisions import dynamic_publication_cutoffs
from shared.push.lifecycle import CLAIMED, READY
from shared.push.settings import (
    DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED,
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    MAX_PUSH_TARGET_INTERVAL_SECONDS,
    MIN_PUSH_TARGET_INTERVAL_SECONDS,
    online_deadline,
)
from shared.push.types import (
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_VIDEO,
    PLATFORM_BILIBILI,
    TRIGGER_MODE_AUTO,
    ensure_utc,
)

VERSION_KEY = "__push_policy_version__"
TIMEOUT_KEY = "dynamic_online_push_timeout_minutes"
FIELDS = ("push_target_interval_seconds", "push_auto_rate_limit_enabled", TIMEOUT_KEY)


@dataclass(frozen=True)
class Policy:
    version: int
    push_target_interval_seconds: int
    push_auto_rate_limit_enabled: bool
    dynamic_online_push_timeout_minutes: int

    def values(self) -> dict[str, int | bool]:
        return {key: getattr(self, key) for key in FIELDS}

    def release_interval(self, effective: Mapping[str, int | bool]) -> int:
        # A failed reload must not silently accelerate an administrator's batch.
        return max(
            self.push_target_interval_seconds,
            int(effective["push_target_interval_seconds"]),
        )

    @property
    def auto_interval(self) -> int:
        return (
            self.push_target_interval_seconds
            if self.push_auto_rate_limit_enabled
            else 0
        )

    def automatic_rate(
        self,
        active_interval: int,
        *,
        interval: int,
        enabled: bool | None,
    ) -> tuple[int, bool]:
        """Later reloads must not weaken the limit approved for this batch."""
        limit = max(self.auto_interval, active_interval)
        if enabled or (enabled is None and self.push_auto_rate_limit_enabled):
            limit = max(limit, interval)
        return limit or interval, bool(limit)


def stricter_timeout(current: int, proposed: int) -> int:
    """A zero timeout has no upper bound."""
    return min(current, proposed) if current and proposed else current or proposed


def parse_policy(raw: Mapping[str, str]) -> Policy:
    """Use the same legacy defaults and bounds for approval and hot reload."""

    def number(key, default, minimum, maximum):
        try:
            value = int(raw.get(key, default))
        except ValueError:
            value = default
        return max(minimum, min(maximum, value))

    enabled = raw.get(
        "push_auto_rate_limit_enabled", str(DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED)
    )
    return Policy(
        int(raw.get(VERSION_KEY, 0)),
        number(
            "push_target_interval_seconds",
            DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
            MIN_PUSH_TARGET_INTERVAL_SECONDS,
            MAX_PUSH_TARGET_INTERVAL_SECONDS,
        ),
        enabled.lower() in ("1", "true", "yes", "on"),
        number(
            TIMEOUT_KEY,
            DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
            0,
            MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
        ),
    )


async def read_policy(session: AsyncSession, *, lock: bool = False) -> Policy:
    """When locking, hold through the caller's approval or settings commit."""
    query = select(SystemSetting.key, SystemSetting.value).where(
        SystemSetting.key.in_((*FIELDS, VERSION_KEY))
    )
    if lock:
        await lock_setting(session, VERSION_KEY, "0")
        query = query.with_for_update()
    return parse_policy(dict((await session.execute(query)).all()))


async def apply_policy_update(
    session: AsyncSession, values: dict[str, str], current: Policy
) -> Policy:
    """Prepare one version under the same lock as automatic and manual approval."""
    from shared.push.permit import invalidate

    invalidate(session, policy=True)
    previous = {key: str(value) for key, value in current.values().items()}
    saved = parse_policy({**previous, **values, VERSION_KEY: str(current.version + 1)})
    minutes = saved.dynamic_online_push_timeout_minutes
    old_minutes = current.dynamic_online_push_timeout_minutes
    if minutes and (not old_minutes or minutes < old_minutes):
        await _tighten_jobs(session, minutes, saved.version)
    return saved


@dataclass(slots=True)
class PolicyActivation:
    """All jobs shortened by the same commit share one observation time."""

    version: int
    at: datetime | None = None
    writer: Session | None = field(default=None, repr=False, compare=False)

    def observe(self) -> datetime:
        if self.at is None:
            self.at = utcnow()
        return self.at


@dataclass(slots=True)
class DeadlineChange:
    cutoff: datetime
    previous: datetime | None
    activation: PolicyActivation

    def observe_read(self, reader: Session, cutoff: datetime | None) -> None:
        writer = self.activation.writer
        if (
            self.activation.at is None
            and self.cutoff == cutoff
            and writer is not None
            and reader is not writer
            and reader.get_bind(mapper=Job) is writer.get_bind(mapper=Job)
        ):
            self.activation.observe()

    def effective(self) -> datetime:
        # The original window can itself expire while COMMIT is blocked.
        deadline = max(self.cutoff, self.activation.observe())
        return min(self.previous, deadline) if self.previous else deadline


def observe_job_deadline(
    reader: Session,
    batch_id: int,
    cutoff: datetime | None,
) -> datetime | None:
    """Scalar reads of a job do not emit ORM load or refresh events."""
    from shared.config.service import get_config_service

    if cutoff is None:
        return None
    cutoff = ensure_utc(cutoff)
    change = get_config_service().push_deadline_changes.get(batch_id)
    if change is not None:
        change.observe_read(reader, cutoff)
    return cutoff


async def read_job_deadline(db: AsyncSession, batch_id: int) -> datetime | None:
    # Closing a reader can yield to a disconnect before the caller sees the value.
    cutoff = await db.scalar(
        select(Job.auto_deadline_at).where(Job.batch_id == batch_id)
    )
    return observe_job_deadline(db.sync_session, batch_id, cutoff)


def effective_deadline(batch_id: int, cutoff: datetime) -> datetime:
    from shared.config.service import get_config_service

    change = get_config_service().push_deadline_changes.get(batch_id)
    if change is None or change.cutoff != cutoff:
        return cutoff
    return change.effective()


async def _tighten_jobs(session: AsyncSession, minutes: int, version: int) -> None:
    from shared.config.service import get_config_service
    from shared.push.dispatcher import get_push_dispatcher

    # Each automatic batch approves one event. Use its immutable plan, not the
    # mutable current_batch_id, and fetch only one target even for large groups.
    first_target = (
        select(func.min(PushPlanTarget.target_pk))
        .where(PushPlanTarget.batch_id == Job.batch_id)
        .correlate(Job)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(
            Job.batch_id,
            Job.auto_deadline_at,
            PushQueueItem.platform,
            PushQueueItem.event_type,
            PushQueueItem.source_key,
            PushQueueItem.event_id,
            PushQueueItem.event_time,
            PushQueueItem.event_time_reliable,
        )
        .select_from(Job)
        .join(PushBatch, PushBatch.id == Job.batch_id)
        .join(PushQueueTarget, PushQueueTarget.id == first_target)
        .join(PushQueueItem, PushQueueItem.id == PushQueueTarget.item_id)
        .where(
            Job.phase.in_((READY, CLAIMED)),
            PushBatch.trigger_mode == TRIGGER_MODE_AUTO,
            PushQueueItem.platform == PLATFORM_BILIBILI,
            PushQueueItem.event_type.in_((EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO)),
        )
        .order_by(Job.batch_id)
    )
    rows = rows.all()
    corrected = await dynamic_publication_cutoffs(
        session, ((row.source_key, row.event_id) for row in rows)
    )
    # The stored cutoff fences submissions atomically with the policy version.
    # A stop is observable only once that transaction has actually committed.
    activation = PolicyActivation(version, writer=session.sync_session)
    prepared_at = utcnow()
    changes: dict[int, DeadlineChange] = {}
    active = set()
    for row in rows:
        active.add(row.batch_id)
        try:
            deadline = max(
                prepared_at,
                online_deadline(
                    row,
                    minutes,
                    corrected=corrected.get((row.source_key, row.event_id)),
                ),
            )
        except ValueError, OverflowError:
            deadline = prepared_at
        previous = ensure_utc(row.auto_deadline_at)
        if previous is None or deadline < previous:
            changes[row.batch_id] = DeadlineChange(deadline, previous, activation)

    # Single live dispatcher. Retain evidence only for the outstanding jobs
    # seen at the latest tightening. Startup never infers an old deadline.
    service = get_config_service()
    observed = service.push_deadline_changes
    for bid in observed.keys() - active:
        del observed[bid]
    if not changes:
        return

    # A claim can race the read above. Only shorten handoff, never a worker's
    # receipt lease. A relaxation never modifies the stored deadline.
    cutoff = bindparam("cutoff", type_=Job.auto_deadline_at.type)
    await session.execute(
        update(Job.__table__)
        .where(
            Job.batch_id == bindparam("bid"),
            or_(Job.phase == READY, Job.phase == CLAIMED),
            or_(Job.auto_deadline_at.is_(None), Job.auto_deadline_at > cutoff),
        )
        .values(
            auto_deadline_at=cutoff,
            expires_at=case(
                (and_(Job.phase == READY, Job.expires_at > cutoff), cutoff),
                else_=Job.expires_at,
            ),
        ),
        [{"bid": bid, "cutoff": change.cutoff} for bid, change in changes.items()],
    )
    observed.update(changes)
    service.pending_push_activation = activation

    def publish():
        activation.observe()
        get_push_dispatcher().tighten_deadlines(
            {bid: change.effective() for bid, change in changes.items()}
        )

    on_commit(session, publish)

    # A separate reader can see the committed job while the driver still
    # awaits an ACK. Never assign a later read to an earlier stop timestamp.
    writer = session.sync_session
    outer = writer.get_transaction()

    @event.listens_for(Job, "load")
    @event.listens_for(Job, "refresh")
    def observe_job(job, context, attrs=None):
        if activation.at is not None:
            return
        # A partial refresh must not trigger lazy SQL or count stale fields.
        if attrs is None or "auto_deadline_at" in attrs:
            values = inspect(job).dict
            change = changes.get(values.get("batch_id"))
            if change:
                change.observe_read(
                    context.session, ensure_utc(values.get("auto_deadline_at"))
                )

    @event.listens_for(writer, "after_transaction_end")
    def end_write(_, transaction):
        if transaction is not outer:
            return
        activation.writer = None
        event.remove(Job, "load", observe_job)
        event.remove(Job, "refresh", observe_job)
        # A driver can raise after a successful COMMIT. Retain the time, but
        # never publish on error. A rollback cannot match the stored cutoff.
        activation.observe()
        if service.pending_push_activation is activation:
            service.pending_push_activation = None
