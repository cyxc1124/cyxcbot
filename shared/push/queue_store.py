"""Transactional persistence store for the unified push queue and delivery records."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from itertools import batched
from typing import Any, AsyncIterator, Optional

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import (
    and_,
    case,
    delete,
    event,
    exists,
    func,
    insert,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, joinedload, selectinload, with_expression

from shared.adapter.ids import normalize_target_id
from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushChannelState,
    PushDecision,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    PushSubscriptionState,
    XTimelineCapture,
)
from shared.push.after_commit import on_commit
from shared.push.channel_state import ChannelAvailabilityService
from shared.push.decisions import (
    _PIN_ROUND,
    _event_key,
    close_events,
    orphaned_event_ids,
    preserve_decisions,
)
from shared.push.ingestion import freeze_segments, ingest
from shared.push.live_sources import (
    _event_ids,
    is_live_dedupe_key,
    live_receipts,
    live_room_variants,
    live_target_conflicts,
    project_live_subscription,
    removable_live_items,
)
from shared.push.media import collect_referenced_media_names, prune_unreferenced_media
from shared.push.outbox import lock_claim, queue_clock
from shared.push.permit import invalidate, retry_policy_miss
from shared.push.pin_origins import (
    load_pin_facts,
    preserve_pin_origins,
    remember_uncertain_pin,
)
from shared.push.plan_store import (
    active_status,
    can_restore_onebot,
    can_submit,
    freeze_members,
    owns_item,
    pending_for_admin,
    reserve_part,
)
from shared.push.policy import observe_job_deadline
from shared.push.receipts import StaleReceiptError, checkpoint, outcome, reservation
from shared.push.stops import record_stop
from shared.push.subscriptions import _locked_state, canonical_scope
from shared.push.tasks import finish_handoff, sqlite_contention
from shared.push.types import (
    ACTION_EXPIRE,
    ACTION_IGNORE,
    ACTION_PUSH,
    ACTION_RELEASE,
    ACTIVE_QUEUE_STATUSES,
    BATCH_STATUS_RUNNING,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_VIDEO,
    OUTCOME_EXPIRED,
    OUTCOME_FAILED,
    OUTCOME_IGNORED,
    OUTCOME_PARTIAL,
    PLATFORM_BILIBILI,
    PLATFORM_X,
    PLUGIN_LIVE_MONITOR,
    PLUGIN_X_MONITOR,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_SENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_SKIPPED,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TERMINAL_QUEUE_STATUSES,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
    DeliveryRecordInput,
    EnqueueOutcome,
    ItemActionResult,
    PushEnqueueRequest,
    TargetRecordSnapshot,
    ensure_utc,
)

DEFAULT_TERMINAL_RETENTION_DAYS = 30
_MAINTENANCE_PAGE = 400


@event.listens_for(Engine, "savepoint")
def _ensure_sqlite_outer_transaction(connection: Connection, name: str | None) -> None:
    # In legacy transaction mode a SELECT may be the only prior statement.
    # Without BEGIN, RELEASE would permanently commit the first savepoint
    # before the caller can atomically commit its monitor cursor and queue.
    if (
        connection.dialect.name == "sqlite"
        and connection.dialect.driver == "aiosqlite"
        and not connection.connection.driver_connection.in_transaction
    ):
        connection.exec_driver_sql("BEGIN")


@asynccontextmanager
async def _use_session(
    session: Optional[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Participate in caller's transaction when *session* is provided, else open one."""
    if session is not None:
        yield session
        return
    async with get_session() as own_session:
        async with own_session.begin():
            yield own_session


def select_counted_page(model, conditions, order_by, page: int, page_size: int):
    """Read count and page in one statement, keeping a count row even past the end."""
    totals = (
        select(func.count().label("total"))
        .select_from(model)
        .where(*conditions)
        .subquery()
    )
    # Page IDs before joining targets so fan-out never splits a message across pages.
    ids = (
        select(model.id)
        .where(*conditions)
        .order_by(*order_by)
        .offset((max(1, page) - 1) * page_size)
        .limit(page_size)
        .subquery()
    )
    return (
        select(model, totals.c.total)
        .select_from(totals)
        .outerjoin(ids, true())
        .outerjoin(model, model.id == ids.c.id)
        .order_by(*order_by)
    )


def _target_loader(strategy, phase):
    loader = strategy(PushQueueItem.targets)
    if phase is None:
        return loader
    # A reservation contributes one step. It can settle exactly once, and a
    # retry appends another attempt. No wall clock or approval version needed.
    progress = (
        select(
            func.coalesce(
                func.sum(case((PushAttempt.status == "reserved", 1), else_=2)), 0
            )
        )
        .where(PushAttempt.target_pk == PushQueueTarget.id)
        .correlate(PushQueueTarget)
        .scalar_subquery()
    )
    return loader.with_expression(
        PushQueueTarget.execution_phase, phase
    ).with_expression(PushQueueTarget.progress_version, progress)


def _subscription_join():
    return and_(
        PushSubscriptionState.source_plugin == PushQueueItem.source_plugin,
        PushSubscriptionState.source_key == PushQueueItem.source_key,
    )


def _original_members(members: dict[str, str] | None) -> dict[str, str] | None:
    return canonical_scope(members.items()) if members is not None else None


def _same_subscription(target: PushQueueTarget, members: dict[str, str] | None) -> bool:
    key = f"{target.target_type}:{target.target_id}"
    return target.subscription_id == ("" if members is None else members.get(key))


class PushQueueStore:
    """CRUD, deduplication, atomic transitions, and cleanup for push queue items."""

    def __init__(self):
        self._sqlite_writer = asyncio.Lock()
        self._pending_unsubscriptions: set[tuple[int, int]] = set()

    @contextmanager
    def pending_unsubscription(self, batch_id: int, target_pk: int):
        """Keep the original owner while its source decision waits for a writer."""
        key = batch_id, target_pk
        self._pending_unsubscriptions.add(key)
        try:
            yield
        finally:
            self._pending_unsubscriptions.discard(key)

    @asynccontextmanager
    async def write_turn(self, db: AsyncSession):
        # A new SQLite writer racing the previous COMMIT enters the driver's
        # non-FIFO busy loop. Prefer finishing the short local transaction
        # first. Never queue a transport request or an admin abort here.
        if db.get_bind(mapper=PushQueueTarget).dialect.name != "sqlite":
            yield
            return
        await self._sqlite_writer.acquire()
        owned = True

        def release(session):
            nonlocal owned
            if owned and not session.in_nested_transaction():
                owned = False
                self._sqlite_writer.release()

        # SQLite's busy loop does not preserve arrival order. Keep our FIFO
        # through the real transaction, including slow fsync. Do not wait for
        # a caller to process a late commit reply after the transaction ends.
        event.listen(db.sync_session, "after_commit", release)
        try:
            yield
        finally:
            event.remove(db.sync_session, "after_commit", release)
            if owned:
                self._sqlite_writer.release()

    @asynccontextmanager
    async def worker_transaction(self, db: AsyncSession):
        async with self.write_turn(db), db.begin():
            yield

    @asynccontextmanager
    async def _writer(self, session: AsyncSession | None):
        if session is not None:
            # Caller-owned transactions may already hold SQLite's writer lock.
            yield session
        else:
            async with get_session() as db, self.worker_transaction(db):
                yield db

    async def enqueue(
        self,
        request: PushEnqueueRequest,
        *,
        session: Optional[AsyncSession] = None,
        allow_reopen_expired: bool = False,
        reopen_terminal: bool = False,
    ) -> EnqueueOutcome:
        """Capture original recipients and immutable contents in the cursor transaction."""

        async def persist():
            async with self._writer(session) as db:
                return await ingest(
                    db,
                    request,
                    allow_reopen_expired=allow_reopen_expired,
                    reopen_terminal=reopen_terminal,
                )

        # Only the transaction owner can retry the source cursor and event together.
        if session is not None:
            return await persist()
        from shared.push.media import hold_snapshot_media

        with hold_snapshot_media(request.payload):
            for delay in (0.05, 0.15, 0.35):
                try:
                    return await persist()
                except Exception as exc:
                    if not sqlite_contention(exc):
                        raise
                    # Roll back and release the writer's turn before racing again.
                    await asyncio.sleep(delay)
            return await persist()

    @staticmethod
    def _pending_count():
        return (
            select(func.count())
            .select_from(PushQueueItem)
            .where(PushQueueItem.status == QUEUE_STATUS_PENDING)
        )

    async def count_pending(self, *, session: Optional[AsyncSession] = None) -> int:
        """Return count of items awaiting admin decision (status == 'pending').

        One logical message with multiple targets or segments counts as 1.
        Excludes queued, sending, completed, ignored, and expired items.
        """
        async with _use_session(session) as db:
            count = await db.scalar(self._pending_count())
            return int(count or 0)

    async def get_pending_summary(
        self, *, session: Optional[AsyncSession] = None
    ) -> dict[str, Any]:
        """Lightweight summary for Dashboard modal & queue header."""
        groups = (
            select(
                PushQueueItem.platform,
                PushQueueItem.event_type,
                func.count(PushQueueItem.id).label("pending"),
            )
            .where(PushQueueItem.status == QUEUE_STATUS_PENDING)
            .group_by(PushQueueItem.platform, PushQueueItem.event_type)
            .subquery()
        )
        active = (
            select(func.count().label("running"))
            .select_from(PushBatch)
            .where(
                PushBatch.status == BATCH_STATUS_RUNNING,
                PushBatch.trigger_mode == TRIGGER_MODE_MANUAL,
            )
            .subquery()
        )
        # Keep the active count even when the last pending message just left.
        async with _use_session(session) as db:
            rows = (
                await db.execute(
                    select(active.c.running, groups)
                    .select_from(active)
                    .outerjoin(groups, true())
                )
            ).all()

        total = 0
        by_platform: dict[str, int] = {}
        by_event_type: dict[str, int] = {}
        for _, platform, event_type, cnt in rows:
            if cnt is None:
                continue
            n = int(cnt or 0)
            total += n
            by_platform[platform] = by_platform.get(platform, 0) + n
            by_event_type[event_type] = by_event_type.get(event_type, 0) + n

        return {
            "pending_count": total,
            "active_batches": int(rows[0].running),
            "by_platform": by_platform,
            "by_event_type": by_event_type,
        }

    async def get_item(
        self, item_id: int, *, target_phase=None, session: Optional[AsyncSession] = None
    ) -> Optional[PushQueueItem]:
        async with _use_session(session) as db:
            row = await db.scalar(
                select(PushQueueItem)
                .options(_target_loader(selectinload, target_phase))
                .where(PushQueueItem.id == item_id)
            )
            if row is not None:
                await load_pin_facts(db, [row])
                if row.event_type == EVENT_TYPE_PINNED:
                    # The rotation marker survives cleanup of individual bodies.
                    # A newer pin of the same post gets a different marker.
                    key = _event_key(
                        row.platform, row.event_type, row.source_key, row.event_id
                    )
                    row._pin_round_id = await db.scalar(
                        select(PushDecision.id).where(
                            PushDecision.event_key == key,
                            PushDecision.decision == _PIN_ROUND,
                            select(PushQueueItem.id)
                            .where(
                                PushQueueItem.id == row.id,
                                ~PushQueueItem.dedupe_key.startswith("archived:"),
                            )
                            .exists(),
                        )
                    )
                if session is None:
                    db.expunge_all()
            return row

    async def get_by_dedupe_key(
        self, dedupe_key: str, *, session: Optional[AsyncSession] = None
    ) -> Optional[PushQueueItem]:
        async with _use_session(session) as db:
            if is_live_dedupe_key(dedupe_key):
                return await live_receipts(db, dedupe_key)
            row = await db.scalar(
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .where(PushQueueItem.dedupe_key == dedupe_key)
            )
            if row is not None:
                await load_pin_facts(db, [row])
                if session is None:
                    db.expunge_all()
            return row

    async def list_items(
        self,
        *,
        status: Optional[str] = QUEUE_STATUS_PENDING,
        statuses: Optional[list[str]] = None,
        platform: Optional[str] = None,
        event_types: Optional[list[str]] = None,
        source_key: Optional[str] = None,
        search: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
        order_asc: bool = True,
        include_pending_total: bool = False,
        target_phase=None,
        session: Optional[AsyncSession] = None,
    ) -> tuple[list[PushQueueItem], int] | tuple[list[PushQueueItem], int, int]:
        """Return the page, filtered total and optionally the global pending count."""
        conditions = []
        if statuses:
            conditions.append(PushQueueItem.status.in_(statuses))
        elif status:
            conditions.append(PushQueueItem.status == status)
        if platform:
            conditions.append(PushQueueItem.platform == platform)
        if event_types:
            conditions.append(PushQueueItem.event_type.in_(event_types))
        if source_key:
            conditions.append(PushQueueItem.source_key == source_key.strip())
        if search:
            keyword = search.strip()
            conditions.append(
                or_(
                    PushQueueItem.source_name.icontains(keyword, autoescape=True),
                    PushQueueItem.source_key.icontains(keyword, autoescape=True),
                    PushQueueItem.summary.icontains(keyword, autoescape=True),
                )
            )
        # Pin notifications describe a newly observed change on a possibly
        # very old post. Use the same timeline for filtering and batch order.
        event_clock = queue_clock()
        effective_time = func.coalesce(event_clock, PushQueueItem.observed_at)
        if start_time is not None:
            conditions.append(effective_time >= ensure_utc(start_time))
        if end_time is not None:
            conditions.append(effective_time <= ensure_utc(end_time))
        null_order = case((event_clock.is_(None), 0), else_=1)
        order_clauses = (
            [null_order.asc(), effective_time.asc(), PushQueueItem.id.asc()]
            if order_asc
            else [effective_time.desc(), PushQueueItem.id.desc()]
        )

        async with _use_session(session) as db:
            stmt = select_counted_page(
                PushQueueItem, conditions, order_clauses, page, page_size
            ).options(_target_loader(joinedload, target_phase))
            pending_only = (
                not statuses and status == QUEUE_STATUS_PENDING and len(conditions) == 1
            )
            if include_pending_total and not pending_only:
                stmt = stmt.add_columns(
                    self._pending_count()
                    .correlate(None)
                    .scalar_subquery()
                    .label("pending_total")
                )
            rows = (await db.execute(stmt)).unique().all()
            total = rows[0].total
            items = [row[0] for row in rows if row[0] is not None]
            if session is None:
                db.expunge_all()
            if include_pending_total:
                return items, total, total if pending_only else rows[0].pending_total
            return items, total

    async def claim_for_release(
        self,
        item_ids: list[int],
        *,
        batch_id: int,
        epochs: dict[str, int] | None = None,
        recipients: set[tuple[str, str]] | None = None,
        allow_uncertain: bool = False,
        handler_available: Callable[[str], bool] | None = None,
        expected_versions: dict[int, int] | None = None,
        session: Optional[AsyncSession] = None,
    ) -> tuple[list[int], list[ItemActionResult]]:
        """Atomically transition pending items to ``queued`` for a release batch.

        Returns ``(accepted_ids_ordered_by_event_time, per_item_results)``.
        Concurrent calls on the same item guarantee at most one succeeds.
        """
        unique_ids = list(dict.fromkeys(int(i) for i in item_ids))
        if not unique_ids:
            return [], []

        now = utcnow()
        results_by_id: dict[int, ItemActionResult] = {}
        accepted_entries: list[tuple[int, datetime, int]] = []

        async with _use_session(session) as db:
            rows = await db.execute(
                select(PushQueueItem, PushSubscriptionState.members)
                .outerjoin(PushSubscriptionState, _subscription_join())
                .options(selectinload(PushQueueItem.targets))
                .where(PushQueueItem.id.in_(unique_ids))
                .execution_options(populate_existing=True)
            )
            by_id = {row.id: (row, _original_members(members)) for row, members in rows}

            if epochs is None:
                epochs = {
                    c.channel: c.epoch
                    for c in (await db.scalars(select(PushChannelState))).all()
                    if c.available
                }
            for item_id in sorted(unique_ids):
                row, members = by_id.get(item_id, (None, None))
                if row is None:
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="not_found",
                        message="记录不存在",
                    )
                    continue
                if row.status == QUEUE_STATUS_EXPIRED:
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="expired",
                        message=row.status_reason or "该提醒已失效，无法放行",
                        current_status=row.status,
                    )
                    continue
                if row.status != QUEUE_STATUS_PENDING:
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="conflict",
                        message=_status_conflict_message(row.status),
                        current_status=row.status,
                    )
                    continue

                # Check inside the approval transaction, after idempotent replay.
                # An absent monitor is not evidence that the user unsubscribed.
                if handler_available is not None and not handler_available(
                    row.source_plugin
                ):
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="conflict",
                        message="来源处理器尚未就绪，消息保留在待发送列表",
                        current_status=row.status,
                    )
                    continue
                selected = {
                    (t.target_type, t.target_id)
                    for t in row.targets
                    if pending_for_admin(t)
                    and t.channel in epochs
                    and (
                        recipients is None or (t.target_type, t.target_id) in recipients
                    )
                    and (allow_uncertain or t.status != TARGET_STATUS_UNCERTAIN)
                    and _same_subscription(t, members)
                }
                if not selected:
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="conflict",
                        message="没有在线的可放行目标，或送达结果待核实",
                        current_status=row.status,
                    )
                    continue
                # Snapshot sort keys BEFORE bulk UPDATE / session commit so
                # expire_on_commit=True never triggers DetachedInstanceError.
                event_clock = (
                    row.observed_at
                    if row.event_type == EVENT_TYPE_PINNED
                    else row.event_time
                )
                sort_key = (
                    0 if event_clock is None else 1,
                    ensure_utc(event_clock) or ensure_utc(row.observed_at) or now,
                    row.id,
                )
                res = await db.execute(
                    update(PushQueueItem)
                    .where(
                        PushQueueItem.id == item_id,
                        PushQueueItem.status == QUEUE_STATUS_PENDING,
                        PushQueueItem.version
                        == (
                            row.version
                            if expected_versions is None
                            else expected_versions.get(item_id, -1)
                        ),
                    )
                    .values(
                        status_reason=None,
                        version=row.version + 1,
                        updated_at=now,
                    )
                )
                if res.rowcount != 1:
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="conflict",
                        message="记录已变更，请刷新后重新确认",
                    )
                    continue
                await freeze_members(
                    db,
                    row,
                    batch_id,
                    epochs,
                    selected,
                    allow_uncertain=allow_uncertain,
                )
                await db.flush()
                accepted_entries.append(sort_key)
                results_by_id[item_id] = ItemActionResult(
                    item_id=item_id,
                    status="accepted",
                    message="已加入放行批次，剩余目标仍待处理"
                    if row.status == QUEUE_STATUS_PENDING
                    else "已加入放行批次",
                    current_status=row.status,
                )

        # Match the source clock used by plan_items, including pin observations.
        accepted_entries.sort()
        accepted_ids = [entry[2] for entry in accepted_entries]
        ordered_results = [results_by_id[item_id] for item_id in unique_ids]
        return accepted_ids, ordered_results

    async def mark_sending(
        self,
        item_id: int,
        *,
        batch_id: int,
        session: Optional[AsyncSession] = None,
    ) -> bool:
        """Move a queued item into ``sending`` status."""
        now = utcnow()
        async with self._writer(session) as db:
            res = await db.execute(
                update(PushQueueItem)
                .where(
                    PushQueueItem.id == item_id,
                    PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                    owns_item(batch_id),
                )
                .values(
                    status=case(
                        (
                            PushQueueItem.status == QUEUE_STATUS_PENDING,
                            QUEUE_STATUS_PENDING,
                        ),
                        else_=QUEUE_STATUS_SENDING,
                    ),
                    last_attempt_at=now,
                    updated_at=now,
                )
            )
            return bool(res.rowcount == 1)

    @retry_policy_miss
    async def freeze_render(
        self,
        target_pk: int,
        batch_id: int,
        offset: int,
        fingerprint: str,
        *,
        compatible_fingerprints: frozenset[str] = frozenset(),
        restored_from: str | None = None,
        total_parts: int | None = None,
        prefix: bool = False,
        frozen_segments: bool = False,
    ) -> bool:
        """Bind the prepared body before the first packet, even if the process dies mid-send."""
        async with get_session() as db, self.worker_transaction(db):
            t = PushQueueTarget
            # Compare body counts, since removing a confirmed prefix shifts
            # the wire cursor but must leave the remaining body unchanged.
            constraints = []
            stored_total = total_parts
            if offset:
                if not frozen_segments:
                    constraints.append(t.plan_fingerprint != "")
                same_count = t.total_parts.is_(None)
                if total_parts is not None:
                    prior_prefix = case((t.had_at_all_prefix.is_(True), 1), else_=0)
                    stored_total = total_parts - int(prefix) + prior_prefix
                    same_count = or_(same_count, t.total_parts == stored_total)
                constraints.append(same_count)
            res = await db.execute(
                update(t)
                .where(
                    t.id == target_pk,
                    *constraints,
                    can_submit(batch_id),
                    can_restore_onebot(batch_id, restored_from)
                    if restored_from is not None
                    else t.plan_fingerprint.in_(
                        ("", fingerprint, *compatible_fingerprints)
                    ),
                    t.part_progress == offset,
                    t.in_flight_part.is_(None),
                )
                .values(
                    plan_fingerprint=fingerprint,
                    **(
                        {"total_parts": stored_total} if total_parts is not None else {}
                    ),
                )
            )
            if res.rowcount != 1:
                return False
            await db.execute(
                update(PushPlanTarget)
                .where(
                    PushPlanTarget.batch_id == batch_id,
                    PushPlanTarget.target_pk == target_pk,
                )
                .values(plan_fingerprint=fingerprint)
            )
            return True

    @retry_policy_miss
    async def get_claimed_target(
        self,
        item_id: int,
        batch_id: int,
        target_id: int,
        attempt_id: int | None = None,
    ) -> PushQueueTarget | None:
        """Read current ownership and progress without holding a transaction during send."""
        # A cancelled SQLite cursor can retain a read lock and block the
        # disconnect that cancelled it. Drain this local lookup before exit.
        for delay in (0.05, 0.15, None):
            try:
                return await finish_handoff(
                    self._read_claimed_target(item_id, batch_id, target_id, attempt_id)
                )
            except Exception as exc:
                # Each read closes its own session. Never retry a handoff.
                if delay is None or not sqlite_contention(exc):
                    raise
                await asyncio.sleep(delay)

    async def _read_claimed_target(
        self, item_id: int, batch_id: int, target_id: int, attempt_id: int | None
    ) -> PushQueueTarget | None:
        async with get_session() as db:
            filters = [
                PushQueueTarget.id == target_id,
                PushQueueItem.id == item_id,
                can_submit(batch_id),
            ]
            if attempt_id is not None:
                filters.extend(
                    [
                        PushQueueTarget.in_flight_part.is_not(None),
                        reservation(batch_id, attempt_id),
                    ]
                )
            match = (
                await db.execute(
                    select(
                        PushQueueTarget,
                        PushSubscriptionState.members,
                        PushQueueItem.source_plugin,
                        PushQueueItem.source_key,
                    )
                    .join(PushQueueItem, PushQueueItem.id == PushQueueTarget.item_id)
                    .outerjoin(PushSubscriptionState, _subscription_join())
                    .options(
                        with_expression(
                            PushQueueTarget.submission_deadline,
                            select(PushDispatchJob.auto_deadline_at)
                            .where(PushDispatchJob.batch_id == batch_id)
                            .correlate(None)
                            .scalar_subquery(),
                        )
                    )
                    .where(*filters)
                )
            ).one_or_none()
            if match is not None:
                observe_job_deadline(
                    db.sync_session, batch_id, match[0].submission_deadline
                )
            if match is None or not _same_subscription(
                match[0], _original_members(match[1])
            ):
                return None
            target = match[0]
            db.expunge(target)
            if match[2] == PLUGIN_LIVE_MONITOR:
                item = await db.get(PushQueueItem, item_id)
                if item is None or await live_target_conflicts(db, item, target):
                    return None
                if attempt_id is None and not await project_live_subscription(
                    db, match[3], target
                ):
                    return None
            return target

    async def plan_epochs(self, batch_id: int) -> dict[int, int]:
        """Only these recipient rows belong to this plan, regardless of later merges."""
        async with get_session() as db:
            return dict(
                (
                    await db.execute(
                        select(PushPlanTarget.target_pk, PushPlanTarget.epoch).where(
                            PushPlanTarget.batch_id == batch_id
                        )
                    )
                ).all()
            )

    @retry_policy_miss
    async def reserve_part(
        self,
        batch_id: int,
        target_pk: int,
        part: int,
        epoch: int,
        *,
        part_key: str | None = None,
        on_reserved: Callable[[int], None] | None = None,
    ) -> int | None:
        async with get_session() as db, self.worker_transaction(db):
            attempt_id = await reserve_part(
                db, batch_id, target_pk, part, epoch, part_key=part_key
            )
            # The identifier is usable for cleanup even if COMMIT loses its reply.
            if on_reserved is not None and attempt_id is not None:
                on_reserved(attempt_id)
            return attempt_id

    async def update_target_progress(
        self,
        item_id: int,
        target_type: str,
        target_id: str,
        *,
        part_progress: int,
        total_parts: Optional[int] = None,
        plan_fingerprint: Optional[str] = None,
        had_at_all_prefix: Optional[bool] = None,
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
        keep_in_flight: bool = False,
        body_acknowledged: bool = False,
        attempt_id: int | None = None,
        receipt: str | None = None,
        part_key: str | None = None,
        rejection_reason: str | None = None,
        terminal_rejected: bool = False,
    ) -> int | None:
        """Persist a transport result and return the attempt id for missing media."""
        async with self._writer(session) as db:
            return await checkpoint(
                db,
                item_id,
                target_type,
                target_id,
                batch_id=batch_id,
                attempt_id=attempt_id,
                receipt=receipt,
                rejection_reason=rejection_reason,
                terminal_rejected=terminal_rejected,
                part_key=part_key,
                part_progress=part_progress,
                total_parts=total_parts,
                plan_fingerprint=plan_fingerprint,
                had_at_all_prefix=had_at_all_prefix,
                keep_in_flight=keep_in_flight,
                body_acknowledged=body_acknowledged,
            )

    async def mark_target_outcome(
        self,
        item_id: int,
        target_type: str,
        target_id: str,
        *,
        status: str,
        part_progress: Optional[int] = None,
        total_parts: Optional[int] = None,
        plan_fingerprint: Optional[str] = None,
        had_at_all_prefix: Optional[bool] = None,
        error: Optional[str] = None,
        sent_at: Optional[datetime] = None,
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
        attempt_id: int | None = None,
        standalone: bool = False,
        observed_at: datetime | None = None,
        channel_service: ChannelAvailabilityService | None = None,
    ) -> None:
        """Settle an unknown post or project the handler result without rewriting receipts."""
        async with self._writer(session) as db:
            await outcome(
                db,
                item_id,
                target_type,
                target_id,
                status=status,
                batch_id=batch_id,
                attempt_id=attempt_id,
                standalone=standalone,
                observed_at=observed_at,
                channel_service=channel_service,
                part_progress=part_progress,
                total_parts=total_parts,
                plan_fingerprint=plan_fingerprint,
                had_at_all_prefix=had_at_all_prefix,
                error=error,
                sent_at=sent_at,
            )

    async def unsubscribe_members(
        self,
        db: AsyncSession,
        batch_id: int,
        targets: list[PushQueueTarget],
        observed_at: datetime,
        channel_service: ChannelAvailabilityService,
    ) -> None:
        """Apply one complete roster observation, retaining each sender's reservation."""
        reason = "目标已取消订阅或停用"
        for target in targets:
            invalidate(db, target_pk=target.id)
        if len(targets) == 1:
            target = targets[0]
            await self.mark_target_outcome(
                target.item_id,
                target.target_type,
                target.target_id,
                batch_id=batch_id,
                status=TARGET_STATUS_UNSUBSCRIBED,
                error=reason,
                observed_at=observed_at,
                channel_service=channel_service,
                session=db,
            )
            return

        if not await lock_claim(db, batch_id, allow_legacy=False):
            raise StaleReceiptError("执行权已失效")
        t = PushQueueTarget
        statuses = (*SENDABLE_TARGET_STATUSES, TARGET_STATUS_UNSUBSCRIBED)
        for page in batched(sorted(target.id for target in targets), _MAINTENANCE_PAGE):
            owned = list(
                await db.scalars(
                    select(t.id)
                    .where(
                        t.id.in_(page),
                        t.owner_batch_id == batch_id,
                        or_(
                            t.status.in_(statuses),
                            t.sent_at >= observed_at,
                            and_(
                                t.status == TARGET_STATUS_REJECTED,
                                t.updated_at >= observed_at,
                            ),
                        ),
                    )
                    .order_by(t.id)
                    .with_for_update()
                )
            )
            if not owned:
                continue
            await record_stop(
                db,
                batch_id,
                "unsubscribed",
                target_pks=owned,
                now=observed_at,
                channel_service=channel_service,
            )
            await db.execute(
                update(t)
                .where(t.id.in_(owned), t.status.in_(SENDABLE_TARGET_STATUSES))
                .values(
                    status=TARGET_STATUS_UNSUBSCRIBED,
                    last_error=reason,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )

    async def update_item_media(
        self,
        item_id: int,
        *,
        media_status: str,
        media_note: Optional[str] = None,
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
    ) -> None:
        """Persist updated media status/note discovered during manual release preparation."""
        now = utcnow()
        async with self._writer(session) as db:
            stmt = update(PushQueueItem).where(PushQueueItem.id == item_id)
            if batch_id is not None:
                stmt = stmt.where(
                    owns_item(batch_id),
                    PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                )
            await db.execute(
                stmt.values(
                    media_status=media_status,
                    media_note=media_note,
                    version=PushQueueItem.version + 1,
                    updated_at=now,
                ).execution_options(synchronize_session=False)
            )

    async def update_pending_reason(
        self, item_id: int, reason: str, *, expected_version: int
    ) -> bool:
        """Fill a late hold reason only for an unchanged, initially automatic event."""
        async with _use_session(None) as db:
            result = await db.execute(
                update(PushQueueItem)
                .where(
                    PushQueueItem.id == item_id,
                    PushQueueItem.status == QUEUE_STATUS_PENDING,
                    PushQueueItem.version == expected_version,
                    PushQueueItem.enqueue_reason == "",
                )
                .values(
                    enqueue_reason=reason,
                    updated_at=utcnow(),
                    version=PushQueueItem.version + 1,
                )
            )
            return result.rowcount == 1

    async def update_item_payload_segments(
        self,
        item_id: int,
        segments: list[dict[str, Any]],
        *,
        snapshot_kind: Optional[str] = None,
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
    ) -> bool:
        """Save the first successful render without replacing another batch's snapshot."""
        async with _use_session(session) as db:
            return await freeze_segments(
                db, item_id, segments, snapshot_kind=snapshot_kind, batch_id=batch_id
            )

    @staticmethod
    def _settle_interrupted(target: PushQueueTarget) -> None:
        from shared.push.settlement import settle_interrupted

        settle_interrupted(target)

    async def finalize_item_after_attempt(
        self,
        item_id: int,
        *,
        aborted: bool = False,
        reason: Optional[str] = None,
        batch_id: Optional[int] = None,
        claim_token: str | None = None,
        session: Optional[AsyncSession] = None,
    ) -> Optional[tuple[str, str]]:
        """Project this plan's result, or return None if it no longer owns the item."""
        from shared.push.settlement import finalize_item

        async with self._writer(session) as db:
            result = await finalize_item(
                db,
                item_id,
                utcnow(),
                aborted=aborted,
                reason=reason,
                batch_id=batch_id,
                claim_token=claim_token,
            )
            if result is None:
                return (
                    None
                    if batch_id is not None
                    else (QUEUE_STATUS_COMPLETED, OUTCOME_FAILED)
                )
            return result.item.status, result.outcome

    async def ignore_items(
        self,
        item_ids: list[int],
        *,
        actor: str = "",
        reason: str = "",
        expected_versions: dict[int, int] | None = None,
        session: Optional[AsyncSession] = None,
    ) -> tuple[list[int], list[ItemActionResult]]:
        """Atomically mark selected pending items as ignored and append history."""
        unique_ids = list(dict.fromkeys(int(i) for i in item_ids))
        if not unique_ids:
            return [], []

        now = utcnow()
        ignored_ids: list[int] = []
        results: list[ItemActionResult] = []

        # Acquire every page in the same global order as claim_for_release.
        # Preserve the administrator's selection order in the response only.
        positions = {item_id: index for index, item_id in enumerate(unique_ids)}
        async with _use_session(session) as db:
            for page in batched(sorted(unique_ids), _MAINTENANCE_PAGE):
                rows = await db.scalars(
                    select(PushQueueItem)
                    .options(
                        defer(PushQueueItem.payload_json),
                        selectinload(PushQueueItem.targets),
                    )
                    .where(PushQueueItem.id.in_(page))
                    .execution_options(populate_existing=True)
                )
                by_id = {row.id: row for row in rows}
                await load_pin_facts(db, by_id.values())
                start = len(ignored_ids)
                for item_id in page:
                    row = by_id.get(item_id)
                    if row is None:
                        results.append(
                            ItemActionResult(
                                item_id=item_id,
                                status="not_found",
                                message="记录不存在",
                            )
                        )
                        continue
                    if row.status != QUEUE_STATUS_PENDING or not any(
                        pending_for_admin(t) for t in row.targets
                    ):
                        results.append(
                            ItemActionResult(
                                item_id=item_id,
                                status="conflict",
                                message=_status_conflict_message(row.status),
                                current_status=row.status,
                            )
                        )
                        continue

                    owners = {
                        t.owner_batch_id
                        for t in row.targets
                        if t.owner_batch_id is not None
                    }
                    new_status = (
                        QUEUE_STATUS_SENDING if owners else QUEUE_STATUS_IGNORED
                    )
                    message = (
                        "已忽略剩余待决目标，已批准的目标继续发送"
                        if owners
                        else "已忽略"
                    )
                    entry = self._item_record(
                        row,
                        [t for t in row.targets if pending_for_admin(t)],
                        trigger_mode=TRIGGER_MODE_MANUAL,
                        action=ACTION_IGNORE,
                        outcome=OUTCOME_PARTIAL if owners else OUTCOME_IGNORED,
                        actor=actor or "admin",
                        reason=reason
                        or ("管理员已忽略剩余待决目标" if owners else "管理员已忽略"),
                    )
                    res = await db.execute(
                        update(PushQueueItem)
                        .where(
                            PushQueueItem.id == item_id,
                            PushQueueItem.status == QUEUE_STATUS_PENDING,
                            PushQueueItem.version
                            == (
                                row.version
                                if expected_versions is None
                                else expected_versions.get(item_id, -1)
                            ),
                        )
                        .values(
                            status=new_status,
                            current_batch_id=next(iter(owners))
                            if len(owners) == 1
                            else None,
                            status_reason=entry.reason,
                            last_outcome=entry.outcome,
                            resolved_at=None if owners else now,
                            version=row.version + 1,
                            updated_at=now,
                        )
                    )
                    if res.rowcount != 1:
                        results.append(
                            ItemActionResult(
                                item_id=item_id,
                                status="conflict",
                                message="记录已变更，请刷新后重新确认",
                            )
                        )
                        continue

                    if row.event_type == EVENT_TYPE_PINNED and any(
                        t.status == TARGET_STATUS_UNCERTAIN and pending_for_admin(t)
                        for t in row.targets
                    ):
                        await db.refresh(row, ["payload_json"])
                        await remember_uncertain_pin(db, row)
                    await db.execute(
                        update(PushQueueTarget)
                        .where(
                            PushQueueTarget.item_id == item_id,
                            PushQueueTarget.owner_batch_id.is_(None),
                            PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
                        )
                        .values(status=TARGET_STATUS_SKIPPED)
                    )
                    ignored_ids.append(item_id)
                    results.append(
                        ItemActionResult(
                            item_id=item_id,
                            status="ignored",
                            message=message,
                            current_status=new_status,
                        )
                    )
                    await self.record_delivery(entry, session=db)

                if len(ignored_ids) > start:
                    await preserve_decisions(db, ignored_ids[start:])

        ignored_ids.sort(key=positions.__getitem__)
        results.sort(key=lambda result: positions[result.item_id])
        return ignored_ids, results

    async def _expire_events(
        self,
        db: AsyncSession,
        plugin: str,
        source: str,
        kinds: set[str],
        reason: str,
        *,
        anchor: PushQueueItem | None = None,
        exclude_event_id: str | None = None,
        actor: str = "system",
        batch_id: int | None = None,
        observed_at: datetime | None = None,
    ) -> int:
        """Close the same event namespace as ingestion under its source lock."""
        if not kinds:
            return 0
        if kinds.intersection((EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO)):
            kinds.update((EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO))
        live = plugin == PLUGIN_LIVE_MONITOR
        sources = live_room_variants(source) if live else [source]
        item = PushQueueItem
        stmt = select(
            item.id,
            item.platform,
            item.event_type,
            item.source_key,
            item.event_id,
            item.observed_at,
            item.status,
        ).where(
            item.source_plugin == plugin,
            item.source_key.in_(sources),
            item.event_type.in_(kinds),
            ~item.dedupe_key.startswith("archived:"),
        )
        prefixes = set()
        excluded = set()
        if anchor is not None:
            ids = _event_ids(source, anchor.event_id) if live else [anchor.event_id]
            stmt = stmt.where(item.platform == anchor.platform, item.event_id.in_(ids))
        else:
            platform = PLATFORM_X if plugin == PLUGIN_X_MONITOR else PLATFORM_BILIBILI
            prefixes = {
                _event_key(platform, kind, key, "") for key in sources for kind in kinds
            }
            if exclude_event_id is not None:
                ids = (
                    _event_ids(source, exclude_event_id) if live else [exclude_event_id]
                )
                stmt = stmt.where(item.event_id.not_in(ids))
                excluded = {
                    _event_key(platform, kind, key, exclude_event_id)
                    for key in sources
                    for kind in kinds
                }
        observed_at = observed_at or utcnow()
        # Close existing permits before waiting for a database writer. A second
        # read under the source lock also captures concurrent admissions.
        for pk in await db.scalars(
            stmt.with_only_columns(item.id).where(
                item.status.in_(ACTIVE_QUEUE_STATUSES)
            )
        ):
            invalidate(db, item_id=pk)
        await _locked_state(db, plugin, source)
        if batch_id is not None:
            stmt = stmt.add_columns(
                item.targets.any(PushQueueTarget.owner_batch_id == batch_id).label(
                    "owned"
                )
            )
        rows = (await db.execute(stmt.order_by(item.id).with_for_update())).all()
        active = {row.id for row in rows if row.status in ACTIVE_QUEUE_STATUSES}
        approved = {row.id for row in rows if batch_id is not None and row.owned}
        if anchor is not None:
            # A delayed validation for an archived ID or an obsolete owner
            # cannot close the round which replaced it.
            if not any(row.id == anchor.id for row in rows):
                return 0
            if batch_id is not None and (
                anchor.id not in active or anchor.id not in approved
            ):
                return 0
        for pk in active:
            invalidate(db, item_id=pk)

        count = len(active)
        if anchor is not None and anchor.id in active:
            active.remove(anchor.id)
            if not await self._expire_snapshot(
                anchor.id,
                reason=reason,
                actor=actor,
                batch_id=batch_id,
                session=db,
                observed_at=observed_at,
            ):
                return 0
        for pk in sorted(active):
            if not await self._expire_snapshot(
                pk,
                reason=reason,
                session=db,
                observed_at=observed_at,
                actor=actor if pk in approved else "system",
                batch_id=batch_id if pk in approved else None,
            ):
                raise ValueError("推送消息已变化，无法完整关闭同一事件")
        events = {}
        for row in rows:
            key = _event_key(row.platform, row.event_type, row.source_key, row.event_id)
            at = ensure_utc(row.observed_at)
            events[key] = min(at, events.get(key, at))
        await close_events(db, events, prefixes=prefixes, excluded=excluded)
        return count

    async def expire_item(
        self,
        item_id: int,
        *,
        reason: str,
        recipients_retired: bool = False,
        actor: str = "system",
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
        observed_at: datetime | None = None,
    ) -> bool:
        """Source expiry closes an event. A retirement only affects its snapshot."""
        observed_at = ensure_utc(observed_at) or utcnow()
        async with _use_session(session) as db:
            if not recipients_retired:
                anchor = await db.scalar(
                    select(PushQueueItem)
                    .options(defer(PushQueueItem.payload_json))
                    .where(PushQueueItem.id == item_id)
                    .execution_options(populate_existing=True)
                )
                if anchor is not None:
                    if anchor.dedupe_key.startswith("archived:"):
                        return False
                    return bool(
                        await self._expire_events(
                            db,
                            anchor.source_plugin,
                            anchor.source_key,
                            {anchor.event_type},
                            reason,
                            anchor=anchor,
                            observed_at=observed_at,
                            actor=actor,
                            batch_id=batch_id,
                        )
                    )
            return await self._expire_snapshot(
                item_id,
                reason=reason,
                recipients_retired=recipients_retired,
                observed_at=observed_at,
                actor=actor,
                batch_id=batch_id,
                session=db,
            )

    async def _expire_snapshot(
        self,
        item_id: int,
        *,
        reason: str,
        session: AsyncSession,
        recipients_retired: bool = False,
        actor: str = "system",
        batch_id: int | None = None,
        observed_at: datetime | None = None,
    ) -> bool:
        now = utcnow()
        _retry = object()

        async def _attempt_expire(db: AsyncSession) -> Any:
            row = await db.scalar(
                select(PushQueueItem)
                .options(
                    defer(PushQueueItem.payload_json),
                    selectinload(PushQueueItem.targets),
                )
                .where(PushQueueItem.id == item_id)
                .execution_options(populate_existing=True)
            )
            if row is None or row.status in TERMINAL_QUEUE_STATUSES:
                return False
            if batch_id is not None and not any(
                t.owner_batch_id == batch_id for t in row.targets
            ):
                return False
            invalidate(db, item_id=item_id)
            row_version = int(row.version)
            where_clauses = [
                PushQueueItem.id == item_id,
                PushQueueItem.version == row_version,
                PushQueueItem.status.notin_(list(TERMINAL_QUEUE_STATUSES)),
            ]
            if batch_id is not None:
                where_clauses.append(owns_item(batch_id))

            res = await db.execute(
                update(PushQueueItem)
                .where(*where_clauses)
                .values(
                    status=QUEUE_STATUS_EXPIRED,
                    recipients_retired=recipients_retired,
                    current_batch_id=None,
                    status_reason=reason,
                    last_outcome=OUTCOME_EXPIRED,
                    resolved_at=now,
                    version=row_version + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if res.rowcount != 1:
                return _retry
            from shared.push.settlement import expire_members

            # Refresh under the item lock. A transport receipt may have arrived
            # while we were acquiring it, without changing the item's version.
            await db.scalars(
                select(PushQueueTarget)
                .where(PushQueueTarget.item_id == item_id)
                .order_by(PushQueueTarget.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            snapshots = await expire_members(db, row, batch_id, observed_at or now)
            entry = self._item_record(
                row,
                [],
                snapshots=snapshots,
                trigger_mode=(
                    await db.scalar(
                        select(PushBatch.trigger_mode).where(PushBatch.id == batch_id)
                    )
                )
                if batch_id is not None
                else TRIGGER_MODE_AUTO,
                action=ACTION_EXPIRE,
                outcome=OUTCOME_EXPIRED,
                actor=actor,
                batch_id=batch_id,
                reason=reason,
            )
            release = update(PushQueueTarget).where(
                PushQueueTarget.item_id == item_id,
                PushQueueTarget.in_flight_part.is_(None),
            )
            # Expiry already prevents submission. Let a still-owned earlier
            # unsubscribe compete by event time, subject to its normal claim check.
            pending = [
                t.id
                for t in row.targets
                if (t.owner_batch_id, t.id) in self._pending_unsubscriptions
            ]
            if pending:
                release = release.where(PushQueueTarget.id.not_in(pending))
            await db.execute(release.values(owner_batch_id=None))
            db.expire(row)

            await self.record_delivery(entry, session=db)
            return True

        for _ in range(5):
            result = await _attempt_expire(session)
            if result is not _retry:
                return bool(result)
        return False

    async def revoke_removed(
        self,
        session: AsyncSession,
        plugin: str,
        source: str,
        keep: set[tuple[str, str]] | None = None,
        *,
        previous: set[tuple[str, str]] | None = None,
    ) -> None:
        """Retire a removed subscription in the same transaction as the mapping edit."""
        observed_at = utcnow()
        if keep is not None:
            from shared.push.subscriptions import update_subscriptions

            keep = {(kind, normalize_target_id(tid)) for kind, tid in keep}
            await update_subscriptions(session, plugin, source, keep, previous=previous)

        now = utcnow()
        reason = "原订阅已取消"
        last_id = 0
        while True:
            items = (
                await session.scalars(
                    select(PushQueueItem)
                    .options(defer(PushQueueItem.payload_json))
                    .where(
                        PushQueueItem.source_plugin == plugin,
                        PushQueueItem.source_key == source,
                        PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                        PushQueueItem.id > last_id,
                    )
                    .order_by(PushQueueItem.id)
                    .limit(_MAINTENANCE_PAGE)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
            if not items:
                break
            last_id = items[-1].id
            targets = await session.scalars(
                select(PushQueueTarget)
                .where(PushQueueTarget.item_id.in_([i.id for i in items]))
                .order_by(PushQueueTarget.item_id, PushQueueTarget.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            by_item = defaultdict(list)
            removed_by_item = defaultdict(list)
            removed = []
            for target in targets:
                by_item[target.item_id].append(target)
                if target.status in SENDABLE_TARGET_STATUSES and (
                    keep is None or (target.target_type, target.target_id) not in keep
                ):
                    removed_by_item[target.item_id].append(target)
                    invalidate(session, target_pk=target.id)
                    removed.append(target.id)
            for chunk in batched(removed, _MAINTENANCE_PAGE):
                # A late receipt may legitimately replace the target status
                # with sent. Preserve the independent first stop before that.
                await record_stop(
                    session, None, "unsubscribed", target_pks=chunk, now=observed_at
                )
                res = await session.execute(
                    update(PushQueueTarget)
                    .where(
                        PushQueueTarget.id.in_(chunk),
                        PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
                    )
                    .values(
                        status=TARGET_STATUS_UNSUBSCRIBED,
                        last_error=reason,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session="evaluate")
                )
                if res.rowcount != len(chunk):
                    raise ValueError("推送记录已变化，请刷新后重新保存订阅")

            # Keep an active owner until it can settle a possible in-flight receipt.
            groups = defaultdict(list)
            history = []
            for item in items:
                if item.id not in removed_by_item:
                    continue
                status = active_status(by_item[item.id]) or QUEUE_STATUS_EXPIRED
                groups[status].append((item.id, item.version))
                if status == QUEUE_STATUS_EXPIRED:
                    entry = self._item_record(
                        item,
                        removed_by_item[item.id],
                        trigger_mode=TRIGGER_MODE_AUTO,
                        action=ACTION_EXPIRE,
                        outcome=OUTCOME_EXPIRED,
                        reason=reason,
                    )
                    history.append(self._record_values(entry, now))

            for status, versions in groups.items():
                values = dict(
                    status=status, version=PushQueueItem.version + 1, updated_at=now
                )
                if status == QUEUE_STATUS_EXPIRED:
                    values.update(
                        recipients_retired=True,
                        current_batch_id=None,
                        status_reason=reason,
                        last_outcome=OUTCOME_EXPIRED,
                        resolved_at=now,
                    )
                res = await session.execute(
                    update(PushQueueItem)
                    .where(
                        tuple_(PushQueueItem.id, PushQueueItem.version).in_(versions),
                        PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                    )
                    .values(**values)
                    .execution_options(synchronize_session="fetch")
                )
                if res.rowcount != len(versions):
                    raise ValueError("推送记录已变化，请刷新后重新保存订阅")
            if history:
                await session.execute(insert(PushDeliveryRecord.__table__), history)

    async def expire_by_source(
        self,
        source_plugin: str,
        source_key: str,
        event_types: list[str],
        *,
        reason: str,
        exclude_event_id: Optional[str] = None,
        session: Optional[AsyncSession] = None,
    ) -> int:
        """Expire matching items, preserving the current session across live aliases."""
        async with _use_session(session) as db:
            return await self._expire_events(
                db,
                source_plugin,
                str(source_key),
                set(event_types),
                reason,
                exclude_event_id=str(exclude_event_id)
                if exclude_event_id is not None
                else None,
            )

    @staticmethod
    def _item_record(
        item: PushQueueItem,
        targets: list[PushQueueTarget],
        *,
        trigger_mode: str,
        action: str,
        outcome: str,
        reason: str,
        actor: str = "system",
        batch_id: int | None = None,
        counted_as_aborted: bool | None = None,
        snapshots: tuple[TargetRecordSnapshot, ...] | None = None,
    ) -> DeliveryRecordInput:
        return DeliveryRecordInput(
            trigger_mode=trigger_mode,
            action=action,
            outcome=outcome,
            counted_as_aborted=counted_as_aborted,
            platform=item.platform,
            source_plugin=item.source_plugin,
            event_type=item.event_type,
            source_key=item.source_key,
            source_name=item.source_name,
            event_id=item.event_id,
            event_time=ensure_utc(item.event_time),
            summary=item.summary,
            source_url=item.source_url,
            actor=actor,
            queue_item_id=item.id,
            batch_id=batch_id,
            targets=snapshots
            if snapshots is not None
            else tuple(
                TargetRecordSnapshot(
                    channel=t.channel,
                    target_type=t.target_type,
                    target_id=t.target_id,
                    status=t.status,
                    part_progress=t.part_progress,
                    total_parts=t.total_parts,
                    error=t.last_error,
                )
                for t in targets
            ),
            reason=reason,
        )

    @staticmethod
    def _record_values(entry: DeliveryRecordInput, now: datetime) -> dict[str, Any]:
        succeeded = sum(1 for t in entry.targets if t.status == TARGET_STATUS_SENT)
        failed = sum(1 for t in entry.targets if t.status == TARGET_STATUS_FAILED)
        rejected = sum(1 for t in entry.targets if t.status == TARGET_STATUS_REJECTED)
        skipped = sum(
            1
            for t in entry.targets
            if t.status in (TARGET_STATUS_UNSUBSCRIBED, TARGET_STATUS_SKIPPED)
            or (
                entry.action in (ACTION_IGNORE, ACTION_EXPIRE)
                and t.status == TARGET_STATUS_PENDING
            )
        )
        return dict(
            queue_item_id=entry.queue_item_id,
            batch_id=entry.batch_id,
            execution_key=(
                f"{entry.batch_id}:{entry.queue_item_id}"
                if entry.action in (ACTION_PUSH, ACTION_RELEASE)
                and entry.batch_id is not None
                and entry.queue_item_id is not None
                else None
            ),
            trigger_mode=entry.trigger_mode,
            action=entry.action,
            outcome=entry.outcome,
            counted_as_aborted=entry.counted_as_aborted,
            platform=entry.platform,
            source_plugin=entry.source_plugin,
            event_type=entry.event_type,
            source_key=str(entry.source_key),
            source_name=entry.source_name or "",
            event_id=str(entry.event_id),
            event_time=ensure_utc(entry.event_time),
            summary=entry.summary or "",
            source_url=entry.source_url or "",
            actor=entry.actor or "system",
            target_total=len(entry.targets),
            target_succeeded=succeeded,
            target_failed=failed,
            target_rejected=rejected,
            target_skipped=skipped,
            targets_json=json.dumps(
                [t.to_dict() for t in entry.targets], ensure_ascii=False
            ),
            reason=entry.reason,
            created_at=now,
        )

    async def record_delivery(
        self,
        entry: DeliveryRecordInput,
        *,
        session: Optional[AsyncSession] = None,
    ) -> int:
        """Append one audit record to ``shared_db_pushdeliveryrecord``."""
        row = PushDeliveryRecord(**self._record_values(entry, utcnow()))
        async with self._writer(session) as db:
            db.add(row)
            await db.flush()
            return row.id

    async def recover_interrupted_items(
        self,
        *,
        session: Optional[AsyncSession] = None,
        batch_id: int | None = None,
        claim_token: str | None = None,
        channels_lost: bool = False,
    ) -> tuple[int, int]:
        """Settle all old plans on startup or just one job held by the lease reaper."""
        from shared.push.recovery import recover_interrupted

        async with _use_session(session) as db:
            if batch_id is None:
                for item_id in await orphaned_event_ids(db):
                    await self.expire_item(item_id, reason="同一事件已失效", session=db)
            reverted, aborted = await recover_interrupted(
                self,
                db,
                utcnow(),
                batch_id=batch_id,
                claim_token=claim_token,
                page_size=_MAINTENANCE_PAGE,
                channels_lost=channels_lost,
            )
            if reverted or aborted:
                on_commit(
                    db,
                    lambda: logger.info(
                        "恢复推送队列：{} 个未完成批次已中止，{} 条消息已回到待发送",
                        aborted,
                        reverted,
                    ),
                )
            return reverted, aborted

    async def cleanup_terminal_items(
        self,
        *,
        retention_days: int = DEFAULT_TERMINAL_RETENTION_DAYS,
        now: Optional[datetime] = None,
        prune_media_min_age_seconds: float = 3600.0,
        session: Optional[AsyncSession] = None,
    ) -> tuple[int, int]:
        """Delete old terminal items (NEVER active/pending items) and unreferenced media.

        Returns ``(deleted_items_count, pruned_media_files_count)``.
        """
        from shared.push.media import media_reference_scan

        current = ensure_utc(now) or utcnow()
        cutoff = current - timedelta(days=max(1, int(retention_days)))

        async with _use_session(session) as db:
            deleted = 0
            last_id = 0
            outstanding = PushQueueItem.targets.any(
                or_(
                    PushQueueTarget.in_flight_part.is_not(None),
                    PushQueueTarget.owner_batch_id.is_not(None),
                )
            )
            # Recovery still needs the queue identity of an already settled
            # member until the entire batch has closed.
            uncounted = exists(
                select(1)
                .select_from(PushDeliveryRecord)
                .join(PushBatch, PushBatch.id == PushDeliveryRecord.batch_id)
                .where(
                    PushDeliveryRecord.queue_item_id == PushQueueItem.id,
                    PushBatch.status == BATCH_STATUS_RUNNING,
                )
                .correlate(PushQueueItem)
            )
            # Source expiry can detach an owner before its execution audit.
            # The fixed plan remains the authoritative link to the open batch.
            unfinished = exists(
                select(1)
                .select_from(PushQueueTarget)
                .join(PushPlanTarget, PushPlanTarget.target_pk == PushQueueTarget.id)
                .join(PushBatch, PushBatch.id == PushPlanTarget.batch_id)
                .where(
                    PushQueueTarget.item_id == PushQueueItem.id,
                    PushBatch.status == BATCH_STATUS_RUNNING,
                )
                .correlate(PushQueueItem)
            )
            eligible = (
                ~unfinished,
                ~uncounted,
                PushQueueItem.status.in_(TERMINAL_QUEUE_STATUSES),
                PushQueueItem.resolved_at < cutoff,
                ~outstanding,
            )
            candidates = select(PushQueueItem.id, PushQueueItem.version).where(
                *eligible
            )
            while True:
                page = await db.execute(
                    candidates.where(PushQueueItem.id > last_id)
                    .order_by(PushQueueItem.id)
                    .limit(_MAINTENANCE_PAGE)
                    .with_for_update()
                )
                versions = dict(page.all())
                if not versions:
                    break
                last_id = max(versions)
                chunk = await removable_live_items(db, list(versions))
                if not chunk:
                    continue
                await preserve_decisions(db, chunk)
                if db.get_bind().dialect.name == "sqlite":
                    # The guarded INSERT now holds the writer lock. Re-read
                    # changed receipts even if resolved_at stayed constant,
                    # and never detach a pin cursor from a reopened snapshot.
                    fresh = await db.execute(
                        candidates.where(PushQueueItem.id.in_(chunk))
                    )
                    locked = dict(fresh.all())
                    chunk = await removable_live_items(db, list(locked))
                    if not chunk:
                        continue
                    changed = [pk for pk in chunk if locked[pk] != versions[pk]]
                    if changed:
                        await preserve_decisions(db, changed)
                await preserve_pin_origins(db, chunk)
                del_res = await db.execute(
                    delete(PushQueueItem)
                    .where(PushQueueItem.id.in_(chunk), *eligible)
                    .execution_options(synchronize_session=False)
                )
                deleted += int(del_res.rowcount or 0)
                parent_exists = exists(
                    select(1).where(PushQueueItem.id == PushQueueTarget.item_id)
                )
                orphan_targets = select(PushQueueTarget.id).where(
                    PushQueueTarget.item_id.in_(chunk), ~parent_exists
                )
                for child in (PushPlanTarget, PushAttempt):
                    await db.execute(
                        delete(child)
                        .where(child.target_pk.in_(orphan_targets))
                        .execution_options(synchronize_session=False)
                    )
                await db.execute(
                    delete(PushQueueTarget)
                    .where(
                        PushQueueTarget.item_id.in_(chunk),
                        ~parent_exists,
                    )
                    .execution_options(synchronize_session=False)
                )
                record_parent_exists = exists(
                    select(1).where(
                        PushQueueItem.id == PushDeliveryRecord.queue_item_id
                    )
                )
                await db.execute(
                    update(PushDeliveryRecord)
                    .where(
                        PushDeliveryRecord.queue_item_id.in_(chunk),
                        ~record_parent_exists,
                    )
                    .values(queue_item_id=None)
                    .execution_options(synchronize_session=False)
                )

            # Media deletion cannot be rolled back with a caller's transaction.
            # The next autonomous cleanup will prune it after commit.
            if session is not None:
                return deleted, 0

        # Recheck durable references after the deletion commits. Writers that
        # finish during the scan also contribute their names to this set.
        with media_reference_scan() as referenced:
            async with _use_session(None) as db:
                # An incomplete X scan can own the only durable reference
                # before the item is admitted to the queue.
                for table in (PushQueueItem, XTimelineCapture):
                    payloads = await db.stream_scalars(
                        select(table.payload_json).execution_options(yield_per=16)
                    )
                    try:
                        async for page in payloads.partitions(16):
                            referenced.update(collect_referenced_media_names(page))
                    finally:
                        await payloads.close()
            pruned_media = prune_unreferenced_media(
                referenced,
                min_age_seconds=prune_media_min_age_seconds,
                now=current.timestamp(),
            )
        return deleted, pruned_media


def _status_conflict_message(status: str) -> str:
    messages = {
        QUEUE_STATUS_QUEUED: "该消息已加入放行批次，请勿重复操作",
        QUEUE_STATUS_SENDING: "该消息正在发送中",
        QUEUE_STATUS_COMPLETED: "该消息已发送完成",
        QUEUE_STATUS_IGNORED: "该消息已忽略",
        QUEUE_STATUS_EXPIRED: "该消息已失效",
    }
    return messages.get(status, f"当前状态（{status}）不允许此操作")


_store_instance: Optional[PushQueueStore] = None


def get_push_queue_store() -> PushQueueStore:
    global _store_instance
    if _store_instance is None:
        _store_instance = PushQueueStore()
    return _store_instance
