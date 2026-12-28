"""Keep the subscription a poll observed, even across deletion and re-creation."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.adapter.ids import (
    live_room_number,
    normalize_target_id,
    normalize_target_ids,
)
from shared.db.defaults import utcnow
from shared.db.models import PushSubscriptionState
from shared.push.permit import invalidate
from shared.push.types import PLUGIN_LIVE_MONITOR, ensure_utc, from_unix_timestamp


def canonical_member(name: str) -> str:
    kind, sep, raw = name.partition(":")
    if not sep or kind not in ("group", "user"):
        return name
    return f"{kind}:{normalize_target_id(raw)}"


def canonical_scope(entries: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Two spellings cannot prove continuity if their subscription IDs disagree."""
    result: dict[str, str] = {}
    conflicts = set()
    for key, identity in entries:
        name = canonical_member(key)
        if name in result and result[name] != identity:
            conflicts.add(name)
        result[name] = identity
    for name in conflicts:
        del result[name]
    return result


def _joined_at(row: PushSubscriptionState) -> dict[str, str]:
    # A legacy duplicate with a later start imposes the stricter cutoff.
    starts = {}
    for raw, at in (row.joined_at or {}).items():
        name = canonical_member(raw)
        if name not in starts or ensure_utc(datetime.fromisoformat(at)) > ensure_utc(
            datetime.fromisoformat(starts[name])
        ):
            starts[name] = at
    return starts


async def _locked_state(
    db: AsyncSession, plugin: str, key: str
) -> PushSubscriptionState:
    # SQLite ignores FOR UPDATE. Take its writer lock before reading membership.
    model = PushSubscriptionState
    fields = dict(source_plugin=plugin, source_key=key)
    query = (
        select(model)
        .filter_by(**fields)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql" and plugin == PLUGIN_LIVE_MONITOR:
        # Match Admin's room lock even before either spelling owns a queue row.
        number = live_room_number(key) or key
        await db.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(f"live-room:{number}")))
        )
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert

        await db.execute(insert(model).values(**fields).on_conflict_do_nothing())
    row = await db.scalar(query)
    if row is None:
        try:
            async with db.begin_nested():
                row = model(**fields)
                db.add(row)
                await db.flush()
        except IntegrityError:
            row = (await db.scalars(query)).one()
    return row


async def update_subscriptions(
    db: AsyncSession,
    plugin: str,
    key: str,
    keep: set[tuple[str, str]],
    *,
    fresh: bool = False,
    previous: set[tuple[str, str]] | None = None,
) -> None:
    """Run in the same transaction as the Admin mapping edit and revocations."""
    row = await _locked_state(db, plugin, key)
    old = {} if fresh else row.members
    if old is None:
        # First edit of imported mappings may add recipients not present at import.
        old = {
            f"{k}:{normalize_target_id(t)}": ""
            for k, t in (keep if previous is None else previous)
        }
    old = canonical_scope(old.items())
    members = {}
    times = {} if fresh else _joined_at(row)
    joined = {}
    now = utcnow().isoformat()
    for name in {f"{kind}:{normalize_target_id(target)}" for kind, target in keep}:
        # Existing installations predate subscription IDs. Their current, continuous
        # subscriptions retain the empty ID until the first removal.
        if name in old:
            members[name] = old[name]
            if name in times:
                joined[name] = times[name]
        else:
            members[name] = uuid4().hex
            joined[name] = now
    if fresh:
        invalidate(db, source=(plugin, key))
    else:
        for name in old.keys() - members.keys():
            invalidate(db, membership=(plugin, key, name))
    row.joined_at = joined
    row.members = members
    await db.flush()


async def capture_subscriptions(
    plugin: str,
    key: str,
    groups: Iterable[str],
    users: Iterable[str],
    *,
    session: AsyncSession | None = None,
    lock: bool = False,
    event_time: datetime | None = None,
) -> dict[str, str]:
    """Take an immutable copy of the configured recipients before any source I/O."""
    recipients = [
        f"{kind}:{normalize_target_id(target)}"
        for kind, ids in (("group", groups), ("user", users))
        for target in ids
    ]
    # A poll can still advance a pin round with an empty recipient list.
    if not recipients and not lock:
        return {}
    if session is None:
        from shared.push.queue_store import get_session

        async with get_session() as db:
            return await _members(db, plugin, key, recipients, False, event_time)
    return await _members(session, plugin, key, recipients, lock, event_time)


async def _members(db, plugin, key, recipients, lock, event_time):
    if lock:
        row = await _locked_state(db, plugin, key)
    else:
        row = await db.scalar(
            select(PushSubscriptionState)
            .filter_by(source_plugin=plugin, source_key=key)
            .execution_options(populate_existing=True)
        )
    return members_at(row, recipients, event_time)


def members_at(
    row: PushSubscriptionState | None,
    recipients: Iterable[str],
    event_time: datetime | None,
    *,
    legacy_pending: bool = False,
) -> dict[str, str]:
    """Apply subscription history to an already loaded row, including a batched restore."""
    if row is None or row.members is None:
        return dict.fromkeys(recipients, "")
    members = canonical_scope(row.members.items())
    starts = _joined_at(row)
    published = ensure_utc(event_time)
    scope = {}
    for name in recipients:
        if name not in members:
            continue
        if (
            legacy_pending
            and members[name]
            and (published is None or name not in starts)
        ):
            # 旧快照没有订阅 ID，不能把当前身份补写成原身份。
            continue
        if published is not None and name in starts:
            joined = ensure_utc(datetime.fromisoformat(starts[name]))
            if published < joined:
                continue
        scope[name] = members[name]
    return scope


def pending_members(
    row: PushSubscriptionState | None,
    groups: list[str],
    users: list[str],
    *,
    observed_at: float | None,
    event_time: float | None = None,
) -> tuple[list[str], list[str]]:
    """Keep the saved addresses and order, never rebuilding an emptied pending list."""
    groups, users = normalize_target_ids(groups), normalize_target_ids(users)
    if row is None or row.members is None or not (groups or users):
        return groups, users
    times = [at for at in (observed_at, event_time) if at is not None]
    cutoff = from_unix_timestamp(min(times)) if times else None
    group_keys = [(value, canonical_member(f"group:{value}")) for value in groups]
    user_keys = [(value, canonical_member(f"user:{value}")) for value in users]
    names = (name for _, name in group_keys + user_keys)
    eligible = members_at(row, names, cutoff, legacy_pending=True)
    return (
        [value for value, name in group_keys if name in eligible],
        [value for value, name in user_keys if name in eligible],
    )


async def sync_live_starts(db: AsyncSession, sources: set[str]) -> None:
    """Share the earliest continuous start, never a retired source's approval ID."""
    rows = (
        await db.scalars(
            select(PushSubscriptionState).where(
                PushSubscriptionState.source_plugin == "live_monitor",
                PushSubscriptionState.source_key.in_(sources),
            )
        )
    ).all()
    starts = {}
    for row in rows:
        joined = _joined_at(row)
        for name in canonical_scope((row.members or {}).items()):
            # 导入的连续订阅没有时间下界，不能因同号项重新启用而截断。
            start = joined.get(name)
            if (
                name not in starts
                or start is None
                or (
                    starts[name]
                    and ensure_utc(datetime.fromisoformat(start))
                    < ensure_utc(datetime.fromisoformat(starts[name]))
                )
            ):
                starts[name] = start
    for row in rows:
        row.joined_at = {
            name: starts[name]
            for name in canonical_scope((row.members or {}).items())
            if starts.get(name)
        }
    await db.flush()
