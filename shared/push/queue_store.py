"""Transactional persistence store for the unified push queue and delivery records."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Optional

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import and_, case, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushChannelState,
    PushDeliveryRecord,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.media import collect_referenced_media_names, prune_unreferenced_media
from shared.push.plan_store import (
    active_status,
    freeze_members,
    owns_item,
    pending_for_admin,
    reserve_part,
)
from shared.push.types import (
    ACTION_EXPIRE,
    ACTION_IGNORE,
    ACTIVE_QUEUE_STATUSES,
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_RUNNING,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_NONE,
    OUTCOME_ABORTED,
    OUTCOME_EXPIRED,
    OUTCOME_FAILED,
    OUTCOME_IGNORED,
    OUTCOME_PARTIAL,
    OUTCOME_SUCCESS,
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
    TRIGGER_MODE_MANUAL,
    DeliveryRecordInput,
    EnqueueOutcome,
    ItemActionResult,
    PushEnqueueRequest,
    TargetRecordSnapshot,
    ensure_utc,
)

DEFAULT_TERMINAL_RETENTION_DAYS = 30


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


class PushQueueStore:
    """CRUD, deduplication, atomic transitions, and cleanup for push queue items."""

    async def enqueue(
        self,
        request: PushEnqueueRequest,
        *,
        session: Optional[AsyncSession] = None,
        allow_reopen_expired: bool = False,
        reopen_terminal: bool = False,
    ) -> EnqueueOutcome:
        """Persist or merge a push queue item inside the active transaction.

        Rules:
        - Ignored items are NEVER resurrected by subsequent polls or recovery
          (unless ``reopen_terminal=True`` for a genuinely new recurring event
          transition such as a new pin cycle).
        - Completed items are NEVER re-queued for already-recorded targets,
          unless ``request.targets`` introduces unseen sendable targets from
          another channel falling back later (or ``reopen_terminal=True``).
        - Active items merge only previously unrecorded planned targets and never
          downgrade confirmed ``sent`` / ``rejected`` targets or ``part_progress``.
        """
        dedupe_key = request.resolved_dedupe_key()
        now = utcnow()
        event_time = ensure_utc(request.event_time)
        observed_at = ensure_utc(request.observed_at) or now
        payload_json = json.dumps(request.payload or {}, ensure_ascii=False)

        def _compute_snapshot_updates(existing: PushQueueItem) -> dict[str, Any]:
            updates: dict[str, Any] = {}
            if request.source_name and not existing.source_name:
                updates["source_name"] = request.source_name
            if request.summary and not existing.summary:
                updates["summary"] = request.summary
            if request.source_url and not existing.source_url:
                updates["source_url"] = request.source_url
            if existing.media_status in (
                MEDIA_STATUS_NONE,
                MEDIA_STATUS_DEFERRED,
            ) and request.media_status not in (
                MEDIA_STATUS_NONE,
                MEDIA_STATUS_DEFERRED,
            ):
                updates["media_status"] = request.media_status
                updates["media_note"] = request.media_note
                if request.payload:
                    updates["payload_json"] = payload_json
            return updates

        async def _merge_existing(
            db: AsyncSession, existing: PushQueueItem
        ) -> Optional[EnqueueOutcome]:
            existing_id = int(existing.id)
            old_version = int(existing.version)
            old_status = existing.status
            existing_by_key = {
                (t.target_type, t.target_id): t for t in existing.targets
            }
            unique_targets: list[Any] = []
            seen_req_keys: set[tuple[str, str]] = set()
            for planned in request.targets:
                key = (planned.target_type, planned.target_id)
                if key not in seen_req_keys:
                    seen_req_keys.add(key)
                    unique_targets.append(planned)
            if old_status in TERMINAL_QUEUE_STATUSES and reopen_terminal:
                # 每次重新置顶都保留上一轮的 ID、目标和审计关系，只让出当前去重键。
                res = await db.execute(
                    update(PushQueueItem)
                    .where(
                        PushQueueItem.id == existing_id,
                        PushQueueItem.version == old_version,
                        PushQueueItem.status == old_status,
                        PushQueueItem.dedupe_key == dedupe_key,
                    )
                    .values(
                        dedupe_key=f"archived:{existing_id}", version=old_version + 1
                    )
                    .execution_options(synchronize_session=False)
                )
                if res.rowcount != 1:
                    return None
                db.expire(existing)
                return await _insert_new(db)

            if old_status == QUEUE_STATUS_IGNORED:
                return EnqueueOutcome(
                    action="ignored",
                    item_id=existing_id,
                    dedupe_key=dedupe_key,
                )
            if old_status == QUEUE_STATUS_COMPLETED:
                unseen_sendable = [
                    planned
                    for planned in unique_targets
                    if (planned.target_type, planned.target_id) not in existing_by_key
                    and planned.status in SENDABLE_TARGET_STATUSES
                ]
                if not unseen_sendable:
                    return EnqueueOutcome(
                        action="already_completed",
                        item_id=existing_id,
                        dedupe_key=dedupe_key,
                    )
                updates = _compute_snapshot_updates(existing)
                updates.update(
                    {
                        "status": QUEUE_STATUS_PENDING,
                        "current_batch_id": None,
                        "status_reason": None,
                        "resolved_at": None,
                        "enqueue_reason": request.enqueue_reason,
                        "version": old_version + 1,
                        "updated_at": now,
                    }
                )
                res = await db.execute(
                    update(PushQueueItem)
                    .where(
                        PushQueueItem.id == existing_id,
                        PushQueueItem.version == old_version,
                        PushQueueItem.status == QUEUE_STATUS_COMPLETED,
                    )
                    .values(**updates)
                    .execution_options(synchronize_session=False)
                )
                if res.rowcount != 1:
                    return None
                added = 0
                for planned in unique_targets:
                    key = (planned.target_type, planned.target_id)
                    if key in existing_by_key:
                        continue
                    target_row = PushQueueTarget(
                        item_id=existing_id,
                        channel=planned.resolved_channel(),
                        target_type=planned.target_type,
                        target_id=planned.target_id,
                        status=planned.status,
                        part_progress=max(0, int(planned.part_progress or 0)),
                        total_parts=planned.total_parts,
                        plan_fingerprint=planned.plan_fingerprint,
                        had_at_all_prefix=bool(planned.had_at_all_prefix),
                        last_error=planned.last_error,
                        sent_at=ensure_utc(planned.sent_at),
                        updated_at=now,
                    )
                    db.add(target_row)
                    existing_by_key[key] = target_row
                    added += 1
                await db.flush()
                db.expire(existing)
                return EnqueueOutcome(
                    action="merged",
                    item_id=existing_id,
                    dedupe_key=dedupe_key,
                    added_targets=added,
                )
            if old_status == QUEUE_STATUS_EXPIRED and not allow_reopen_expired:
                return EnqueueOutcome(
                    action="already_expired",
                    item_id=existing_id,
                    dedupe_key=dedupe_key,
                )

            was_expired = old_status == QUEUE_STATUS_EXPIRED
            new_targets: list[Any] = []
            has_existing_mutations = False
            projected_status: dict[tuple[str, str], str] = {
                (t.target_type, t.target_id): t.status for t in existing.targets
            }
            for planned in unique_targets:
                key = (planned.target_type, planned.target_id)
                current = existing_by_key.get(key)
                if current is None:
                    new_targets.append(planned)
                    projected_status[key] = planned.status
                else:
                    if current.owner_batch_id is not None or (
                        current.plan_fingerprint
                        and planned.plan_fingerprint
                        and current.plan_fingerprint != planned.plan_fingerprint
                    ):
                        continue
                    if (
                        was_expired
                        and current.status
                        in (TARGET_STATUS_UNSUBSCRIBED, TARGET_STATUS_SKIPPED)
                        and planned.status in SENDABLE_TARGET_STATUSES
                    ):
                        has_existing_mutations = True
                        projected_status[key] = planned.status
                    elif (
                        current.status in SENDABLE_TARGET_STATUSES
                        and planned.status == TARGET_STATUS_SENT
                    ):
                        has_existing_mutations = True
                        projected_status[key] = TARGET_STATUS_SENT
                    if (
                        planned.part_progress > current.part_progress
                        and current.status != TARGET_STATUS_SENT
                    ):
                        has_existing_mutations = True
                    if planned.total_parts is not None and current.total_parts is None:
                        has_existing_mutations = True
                    if planned.plan_fingerprint and not current.plan_fingerprint:
                        has_existing_mutations = True

            will_have_sendable = any(
                st in SENDABLE_TARGET_STATUSES for st in projected_status.values()
            )
            if was_expired and not will_have_sendable:
                return EnqueueOutcome(
                    action="already_expired",
                    item_id=existing_id,
                    dedupe_key=dedupe_key,
                )

            updates = _compute_snapshot_updates(existing)
            if (
                not was_expired
                and not will_have_sendable
                and not any(t.owner_batch_id is not None for t in existing.targets)
            ):
                updates.update(status=QUEUE_STATUS_COMPLETED, resolved_at=now)
            if any(t.status in SENDABLE_TARGET_STATUSES for t in new_targets):
                updates["status"] = QUEUE_STATUS_PENDING
            if any(t.owner_batch_id is not None for t in existing.targets):
                # Do not replace a payload already being rendered by a worker.
                for key in ("payload_json", "media_status", "media_note"):
                    updates.pop(key, None)
            if was_expired:
                updates.update(
                    {
                        "status": QUEUE_STATUS_PENDING,
                        "current_batch_id": None,
                        "status_reason": None,
                        "last_outcome": None,
                        "resolved_at": None,
                        "enqueue_reason": request.enqueue_reason,
                        "observed_at": observed_at,
                    }
                )
                if request.payload:
                    updates["payload_json"] = payload_json
                    updates["media_status"] = request.media_status
                    updates["media_note"] = request.media_note

            if not new_targets and not has_existing_mutations and not updates:
                return EnqueueOutcome(
                    action="merged",
                    item_id=existing_id,
                    dedupe_key=dedupe_key,
                    added_targets=0,
                )

            status_cond = (
                PushQueueItem.status == QUEUE_STATUS_EXPIRED
                if was_expired
                else PushQueueItem.status.notin_(list(TERMINAL_QUEUE_STATUSES))
            )
            updates["version"] = old_version + 1
            updates["updated_at"] = now
            res = await db.execute(
                update(PushQueueItem)
                .where(
                    PushQueueItem.id == existing_id,
                    PushQueueItem.version == old_version,
                    status_cond,
                )
                .values(**updates)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount != 1:
                return None

            added = 0
            for planned in new_targets:
                target_row = PushQueueTarget(
                    item_id=existing_id,
                    channel=planned.resolved_channel(),
                    target_type=planned.target_type,
                    target_id=planned.target_id,
                    status=planned.status,
                    part_progress=max(0, int(planned.part_progress or 0)),
                    total_parts=planned.total_parts,
                    plan_fingerprint=planned.plan_fingerprint,
                    had_at_all_prefix=bool(planned.had_at_all_prefix),
                    last_error=planned.last_error,
                    sent_at=ensure_utc(planned.sent_at),
                    updated_at=now,
                )
                db.add(target_row)
                added += 1

            for planned in unique_targets:
                key = (planned.target_type, planned.target_id)
                current = existing_by_key.get(key)
                if current is None:
                    continue
                if current.owner_batch_id is not None or (
                    current.plan_fingerprint
                    and planned.plan_fingerprint
                    and current.plan_fingerprint != planned.plan_fingerprint
                ):
                    continue
                prev_status = current.status
                mutated = False
                if (
                    was_expired
                    and prev_status
                    in (TARGET_STATUS_UNSUBSCRIBED, TARGET_STATUS_SKIPPED)
                    and planned.status in SENDABLE_TARGET_STATUSES
                ):
                    current.status = planned.status
                    current.last_error = planned.last_error
                    mutated = True
                elif (
                    prev_status in SENDABLE_TARGET_STATUSES
                    and planned.status == TARGET_STATUS_SENT
                ):
                    current.status = TARGET_STATUS_SENT
                    current.sent_at = ensure_utc(planned.sent_at) or now
                    mutated = True
                if (
                    planned.part_progress > current.part_progress
                    and prev_status != TARGET_STATUS_SENT
                ):
                    current.part_progress = planned.part_progress
                    current.had_at_all_prefix = bool(planned.had_at_all_prefix)
                    mutated = True
                if planned.total_parts is not None and current.total_parts is None:
                    current.total_parts = planned.total_parts
                    mutated = True
                if planned.plan_fingerprint and not current.plan_fingerprint:
                    current.plan_fingerprint = planned.plan_fingerprint
                    if (
                        planned.part_progress >= current.part_progress > 0
                        and planned.had_at_all_prefix
                    ):
                        current.had_at_all_prefix = True
                    mutated = True
                if mutated:
                    current.updated_at = now

            await db.flush()
            db.expire(existing)
            return EnqueueOutcome(
                action="merged",
                item_id=existing_id,
                dedupe_key=dedupe_key,
                added_targets=added,
            )

        async def _insert_new(db: AsyncSession) -> EnqueueOutcome:
            has_pending = any(
                t.status in SENDABLE_TARGET_STATUSES for t in request.targets
            )
            item = PushQueueItem(
                dedupe_key=dedupe_key,
                platform=request.platform,
                source_plugin=request.source_plugin,
                event_type=request.event_type,
                source_key=str(request.source_key),
                source_name=request.source_name or "",
                event_id=str(request.event_id),
                event_time=event_time,
                event_time_reliable=bool(request.event_time_reliable),
                observed_at=observed_at,
                enqueue_reason=request.enqueue_reason,
                status=QUEUE_STATUS_PENDING if has_pending else QUEUE_STATUS_COMPLETED,
                resolved_at=None if has_pending else now,
                summary=request.summary or "",
                source_url=request.source_url or "",
                media_status=request.media_status,
                media_note=request.media_note,
                payload_json=payload_json,
                at_all_configured=bool(request.at_all_configured),
                version=1,
                created_at=now,
                updated_at=now,
            )
            db.add(item)
            await db.flush()

            seen_targets: set[tuple[str, str]] = set()
            added = 0
            for planned in request.targets:
                key = (planned.target_type, planned.target_id)
                if key in seen_targets:
                    continue
                seen_targets.add(key)
                db.add(
                    PushQueueTarget(
                        item_id=item.id,
                        channel=planned.resolved_channel(),
                        target_type=planned.target_type,
                        target_id=planned.target_id,
                        status=planned.status,
                        part_progress=max(0, int(planned.part_progress or 0)),
                        total_parts=planned.total_parts,
                        plan_fingerprint=planned.plan_fingerprint,
                        had_at_all_prefix=bool(planned.had_at_all_prefix),
                        last_error=planned.last_error,
                        sent_at=ensure_utc(planned.sent_at),
                        updated_at=now,
                    )
                )
                added += 1

            await db.flush()
            return EnqueueOutcome(
                action="created",
                item_id=item.id,
                dedupe_key=dedupe_key,
                added_targets=added,
            )

        async def _load_existing(db: AsyncSession) -> Optional[PushQueueItem]:
            return await db.scalar(
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .where(PushQueueItem.dedupe_key == dedupe_key)
                .execution_options(populate_existing=True)
            )

        if session is None:
            for _ in range(5):
                try:
                    async with _use_session(None) as db:
                        existing = await _load_existing(db)
                        if existing is not None:
                            outcome = await _merge_existing(db, existing)
                            if outcome is not None:
                                return outcome
                            continue
                        return await _insert_new(db)
                except IntegrityError:
                    continue
            raise RuntimeError(f"并发写入冲突，无法合并推送队列项: {dedupe_key}")

        async with _use_session(session) as db:
            for _ in range(5):
                existing = await _load_existing(db)
                if existing is not None:
                    outcome = await _merge_existing(db, existing)
                    if outcome is not None:
                        return outcome
                    continue

                dialect_name = db.bind.dialect.name if db.bind is not None else ""
                if dialect_name == "sqlite":
                    # Avoid pysqlite SAVEPOINT auto-commit quirk inside caller-owned transactions.
                    return await _insert_new(db)
                try:
                    async with db.begin_nested():
                        return await _insert_new(db)
                except IntegrityError:
                    continue
            raise RuntimeError(f"并发写入冲突，无法合并推送队列项: {dedupe_key}")

    async def count_pending(self, *, session: Optional[AsyncSession] = None) -> int:
        """Return count of items awaiting admin decision (status == 'pending').

        One logical message with multiple targets or segments counts as 1.
        Excludes queued, sending, completed, ignored, and expired items.
        """
        async with _use_session(session) as db:
            count = await db.scalar(
                select(func.count())
                .select_from(PushQueueItem)
                .where(PushQueueItem.status == QUEUE_STATUS_PENDING)
            )
            return int(count or 0)

    async def get_pending_summary(
        self, *, session: Optional[AsyncSession] = None
    ) -> dict[str, Any]:
        """Lightweight summary for Dashboard modal & queue header."""
        async with _use_session(session) as db:
            rows = (
                await db.execute(
                    select(
                        PushQueueItem.platform,
                        PushQueueItem.event_type,
                        func.count(PushQueueItem.id),
                    )
                    .where(PushQueueItem.status == QUEUE_STATUS_PENDING)
                    .group_by(PushQueueItem.platform, PushQueueItem.event_type)
                )
            ).all()
            active_batches = await db.scalar(
                select(func.count())
                .select_from(PushBatch)
                .where(
                    PushBatch.status == BATCH_STATUS_RUNNING,
                    PushBatch.trigger_mode == TRIGGER_MODE_MANUAL,
                )
            )

        total = 0
        by_platform: dict[str, int] = {}
        by_event_type: dict[str, int] = {}
        for platform, event_type, cnt in rows:
            n = int(cnt or 0)
            total += n
            by_platform[platform] = by_platform.get(platform, 0) + n
            by_event_type[event_type] = by_event_type.get(event_type, 0) + n

        return {
            "pending_count": total,
            "active_batches": int(active_batches or 0),
            "by_platform": by_platform,
            "by_event_type": by_event_type,
        }

    async def get_item(
        self, item_id: int, *, session: Optional[AsyncSession] = None
    ) -> Optional[PushQueueItem]:
        async with _use_session(session) as db:
            row = await db.scalar(
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .where(PushQueueItem.id == item_id)
            )
            if row is not None and session is None:
                db.expunge_all()
            return row

    async def get_by_dedupe_key(
        self, dedupe_key: str, *, session: Optional[AsyncSession] = None
    ) -> Optional[PushQueueItem]:
        async with _use_session(session) as db:
            row = await db.scalar(
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .where(PushQueueItem.dedupe_key == dedupe_key)
            )
            if row is not None and session is None:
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
        session: Optional[AsyncSession] = None,
    ) -> tuple[list[PushQueueItem], int]:
        """Paginated query for push queue items ordered by event time."""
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
            pattern = f"%{search.strip()}%"
            conditions.append(
                or_(
                    PushQueueItem.source_name.ilike(pattern),
                    PushQueueItem.source_key.ilike(pattern),
                    PushQueueItem.summary.ilike(pattern),
                )
            )
        if start_time is not None:
            st = ensure_utc(start_time)
            conditions.append(
                or_(
                    PushQueueItem.event_time >= st,
                    and_(
                        PushQueueItem.event_time.is_(None),
                        PushQueueItem.observed_at >= st,
                    ),
                )
            )
        if end_time is not None:
            et = ensure_utc(end_time)
            conditions.append(
                or_(
                    PushQueueItem.event_time <= et,
                    and_(
                        PushQueueItem.event_time.is_(None),
                        PushQueueItem.observed_at <= et,
                    ),
                )
            )

        effective_time = func.coalesce(
            PushQueueItem.event_time, PushQueueItem.observed_at
        )
        # Put unknown-time items before reliable items when ascending so nothing hides.
        null_order = case((PushQueueItem.event_time.is_(None), 0), else_=1)
        order_clauses = (
            [null_order.asc(), effective_time.asc(), PushQueueItem.id.asc()]
            if order_asc
            else [effective_time.desc(), PushQueueItem.id.desc()]
        )

        async with _use_session(session) as db:
            count_stmt = select(func.count()).select_from(PushQueueItem)
            if conditions:
                count_stmt = count_stmt.where(*conditions)
            total = int((await db.scalar(count_stmt)) or 0)

            stmt = (
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .order_by(*order_clauses)
                .offset((max(1, page) - 1) * page_size)
                .limit(page_size)
            )
            if conditions:
                stmt = stmt.where(*conditions)
            items = list((await db.scalars(stmt)).all())
            if session is None:
                db.expunge_all()
            return items, total

    async def claim_for_release(
        self,
        item_ids: list[int],
        *,
        batch_id: int,
        epochs: dict[str, int] | None = None,
        recipients: set[tuple[str, str]] | None = None,
        allow_uncertain: bool = False,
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
            rows = (
                await db.scalars(
                    select(PushQueueItem)
                    .options(selectinload(PushQueueItem.targets))
                    .where(PushQueueItem.id.in_(unique_ids))
                    .execution_options(populate_existing=True)
                )
            ).all()
            by_id = {row.id: row for row in rows}

            if epochs is None:
                epochs = {
                    c.channel: c.epoch
                    for c in (await db.scalars(select(PushChannelState))).all()
                    if c.available
                }
            for item_id in sorted(unique_ids):
                row = by_id.get(item_id)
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

                if not any(
                    pending_for_admin(t)
                    and t.channel in epochs
                    and (
                        recipients is None or (t.target_type, t.target_id) in recipients
                    )
                    and (allow_uncertain or t.status != TARGET_STATUS_UNCERTAIN)
                    for t in row.targets
                ):
                    results_by_id[item_id] = ItemActionResult(
                        item_id=item_id,
                        status="conflict",
                        message="没有在线的可放行目标，或送达结果待核实",
                    )
                    continue
                # Snapshot sort keys BEFORE bulk UPDATE / session commit so
                # expire_on_commit=True never triggers DetachedInstanceError.
                sort_key = (
                    0 if row.event_time is None else 1,
                    ensure_utc(row.event_time) or ensure_utc(row.observed_at) or now,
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
                    recipients,
                    allow_uncertain=allow_uncertain,
                )
                await db.flush()
                accepted_entries.append(sort_key)
                results_by_id[item_id] = ItemActionResult(
                    item_id=item_id,
                    status="accepted",
                    message="已加入放行批次",
                    current_status=QUEUE_STATUS_QUEUED,
                )

        # Order accepted items by original event_time ascending (oldest first).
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
        async with _use_session(session) as db:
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

    async def freeze_render(
        self, target_pk: int, batch_id: int, offset: int, fingerprint: str
    ) -> bool:
        """Bind the prepared body before the first packet, even if the process dies mid-send."""
        async with _use_session(None) as db:
            t = PushQueueTarget
            res = await db.execute(
                update(t)
                .where(
                    t.id == target_pk,
                    t.owner_batch_id == batch_id,
                    t.part_progress == offset,
                    t.in_flight_part.is_(None),
                    t.status.in_(SENDABLE_TARGET_STATUSES),
                )
                .values(plan_fingerprint=fingerprint)
            )
            if res.rowcount != 1:
                return False
            await db.execute(
                update(PushPlanTarget)
                .where(
                    PushPlanTarget.batch_id == batch_id,
                    PushPlanTarget.target_pk == target_pk,
                    PushPlanTarget.plan_fingerprint == "",
                )
                .values(plan_fingerprint=fingerprint)
            )
            return True

    async def get_claimed_target(
        self, item_id: int, batch_id: int, target_id: int
    ) -> PushQueueTarget | None:
        """Read current ownership and progress without holding a transaction during send."""
        async with _use_session(None) as db:
            target = await db.scalar(
                select(PushQueueTarget)
                .join(PushQueueItem, PushQueueItem.id == PushQueueTarget.item_id)
                .where(
                    PushQueueTarget.id == target_id,
                    PushQueueItem.id == item_id,
                    PushQueueTarget.owner_batch_id == batch_id,
                    PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                    PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
                )
            )
            if target is not None:
                db.expunge(target)
            return target

    async def plan_epochs(self, batch_id: int) -> dict[int, int]:
        """Only these recipient rows belong to this plan, regardless of later merges."""
        async with _use_session(None) as db:
            return dict(
                (
                    await db.execute(
                        select(PushPlanTarget.target_pk, PushPlanTarget.epoch).where(
                            PushPlanTarget.batch_id == batch_id
                        )
                    )
                ).all()
            )

    async def reserve_part(
        self, batch_id: int, target_pk: int, part: int, epoch: int
    ) -> bool:
        async with _use_session(None) as db:
            return await reserve_part(db, batch_id, target_pk, part, epoch)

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
    ) -> None:
        """Persist confirmed segment/batch checkpoint for a single target."""
        now = utcnow()
        async with _use_session(session) as db:
            T = PushQueueTarget
            filters = [
                T.item_id == item_id,
                T.target_type == target_type,
                T.target_id == target_id,
                or_(
                    T.status.in_(SENDABLE_TARGET_STATUSES),
                    (T.status == TARGET_STATUS_UNSUBSCRIBED)
                    & T.in_flight_part.is_not(None),
                ),
                T.part_progress <= part_progress,
            ]
            if batch_id is not None:
                filters.append(T.owner_batch_id == batch_id)
            values = dict(
                in_flight_part=None, part_progress=part_progress, updated_at=now
            )
            for key, value in (
                ("total_parts", total_parts),
                ("plan_fingerprint", plan_fingerprint),
                ("had_at_all_prefix", had_at_all_prefix),
            ):
                if value is not None:
                    values[key] = value
            if (
                total_parts is not None
                and total_parts > 0
                and part_progress == total_parts
            ):
                values.update(status=TARGET_STATUS_SENT, sent_at=now, last_error=None)
            await db.execute(
                update(T)
                .where(*filters)
                .values(**values)
                .execution_options(synchronize_session=False)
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
    ) -> None:
        """Update final or intermediate outcome for one target."""
        now = utcnow()
        async with _use_session(session) as db:
            T = PushQueueTarget
            filters = [
                T.item_id == item_id,
                T.target_type == target_type,
                T.target_id == target_id,
                T.status.in_(
                    SENDABLE_TARGET_STATUSES | {TARGET_STATUS_UNSUBSCRIBED}
                    if batch_id is not None and status == TARGET_STATUS_SENT
                    else SENDABLE_TARGET_STATUSES
                ),
            ]
            if batch_id is not None:
                filters.append(T.owner_batch_id == batch_id)
            values = dict(
                status=status, last_error=error, updated_at=now, in_flight_part=None
            )
            if part_progress is not None:
                filters.append(T.part_progress <= part_progress)
                values["part_progress"] = part_progress
            for key, value in (
                ("total_parts", total_parts),
                ("plan_fingerprint", plan_fingerprint),
                ("had_at_all_prefix", had_at_all_prefix),
            ):
                if value is not None:
                    values[key] = value
            if status == TARGET_STATUS_SENT:
                values.update(sent_at=ensure_utc(sent_at) or now, last_error=None)
            await db.execute(
                update(T)
                .where(*filters)
                .values(**values)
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
        async with _use_session(session) as db:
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

    async def update_item_payload_segments(
        self,
        item_id: int,
        segments: list[dict[str, Any]],
        *,
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
    ) -> bool:
        """Freeze lazily-rendered segments into item.payload_json so multi-part retries stay aligned."""
        if not segments:
            return False
        now = utcnow()
        async with _use_session(session) as db:
            stmt = select(PushQueueItem).where(PushQueueItem.id == item_id)
            if batch_id is not None:
                stmt = stmt.where(
                    owns_item(batch_id),
                    PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                )
            item = await db.scalar(stmt)
            if item is None:
                return False
            payload: dict[str, Any] = {}
            if item.payload_json:
                try:
                    loaded = json.loads(item.payload_json)
                    if isinstance(loaded, dict):
                        payload = loaded
                except json.JSONDecodeError:
                    payload = {}
            if isinstance(payload.get("segments"), list) and payload["segments"]:
                return False
            payload["segments"] = segments
            write = update(PushQueueItem).where(
                PushQueueItem.id == item_id,
                PushQueueItem.version == item.version,
                PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
            )
            if batch_id is not None:
                write = write.where(owns_item(batch_id))
            res = await db.execute(
                write.values(
                    payload_json=json.dumps(payload, ensure_ascii=False),
                    updated_at=now,
                    version=PushQueueItem.version + 1,
                )
            )
            return res.rowcount == 1

    @staticmethod
    def _settle_interrupted(target: PushQueueTarget) -> None:
        if target.in_flight_part is None:
            return
        target.in_flight_part = None
        if target.status in SENDABLE_TARGET_STATUSES:
            target.status = TARGET_STATUS_UNCERTAIN
            target.last_error = "送达待核实，请确认后再放行"
        elif target.status == TARGET_STATUS_UNSUBSCRIBED:
            target.last_error = "原订阅已取消，在途请求送达情况未知，不能重发"

    async def finalize_item_after_attempt(
        self,
        item_id: int,
        *,
        aborted: bool = False,
        reason: Optional[str] = None,
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
    ) -> Optional[tuple[str, str]]:
        """Reconcile item status from its targets after a manual send attempt.

        Returns ``(new_item_status, outcome)``, or ``None`` when ``batch_id`` is
        specified and the item is no longer owned by that batch.
        Unfinished items return to ``pending`` so the admin retains full control.
        """
        now = utcnow()
        for _ in range(5):
            async with _use_session(session) as db:
                item = await db.scalar(
                    select(PushQueueItem)
                    .options(selectinload(PushQueueItem.targets))
                    .where(PushQueueItem.id == item_id)
                    .execution_options(populate_existing=True)
                )
                if item is None:
                    return (
                        None
                        if batch_id is not None
                        else (QUEUE_STATUS_COMPLETED, OUTCOME_FAILED)
                    )
                if item.status in TERMINAL_QUEUE_STATUSES:
                    return (
                        None
                        if batch_id is not None
                        else (item.status, item.last_outcome or OUTCOME_EXPIRED)
                    )
                members = [t for t in item.targets if t.owner_batch_id == batch_id]
                if batch_id is not None and not members:
                    return None
                handled = [t.status for t in members]
                sent = TARGET_STATUS_SENT in handled
                rejected = TARGET_STATUS_REJECTED in handled
                remaining = any(s in SENDABLE_TARGET_STATUSES for s in handled)
                if remaining:
                    outcome = (
                        OUTCOME_PARTIAL
                        if sent
                        else (OUTCOME_ABORTED if aborted else OUTCOME_FAILED)
                    )
                elif sent:
                    outcome = OUTCOME_PARTIAL if rejected else OUTCOME_SUCCESS
                else:
                    outcome = OUTCOME_FAILED if rejected else OUTCOME_EXPIRED

                # Only release this batch's recipients. Another plan or an unapproved target
                # may now share the event. Serialize this projection with enqueue/ignore.
                changed = await db.execute(
                    update(PushQueueItem)
                    .where(
                        PushQueueItem.id == item_id,
                        PushQueueItem.version == item.version,
                        PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                    )
                    .values(version=PushQueueItem.version + 1, updated_at=now)
                )
                if not changed.rowcount:
                    continue
                for target in members:
                    target.owner_batch_id = None
                    self._settle_interrupted(target)
                owners = {
                    t.owner_batch_id
                    for t in item.targets
                    if t.owner_batch_id is not None
                }
                item.current_batch_id = next(iter(owners)) if len(owners) == 1 else None
                item.status = active_status(item.targets) or (
                    QUEUE_STATUS_COMPLETED
                    if any(
                        t.status in (TARGET_STATUS_SENT, TARGET_STATUS_REJECTED)
                        for t in item.targets
                    )
                    else QUEUE_STATUS_EXPIRED
                )
                item.resolved_at = (
                    now if item.status in TERMINAL_QUEUE_STATUSES else None
                )
                item.last_outcome = outcome
                item.status_reason = reason
                return item.status, outcome
        raise RuntimeError(f"消息 {item_id} 并发更新，未能结束投递")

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

        async with _use_session(session) as db:
            rows = (
                await db.scalars(
                    select(PushQueueItem)
                    .options(selectinload(PushQueueItem.targets))
                    .where(PushQueueItem.id.in_(unique_ids))
                )
            ).all()
            by_id = {row.id: row for row in rows}

            for item_id in unique_ids:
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
                if row.status != QUEUE_STATUS_PENDING:
                    results.append(
                        ItemActionResult(
                            item_id=item_id,
                            status="conflict",
                            message=_status_conflict_message(row.status),
                            current_status=row.status,
                        )
                    )
                    continue

                other_owner = next(
                    (
                        t.owner_batch_id
                        for t in row.targets
                        if t.owner_batch_id is not None
                    ),
                    None,
                )
                row_snapshot = (
                    row.platform,
                    row.source_plugin,
                    row.event_type,
                    row.source_key,
                    row.source_name,
                    row.event_id,
                    ensure_utc(row.event_time),
                    row.summary,
                    row.source_url,
                    row.id,
                    tuple(
                        TargetRecordSnapshot(
                            channel=t.channel,
                            target_type=t.target_type,
                            target_id=t.target_id,
                            status=t.status,
                            part_progress=t.part_progress,
                            total_parts=t.total_parts,
                            error=t.last_error,
                        )
                        for t in row.targets
                        if pending_for_admin(t)
                    ),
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
                        status=QUEUE_STATUS_IGNORED
                        if other_owner is None
                        else QUEUE_STATUS_SENDING,
                        current_batch_id=other_owner,
                        status_reason=reason or "管理员已忽略",
                        last_outcome=OUTCOME_IGNORED,
                        resolved_at=now if other_owner is None else None,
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
                        message="已忽略",
                        current_status=QUEUE_STATUS_IGNORED,
                    )
                )
                await self.record_delivery(
                    DeliveryRecordInput(
                        trigger_mode=TRIGGER_MODE_MANUAL,
                        action=ACTION_IGNORE,
                        outcome=OUTCOME_IGNORED,
                        platform=row_snapshot[0],
                        source_plugin=row_snapshot[1],
                        event_type=row_snapshot[2],
                        source_key=row_snapshot[3],
                        source_name=row_snapshot[4],
                        event_id=row_snapshot[5],
                        event_time=row_snapshot[6],
                        summary=row_snapshot[7],
                        source_url=row_snapshot[8],
                        actor=actor or "admin",
                        queue_item_id=row_snapshot[9],
                        targets=row_snapshot[10],
                        reason=reason or "管理员已忽略",
                    ),
                    session=db,
                )

        return ignored_ids, results

    async def expire_item(
        self,
        item_id: int,
        *,
        reason: str,
        actor: str = "system",
        batch_id: Optional[int] = None,
        session: Optional[AsyncSession] = None,
    ) -> bool:
        """Mark an active queue item as expired (e.g., superseded pin or ended live)."""
        now = utcnow()
        _retry = object()

        async def _attempt_expire(db: AsyncSession) -> Any:
            row = await db.scalar(
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .where(PushQueueItem.id == item_id)
                .execution_options(populate_existing=True)
            )
            if row is None or row.status in TERMINAL_QUEUE_STATUSES:
                return False
            if batch_id is not None and not any(
                t.owner_batch_id == batch_id for t in row.targets
            ):
                return False

            row_version = int(row.version)
            row_snapshot = (
                row.platform,
                row.source_plugin,
                row.event_type,
                row.source_key,
                row.source_name,
                row.event_id,
                ensure_utc(row.event_time),
                row.summary,
                row.source_url,
                row.id,
                tuple(
                    TargetRecordSnapshot(
                        channel=t.channel,
                        target_type=t.target_type,
                        target_id=t.target_id,
                        status=t.status,
                        part_progress=t.part_progress,
                        total_parts=t.total_parts,
                        error=t.last_error,
                    )
                    for t in row.targets
                ),
            )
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
            await db.execute(
                update(PushQueueTarget)
                .where(
                    PushQueueTarget.item_id == item_id,
                    PushQueueTarget.in_flight_part.is_(None),
                )
                .values(owner_batch_id=None)
            )
            db.expire(row)

            await self.record_delivery(
                DeliveryRecordInput(
                    trigger_mode=TRIGGER_MODE_MANUAL if batch_id else "auto",
                    action=ACTION_EXPIRE,
                    outcome=OUTCOME_EXPIRED,
                    platform=row_snapshot[0],
                    source_plugin=row_snapshot[1],
                    event_type=row_snapshot[2],
                    source_key=row_snapshot[3],
                    source_name=row_snapshot[4],
                    event_id=row_snapshot[5],
                    event_time=row_snapshot[6],
                    summary=row_snapshot[7],
                    source_url=row_snapshot[8],
                    actor=actor,
                    queue_item_id=row_snapshot[9],
                    batch_id=batch_id,
                    targets=row_snapshot[10],
                    reason=reason,
                ),
                session=db,
            )
            return True

        if session is None:
            for _ in range(5):
                async with _use_session(None) as db:
                    result = await _attempt_expire(db)
                    if result is not _retry:
                        return bool(result)
            return False

        async with _use_session(session) as db:
            for _ in range(5):
                result = await _attempt_expire(db)
                if result is not _retry:
                    return bool(result)
            return False

    async def revoke_removed(
        self,
        session: AsyncSession,
        plugin: str,
        source: str,
        keep: set[tuple[str, str]] | None = None,
    ) -> None:
        """Retire a removed subscription in the same transaction as the mapping edit."""
        items = (
            await session.scalars(
                select(PushQueueItem)
                .options(selectinload(PushQueueItem.targets))
                .where(
                    PushQueueItem.source_plugin == plugin,
                    PushQueueItem.source_key == source,
                    PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                )
                .order_by(PushQueueItem.id)
            )
        ).all()
        for item in items:
            removed = [
                t.id
                for t in item.targets
                if t.status in SENDABLE_TARGET_STATUSES
                and (keep is None or (t.target_type, t.target_id) not in keep)
            ]
            if not removed:
                continue
            change = await session.execute(
                update(PushQueueItem)
                .where(
                    PushQueueItem.id == item.id,
                    PushQueueItem.version == item.version,
                    PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                )
                .values(version=PushQueueItem.version + 1)
            )
            if not change.rowcount:
                raise ValueError("推送记录已变化，请刷新后重新保存订阅")
            await session.execute(
                update(PushQueueTarget)
                .where(
                    PushQueueTarget.id.in_(removed),
                    PushQueueTarget.status.in_(SENDABLE_TARGET_STATUSES),
                )
                .values(status=TARGET_STATUS_UNSUBSCRIBED, last_error="原订阅已取消")
            )
            await session.refresh(item, ["targets"])
            status = active_status(item.targets)
            if status is None:
                await self.expire_item(item.id, reason="原订阅已取消", session=session)
            else:
                item.status = status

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
        """Expire all active items matching source + event types except optional event_id."""
        async with _use_session(session) as db:
            stmt = select(PushQueueItem.id).where(
                PushQueueItem.source_plugin == source_plugin,
                PushQueueItem.source_key == str(source_key),
                PushQueueItem.event_type.in_(event_types),
                PushQueueItem.status.in_(list(ACTIVE_QUEUE_STATUSES)),
            )
            if exclude_event_id is not None:
                stmt = stmt.where(PushQueueItem.event_id != str(exclude_event_id))
            row_ids = list((await db.scalars(stmt)).all())
            expired_count = 0
            for row_id in row_ids:
                if await self.expire_item(int(row_id), reason=reason, session=db):
                    expired_count += 1
            return expired_count

    async def record_delivery(
        self,
        entry: DeliveryRecordInput,
        *,
        session: Optional[AsyncSession] = None,
    ) -> int:
        """Append one audit record to ``shared_db_pushdeliveryrecord``."""
        now = utcnow()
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
        row = PushDeliveryRecord(
            queue_item_id=entry.queue_item_id,
            batch_id=entry.batch_id,
            trigger_mode=entry.trigger_mode,
            action=entry.action,
            outcome=entry.outcome,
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
        async with _use_session(session) as db:
            db.add(row)
            await db.flush()
            return row.id

    async def recover_interrupted_items(
        self, *, session: Optional[AsyncSession] = None
    ) -> tuple[int, int]:
        """Revert in-flight ``queued`` / ``sending`` items back to ``pending`` on startup.

        Returns ``(reverted_items_count, aborted_batches_count)``.
        Confirmed target results and part progress are preserved untouched.
        """
        now = utcnow()
        async with _use_session(session) as db:
            batch_res = await db.execute(
                update(PushBatch)
                .where(PushBatch.status == BATCH_STATUS_RUNNING)
                .values(
                    status=BATCH_STATUS_ABORTED,
                    abort_requested=True,
                    error="进程重启，未完成项目已回到待发送队列",
                    finished_at=now,
                    updated_at=now,
                )
            )
            in_flight_rows = (
                await db.scalars(
                    select(PushQueueItem)
                    .options(selectinload(PushQueueItem.targets))
                    .where(
                        or_(
                            PushQueueItem.status.in_(
                                [QUEUE_STATUS_QUEUED, QUEUE_STATUS_SENDING]
                            ),
                            (PushQueueItem.status == QUEUE_STATUS_PENDING)
                            & PushQueueItem.targets.any(
                                PushQueueTarget.owner_batch_id.is_not(None)
                            ),
                        )
                    )
                )
            ).all()
            reverted = 0
            completed = 0
            for row in in_flight_rows:
                for target in row.targets:
                    target.owner_batch_id = None
                    self._settle_interrupted(target)
                has_sendable = any(
                    t.status in SENDABLE_TARGET_STATUSES for t in row.targets
                )
                if not has_sendable:
                    await self.finalize_item_after_attempt(
                        row.id,
                        aborted=False,
                        reason="进程重启恢复：全部目标已处理完成",
                        session=db,
                    )
                    completed += 1
                    continue
                row.status = QUEUE_STATUS_PENDING
                row.current_batch_id = None
                row.last_outcome = OUTCOME_ABORTED
                row.status_reason = "进程重启，已回到待发送等待人工决定"
                row.version += 1
                row.updated_at = now
                reverted += 1
            aborted_batches = int(batch_res.rowcount or 0)
            if reverted or completed or aborted_batches:
                logger.info(
                    "启动恢复推送队列：{} 个未完成批次已中止，{} 条消息已回到待发送，{} 条已全量完成消息已收敛",
                    aborted_batches,
                    reverted,
                    completed,
                )
            return reverted, aborted_batches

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
        current = ensure_utc(now) or utcnow()
        cutoff = current - timedelta(days=max(1, int(retention_days)))

        async with _use_session(session) as db:
            expired_ids = list(
                (
                    await db.scalars(
                        select(PushQueueItem.id).where(
                            PushQueueItem.status.in_(list(TERMINAL_QUEUE_STATUSES)),
                            PushQueueItem.resolved_at.is_not(None),
                            PushQueueItem.resolved_at < cutoff,
                        )
                    )
                ).all()
            )
            deleted = 0
            # Explicit child cleanup keeps SQLite (foreign_keys OFF by default),
            # PostgreSQL, and MySQL consistent with zero orphaned targets or
            # dangling queue_item_id references.
            chunk_size = 500
            for idx in range(0, len(expired_ids), chunk_size):
                chunk = expired_ids[idx : idx + chunk_size]
                # Re-verify terminal status & cutoff at delete time so a concurrently
                # reopened item is never deleted along with its newly added targets.
                del_res = await db.execute(
                    delete(PushQueueItem)
                    .where(
                        PushQueueItem.id.in_(chunk),
                        PushQueueItem.status.in_(list(TERMINAL_QUEUE_STATUSES)),
                        PushQueueItem.resolved_at.is_not(None),
                        PushQueueItem.resolved_at < cutoff,
                    )
                    .execution_options(synchronize_session=False)
                )
                deleted += int(del_res.rowcount or 0)
                parent_exists = exists(
                    select(1).where(PushQueueItem.id == PushQueueTarget.item_id)
                )
                await db.execute(
                    delete(PushPlanTarget)
                    .where(
                        PushPlanTarget.target_pk.in_(
                            select(PushQueueTarget.id).where(
                                PushQueueTarget.item_id.in_(chunk), ~parent_exists
                            )
                        )
                    )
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

            remaining_payloads = (
                await db.scalars(select(PushQueueItem.payload_json))
            ).all()

        referenced = collect_referenced_media_names(remaining_payloads)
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
        QUEUE_STATUS_IGNORED: "该消息已被其他管理员忽略",
        QUEUE_STATUS_EXPIRED: "该消息已失效",
    }
    return messages.get(status, f"当前状态（{status}）不允许此操作")


_store_instance: Optional[PushQueueStore] = None


def get_push_queue_store() -> PushQueueStore:
    global _store_instance
    if _store_instance is None:
        _store_instance = PushQueueStore()
    return _store_instance
