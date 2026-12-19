"""Unified manual release dispatcher with batch progress, abort, and resume safety."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional, Protocol

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import func, or_, select, update

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushDeliveryRecord,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.channel_state import (
    ChannelAvailabilityService,
    get_channel_availability_service,
)
from shared.push.queue_store import PushQueueStore, get_push_queue_store
from shared.push.rate_limiter import (
    DispatchAbortedError,
    TargetRateLimiter,
    get_target_rate_limiter,
)
from shared.push.settings import (
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    validate_push_target_interval,
)
from shared.push.types import (
    ACTION_RELEASE,
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_FAILED,
    BATCH_STATUS_PARTIAL,
    BATCH_STATUS_RUNNING,
    CHANNEL_OFFICIAL_QQ,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_MISSING,
    OUTCOME_ABORTED,
    OUTCOME_SUCCESS,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNSUBSCRIBED,
    TRIGGER_MODE_MANUAL,
    DeliveryRecordInput,
    ItemActionResult,
    TargetRecordSnapshot,
    ensure_utc,
)


@dataclass(frozen=True)
class ReleaseValidationResult:
    """Result of plugin-level validity re-check before releasing a queued item."""

    status: Literal["valid", "expired", "unverifiable"]
    reason: str = ""


@dataclass
class PreparedPushMessage:
    """Plugin-prepared payload ready to send across targets of one queue item."""

    payload: Any
    media_status: Optional[str] = None
    media_note: Optional[str] = None
    total_parts_by_channel: dict[str, int] = field(default_factory=dict)
    at_all_prefix_channels: frozenset[str] = field(
        default_factory=lambda: frozenset({CHANNEL_OFFICIAL_QQ})
    )


@dataclass(frozen=True)
class TargetSendResult:
    """Outcome returned by a plugin handler after attempting delivery to one target."""

    success: bool
    terminal_rejected: bool = False
    part_progress: Optional[int] = None
    total_parts: Optional[int] = None
    plan_fingerprint: Optional[str] = None
    error: Optional[str] = None
    actually_attempted: bool = True


class PushPluginHandler(Protocol):
    """Contract implemented by each monitor plugin to participate in manual release."""

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        """Return currently subscribed ``(group_ids, user_ids)`` for *source_key*."""

    async def validate_before_release(
        self, item: PushQueueItem
    ) -> ReleaseValidationResult:
        """Re-verify whether *item* is still valid to send (e.g., pinned / live state)."""

    async def prepare_message(
        self, item: PushQueueItem, *, at_all: bool
    ) -> PreparedPushMessage:
        """Prepare message content from saved snapshot (or lazy render/screenshot)."""

    async def send_to_target(
        self,
        item: PushQueueItem,
        prepared: PreparedPushMessage,
        target: PushQueueTarget,
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent: Callable[[int], Awaitable[None]],
        can_send: Callable[[], bool],
    ) -> TargetSendResult:
        """Deliver prepared message to *target*, resuming at *effective_start*."""


def resolve_effective_start(
    target: PushQueueTarget, *, at_all: bool
) -> tuple[int, bool]:
    """Compute safe resume part index when manual release changes ``@all`` state.

    When an earlier online attempt had ``at_all=True`` (inserting an ``@all``
    prefix as part 0) and confirmed ``part_progress >= 1``, manual release with
    ``at_all=False`` omits part 0, so remaining parts shift by ``-1``.
    Returns ``(effective_start, dropped_prefix_shift)``.
    """
    raw = max(0, int(target.part_progress or 0))
    if raw == 0:
        return 0, False
    if target.target_type == "group" and target.had_at_all_prefix and not at_all:
        return max(0, raw - 1), True
    return raw, False


@dataclass(frozen=True)
class ReleaseBatchResult:
    """Immediate response returned when an admin requests releasing selected items."""

    batch_id: Optional[int]
    batch_status: Optional[str]
    accepted_ids: list[int]
    results: list[ItemActionResult]
    interval_seconds: int
    at_all: bool


@dataclass
class _ActiveBatchState:
    batch_id: int
    abort_event: asyncio.Event
    channel_abort_events: dict[str, asyncio.Event]
    task: Optional[asyncio.Task] = None


class PushDispatcher:
    """Coordinates manual release batches, per-target rate limiting, and aborts."""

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

    async def release_items(
        self,
        item_ids: list[int],
        *,
        actor: str = "admin",
        at_all: bool = False,
        interval_seconds: Optional[int] = None,
        wait_for_completion: bool = False,
        expected_versions: dict[int, int] | None = None,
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
        async with self._lock:
            async with get_session() as session:
                async with session.begin():
                    batch = PushBatch(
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
                    )
                    if not accepted_ids:
                        await session.delete(batch)
                        return ReleaseBatchResult(
                            batch_id=None,
                            batch_status=None,
                            accepted_ids=[],
                            results=results,
                            interval_seconds=interval,
                            at_all=bool(at_all),
                        )
                    batch.total_items = len(accepted_ids)

            abort_event = asyncio.Event()
            channel_abort_events: dict[str, asyncio.Event] = defaultdict(asyncio.Event)
            active = _ActiveBatchState(
                batch_id=batch_id,
                abort_event=abort_event,
                channel_abort_events=channel_abort_events,
            )
            self._active_batches[batch_id] = active
            task = asyncio.create_task(
                self._run_batch(
                    active,
                    accepted_ids,
                    actor=actor or "admin",
                    at_all=bool(at_all),
                    interval_seconds=interval,
                ),
                name=f"push-batch-{batch_id}",
            )
            active.task = task

        if wait_for_completion:
            await task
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
                            select(PushQueueItem).where(
                                PushQueueItem.current_batch_id == batch_id
                            )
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

    async def _recheck_target(
        self,
        item: PushQueueItem,
        target: PushQueueTarget,
        batch_id: int,
        handler: PushPluginHandler,
    ) -> tuple[PushQueueTarget | None, str]:
        """Preparation is shared, but each recipient can wait a different amount of time."""
        try:
            validation = await handler.validate_before_release(item)
        except Exception:
            logger.opt(exception=True).warning("补发前无法复核消息 {}", item.id)
            validation = ReleaseValidationResult(
                status="unverifiable", reason="状态复核失败"
            )
        if validation.status == "expired":
            reason = validation.reason or "提醒已失效"
            await self.store.expire_item(item.id, reason=reason, batch_id=batch_id)
            return None, reason

        current = await self.store.get_claimed_target(item.id, batch_id, target.id)
        if current is None:
            return None, "批次或目标状态已变化"

        error = validation.reason or "状态无法核实，暂不发送"
        status = TARGET_STATUS_FAILED
        if validation.status == "valid":
            try:
                groups, users = await handler.get_active_targets(item.source_key)
            except Exception:
                logger.opt(exception=True).warning("补发前读取订阅失败 {}", item.id)
                error = "无法核实当前订阅"
            else:
                if target.target_id in (
                    groups if target.target_type == "group" else users
                ):
                    return current, ""
                status, error = TARGET_STATUS_UNSUBSCRIBED, "目标已取消订阅或停用"
        await self.store.mark_target_outcome(
            item.id,
            target.target_type,
            target.target_id,
            status=status,
            error=error,
            batch_id=batch_id,
        )
        return None, error

    async def _run_batch(
        self,
        active: _ActiveBatchState,
        accepted_ids: list[int],
        *,
        actor: str,
        at_all: bool,
        interval_seconds: int,
    ) -> None:
        batch_id = active.batch_id
        completed_items = 0
        failed_items = 0
        aborted_items = 0
        item_finalized: set[int] = set()
        item_lost_ownership: set[int] = set()
        pipeline_tasks: list[asyncio.Task[None]] = []

        try:
            items_by_id: dict[int, PushQueueItem] = {}
            for item_id in accepted_ids:
                item = await self.store.get_item(item_id)
                if item is not None:
                    items_by_id[item_id] = item

            # Group (item_id, target) work per distinct target key preserving event_time order.
            # Different targets run concurrently; each target sends strictly oldest-first!
            per_target_work: dict[
                tuple[str, str, str], list[tuple[int, PushQueueTarget]]
            ] = defaultdict(list)
            items_with_no_sendable: list[int] = []
            # Per-item shared state for lazy validation & preparation.
            item_prep_locks: dict[int, asyncio.Lock] = {
                iid: asyncio.Lock() for iid in items_by_id
            }
            item_prep_cache: dict[
                int,
                tuple[
                    Optional[PushPluginHandler],
                    Optional[ReleaseValidationResult],
                    Optional[PreparedPushMessage],
                    Optional[tuple[set[str], set[str]]],
                    Optional[str],  # prep error
                ],
            ] = {}
            item_aborted: dict[int, bool] = {iid: False for iid in items_by_id}
            item_reasons: dict[int, list[str]] = defaultdict(list)
            item_remaining_targets: dict[int, int] = {}
            finalize_lock = asyncio.Lock()

            for item_id in accepted_ids:
                item = items_by_id.get(item_id)
                if item is None:
                    continue
                sendable = [
                    t for t in item.targets if t.status in SENDABLE_TARGET_STATUSES
                ]
                if not sendable:
                    items_with_no_sendable.append(item_id)
                    continue
                item_remaining_targets[item_id] = len(sendable)
                for target in sendable:
                    tkey = (target.channel, target.target_type, target.target_id)
                    per_target_work[tkey].append((item_id, target))

            async def ensure_item_prepared(
                item_id: int,
            ) -> tuple[
                Optional[PushPluginHandler],
                Optional[ReleaseValidationResult],
                Optional[PreparedPushMessage],
                Optional[tuple[set[str], set[str]]],
                Optional[str],
            ]:
                async with item_prep_locks[item_id]:
                    cached = item_prep_cache.get(item_id)
                    if cached is not None:
                        return cached

                    item = items_by_id[item_id]
                    if not await self.store.mark_sending(item_id, batch_id=batch_id):
                        # Item lost ownership while queued (externally expired/ignored/reverted).
                        item_lost_ownership.add(item_id)
                        result = (None, None, None, None, None)
                        item_prep_cache[item_id] = result
                        return result
                    handler = self.get_handler(item.source_plugin)
                    if handler is None:
                        result = (
                            None,
                            None,
                            None,
                            None,
                            f"未注册插件处理器：{item.source_plugin}",
                        )
                        item_prep_cache[item_id] = result
                        return result

                    try:
                        validation = await handler.validate_before_release(item)
                    except Exception as exc:
                        logger.opt(exception=True).warning(
                            "放行前复核消息 {} 异常", item_id
                        )
                        validation = ReleaseValidationResult(
                            status="unverifiable",
                            reason=f"状态复核失败：{exc}",
                        )

                    if validation.status != "valid":
                        result = (handler, validation, None, None, None)
                        item_prep_cache[item_id] = result
                        return result

                    try:
                        active_targets = await handler.get_active_targets(
                            item.source_key
                        )
                    except Exception as exc:
                        logger.opt(exception=True).warning(
                            "获取订阅范围失败 source={}", item.source_key
                        )
                        result = (
                            handler,
                            ReleaseValidationResult(
                                status="unverifiable",
                                reason=f"读取当前订阅范围失败：{exc}",
                            ),
                            None,
                            None,
                            None,
                        )
                        item_prep_cache[item_id] = result
                        return result

                    # Check if ANY planned sendable target is still subscribed before heavy render!
                    active_groups, active_users = active_targets
                    has_active_sendable = any(
                        (
                            t.target_id in active_groups
                            if t.target_type == "group"
                            else t.target_id in active_users
                        )
                        for t in item.targets
                        if t.status in SENDABLE_TARGET_STATUSES
                    )
                    if not has_active_sendable:
                        result = (handler, validation, None, active_targets, None)
                        item_prep_cache[item_id] = result
                        return result

                    try:
                        prepared = await handler.prepare_message(item, at_all=at_all)
                    except Exception as exc:
                        logger.opt(exception=True).error(
                            "准备待发送消息 {} 失败", item_id
                        )
                        result = (
                            handler,
                            validation,
                            None,
                            active_targets,
                            f"准备消息失败：{exc}",
                        )
                        item_prep_cache[item_id] = result
                        return result

                    if prepared.media_status and (
                        prepared.media_status != item.media_status
                        or prepared.media_note != item.media_note
                    ):
                        await self.store.update_item_media(
                            item_id,
                            media_status=prepared.media_status,
                            media_note=prepared.media_note,
                            batch_id=batch_id,
                        )
                        item.media_status = prepared.media_status
                        item.media_note = prepared.media_note
                    if prepared.media_note and prepared.media_status in (
                        MEDIA_STATUS_DEGRADED,
                        MEDIA_STATUS_MISSING,
                    ):
                        item_reasons[item_id].append(prepared.media_note)

                    result = (handler, validation, prepared, active_targets, None)
                    item_prep_cache[item_id] = result
                    return result

            async def finalize_one_item(item_id: int) -> None:
                nonlocal completed_items, failed_items, aborted_items
                async with finalize_lock:
                    if item_id in item_finalized:
                        return
                    item = items_by_id.get(item_id)
                    if item is None:
                        item_finalized.add(item_id)
                        return

                    if item_id in item_lost_ownership:
                        if active.abort_event.is_set():
                            aborted_items += 1
                        else:
                            failed_items += 1
                        item_finalized.add(item_id)
                        now_progress = utcnow()
                        async with get_session() as session:
                            async with session.begin():
                                batch = await session.get(PushBatch, batch_id)
                                if (
                                    batch is not None
                                    and batch.status == BATCH_STATUS_RUNNING
                                ):
                                    batch.completed_items = completed_items
                                    batch.failed_items = failed_items
                                    batch.aborted_items = aborted_items
                                    batch.updated_at = now_progress
                        return

                    prep = item_prep_cache.get(item_id)
                    validation = prep[1] if prep else None
                    reason_text = (
                        "；".join(dict.fromkeys(r for r in item_reasons[item_id] if r))
                        or None
                    )

                    if validation is not None and validation.status == "expired":
                        await self.store.expire_item(
                            item_id,
                            reason=validation.reason or "提醒已失效",
                            actor=actor,
                            batch_id=batch_id,
                        )
                        failed_items += 1
                    else:
                        if item_id in items_with_no_sendable:
                            fin_res = await self.store.finalize_item_after_attempt(
                                item_id, reason="无待发送目标", batch_id=batch_id
                            )
                        else:
                            was_aborted = (
                                item_aborted[item_id] or active.abort_event.is_set()
                            )
                            fin_res = await self.store.finalize_item_after_attempt(
                                item_id,
                                aborted=was_aborted,
                                reason=reason_text,
                                batch_id=batch_id,
                            )

                        if fin_res is None:
                            item_lost_ownership.add(item_id)
                            failed_items += 1
                            item_finalized.add(item_id)
                            now_progress = utcnow()
                            async with get_session() as session:
                                async with session.begin():
                                    batch = await session.get(PushBatch, batch_id)
                                    if batch is not None:
                                        batch.completed_items = completed_items
                                        batch.failed_items = failed_items
                                        batch.aborted_items = aborted_items
                                        batch.updated_at = now_progress
                            return

                        new_status, outcome = fin_res

                        refreshed = await self.store.get_item(item_id)
                        if refreshed is not None:
                            await self.store.record_delivery(
                                DeliveryRecordInput(
                                    trigger_mode=TRIGGER_MODE_MANUAL,
                                    action=ACTION_RELEASE,
                                    outcome=outcome,
                                    platform=refreshed.platform,
                                    source_plugin=refreshed.source_plugin,
                                    event_type=refreshed.event_type,
                                    source_key=refreshed.source_key,
                                    source_name=refreshed.source_name,
                                    event_id=refreshed.event_id,
                                    event_time=ensure_utc(refreshed.event_time),
                                    summary=refreshed.summary,
                                    source_url=refreshed.source_url,
                                    actor=actor,
                                    queue_item_id=refreshed.id,
                                    batch_id=batch_id,
                                    targets=tuple(
                                        TargetRecordSnapshot(
                                            channel=t.channel,
                                            target_type=t.target_type,
                                            target_id=t.target_id,
                                            status=t.status,
                                            part_progress=t.part_progress,
                                            total_parts=t.total_parts,
                                            error=t.last_error,
                                        )
                                        for t in refreshed.targets
                                    ),
                                    reason=reason_text,
                                )
                            )

                        if (
                            new_status == QUEUE_STATUS_COMPLETED
                            and outcome == OUTCOME_SUCCESS
                        ):
                            completed_items += 1
                        elif outcome == OUTCOME_ABORTED or (
                            new_status == QUEUE_STATUS_PENDING
                            and active.abort_event.is_set()
                        ):
                            aborted_items += 1
                        elif new_status == QUEUE_STATUS_COMPLETED:
                            completed_items += 1
                        elif new_status == QUEUE_STATUS_EXPIRED:
                            failed_items += 1
                        else:
                            failed_items += 1

                    item_finalized.add(item_id)
                    now_progress = utcnow()
                    async with get_session() as session:
                        async with session.begin():
                            batch = await session.get(PushBatch, batch_id)
                            if batch is not None:
                                batch.completed_items = completed_items
                                batch.failed_items = failed_items
                                batch.aborted_items = aborted_items
                                batch.updated_at = now_progress

            async def run_target_pipeline(
                tkey: tuple[str, str, str],
                entries: list[tuple[int, PushQueueTarget]],
            ) -> None:
                channel, target_type, target_id = tkey
                ch_abort = active.channel_abort_events[channel]
                abort_events = (active.abort_event, ch_abort)

                for item_id, target in entries:
                    try:
                        if active.abort_event.is_set():
                            item_aborted[item_id] = True
                            item_reasons[item_id].append("批次已中止")
                            continue

                        if ch_abort.is_set() or not self.channel_service.is_available(
                            channel
                        ):
                            ch_abort.set()
                            item_aborted[item_id] = True
                            err_msg = f"通道 {channel} 当前离线"
                            item_reasons[item_id].append(err_msg)
                            await self.store.mark_target_outcome(
                                item_id,
                                target_type,
                                target_id,
                                status=TARGET_STATUS_FAILED,
                                error=err_msg,
                                batch_id=batch_id,
                            )
                            continue

                        # Validate, check subscriptions, and render OUTSIDE the
                        # target rate-limit lock so slow preparation never blocks
                        # auto-pushes and invalid/unsubscribed items skip without waiting.
                        (
                            handler,
                            validation,
                            prepared,
                            active_targets,
                            prep_error,
                        ) = await ensure_item_prepared(item_id)

                        if item_id in item_lost_ownership:
                            continue

                        if prep_error:
                            item_reasons[item_id].append(prep_error)
                            await self.store.mark_target_outcome(
                                item_id,
                                target_type,
                                target_id,
                                status=TARGET_STATUS_FAILED,
                                error=prep_error,
                                batch_id=batch_id,
                            )
                            continue

                        assert validation is not None and handler is not None
                        if validation.status == "expired":
                            item_reasons[item_id].append(
                                validation.reason or "提醒已失效"
                            )
                            continue
                        if validation.status == "unverifiable":
                            err_msg = validation.reason or "状态无法核实，暂不发送"
                            item_reasons[item_id].append(err_msg)
                            await self.store.mark_target_outcome(
                                item_id,
                                target_type,
                                target_id,
                                status=TARGET_STATUS_FAILED,
                                error=err_msg,
                                batch_id=batch_id,
                            )
                            continue

                        assert active_targets is not None
                        active_groups, active_users = active_targets
                        still_subscribed = (
                            target_id in active_groups
                            if target_type == "group"
                            else target_id in active_users
                        )
                        if not still_subscribed:
                            await self.store.mark_target_outcome(
                                item_id,
                                target_type,
                                target_id,
                                status=TARGET_STATUS_UNSUBSCRIBED,
                                error="目标已取消订阅或停用",
                                batch_id=batch_id,
                            )
                            continue

                        if prepared is None:
                            continue

                        if active.abort_event.is_set():
                            item_aborted[item_id] = True
                            item_reasons[item_id].append("批次已中止")
                            continue

                        if ch_abort.is_set() or not self.channel_service.is_available(
                            channel
                        ):
                            ch_abort.set()
                            item_aborted[item_id] = True
                            err_msg = f"通道 {channel} 已离线"
                            item_reasons[item_id].append(err_msg)
                            await self.store.mark_target_outcome(
                                item_id,
                                target_type,
                                target_id,
                                status=TARGET_STATUS_FAILED,
                                error=err_msg,
                                batch_id=batch_id,
                            )
                            continue

                        try:
                            async with self.rate_limiter.acquire_slot(
                                channel,
                                target_type,
                                target_id,
                                mode="manual",
                                interval_seconds=interval_seconds,
                                abort_events=abort_events,
                            ) as lease:
                                if active.abort_event.is_set():
                                    item_aborted[item_id] = True
                                    item_reasons[item_id].append("批次已中止")
                                    continue
                                if (
                                    ch_abort.is_set()
                                    or not self.channel_service.is_available(channel)
                                ):
                                    ch_abort.set()
                                    item_aborted[item_id] = True
                                    err_msg = f"通道 {channel} 已离线"
                                    item_reasons[item_id].append(err_msg)
                                    await self.store.mark_target_outcome(
                                        item_id,
                                        target_type,
                                        target_id,
                                        status=TARGET_STATUS_FAILED,
                                        error=err_msg,
                                        batch_id=batch_id,
                                    )
                                    continue

                                item = items_by_id[item_id]
                                current_handler = self.get_handler(item.source_plugin)
                                if current_handler is None:
                                    item_aborted[item_id] = True
                                    item_reasons[item_id].append("插件已停止")
                                    continue
                                handler = current_handler
                                checked, reason = await self._recheck_target(
                                    item, target, batch_id, handler
                                )
                                if checked is None:
                                    item_reasons[item_id].append(reason)
                                    continue
                                target = checked
                                if any(
                                    ev.is_set() for ev in abort_events
                                ) or not self.channel_service.is_available(channel):
                                    item_aborted[item_id] = True
                                    continue

                                effective_start, dropped_prefix_shift = (
                                    resolve_effective_start(target, at_all=at_all)
                                )
                                raw_progress = max(0, int(target.part_progress or 0))
                                # Do not inject @all mid-resume when Part 0 was already sent without @all.
                                effective_at_all = bool(
                                    at_all
                                    and target_type == "group"
                                    and (raw_progress == 0 or target.had_at_all_prefix)
                                )
                                next_had_at_all_prefix = bool(
                                    effective_at_all
                                    and target_type == "group"
                                    and channel in prepared.at_all_prefix_channels
                                )
                                total_parts_hint = prepared.total_parts_by_channel.get(
                                    channel, target.total_parts
                                )
                                part_progressed = False

                                async def on_part_sent(next_part: int) -> None:
                                    nonlocal part_progressed
                                    if next_part > effective_start:
                                        part_progressed = True
                                    await self.store.update_target_progress(
                                        item_id,
                                        target_type,
                                        target_id,
                                        part_progress=next_part,
                                        total_parts=total_parts_hint,
                                        had_at_all_prefix=next_had_at_all_prefix,
                                        batch_id=batch_id,
                                    )

                                def can_send() -> bool:
                                    return (
                                        not active.abort_event.is_set()
                                        and not ch_abort.is_set()
                                        and self.channel_service.is_available(channel)
                                    )

                                try:
                                    send_res = await handler.send_to_target(
                                        item,
                                        prepared,
                                        target,
                                        at_all=effective_at_all,
                                        effective_start=effective_start,
                                        on_part_sent=on_part_sent,
                                        can_send=can_send,
                                    )
                                except Exception as exc:
                                    logger.opt(exception=True).error(
                                        "人工补发消息 {} 到 {}:{} 异常",
                                        item_id,
                                        target_type,
                                        target_id,
                                    )
                                    send_res = TargetSendResult(
                                        success=False,
                                        error=str(exc),
                                        actually_attempted=True,
                                    )

                                if send_res.actually_attempted:
                                    lease.mark_sent()

                                progressed_in_plan = (
                                    send_res.success
                                    or part_progressed
                                    or (
                                        send_res.actually_attempted
                                        and send_res.part_progress is not None
                                        and send_res.part_progress > effective_start
                                    )
                                )
                                persisted_had_at_all = (
                                    next_had_at_all_prefix
                                    if progressed_in_plan
                                    else None
                                )
                                persisted_total_parts = (
                                    (send_res.total_parts or total_parts_hint)
                                    if (progressed_in_plan or not dropped_prefix_shift)
                                    else None
                                )

                                if send_res.success:
                                    await self.store.mark_target_outcome(
                                        item_id,
                                        target_type,
                                        target_id,
                                        status=TARGET_STATUS_SENT,
                                        part_progress=send_res.part_progress,
                                        total_parts=send_res.total_parts
                                        or total_parts_hint,
                                        plan_fingerprint=send_res.plan_fingerprint,
                                        had_at_all_prefix=next_had_at_all_prefix,
                                        batch_id=batch_id,
                                    )
                                elif send_res.terminal_rejected:
                                    item_reasons[item_id].append(
                                        send_res.error or "平台拒绝投递"
                                    )
                                    await self.store.mark_target_outcome(
                                        item_id,
                                        target_type,
                                        target_id,
                                        status=TARGET_STATUS_REJECTED,
                                        part_progress=send_res.part_progress,
                                        total_parts=persisted_total_parts,
                                        plan_fingerprint=send_res.plan_fingerprint,
                                        had_at_all_prefix=persisted_had_at_all,
                                        error=send_res.error or "平台拒绝投递",
                                        batch_id=batch_id,
                                    )
                                else:
                                    if (
                                        active.abort_event.is_set()
                                        or ch_abort.is_set()
                                        or not self.channel_service.is_available(
                                            channel
                                        )
                                    ):
                                        item_aborted[item_id] = True
                                        if not active.abort_event.is_set():
                                            ch_abort.set()
                                            err_text = (
                                                send_res.error
                                                or f"通道 {channel} 已离线"
                                            )
                                        else:
                                            err_text = send_res.error or "批次已中止"
                                    else:
                                        err_text = send_res.error or "发送失败"
                                    item_reasons[item_id].append(err_text)
                                    await self.store.mark_target_outcome(
                                        item_id,
                                        target_type,
                                        target_id,
                                        status=TARGET_STATUS_FAILED,
                                        part_progress=send_res.part_progress,
                                        total_parts=persisted_total_parts,
                                        plan_fingerprint=send_res.plan_fingerprint,
                                        had_at_all_prefix=persisted_had_at_all,
                                        error=err_text,
                                        batch_id=batch_id,
                                    )
                        except DispatchAbortedError:
                            item_aborted[item_id] = True
                            if active.abort_event.is_set():
                                item_reasons[item_id].append("批次已中止")
                            else:
                                item_reasons[item_id].append(f"通道 {channel} 已离线")
                    finally:
                        item_remaining_targets[item_id] = (
                            item_remaining_targets.get(item_id, 1) - 1
                        )
                        if item_remaining_targets[item_id] <= 0:
                            await finalize_one_item(item_id)

            for item_id in items_with_no_sendable:
                await finalize_one_item(item_id)

            if per_target_work:
                pipeline_tasks = [
                    asyncio.create_task(run_target_pipeline(tkey, entries))
                    for tkey, entries in per_target_work.items()
                ]
                await asyncio.gather(*pipeline_tasks)

            # Safety pass for any claimed item not yet finalized.
            for item_id in accepted_ids:
                if item_id not in item_finalized:
                    await finalize_one_item(item_id)

            # Determine final batch status.
            if active.abort_event.is_set():
                final_batch_status = BATCH_STATUS_ABORTED
            elif failed_items == 0 and aborted_items == 0:
                final_batch_status = BATCH_STATUS_COMPLETED
            elif completed_items > 0:
                final_batch_status = BATCH_STATUS_PARTIAL
            else:
                final_batch_status = BATCH_STATUS_FAILED

            now = utcnow()
            async with get_session() as session:
                async with session.begin():
                    batch = await session.get(PushBatch, batch_id)
                    if batch is not None and batch.status == BATCH_STATUS_RUNNING:
                        batch.status = final_batch_status
                        batch.completed_items = completed_items
                        batch.failed_items = failed_items
                        batch.aborted_items = aborted_items
                        batch.finished_at = now
                        batch.updated_at = now
        except BaseException as exc:
            is_cancelled = isinstance(exc, asyncio.CancelledError)
            active.abort_event.set()
            for ptask in pipeline_tasks:
                if not ptask.done():
                    ptask.cancel()
            if pipeline_tasks:
                await asyncio.gather(*pipeline_tasks, return_exceptions=True)

            if not is_cancelled:
                logger.opt(exception=True).error("执行人工放行批次 {} 失败", batch_id)
            now = utcnow()
            # Ensure no unfinished claimed items stay stuck in queued/sending.
            for item_id in accepted_ids:
                if item_id in item_finalized:
                    continue
                if item_id in item_lost_ownership:
                    if active.abort_event.is_set():
                        aborted_items += 1
                    else:
                        failed_items += 1
                    item_finalized.add(item_id)
                    continue
                try:
                    fin_res = await self.store.finalize_item_after_attempt(
                        item_id,
                        aborted=True,
                        reason="批次任务已取消"
                        if is_cancelled
                        else f"批次执行异常：{exc}",
                        batch_id=batch_id,
                    )
                    if fin_res is None:
                        failed_items += 1
                    else:
                        new_status, outcome = fin_res
                        if new_status == QUEUE_STATUS_COMPLETED:
                            completed_items += 1
                        elif outcome == OUTCOME_ABORTED or (
                            new_status == QUEUE_STATUS_PENDING
                            and active.abort_event.is_set()
                        ):
                            aborted_items += 1
                        else:
                            failed_items += 1
                except Exception:
                    logger.opt(exception=True).warning(
                        "异常恢复待发送项 {} 失败", item_id
                    )
            try:
                async with get_session() as session:
                    async with session.begin():
                        batch = await session.get(PushBatch, batch_id)
                        if batch is not None and batch.status == BATCH_STATUS_RUNNING:
                            batch.status = (
                                BATCH_STATUS_ABORTED
                                if is_cancelled
                                else BATCH_STATUS_FAILED
                            )
                            batch.completed_items = completed_items
                            batch.failed_items = failed_items
                            batch.aborted_items = aborted_items
                            batch.error = "批次任务已取消" if is_cancelled else str(exc)
                            batch.finished_at = now
                            batch.updated_at = now
            except Exception:
                logger.opt(exception=True).warning("更新异常批次 {} 终态失败", batch_id)
            if is_cancelled:
                raise
        finally:
            self._active_batches.pop(batch_id, None)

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
