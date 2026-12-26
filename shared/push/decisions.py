"""Keep recipient decisions after the queue releases its message snapshots."""

from datetime import datetime
from itertools import batched

from sqlalchemy import and_, bindparam, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shared.adapter.ids import live_room_number, normalize_target_id
from shared.db.models import PushAttempt, PushDecision, PushQueueItem, PushQueueTarget
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_SKIPPED,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_QUEUE_STATUSES,
    PushEnqueueRequest,
    dedupe_key_for,
    ensure_utc,
)

_OBSERVED = "observed"
DYNAMIC_SCOPE = "dynamic_scope"
_PIN_SCOPE = "pin_scope"
_PIN_ROUND = "pin_round"


def _event_key(platform: str, event_type: str, source: str, event: str) -> str:
    # Keep the spelling of the subscription owner, normalize only the session.
    if platform == PLATFORM_BILIBILI and event_type in (
        EVENT_TYPE_LIVE_START,
        EVENT_TYPE_LIVE_END,
    ):
        prefix, sep, suffix = event.partition(":")
        number = live_room_number(source)
        if number and sep and live_room_number(prefix) == number:
            event = f"{number}:{suffix}"
    return dedupe_key_for(platform, event_type, source, event)


def _sources(platform: str, event_type: str, source: str, event: str) -> dict[str, str]:
    keys = [source]
    if platform == PLATFORM_BILIBILI and event_type in (
        EVENT_TYPE_LIVE_START,
        EVENT_TYPE_LIVE_END,
    ):
        from shared.push.live_sources import live_room_variants

        keys = live_room_variants(source)
    return {_event_key(platform, event_type, key, event): key for key in keys}


async def sent_receipts(
    db: AsyncSession, platform: str, event_type: str, source_key: str, event_id: str
) -> list[tuple[str, str, str]]:
    """Keep original source and subscription together for live start eligibility."""
    sources = _sources(platform, event_type, source_key, event_id)
    rows = await db.execute(
        select(
            PushDecision.event_key,
            PushDecision.target_key,
            PushDecision.subscription_id,
        )
        .where(
            PushDecision.event_key.in_(sources),
            PushDecision.decision == TARGET_STATUS_SENT,
        )
        .order_by(PushDecision.id)
    )
    return [(sources[key], target, subscription) for key, target, subscription in rows]


async def read_decisions(
    db: AsyncSession,
    request: PushEnqueueRequest | PushQueueItem,
    *,
    reopen_terminal: bool = False,
    scope: dict[str, str] | None = None,
) -> tuple[dict[str, str], datetime | None]:
    """Suppress repeats even after re-subscription. Only a new pin round resets decisions."""
    sources = _sources(
        request.platform,
        request.event_type,
        str(request.source_key),
        str(request.event_id),
    )
    matching = PushDecision.event_key.in_(sources)
    if reopen_terminal and request.event_type == EVENT_TYPE_PINNED:
        await db.execute(delete(PushDecision).where(matching))
        return {}, None
    rows = await db.execute(
        select(
            PushDecision.event_key,
            PushDecision.target_key,
            PushDecision.subscription_id,
            PushDecision.decision,
            PushDecision.created_at,
        ).where(matching)
    )
    decisions = {}
    cutoff = None
    for key, target, identity, decision, at in rows:
        if decision == _PIN_ROUND:
            continue
        at = ensure_utc(at)
        cutoff = min(cutoff, at) if cutoff else at
        if decision in (_PIN_SCOPE, DYNAMIC_SCOPE):
            continue
        if decision == _OBSERVED:
            # A replacement may already have joined before the poll returned.
            # Compare IDs only within the source that captured this subscription.
            if (
                scope is not None
                and sources[key] == str(request.source_key)
                and target in scope
                and scope[target] != identity
            ):
                decisions.setdefault(target, TARGET_STATUS_UNSUBSCRIBED)
            continue
        if (
            decisions.get(target) in (None, TARGET_STATUS_UNSUBSCRIBED)
            or decision == TARGET_STATUS_SENT
            or (target == "*" and decision == QUEUE_STATUS_EXPIRED)
        ):
            decisions[target] = decision
    return decisions, cutoff


async def pin_transition(
    db: AsyncSession, request: PushEnqueueRequest, observed: datetime, *, may_open: bool
) -> bool | None:
    """Return True for rotation, False for the current round, None for stale input.

    Called under the subscription source lock. Only an explicitly newer cursor
    may replace a numbered round, even after its last snapshot was collected.
    """
    key = _event_key(
        request.platform,
        request.event_type,
        str(request.source_key),
        str(request.event_id),
    )
    prior = (
        await db.execute(
            select(PushDecision.target_key, PushDecision.created_at).where(
                PushDecision.event_key == key, PushDecision.decision == _PIN_ROUND
            )
        )
    ).one_or_none()
    number = request.pin_round
    if number is not None and (type(number) is not int or not 0 < number < 2**63):
        raise ValueError("置顶轮次必须是正整数且小于 2^63")
    current = int(prior.target_key) if prior else 0
    if number is None and not current:
        # A legacy poll can only identify an older round by observation time.
        if prior and observed < ensure_utc(prior.created_at):
            return None
        return may_open
    if number is None or number < current:
        return None
    if number == current:
        return False
    return True if may_open else None


async def remember_pin_round(
    db: AsyncSession, request: PushEnqueueRequest, observed: datetime
) -> None:
    key = _event_key(
        request.platform,
        request.event_type,
        str(request.source_key),
        str(request.event_id),
    )
    db.add(
        PushDecision(
            event_key=key,
            target_key=str(request.pin_round or 0),
            subscription_id="",
            decision=_PIN_ROUND,
            created_at=observed,
        )
    )
    await db.flush()


async def resolve_original_scope(
    db: AsyncSession,
    request: PushEnqueueRequest,
    cutoff: datetime,
    *,
    has_snapshot: bool,
    has_decisions: bool,
) -> dict[str, str] | None:
    """Capture once per subscription source, including each alias of a live room."""
    key = _event_key(
        request.platform, request.event_type, request.source_key, request.event_id
    )
    marker = _PIN_SCOPE if request.event_type == EVENT_TYPE_PINNED else DYNAMIC_SCOPE
    if has_decisions:
        # An alias can supply the event's first cutoff but cannot supply this
        # source's roster. Legacy decisions without a marker stay time-bound.
        rows = (
            await db.execute(
                select(
                    PushDecision.target_key,
                    PushDecision.subscription_id,
                    PushDecision.decision,
                ).where(PushDecision.event_key == key)
            )
        ).all()
        if rows:
            scope = {
                target: identity
                for target, identity, decision in rows
                if decision == marker
            }
            return scope if scope.pop("*", None) is not None else None

    captured = request.subscription_scope
    if has_snapshot or captured is None:
        return None
    entries = {
        (key, name, identity, marker, None): cutoff
        for name, identity in captured.items()
    }
    entries[key, "*", "", marker, None] = cutoff
    await _write_decisions(db, entries)
    return captured


async def preserve_retired_receipts(
    db: AsyncSession,
    request: PushEnqueueRequest,
    cutoff: datetime,
    receipts: dict[str, str],
) -> None:
    """Remember positive evidence even when a legacy roster cannot authorize a retry."""
    key = _event_key(
        request.platform, request.event_type, request.source_key, request.event_id
    )
    await _write_decisions(
        db,
        {
            (key, name, identity, TARGET_STATUS_SENT, None): cutoff
            for name, identity in receipts.items()
        },
    )


async def close_pin_rounds(
    db: AsyncSession,
    source: str,
    events: dict[str, datetime],
    *,
    by_source: bool,
    exclude_event_id: str | None,
) -> None:
    """Close the current rounds under the same source lock used by rotation."""
    if by_source:
        # A filtered first channel, or a completed and collected snapshot, may
        # leave no queue row. The ledger still identifies that exact round.
        prefix = _event_key(PLATFORM_BILIBILI, EVENT_TYPE_PINNED, source, "")
        key = PushDecision.event_key
        closed = func.count().filter(
            PushDecision.target_key == "*",
            PushDecision.decision == QUEUE_STATUS_EXPIRED,
        )
        prior = await db.execute(
            select(key, func.min(PushDecision.created_at), closed)
            .where(key.startswith(prefix, autoescape=True))
            .group_by(key)
        )
        for name, at, already_closed in prior:
            if already_closed:
                events.pop(name, None)
            elif name.startswith(prefix) and name[len(prefix) :] != exclude_event_id:
                events.setdefault(name, ensure_utc(at))
    await _write_decisions(
        db,
        {(key, "*", "", QUEUE_STATUS_EXPIRED, None): at for key, at in events.items()},
    )


async def orphaned_pin_ids(db: AsyncSession) -> list[int]:
    """Find pre-upgrade snapshots left active after a sibling closed their round."""
    item = PushQueueItem
    sibling = aliased(item)
    expired = exists().where(
        sibling.platform == item.platform,
        sibling.source_plugin == item.source_plugin,
        sibling.source_key == item.source_key,
        sibling.event_type == item.event_type,
        sibling.event_id == item.event_id,
        ~sibling.dedupe_key.startswith("archived:"),
        sibling.status == QUEUE_STATUS_EXPIRED,
        sibling.recipients_retired.is_(False),
    )
    # The original expired snapshot may have been collected already.
    closed = exists().where(
        PushDecision.event_key
        == (
            item.platform
            + ":pinned:"
            + func.trim(item.source_key)
            + ":"
            + func.trim(item.event_id)
        ),
        PushDecision.decision == QUEUE_STATUS_EXPIRED,
        PushDecision.target_key == "*",
    )
    return list(
        await db.scalars(
            select(func.min(item.id))
            .where(
                item.source_plugin == PLUGIN_DYNAMIC_MONITOR,
                item.event_type == EVENT_TYPE_PINNED,
                item.status.in_(ACTIVE_QUEUE_STATUSES),
                ~item.dedupe_key.startswith("archived:"),
                or_(expired, closed),
            )
            .group_by(item.source_key, item.platform, item.event_id)
            .order_by(item.source_key)
        )
    )


async def preserve_observation(
    db: AsyncSession,
    request: PushEnqueueRequest,
    cutoff: datetime,
    replaced: dict[str, str],
) -> None:
    """Remember the first poll and any identities replaced while it was in flight."""
    key = _event_key(
        request.platform,
        request.event_type,
        str(request.source_key),
        str(request.event_id),
    )
    entries = {
        (key, name, identity, _OBSERVED, None): cutoff
        for name, identity in replaced.items()
    }
    await _write_decisions(db, entries or {(key, "*", "", _OBSERVED, None): cutoff})


async def preserve_decisions(db: AsyncSession, item_ids: list[int]) -> None:
    """Fold one maintenance page into the ledger in the caller's transaction."""
    item, target = PushQueueItem, PushQueueTarget
    rows = await db.execute(
        select(
            item.id,
            item.version,
            item.platform,
            item.event_type,
            item.source_key,
            item.event_id,
            item.observed_at,
            item.event_time,
            item.event_time_reliable,
            item.status.label("item_status"),
            item.recipients_retired,
            target.target_type,
            target.target_id,
            target.subscription_id,
            target.status.label("target_status"),
        )
        .outerjoin(
            target,
            and_(
                target.item_id == item.id,
                # Partial ignores also visit active rows. Only close a pending
                # or uncertain recipient when its whole snapshot is terminal.
                or_(
                    target.status.in_(
                        (
                            TARGET_STATUS_SENT,
                            TARGET_STATUS_SKIPPED,
                            TARGET_STATUS_REJECTED,
                        )
                    ),
                    and_(
                        item.status.in_(TERMINAL_QUEUE_STATUSES),
                        or_(
                            target.status != TARGET_STATUS_UNSUBSCRIBED,
                            target.part_progress > 0,
                            exists().where(PushAttempt.target_pk == target.id),
                        ),
                    ),
                ),
            ),
        )
        .where(item.id.in_(item_ids), ~item.dedupe_key.startswith("archived:"))
    )
    entries = {}
    for row in rows:
        key = _event_key(row.platform, row.event_type, row.source_key, row.event_id)
        snapshot = (row.id, row.version)
        # The original subscription cutoff must not advance to the cleanup date.
        at = ensure_utc(row.observed_at)
        if (
            row.event_type != EVENT_TYPE_PINNED
            and row.event_time_reliable
            and row.event_time
        ):
            at = min(at, ensure_utc(row.event_time))
        if row.item_status == QUEUE_STATUS_IGNORED:
            marker = (key, "*", "", QUEUE_STATUS_IGNORED, snapshot)
            entries[marker] = min(at, entries.get(marker, at))
        elif (
            row.event_type == EVENT_TYPE_PINNED
            and row.item_status == QUEUE_STATUS_EXPIRED
            and not row.recipients_retired
        ):
            marker = (key, "*", "", QUEUE_STATUS_EXPIRED, snapshot)
            entries[marker] = min(at, entries.get(marker, at))
        elif row.target_status is None:
            # All recipients may have been retired. Keep their original cutoff
            # without inventing a receipt or ignoring future eligible recipients.
            marker = (key, "*", "", _OBSERVED, snapshot)
            entries[marker] = min(at, entries.get(marker, at))
        if row.target_status:
            name = f"{row.target_type}:{normalize_target_id(row.target_id)}"
            decision = row.target_status
            if decision == TARGET_STATUS_SKIPPED:
                decision = QUEUE_STATUS_IGNORED
            elif decision not in (
                TARGET_STATUS_SENT,
                TARGET_STATUS_REJECTED,
                TARGET_STATUS_UNCERTAIN,
            ):
                # Expiring a snapshot need not change individual pending offsets.
                # Once the attempts are gone, never rebuild that plan from zero.
                decision = QUEUE_STATUS_EXPIRED
            marker = (key, name, row.subscription_id, decision, snapshot)
            entries[marker] = min(at, entries.get(marker, at))
    await _write_decisions(db, entries)


async def _write_decisions(
    db: AsyncSession,
    entries: dict[tuple[str, str, str, str, tuple[int, int] | None], datetime],
) -> None:
    if not entries:
        return
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    table = PushDecision.__table__
    stmt = insert(table)
    # SQLite ignores FOR UPDATE. A merge or pin rotation can supersede
    # this snapshot before the first INSERT obtains the writer lock.
    guarded = any(snapshot is not None for *_, snapshot in entries)
    if guarded:
        names = ["event_key", "target_key", "subscription_id", "decision", "created_at"]
        item = bindparam("item_id", type_=PushQueueItem.id.type)
        version = bindparam("item_version", type_=PushQueueItem.version.type)
        stmt = stmt.from_select(
            names,
            select(
                *(bindparam(name, type_=table.c[name].type) for name in names)
            ).where(
                or_(
                    item.is_(None),
                    exists().where(
                        PushQueueItem.id == item,
                        PushQueueItem.version == version,
                        ~PushQueueItem.dedupe_key.startswith("archived:"),
                    ),
                )
            ),
        )
    stmt = stmt.on_conflict_do_update(
        index_elements=["event_key", "target_key", "subscription_id", "decision"],
        set_={"created_at": stmt.excluded.created_at},
        where=stmt.excluded.created_at < PushDecision.created_at,
    )
    for page in batched(entries.items(), 160):
        await db.execute(
            stmt,
            [
                dict(
                    event_key=key,
                    target_key=name,
                    subscription_id=subscription,
                    decision=decision,
                    created_at=at,
                    **(
                        {
                            "item_id": snapshot[0] if snapshot else None,
                            "item_version": snapshot[1] if snapshot else None,
                        }
                        if guarded
                        else {}
                    ),
                )
                for (key, name, subscription, decision, snapshot), at in page
            ],
        )
