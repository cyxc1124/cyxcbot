"""Keep the subscription a poll observed, even across deletion and re-creation."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.adapter.ids import normalize_target_id
from shared.db.defaults import utcnow
from shared.db.models import PushSubscriptionState
from shared.push.permit import invalidate
from shared.push.types import ensure_utc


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
    if db.get_bind().dialect.name == "sqlite":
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
    members = {}
    times = {} if fresh else (row.joined_at or {})
    joined = {}
    now = utcnow().isoformat()
    for kind, target in keep:
        name = f"{kind}:{normalize_target_id(target)}"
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
    if row is None or row.members is None:
        return dict.fromkeys(recipients, "")
    starts = row.joined_at or {}
    published = ensure_utc(event_time)
    scope = {}
    for name in recipients:
        if name not in row.members:
            continue
        if published is not None and name in starts:
            joined = ensure_utc(datetime.fromisoformat(starts[name]))
            if published < joined:
                continue
        scope[name] = row.members[name]
    return scope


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
        for name in row.members:
            # 导入的连续订阅没有时间下界，不能因同号项重新启用而截断。
            start = (row.joined_at or {}).get(name)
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
        row.joined_at = {name: starts[name] for name in row.members if starts[name]}
    await db.flush()
