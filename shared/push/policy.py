"""Serialize approval and policy changes on the persisted push settings version."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from sqlalchemy import and_, bindparam, case, event, func, or_, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushCommand,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    SystemSetting,
)
from shared.db.models import (
    PushDispatchJob as Job,
)
from shared.push.outbox import CLAIMED, READY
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

    def automatic_rate(
        self,
        effective: Mapping[str, int | bool],
        *,
        interval: int,
        enabled: bool | None,
    ) -> tuple[int, bool]:
        """Freeze the strictest enabled rate, including the last applied policy."""
        # A transient DB update may never become effective. No later successful
        # reload can repair a more permissive rate already frozen into a job.
        limits = []
        if self.push_auto_rate_limit_enabled:
            limits.append(self.push_target_interval_seconds)
        if effective["push_auto_rate_limit_enabled"]:
            limits.append(int(effective["push_target_interval_seconds"]))
        if enabled or (enabled is None and self.push_auto_rate_limit_enabled):
            limits.append(interval)
        return max(limits, default=interval), bool(limits)


@dataclass(frozen=True)
class PolicyUpdate:
    actor: str
    command_id: str | None
    expected_version: int | None
    expected: dict[str, int | bool] | None
    payload: dict

    async def reserve(self, session: AsyncSession) -> PushCommand:
        from shared.push.command_store import reserve_command

        entry = await reserve_command(
            session,
            action="settings",
            actor=self.actor,
            command_id=self.command_id,
            payload=self.payload,
        )
        if entry is None:
            raise ValueError("请提供推送设置操作标识")
        return entry


@dataclass(frozen=True)
class PolicyReceipt:
    version: int
    replayed: bool = False
    timeout_minutes: int = 0


class PolicyConflict(ValueError):
    pass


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
        # Materialize the guard even on a fresh installation. The INSERT also takes
        # SQLite's writer lock before the first policy read.
        dialect = session.get_bind(mapper=SystemSetting).dialect.name
        values = {"key": VERSION_KEY, "value": "0"}
        if dialect in {"mysql", "mariadb"}:
            stmt = mysql_insert(SystemSetting).values(values)
            stmt = stmt.on_duplicate_key_update(key=stmt.inserted.key)
        else:
            insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
            stmt = insert(SystemSetting).values(values).on_conflict_do_nothing()
        await session.execute(stmt)
        # Lock the guard separately before reading *any* of the policy fields.
        # PostgreSQL can otherwise return pre-wait values for the other rows.
        if dialect != "sqlite":
            await session.scalar(
                select(SystemSetting.value)
                .where(SystemSetting.key == VERSION_KEY)
                .with_for_update()
            )
            query = query.with_for_update()
    return parse_policy(dict((await session.execute(query)).all()))


async def prepare_policy_update(
    session: AsyncSession,
    values: dict[str, str],
    command: PolicyUpdate | None,
    *,
    current: Policy,
) -> PolicyReceipt:
    """Apply preconditions and tighten existing jobs in the caller's transaction."""
    entry = None
    if command:
        if command.command_id:
            entry = await command.reserve(session)
            if entry.result is not None:
                if entry.result.get("cancelled"):
                    raise PolicyConflict("该推送设置请求已撤销，请使用新的操作标识")
                return PolicyReceipt(entry.result["version"], replayed=True)
        if (
            command.expected_version is not None
            and command.expected_version != current.version
        ):
            raise PolicyConflict("推送设置版本已变化，请刷新后重新确认")
        if command.expected is not None:
            if command.expected.keys() != (values.keys() & set(FIELDS)):
                raise ValueError("请仅提供本次修改的全部推送字段的原值")
            if any(
                getattr(current, key) != value
                for key, value in command.expected.items()
            ):
                raise PolicyConflict("所修改的推送设置已变化，请刷新后重新确认")

    from shared.push.permit import invalidate

    invalidate(session, policy=True)
    version = current.version + 1
    if entry is not None:
        entry.result = {"version": version}
    minutes = 0
    if TIMEOUT_KEY in values:
        minutes = parse_policy(values).dynamic_online_push_timeout_minutes
        previous = current.dynamic_online_push_timeout_minutes
        if minutes and (not previous or minutes < previous):
            await _tighten_jobs(session, minutes)
    return PolicyReceipt(version, timeout_minutes=minutes)


async def _tighten_jobs(session: AsyncSession, minutes: int) -> None:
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
    deadlines: dict[int, datetime] = {}
    for row in rows:
        try:
            deadline = online_deadline(row, minutes)
        except ValueError, OverflowError:
            deadline = utcnow()
        previous = ensure_utc(row.auto_deadline_at)
        if previous is None or deadline < previous:
            deadlines[row.batch_id] = deadline
    if not deadlines:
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
        [{"bid": bid, "cutoff": value} for bid, value in deadlines.items()],
    )

    # Publish before yielding control for a full config reload or its callbacks.
    def publish(_):
        get_push_dispatcher().tighten_deadlines(deadlines)

    event.listen(session.sync_session, "after_commit", publish, once=True)
