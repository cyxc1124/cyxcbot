"""Automatic and manual dispatch over committed recipient plans."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import func, or_, select, update

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushDeliveryRecord,
    PushQueueItem,
)
from shared.push.channel_state import (
    ChannelAvailabilityService,
    get_channel_availability_service,
)
from shared.push.plan_store import owns_item
from shared.push.queue_store import PushQueueStore, get_push_queue_store
from shared.push.rate_limiter import (
    TargetRateLimiter,
    get_target_rate_limiter,
)
from shared.push.settings import (
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    validate_push_target_interval,
)
from shared.push.types import (
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_RUNNING,
    KNOWN_CHANNELS,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
    ItemActionResult,
    PushEnqueueRequest,
    ensure_utc,
)

from .contracts import PreparedPushMessage as PreparedPushMessage
from .contracts import PushPluginHandler as PushPluginHandler
from .contracts import ReleaseValidationResult as ReleaseValidationResult
from .contracts import TargetSendResult as TargetSendResult
from .contracts import resolve_effective_start as resolve_effective_start
from .execution import BatchExecution


@dataclass(frozen=True)
class ReleaseBatchResult:
    """Immediate response returned when an admin requests releasing selected items."""

    batch_id: Optional[int]
    batch_status: Optional[str]
    accepted_ids: list[int]
    results: list[ItemActionResult]
    interval_seconds: int
    at_all: bool


@dataclass(frozen=True)
class StagedEvent:
    item_id: int
    batch_id: int | None
    interval_seconds: int
    at_all: bool
    auto_rate_limit_enabled: bool
    action: str


@dataclass
class _ActiveBatchState:
    batch_id: int
    abort_event: asyncio.Event
    channel_abort_events: dict[str, asyncio.Event]
    task: Optional[asyncio.Task] = None
    automatic: bool = False
    auto_rate_limit_enabled: bool = False


class PushDispatcher:
    """Share one fixed-plan execution path for automatic and approved delivery."""

    def __init__(
        self,
        *,
        store: Optional[PushQueueStore] = None,
        rate_limiter: Optional[TargetRateLimiter] = None,
        channel_service: Optional[ChannelAvailabilityService] = None,
    ) -> None:
        self._store = store
        self._rate_limiter = rate_limiter
        self._channel_service = channel_service
        self._handlers: dict[str, PushPluginHandler] = {}
        self._active_batches: dict[int, _ActiveBatchState] = {}
        self._lock = asyncio.Lock()
        self._checks: dict[tuple[int, int, int], asyncio.Task] = {}
        self._network = asyncio.Semaphore(16)

    @staticmethod
    def session():
        return get_session()

    @property
    def store(self) -> PushQueueStore:
        return self._store or get_push_queue_store()

    @property
    def rate_limiter(self) -> TargetRateLimiter:
        return self._rate_limiter or get_target_rate_limiter()

    @property
    def channel_service(self) -> ChannelAvailabilityService:
        return self._channel_service or get_channel_availability_service()

    def register_handler(self, source_plugin: str, handler: PushPluginHandler) -> None:
        self._handlers[source_plugin] = handler

    def unregister_handler(self, source_plugin: str) -> None:
        self._handlers.pop(source_plugin, None)

    def get_handler(self, source_plugin: str) -> Optional[PushPluginHandler]:
        return self._handlers.get(source_plugin)

    async def on_channel_disconnected(self, channel: str) -> None:
        """Stop waiting/sending on *channel* immediately for all active batches."""
        for active in list(self._active_batches.values()):
            ev = active.channel_abort_events.get(channel)
            if ev is not None:
                ev.set()

    def _resolve_interval(self, interval_seconds: Optional[int]) -> int:
        if interval_seconds is not None:
            return validate_push_target_interval(interval_seconds)
        try:
            from shared.config.service import get_config_service

            snap = get_config_service().get_snapshot()
            return validate_push_target_interval(int(snap.push_target_interval_seconds))
        except Exception:
            return DEFAULT_PUSH_TARGET_INTERVAL_SECONDS

    def _epochs(self) -> dict[str, int]:
        return {
            name: state.epoch
            for name, state in self.channel_service.snapshot_all().items()
            if state.available
        }

    async def stage_event(
        self,
        request: PushEnqueueRequest,
        *,
        session: Any,
        auto_targets: set[tuple[str, str]],
        interval_seconds: int | None = None,
        auto_rate_limit_enabled: bool = False,
        reopen_terminal: bool = False,
        epochs: dict[str, int] | None = None,
    ) -> StagedEvent:
        """Within the cursor transaction: durably capture all targets, approve only new auto work.

        Call start_auto only after commit. Replayed ingestion cannot re-approve a held target.
        """
        interval = self._resolve_interval(interval_seconds)
        epochs = self._epochs() if epochs is None else epochs
        out = await self.store.enqueue(
            request, session=session, reopen_terminal=reopen_terminal
        )
        batch_id = None
        if out.action == "created" and auto_targets:
            batch = PushBatch(
                trigger_mode=TRIGGER_MODE_AUTO,
                created_by="system",
                total_items=1,
                interval_seconds=interval,
                at_all=request.at_all_configured,
                started_at=utcnow(),
            )
            session.add(batch)
            await session.flush()
            ids, _ = await self.store.claim_for_release(
                [out.item_id],
                batch_id=batch.id,
                session=session,
                epochs=epochs,
                recipients=auto_targets,
            )
            if ids:
                batch_id = batch.id
            else:
                await session.delete(batch)
        return StagedEvent(
            out.item_id,
            batch_id,
            interval,
            request.at_all_configured,
            auto_rate_limit_enabled,
            out.action,
        )

    def start_auto(self, event: StagedEvent) -> asyncio.Task | None:
        if event.batch_id is None:
            return None
        return self._launch(
            event.batch_id,
            [event.item_id],
            "system",
            event.at_all,
            event.interval_seconds,
            automatic=True,
            auto_rate_limit_enabled=event.auto_rate_limit_enabled,
        )

    def _launch(
        self,
        batch_id: int,
        item_ids: list[int],
        actor: str,
        at_all: bool,
        interval: int,
        *,
        automatic: bool = False,
        auto_rate_limit_enabled: bool = False,
    ) -> asyncio.Task:
        existing = self._active_batches.get(batch_id)
        if existing and existing.task:
            return existing.task
        active = _ActiveBatchState(
            batch_id,
            asyncio.Event(),
            {ch: asyncio.Event() for ch in KNOWN_CHANNELS},
            automatic=automatic,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
        )
        self._active_batches[batch_id] = active
        active.task = asyncio.create_task(
            self._run_batch(
                active, item_ids, actor=actor, at_all=at_all, interval_seconds=interval
            ),
            name=f"push-batch-{batch_id}",
        )
        return active.task

    async def release_items(
        self,
        item_ids: list[int],
        *,
        actor: str = "admin",
        at_all: bool = False,
        interval_seconds: Optional[int] = None,
        wait_for_completion: bool = False,
        expected_versions: dict[int, int] | None = None,
        command_id: str | None = None,
        allow_uncertain: bool = False,
    ) -> ReleaseBatchResult:
        """Claim selected pending items and start a rate-limited release batch."""
        interval = self._resolve_interval(interval_seconds)
        unique_ids = list(dict.fromkeys(int(i) for i in item_ids))
        if not unique_ids:
            return ReleaseBatchResult(
                batch_id=None,
                batch_status=None,
                accepted_ids=[],
                results=[],
                interval_seconds=interval,
                at_all=bool(at_all),
            )

        now = utcnow()
        epochs = self._epochs()
        command_key = (
            hashlib.sha256(json.dumps([actor, command_id]).encode()).hexdigest()
            if command_id
            else None
        )
        signature = hashlib.sha256(
            json.dumps(
                [
                    sorted(unique_ids),
                    expected_versions,
                    at_all,
                    interval_seconds,
                    allow_uncertain,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        async with self._lock:
            async with get_session() as session:
                async with session.begin():
                    if command_key:
                        prior = await session.scalar(
                            select(PushBatch).where(
                                PushBatch.command_key == command_key
                            )
                        )
                        if prior is not None:
                            if prior.request_signature != signature:
                                raise ValueError("同一操作标识不能用于不同的放行请求")
                            data = json.loads(prior.result_json)
                            return ReleaseBatchResult(
                                prior.id if data["accepted_ids"] else None,
                                prior.status if data["accepted_ids"] else None,
                                data["accepted_ids"],
                                [ItemActionResult(**r) for r in data["results"]],
                                prior.interval_seconds,
                                prior.at_all,
                            )
                    batch = PushBatch(
                        command_key=command_key,
                        request_signature=signature if command_key else None,
                        status=BATCH_STATUS_RUNNING,
                        created_by=actor or "admin",
                        total_items=0,
                        interval_seconds=interval,
                        at_all=bool(at_all),
                        abort_requested=False,
                        created_at=now,
                        started_at=now,
                        updated_at=now,
                    )
                    session.add(batch)
                    await session.flush()
                    batch_id = batch.id

                    accepted_ids, results = await self.store.claim_for_release(
                        unique_ids,
                        batch_id=batch_id,
                        session=session,
                        expected_versions=expected_versions,
                        epochs=epochs,
                        allow_uncertain=allow_uncertain,
                    )
                    batch.total_items = len(accepted_ids)
                    if command_key:
                        batch.result_json = json.dumps(
                            dict(
                                accepted_ids=accepted_ids,
                                results=[asdict(r) for r in results],
                            ),
                            ensure_ascii=False,
                        )
                    if not accepted_ids:
                        if command_key:
                            # A rejected command stays rejected even if the channel reconnects.
                            batch.trigger_mode = "command"
                            batch.status = BATCH_STATUS_COMPLETED
                            batch.finished_at = utcnow()
                        else:
                            await session.delete(batch)
                        return ReleaseBatchResult(
                            None, None, [], results, interval, bool(at_all)
                        )
            task = self._launch(
                batch_id, accepted_ids, actor or "admin", bool(at_all), interval
            )

        if wait_for_completion:
            await asyncio.shield(task)
            updated = await self.get_batch(batch_id)
            return ReleaseBatchResult(
                batch_id=batch_id,
                batch_status=updated.status if updated else BATCH_STATUS_COMPLETED,
                accepted_ids=accepted_ids,
                results=results,
                interval_seconds=interval,
                at_all=bool(at_all),
            )

        return ReleaseBatchResult(
            batch_id=batch_id,
            batch_status=BATCH_STATUS_RUNNING,
            accepted_ids=accepted_ids,
            results=results,
            interval_seconds=interval,
            at_all=bool(at_all),
        )

    async def abort_batch(
        self, batch_id: int, *, actor: str = "admin"
    ) -> Optional[PushBatch]:
        """Request immediate abort of a running batch; unfinished items return to pending."""
        now = utcnow()
        task_to_wait: Optional[asyncio.Task] = None
        needs_orphan_finalize = False
        async with self._lock:
            async with get_session() as session:
                async with session.begin():
                    batch = await session.get(PushBatch, batch_id)
                    if batch is None:
                        return None
                    if batch.status != BATCH_STATUS_RUNNING:
                        session.expunge(batch)
                        return batch
                    batch.abort_requested = True
                    batch.error = f"已由 {actor or 'admin'} 中止"
                    batch.updated_at = now

            active = self._active_batches.get(batch_id)
            if active is not None:
                active.abort_event.set()
                task_to_wait = active.task
            else:
                needs_orphan_finalize = True

        if task_to_wait is not None:
            await asyncio.gather(task_to_wait, return_exceptions=True)
        elif needs_orphan_finalize:
            # Batch had no live task in memory (e.g. stale state) -> finalize directly.
            await self._finalize_orphaned_aborted_batch(batch_id, actor=actor)

        return await self.get_batch(batch_id)

    async def wait_for_batch(self, batch_id: int) -> None:
        active = self._active_batches.get(batch_id)
        if active is not None and active.task is not None:
            await asyncio.gather(active.task, return_exceptions=True)

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        """Gracefully abort and drain running release batches during process shutdown."""
        async with self._lock:
            active_entries = list(self._active_batches.items())
        if not active_entries:
            return
        batch_ids = [bid for bid, _ in active_entries]
        now = utcnow()
        try:
            async with get_session() as session:
                async with session.begin():
                    await session.execute(
                        update(PushBatch)
                        .where(
                            PushBatch.id.in_(batch_ids),
                            PushBatch.status == BATCH_STATUS_RUNNING,
                        )
                        .values(
                            abort_requested=True,
                            error="系统正在关闭，批次已中止",
                            updated_at=now,
                        )
                    )
        except Exception:
            logger.opt(exception=True).warning("停机前标记中止放行批次失败")

        tasks: list[asyncio.Task] = []
        for _, active in active_entries:
            active.abort_event.set()
            if active.task is not None and not active.task.done():
                tasks.append(active.task)

        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=max(0.1, float(timeout)))
        for task in done:
            if not task.cancelled():
                task.exception()
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _finalize_orphaned_aborted_batch(
        self, batch_id: int, *, actor: str
    ) -> None:
        now = utcnow()
        async with get_session() as session:
            async with session.begin():
                batch = await session.get(PushBatch, batch_id)
                if batch is None or batch.status != BATCH_STATUS_RUNNING:
                    return
                items = list(
                    (
                        await session.scalars(
                            select(PushQueueItem).where(owns_item(batch_id))
                        )
                    ).all()
                )
                aborted_count = 0
                for item in items:
                    res = await self.store.finalize_item_after_attempt(
                        item.id,
                        aborted=True,
                        reason=f"批次已由 {actor} 中止，未完成项已回到待发送",
                        batch_id=batch_id,
                        session=session,
                    )
                    if res is not None:
                        aborted_count += 1
                await session.execute(
                    update(PushBatch)
                    .where(
                        PushBatch.id == batch_id,
                        PushBatch.status == BATCH_STATUS_RUNNING,
                    )
                    .values(
                        status=BATCH_STATUS_ABORTED,
                        aborted_items=PushBatch.aborted_items + aborted_count,
                        finished_at=now,
                        updated_at=now,
                    )
                )

    async def _run_batch(
        self,
        active: _ActiveBatchState,
        accepted_ids: list[int],
        *,
        actor: str,
        at_all: bool,
        interval_seconds: int,
    ) -> None:
        try:
            await BatchExecution(
                self, active, accepted_ids, actor, at_all, interval_seconds
            ).run()
        except Exception:
            logger.opt(exception=True).error("推送批次 {} 结算失败", active.batch_id)
            await self._finalize_orphaned_aborted_batch(active.batch_id, actor="system")
        finally:
            self._active_batches.pop(active.batch_id, None)

    async def get_batch(self, batch_id: int) -> Optional[PushBatch]:
        async with get_session() as session:
            batch = await session.get(PushBatch, batch_id)
            if batch is not None:
                session.expunge(batch)
            return batch

    async def list_batches(
        self,
        *,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> list[PushBatch]:
        async with get_session() as session:
            stmt = (
                select(PushBatch)
                .where(PushBatch.trigger_mode == TRIGGER_MODE_MANUAL)
                .order_by(PushBatch.created_at.desc(), PushBatch.id.desc())
                .limit(max(1, min(100, limit)))
            )
            if status:
                stmt = stmt.where(PushBatch.status == status)
            rows = list((await session.scalars(stmt)).all())
            session.expunge_all()
            return rows

    async def list_records(
        self,
        *,
        trigger_mode: Optional[str] = None,
        outcome: Optional[str] = None,
        platform: Optional[str] = None,
        event_types: Optional[list[str]] = None,
        source_key: Optional[str] = None,
        queue_item_id: Optional[int] = None,
        event_id: Optional[str] = None,
        search: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[tuple[PushDeliveryRecord, Optional[str]]], int]:
        """Return paginated PushDeliveryRecord rows paired with current queue_item status."""
        conditions = []
        if trigger_mode:
            conditions.append(PushDeliveryRecord.trigger_mode == trigger_mode)
        if outcome:
            conditions.append(PushDeliveryRecord.outcome == outcome)
        if platform:
            conditions.append(PushDeliveryRecord.platform == platform)
        if event_types:
            conditions.append(PushDeliveryRecord.event_type.in_(event_types))
        if source_key:
            conditions.append(PushDeliveryRecord.source_key == source_key.strip())
        if queue_item_id is not None and event_id:
            conditions.append(
                or_(
                    PushDeliveryRecord.queue_item_id == queue_item_id,
                    PushDeliveryRecord.event_id == event_id.strip(),
                )
            )
        elif queue_item_id is not None:
            conditions.append(PushDeliveryRecord.queue_item_id == queue_item_id)
        elif event_id:
            conditions.append(PushDeliveryRecord.event_id == event_id.strip())
        if search:
            pattern = f"%{search.strip()}%"
            conditions.append(
                PushDeliveryRecord.source_name.ilike(pattern)
                | PushDeliveryRecord.source_key.ilike(pattern)
                | PushDeliveryRecord.summary.ilike(pattern)
            )
        if start_time is not None:
            conditions.append(PushDeliveryRecord.created_at >= ensure_utc(start_time))
        if end_time is not None:
            conditions.append(PushDeliveryRecord.created_at <= ensure_utc(end_time))

        async with get_session() as session:
            count_stmt = select(func.count()).select_from(PushDeliveryRecord)
            if conditions:
                count_stmt = count_stmt.where(*conditions)
            total = int((await session.scalar(count_stmt)) or 0)

            stmt = (
                select(PushDeliveryRecord, PushQueueItem.status)
                .outerjoin(
                    PushQueueItem,
                    PushDeliveryRecord.queue_item_id == PushQueueItem.id,
                )
                .order_by(
                    PushDeliveryRecord.created_at.desc(),
                    PushDeliveryRecord.id.desc(),
                )
                .offset((max(1, page) - 1) * page_size)
                .limit(page_size)
            )
            if conditions:
                stmt = stmt.where(*conditions)
            rows = list((await session.execute(stmt)).all())
            result: list[tuple[PushDeliveryRecord, Optional[str]]] = []
            for rec, item_status in rows:
                session.expunge(rec)
                result.append((rec, item_status))
            return result, total


_dispatcher_instance: Optional[PushDispatcher] = None


def get_push_dispatcher() -> PushDispatcher:
    global _dispatcher_instance
    if _dispatcher_instance is None:
        _dispatcher_instance = PushDispatcher()
    return _dispatcher_instance


def set_push_dispatcher(dispatcher: Optional[PushDispatcher]) -> None:
    """Override singleton (for isolated testing)."""
    global _dispatcher_instance
    _dispatcher_instance = dispatcher
