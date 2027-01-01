"""Execute immutable batches with one pipeline per recipient."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from time import monotonic
from typing import TYPE_CHECKING

from nonebot.log import logger
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from shared.adapter.ids import normalize_target_id
from shared.adapter.qq_errors import LoggedQQApiError
from shared.db.defaults import utcnow
from shared.db.models import PushBatch
from shared.notify.delivery import DeliveryCancelledError, delivery_error_summary
from shared.push import outbox
from shared.push.live_sources import route_live_item
from shared.push.media import EMPTY_MEDIA_NOTE, empty_materialized_body
from shared.push.permit import (
    LocalReservation,
    SubmissionGuard,
    SubmissionPermit,
    pending_expiry,
    read_current_policy,
    settlement_guard,
    wait_pending_abort,
)
from shared.push.policy import read_job_deadline
from shared.push.rate_limiter import DispatchAbortedError, wait_with_abort
from shared.push.receipts import discard_unsubmitted, recorded_receipt
from shared.push.settings import is_dynamic_post
from shared.push.settlement import (
    record_stop,
    settle_batch,
    settle_execution,
)
from shared.push.types import (
    BATCH_STATUS_RUNNING,
    CHANNEL_ONEBOT,
    OUTCOME_ABORTED,
    OUTCOME_SUCCESS,
    PLUGIN_LIVE_MONITOR,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_UNCERTAIN,
)

from .contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
    resolve_effective_start,
)
from .tasks import finish_handoff, retry_transaction, sqlite_contention

if TYPE_CHECKING:
    from shared.db.models import PushQueueTarget

    from .dispatcher import PushDispatcher, _ActiveBatchState, _HandlerRegistration


# None 仍要求复核订阅，异常失败时则不再触发额外的逐目标查询。
_PREPARATION_FAILED = sentinel("_PREPARATION_FAILED")
_prepare_check: ContextVar[Callable[[], bool] | None] = ContextVar(
    "push_prepare_check", default=None
)


def can_prepare_push() -> bool:
    """Recheck the plan after a plugin has waited for a renderer."""
    check = _prepare_check.get()
    return check is None or check()


class _HandlerChanged(DeliveryCancelledError):
    """Discard decisions from a plugin that no longer owns this registration."""


@dataclass
class _PartBudget:
    rejections: int = 0
    reauthenticated: bool = False
    uploads: int = 0
    denied_accounts: set[str] = field(default_factory=set)
    retry_account: str | None = None


def check_deadline(active: _ActiveBatchState) -> None:
    deadline = active.auto_deadline_at
    if deadline is not None and deadline <= utcnow():
        active.deadline_reached.set()


_PIPELINES_PER_CHANNEL = 32
_SOURCE_CHECK_TIMEOUT = 10
_RECEIPT_WRITE_TIMEOUT = 12
_RECEIPT_REPAIR_TIMEOUT = 4


def _live_auto_interval() -> float:
    from shared.config.service import get_config_service

    return get_config_service().push_auto_interval


def _policy_changed() -> asyncio.Event:
    from shared.config.service import get_config_service

    return get_config_service().push_policy_changed


class BatchExecution:
    """One committed plan. Every pipeline is keyed by recipient, never by plugin."""

    def __init__(
        self,
        dispatcher: PushDispatcher,
        active: _ActiveBatchState,
        ids: list[int],
        actor: str,
        at_all: bool,
        interval: int,
    ):
        self.dispatcher = dispatcher
        self.active = active
        self.store = dispatcher.store
        self.batch_id = active.batch_id
        self.ids = ids
        self.actor = actor
        self.at_all = at_all
        self.rate_options = dict(
            mode="auto" if active.automatic else "manual",
            interval_seconds=interval,
            auto_rate_limit_enabled=active.auto_rate_limit_enabled,
            live_interval=_live_auto_interval if active.automatic else None,
        )
        self.epochs: dict[int, int] = {}
        self._recipients: dict[
            tuple[str, str, str], dict[str, list[PushQueueTarget]]
        ] = defaultdict(dict)
        self._decisions: dict[int, SubmissionGuard] = {}
        self._roster_writes: dict[int, set[asyncio.Event]] = defaultdict(set)
        self.validation_channels: dict[int, str | None] = {}
        self.prepared: dict[
            int,
            tuple[
                _HandlerRegistration | None,
                asyncio.Task[PreparedPushMessage | None | _PREPARATION_FAILED],
            ],
        ] = {}
        self.remaining: dict[int, int] = defaultdict(int)
        self.reasons: dict[int, list[str]] = defaultdict(list)
        self.aborted: set[int] = set()
        self.stops: dict[int, dict[int, datetime]] = defaultdict(dict)
        self.deadline_reached = active.deadline_reached
        self.finished: dict[int, str] = {}
        self.deferred: set[int] = set()
        self.budgets: dict[int, _PartBudget] = defaultdict(_PartBudget)
        self.finish_lock = asyncio.Lock()
        self._batch_preparation = asyncio.Semaphore(15)
        self._channel_turn = defaultdict(asyncio.Lock)
        self._channel_checks = defaultdict(lambda: asyncio.Semaphore(2))
        self._lease_count: dict[int, int] = defaultdict(int)
        self._lease_group: dict[int, asyncio.Event] = defaultdict(asyncio.Event)
        self._batch_turn = asyncio.Lock()
        self._batch_validated_turn = asyncio.Lock()
        self.completed_count = self.failed_count = self.aborted_count = 0

    async def _read_initial[T](self, read: Callable[[], Awaitable[T]]) -> T:
        # Each attempt opens a fresh reader. Never replay pipeline construction,
        # handler calls, or a submission after a transient SQLite lock.
        async def attempt():
            check_deadline(self.active)
            claim = self.active.claim
            if (
                self.active.abort_event.is_set()
                or self.deadline_reached.is_set()
                or (claim is not None and not claim.permits_send())
            ):
                raise DispatchAbortedError("批次已中止或执行权已过期")
            return await read()

        return await retry_transaction(attempt, retryable=sqlite_contention)

    async def _initialize(self):
        # Every lookup of a source in this batch belongs to one registration.
        self._registrations = self.dispatcher._handlers.copy()
        self.epochs = await self._read_initial(
            lambda: self.store.plan_epochs(self.batch_id)
        )
        if self.active.automatic:

            async def read_deadline():
                async with self.dispatcher.session() as db:
                    return await read_job_deadline(db, self.batch_id)

            deadline = await self._read_initial(read_deadline)
            if deadline is not None:
                self.dispatcher.tighten_deadlines({self.batch_id: deadline})
        pipelines = defaultdict(list)
        for item_id in self.ids:
            item = await self._read_initial(
                lambda item_id=item_id: self.store.get_item(item_id)
            )
            self._decisions[item_id] = settlement_guard(self.batch_id, item)
            if item is None:
                continue
            if item.source_plugin == PLUGIN_LIVE_MONITOR:
                async with self.dispatcher.session() as db:
                    if not await route_live_item(db, item):
                        self.reasons[item_id].append("同号直播间存在冲突记录，等待核实")
                        continue
            # A message can have other pending recipients and even other active plans.
            item.current_batch_id = self.batch_id
            channels = set()
            for t in item.targets:
                if (
                    t.id in self.epochs
                    and t.owner_batch_id == self.batch_id
                    and self._sendable(t)
                ):
                    pipelines[
                        t.channel, t.target_type, normalize_target_id(t.target_id)
                    ].append((item, t))
                    self._recipients[
                        item.source_plugin, item.source_key, t.target_type
                    ].setdefault(t.target_id, []).append(t)
                    self.remaining[item_id] += 1
                    channels.add(t.channel)
            self.validation_channels[item_id] = (
                next(iter(channels)) if len(channels) == 1 else None
            )
        channels = defaultdict(list)
        for key in pipelines:
            channels[key[0]].append(key)
        for keys in channels.values():
            if len(keys) > _PIPELINES_PER_CHANNEL:
                await self._read_initial(
                    lambda keys=keys: self.dispatcher.rate_limiter.prioritize_ready(
                        keys, self.dispatcher.session, **self.rate_options
                    )
                )
        # Initialization may have outlasted a blocked abort writer. No reader
        # is open here. Let its commit or rollback decide whether work starts.
        await wait_pending_abort(self.batch_id)
        return [[pipelines[key] for key in keys] for keys in channels.values()]

    async def run(self):
        pipelines = await wait_with_abort(
            self._initialize, (self.active.abort_event, self.deadline_reached)
        )
        tasks = []
        group = None
        try:
            self.active.initialized = True
            check_deadline(self.active)
            # A mixed plan must keep making progress when one channel stalls.
            # Prefer recipients that can run now over those already waiting
            # on a lease or cooldown. The actual lease remains authoritative.
            for histories in pipelines:
                queue = deque(map(deque, histories))
                for _ in range(min(len(queue), _PIPELINES_PER_CHANNEL)):
                    tasks.append(asyncio.create_task(self._drain(queue)))
            group = asyncio.gather(*tasks)
            await asyncio.shield(group)
        except BaseException as exc:
            self.active.abort_event.set()
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if group is not None and group.done() and not group.cancelled():
                group.exception()
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.opt(exception=True).error("批次 {} 执行异常", self.batch_id)
        finally:
            for item_id in list(self.prepared):
                await self._release_prepared(item_id)
            await self.finish()

    async def _drain(self, queue):
        while (
            queue
            and not self.active.abort_event.is_set()
            and not self.deadline_reached.is_set()
        ):
            history = queue.popleft()
            await self._pipeline((history.popleft(),))
            # Do not monopolize a worker during the interval before the
            # recipient's next message. Only this worker can requeue its tail.
            if history:
                queue.append(history)

    async def _release_prepared(self, item_id):
        entry = self.prepared.pop(item_id, None)
        if entry is not None:
            _, task = entry
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def finish(self):
        for item_id in self.ids:
            if item_id not in self.finished:
                await self._finish_item(item_id)
        if self.deferred:
            # Keep the plan and owner together until startup can reconcile them.
            return
        await retry_transaction(lambda: self._progress(status=True))

    async def _progress(self, status=None):
        async with (
            self.dispatcher.session() as db,
            self.store.worker_transaction(db),
        ):
            if not await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                self.active.abort_event.set()
                return
            batch = await db.get(PushBatch, self.batch_id, with_for_update=True)
            if batch is None or batch.status != BATCH_STATUS_RUNNING:
                return
            if status is None:
                batch.completed_items = self.completed_count
                batch.failed_items = self.failed_count
                batch.aborted_items = self.aborted_count
                batch.updated_at = utcnow()
                return
            settle_batch(
                batch,
                self.finished.values(),
                utcnow(),
                reason="批次已中止，未完成的有效消息等待人工决定",
            )
            await outbox.close_jobs(db, [self.batch_id])

    async def _finish_item(self, item_id: int):
        # The last pipeline settles this item. Other recipients can still
        # finish while this item waits for a source or command transaction.
        if item_id in self.finished or item_id in self.deferred:
            return
        aborted = item_id in self.aborted or self.active.abort_event.is_set()
        try:
            # Persist a witnessed stop separately. Failure of the audit
            # transaction must not erase the reason for the interruption.
            if self.stops.get(item_id):
                await retry_transaction(lambda: self._persist_stops(item_id))
            if self.deadline_reached.is_set():
                await retry_transaction(lambda: self._stop(item_id, "deadline"))
            elif self.active.abort_event.is_set():
                await retry_transaction(lambda: self._stop(item_id, "interrupted"))
            outcome = await retry_transaction(
                lambda: self._settle_item(item_id, aborted)
            )
        except Exception as exc:
            self.deferred.add(item_id)
            logger.error(
                "批次 {} 消息 {} 结算失败（{}），保留归属待恢复",
                self.batch_id,
                item_id,
                type(exc).__name__,
            )
            return
        if outcome is None:
            self.deferred.add(item_id)
            return
        async with self.finish_lock:
            if item_id in self.finished:
                return
            self.finished[item_id] = outcome
            if outcome == OUTCOME_SUCCESS:
                self.completed_count += 1
            elif outcome == OUTCOME_ABORTED:
                self.aborted_count += 1
            else:
                self.failed_count += 1
            await retry_transaction(self._progress)

    async def _persist_stops(self, item_id: int):
        async with self.dispatcher.session() as db, self.store.worker_transaction(db):
            if await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                by_time = defaultdict(list)
                for target_pk, lost_at in self.stops[item_id].items():
                    by_time[lost_at].append(target_pk)
                for lost_at, targets in by_time.items():
                    for group in batched(sorted(targets), 400):
                        await record_stop(
                            db,
                            self.batch_id,
                            "channel_lost",
                            item_id=item_id,
                            target_pks=group,
                            now=lost_at,
                            channel_service=self.dispatcher.channel_service,
                        )

    async def _stop(self, item_id: int, reason: str, target_pk: int | None = None):
        observed_at = utcnow()

        async def persist():
            async with (
                self.dispatcher.session() as db,
                self.store.worker_transaction(db),
            ):
                if await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                    await record_stop(
                        db,
                        self.batch_id,
                        reason,
                        item_id=item_id,
                        target_pk=target_pk,
                        now=observed_at,
                        channel_service=getattr(
                            self.dispatcher, "channel_service", None
                        ),
                    )

        # A cancelled preparation can leave a queued SQLite UPDATE holding the
        # writer lock. Drain this local transaction, never the remote check.
        await finish_handoff(persist())

    async def _settle_item(self, item_id: int, aborted: bool) -> str | None:
        guard = self._decisions.get(item_id)
        if guard is None:
            # Cancellation can interrupt initialization between items.
            guard = settlement_guard(self.batch_id, await self.store.get_item(item_id))
        while True:
            # Receipts are already durable. Wait without a database transaction
            # or a batch progress lock before projecting the immutable audit.
            await guard.begin()
            for written in tuple(self._roster_writes.get(item_id, ())):
                await written.wait()
            async with (
                self.dispatcher.session() as db,
                self.store.worker_transaction(db),
            ):
                if not await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                    self.active.abort_event.set()
                    return None
                batch = await db.get(PushBatch, self.batch_id, with_for_update=True)
                if batch is None or batch.status != BATCH_STATUS_RUNNING:
                    return None
                outcome = await settle_execution(
                    self.store,
                    db,
                    batch,
                    item_id,
                    utcnow(),
                    stop="deadline"
                    if self.deadline_reached.is_set()
                    else "interrupted"
                    if aborted and not self.stops.get(item_id)
                    else None,
                    reason="；".join(dict.fromkeys(self.reasons[item_id])) or None,
                    channel_service=getattr(self.dispatcher, "channel_service", None),
                )
                if guard.unchanged() and not self._roster_writes.get(item_id):
                    return outcome
                # A decision started during the transaction. Yield the claim
                # first, then repeat only settlement, including after rollback.
                await db.rollback()

    def _sendable(self, target):
        return target.status in SENDABLE_TARGET_STATUSES and not (
            self.active.automatic and target.status == TARGET_STATUS_UNCERTAIN
        )

    def _online(self, target):
        state = self.dispatcher.channel_service.get_state(target.channel)
        return (
            state.available
            and self.dispatcher.channel_service.connection_unchanged(target.channel)
            and state.epoch == self.epochs[target.id]
            and not self.active.abort_event.is_set()
            and not self.active.channel_abort_events[target.channel].is_set()
        )

    def _require_handler(self, item, registration):
        if registration is None:
            raise _HandlerChanged("未注册推送处理器")
        if self.dispatcher._handlers.get(item.source_plugin) is not registration:
            raise _HandlerChanged("推送处理器已注销或更换，等待重新确认")
        return registration.handler

    @asynccontextmanager
    async def _decision(self, item, registration):
        # A later disconnect or abort stops submission, not an earlier observation.
        # The original registration and worker still have to own the decision.
        async with self.dispatcher.session() as db, db.begin():
            self._require_handler(item, registration)
            yield db
            await db.flush()
            if not await db.scalar(
                select(outbox.claim_is_current(self.batch_id, allow_legacy=False))
            ):
                raise DispatchAbortedError("执行权已失效")
            self._require_handler(item, registration)

    def _can_send(self, item, registration, target):
        if (
            not self._online(target)
            or not self._listed(item, target)
            or self.dispatcher._handlers.get(item.source_plugin) is not registration
        ):
            return False
        if not self.active.automatic:
            return True
        check_deadline(self.active)
        if self.deadline_reached.is_set():
            return False
        check = getattr(registration.handler, "can_auto_send", None)
        return check is None or check(item, target)

    def _stop_events(self, target):
        stops = (
            self.active.abort_event,
            self.active.channel_abort_events[target.channel],
        )
        return (*stops, self.deadline_reached) if self.active.automatic else stops

    async def _await_shared(self, task, target):
        # Cancelling one wait must not cancel a query or render for another channel.
        await wait_with_abort(lambda: asyncio.shield(task), self._stop_events(target))
        if not self._online(target):
            raise DispatchAbortedError("通道已变化")
        return task.result()

    async def _expire(self, item, registration, reason):
        self._require_handler(item, registration)
        observed_at = utcnow()

        async def expire():
            async with self._decision(item, registration) as db:
                await self.store.expire_item(
                    item.id,
                    reason=reason,
                    actor=self.actor,
                    batch_id=self.batch_id,
                    observed_at=observed_at,
                    session=db,
                )

        async def persist(turn):
            async with turn:
                await retry_transaction(expire, retryable=sqlite_contention)

        with pending_expiry(item) as turn:
            await finish_handoff(persist(turn))

    async def _validate(self, item, registration, target, *, fresh, since):
        async def fetch():
            handler = self._require_handler(item, registration)
            try:
                async with asyncio.timeout(_SOURCE_CHECK_TIMEOUT):
                    validation = await handler.validate_before_release(item)
            except Exception as exc:
                logger.warning(
                    "推送批次 {} 消息 {} 来源复核失败（{}）",
                    self.batch_id,
                    item.id,
                    type(exc).__name__,
                )
                return ReleaseValidationResult("unverifiable", "当前状态无法核实")
            # A waiter can lose its channel in the same loop turn as the result.
            # Persist once from the shared check, even if all waiters leave.
            if validation.status == "expired":
                await self._expire(
                    item, registration, validation.reason or "来源已失效"
                )
            return validation

        if fresh:
            # The caller already owns bounded post-grant capacity. An older
            # in-flight check may describe the source before the slot was granted.
            return await fetch()

        channel = self.validation_channels[item.id]
        key = (item.id, id(registration), self.batch_id, channel)
        checks = self.dispatcher._checks
        waiters = self.dispatcher._check_waiters
        check = checks.get(key)
        started = self.dispatcher._check_started
        # A waiter can share a query that is still queued, or one started
        # after it became eligible. An older query may already have a result.
        if (
            check is None
            or check.done()
            or (since is not None and started.get(check, since) < since)
        ):

            async def limited_fetch():
                async with self.dispatcher._validation_slots[channel]:
                    started[asyncio.current_task()] = monotonic()
                    return await fetch()

            check = checks[key] = asyncio.create_task(limited_fetch())
            waiters[check] = 0
        waiters[check] += 1
        try:
            if target is None:
                # All recipients share the preparation task, which owns this wait.
                return await asyncio.shield(check)
            return await self._await_shared(check, target)
        finally:
            waiters[check] -= 1
            if not waiters[check]:
                del waiters[check]
                started.pop(check, None)
                if checks.get(key) is check:
                    del checks[key]
                if not check.done():
                    check.cancel()
                    await asyncio.gather(check, return_exceptions=True)

    async def _valid(self, item, registration, target=None, *, fresh=False, since=None):
        self._require_handler(item, registration)
        validation = await self._validate(
            item, registration, target, fresh=fresh, since=since
        )
        self._require_handler(item, registration)
        if validation.status == "valid":
            return True
        if validation.status == "expired":
            reason = validation.reason or "来源已失效"
        else:
            reason = validation.reason or "暂时无法核实"
            await self._stop(item.id, "unverifiable", target.id if target else None)
        self.reasons[item.id].append(reason)
        return False

    async def _grant(self, stack, channel, *, final: bool):
        # Each batch has at most one waiter at each FIFO. No ordering lock
        # survives this local grant, including when remote checks are slow.
        dispatcher = self.dispatcher
        async with self._channel_turn[channel]:
            await stack.enter_async_context(dispatcher._channel_network[channel])
        local = self._batch_validated_turn if final else self._batch_turn
        turn = dispatcher._validated_turn if final else dispatcher._network_turn
        async with local, turn:
            await stack.enter_async_context(dispatcher._network)

    async def _acquire_network(
        self, stack: AsyncExitStack, target, checks: AsyncExitStack
    ) -> bool:
        """Only reserve a part near a grant. Bound outstanding checks per batch."""

        async def acquire():
            await checks.enter_async_context(self._channel_checks[target.channel])
            await self._grant(stack, target.channel, final=False)
            return True

        return await wait_with_abort(acquire, self._stop_events(target))

    async def _final_submission(self, stack, target, revalidate):
        # Release the provisional grant before source I/O. A newly started
        # check is mandatory even if none of the writes reported contention.
        await stack.aclose()
        if not await revalidate():
            return False
        dispatcher = self.dispatcher
        channel = dispatcher._channel_network[target.channel]
        if not (
            channel.locked()
            or dispatcher._network.locked()
            or dispatcher._validated_turn.locked()
            or self._channel_turn[target.channel].locked()
        ):
            # Free semaphores can be acquired without yielding to the loop.
            await stack.enter_async_context(channel)
            await stack.enter_async_context(dispatcher._network)
            return True

        # One final FIFO turn if the provisional slot was taken. Acquire
        # check capacity first, so a queued check cannot pin a transport slot.
        async with dispatcher._final_checks[target.channel]:
            await self._grant(stack, target.channel, final=True)
            return await revalidate(fresh=True)

    async def _check_render_deadline(self, item) -> bool:
        if not self.active.automatic or not is_dynamic_post(item):
            return True

        async def read_deadline():
            # The commit notification can stop this worker while it waits for
            # a stable read. Do not open another connection once it has fired.
            if self.deadline_reached.is_set():
                return None
            async with self.dispatcher.session() as db:
                return await read_job_deadline(db, self.batch_id)

        deadline = await read_current_policy(read_deadline)
        if deadline is not None:
            self.dispatcher.tighten_deadlines({self.batch_id: deadline})
        check_deadline(self.active)
        return not self.deadline_reached.is_set()

    @asynccontextmanager
    async def _prepare_slot(self, channel):
        # Wait for all three budgets without holding a partial allocation.
        # With no semaphore waiters, acquire() cannot suspend between checks.
        dispatcher = self.dispatcher
        slots = (
            self._batch_preparation,
            dispatcher._channel_preparation[channel],
            dispatcher._preparation_slots,
        )
        changed = dispatcher._preparation_changed
        while any(slot.locked() for slot in slots):
            changed.clear()
            await changed.wait()
        try:
            async with slots[0], slots[1], slots[2]:
                yield
        finally:
            changed.set()

    async def _prepare_once(self, item, registration):
        try:
            return await self._prepare(item, registration)
        except DispatchAbortedError, _HandlerChanged:
            # 中止和处理器变更仍由每个接收目标按原计划结算。
            raise
        except Exception as exc:
            logger.warning(
                "推送批次 {} 消息 {} 共享准备失败，剩余 {} 个目标（{}）",
                self.batch_id,
                item.id,
                self.remaining[item.id],
                type(exc).__name__,
            )
            self.reasons[item.id].append("执行失败，等待重新确认")
            return _PREPARATION_FAILED

    async def _prepare(self, item, registration):
        # Last-waiter cancellation must let a local SQLite write finish before
        # the same batch tries to take the writer lock for settlement.
        if not await finish_handoff(
            self.store.mark_sending(item.id, batch_id=self.batch_id)
        ):
            return None
        if not await self._valid(item, registration):
            return None
        async with self._prepare_slot(self.validation_channels[item.id]):
            handler = self._require_handler(item, registration)
            await self._active_targets(item, registration)

            def ready():
                return any(
                    self._can_send(item, registration, t)
                    for t in item.targets
                    if t.id in self.epochs
                    and t.owner_batch_id == self.batch_id
                    and self._sendable(t)
                )

            if not await self._check_render_deadline(item) or not ready():
                return None
            token = _prepare_check.set(ready)
            try:
                prepared = await handler.prepare_message(item, at_all=self.at_all)
            finally:
                _prepare_check.reset(token)
            if not ready():
                return None
            if prepared.media_status and (
                prepared.media_status,
                prepared.media_note,
            ) != (item.media_status, item.media_note):
                await finish_handoff(
                    self.store.update_item_media(
                        item.id,
                        media_status=prepared.media_status,
                        media_note=prepared.media_note,
                        batch_id=self.batch_id,
                    )
                )
                if prepared.media_note:
                    self.reasons[item.id].append(prepared.media_note)
            return prepared

    async def _pipeline(self, work):
        for item, target in work:
            try:
                retry = await self._deliver(item, target)
                if self.active.automatic and retry and self._online(target):
                    # One bounded automatic retry, outside the target slot. Never retry an unknown receipt.
                    await self.dispatcher.rate_limiter._sleep_with_abort(
                        1,
                        self._stop_events(target),
                    )
                    await self._deliver(item, target)
            except DispatchAbortedError:
                if not self.deadline_reached.is_set():
                    self.aborted.add(item.id)
            except asyncio.CancelledError:
                self.aborted.add(item.id)
                raise
            except Exception as exc:
                logger.warning(
                    "推送批次 {} 消息 {} 目标 {} 暂时无法处理（{}）",
                    self.batch_id,
                    item.id,
                    target.id,
                    type(exc).__name__,
                )
                self.reasons[item.id].append("执行失败，等待重新确认")
            finally:
                self.remaining[item.id] -= 1
                if not self._online(target) and not self.active.abort_event.is_set():
                    self.stops[item.id][target.id] = (
                        self.dispatcher.channel_service.lost_at(
                            target.channel, self.epochs[target.id]
                        )
                        or utcnow()
                    )
                if not self.remaining[item.id]:
                    await self._release_prepared(item.id)
                    await self._finish_item(item.id)

    async def _deliver(self, item, target):
        if not self._online(target):
            self.aborted.add(item.id)
            if not self.active.abort_event.is_set():
                self.reasons[item.id].append("通道离线或连接已变化")
            return
        if self.deadline_reached.is_set():
            return
        if item.id not in self.prepared:
            registration = self._registrations.get(item.source_plugin)
            self.prepared[item.id] = (
                registration,
                asyncio.create_task(self._prepare_once(item, registration)),
            )
        registration, task = self.prepared[item.id]
        try:
            prepared = await self._await_shared(task, target)
            if prepared is _PREPARATION_FAILED:
                return
            self._require_handler(item, registration)
            return await self._deliver_prepared(item, target, registration, prepared)
        except _HandlerChanged as exc:
            self.reasons[item.id].append(str(exc))
            await self.store.mark_target_outcome(
                item.id,
                target.target_type,
                target.target_id,
                batch_id=self.batch_id,
                status=TARGET_STATUS_FAILED,
                error=str(exc),
            )

    async def _lease_ready(self, item_id):
        # A clock read itself can span a cooldown. Never reuse a query that
        # started before this lease. Group the first wave of concurrently
        # granted leases so they can still share one remote status request.
        since = monotonic()
        count = min(self.remaining[item_id], _PIPELINES_PER_CHANNEL)
        if count > 1:
            ready = self._lease_group[item_id]
            self._lease_count[item_id] += 1
            if self._lease_count[item_id] < count and not ready.is_set():
                try:
                    async with asyncio.timeout(0.05):
                        await ready.wait()
                except TimeoutError:
                    pass
            ready.set()
        return since

    async def _deliver_prepared(self, item, target, registration, prepared):
        if not self._listed(item, target):
            return
        if prepared is None:
            await self._subscribed(registration, item, target)
            return
        async with self.dispatcher.rate_limiter.acquire_slot(
            target.channel,
            target.target_type,
            target.target_id,
            **self.rate_options,
            interval_changed=_policy_changed if self.active.automatic else None,
            abort_events=self._stop_events(target),
            session=self.dispatcher.session,
        ) as lease:
            eligible = await self._lease_ready(item.id)
            if not self._online(target):
                raise DispatchAbortedError("通道已变化")
            if not self._listed(item, target):
                return
            if not await self._valid(item, registration, target, since=eligible):
                return
            current = await wait_with_abort(
                lambda: self.store.get_claimed_target(
                    item.id, self.batch_id, target.id
                ),
                self._stop_events(target),
            )
            if current is None or not self._sendable(current):
                return
            if not await self._subscribed(registration, item, current):
                return
            async with AsyncExitStack() as checks, AsyncExitStack() as network:
                guard = _PartGuard(
                    self, registration, item, current, lease, network, checks
                )
                # OneBot submits a plain first message without an intervening upload.
                # Reuse the shared post-slot validation only on that immediate path.
                if target.channel == CHANNEL_ONEBOT and not self.at_all:
                    if not await guard.acquire_submission(checked=True):
                        return
                self._require_handler(item, registration)
                if not guard():
                    self.aborted.add(item.id)
                    return
                return await self._send(
                    item, current, registration, prepared, guard, lease
                )

    def _listed(self, item, target):
        return (
            target.target_id
            in self._recipients[item.source_plugin, item.source_key, target.target_type]
        )

    async def _active_targets(self, item, registration):
        handler = self._require_handler(item, registration)
        groups, users = await handler.get_active_targets(item.source_key)
        self._require_handler(item, registration)
        # Each response covers both protocols. Retire the difference once, before
        # another waiter can consume a permit or lose this result to cancellation.
        observed_at = utcnow()
        group_targets = self._recipients[item.source_plugin, item.source_key, "group"]
        user_targets = self._recipients[item.source_plugin, item.source_key, "user"]
        if group_targets.keys() <= groups and user_targets.keys() <= users:
            return
        missing = [
            target
            for roster, absent in (
                (group_targets, group_targets.keys() - groups),
                (user_targets, user_targets.keys() - users),
            )
            for key in absent
            for target in roster.pop(key)
            if target.item_id not in self.finished
        ]
        if missing:
            await self._unsubscribe_targets(item, registration, missing, observed_at)

    async def _subscribed(self, registration, item, target):
        await wait_with_abort(
            lambda: self._active_targets(item, registration),
            self._stop_events(target),
        )
        return self._listed(item, target)

    async def _unsubscribe_targets(self, item, registration, targets, observed_at):
        async def persist():
            async with self._decision(item, registration) as db:
                await self.store.unsubscribe_members(
                    db,
                    self.batch_id,
                    targets,
                    observed_at,
                    self.dispatcher.channel_service,
                )

        # Hold all missing members from the same lookup through the commit.
        with ExitStack() as pending:
            written = asyncio.Event()
            pending.callback(written.set)
            for other in {t.item_id for t in targets} - {item.id}:
                writes = self._roster_writes[other]
                writes.add(written)
                pending.callback(writes.discard, written)
            for target in targets:
                pending.enter_context(
                    self.store.pending_unsubscription(self.batch_id, target.id)
                )
            await finish_handoff(persist())

    async def _send(self, item, target, registration, prepared, guard, lease):
        from shared.push.legacy_compat import legacy_x_layout_matches
        from shared.push.media import onebot_body_fingerprint, restored_onebot_body

        if not legacy_x_layout_matches(item, target, prepared, at_all=self.at_all):
            self.reasons[item.id].append(
                "旧 X 群提醒与正文的分段位置无法核实，暂停续发"
            )
            return False

        start, _ = resolve_effective_start(target, at_all=self.at_all)
        fingerprint = prepared.body_fingerprint()
        compatible = prepared.compatible_fingerprints
        restored_from = None
        if target.channel == CHANNEL_ONEBOT:
            previous = target.plan_fingerprint
            snapshot = item.payload_json if prepared.frozen_segments else None
            actual = onebot_body_fingerprint(
                prepared.payload, fingerprint, snapshot=snapshot, previous=previous
            )
            if actual is None:
                self.reasons[item.id].append(EMPTY_MEDIA_NOTE)
                return False
            if actual != fingerprint or previous.startswith("ob:"):
                # Renderer aliases never prove equality of two omitted-media bodies.
                compatible = frozenset()
                mismatch = previous != actual and (
                    previous or target.status == TARGET_STATUS_UNCERTAIN
                )
                if mismatch and not (
                    not self.active.automatic
                    and not target.part_progress
                    and target.status != TARGET_STATUS_UNCERTAIN
                    and previous.startswith("ob:")
                    and actual == fingerprint
                    and snapshot
                    and await asyncio.to_thread(
                        restored_onebot_body,
                        prepared.payload,
                        fingerprint,
                        snapshot,
                        previous,
                    )
                ):
                    self.reasons[item.id].append(
                        "正文或媒体与原分段计划不一致，不能安全续发，请核实原快照及回执"
                    )
                    return False
                if mismatch:
                    restored_from = previous
                fingerprint = actual
        elif not target.part_progress and empty_materialized_body(prepared.payload):
            # Prevent a standalone @all. Preserve the existing missing-part
            # checkpoints for official QQ plans that have already started.
            self.reasons[item.id].append(EMPTY_MEDIA_NOTE)
            return False
        if target.part_progress and not (
            (
                target.plan_fingerprint
                and (
                    target.plan_fingerprint == fingerprint
                    or target.plan_fingerprint in compatible
                )
            )
            or (not target.plan_fingerprint and prepared.frozen_segments)
        ):
            self.reasons[item.id].append("缺少匹配的分段计划，不能安全续发")
            return False
        at_all = bool(
            self.at_all
            and target.target_type == "group"
            and (target.part_progress == 0 or target.had_at_all_prefix)
        )
        prefix = at_all and target.channel in prepared.at_all_prefix_channels
        body_parts = prepared.total_parts_by_channel.get(target.channel)
        if type(body_parts) is not int or body_parts <= 0:
            self.reasons[item.id].append("缺少有效的正文分段数，无法核实完整投递")
            return False
        total = body_parts + int(prefix)
        if target.part_progress and at_all and not prefix:
            self.reasons[item.id].append("群提醒布局发生变化，无法核实原分段")
            return False
        # Dropping a prefix renumbers the wire cursor, not the reserved DB offset.
        guard.at_all = at_all
        guard.prefix = prefix
        guard.offset = target.part_progress
        guard.next_part = start
        guard.total = total
        guard.blocked = start >= total
        guard.fingerprint = fingerprint

        async def bind_render():
            return await self.store.freeze_render(
                target.id,
                self.batch_id,
                target.part_progress,
                fingerprint,
                compatible_fingerprints=compatible,
                restored_from=restored_from,
                prefix=prefix,
                frozen_segments=prepared.frozen_segments,
                total_parts=total,
            )

        # Each attempt starts a new transaction and checks the original owner,
        # offset and fingerprint. Neither rendering nor delivery is replayed.
        if not await retry_transaction(
            bind_render, retryable=sqlite_contention, on_retry=guard.release_network
        ):
            self.reasons[item.id].append("无法核实原分段计划或投递回执，已停止发送")
            return False

        async def outcome(status: str, error: str | None):
            if guard.in_flight:
                guard.reservation.forget()
            clock = guard.submission_clock if guard.in_flight else None

            async def persist(db):
                await self.store.mark_target_outcome(
                    item.id,
                    target.target_type,
                    target.target_id,
                    status=status,
                    error=error,
                    batch_id=self.batch_id,
                    attempt_id=guard.attempt_id,
                    session=db,
                )

            try:
                await guard.release_network()
                await guard._write_receipt("unknown", clock, persist)
            except Exception, asyncio.CancelledError:
                # Recovery needs the reservation to reconstruct an unwritten clock.
                self.deferred.add(item.id)
                raise

        handler = self._require_handler(item, registration)
        try:
            result = await handler.send_to_target(
                item,
                prepared,
                # A source handler must never mutate our receipt destination.
                copy(target),
                at_all=at_all,
                effective_start=start,
                on_part_sent=guard.checkpoint,
                can_send=guard,
            )
        except _HandlerChanged:
            raise
        except (DeliveryCancelledError, DispatchAbortedError) as exc:
            result = TargetSendResult(
                success=False, error=str(exc), actually_attempted=False
            )
        except Exception as exc:
            reason = delivery_error_summary(exc)
            if not isinstance(exc, LoggedQQApiError):
                logger.error(
                    "发送消息 {} 失败（目标 {}，已发 {}/{}）：{}",
                    item.id,
                    target.id,
                    guard.next_part,
                    total,
                    reason,
                )
            result = TargetSendResult(success=False, error=reason)
        except asyncio.CancelledError:
            if guard.in_flight and not guard.write_failed:
                # Let settlement close the interrupted reservation atomically
                # with its audit. A completed timeout is a different outcome.
                if guard.submission_clock is not None:
                    self.reasons[item.id].append("送达待核实，重发可能重复")
            raise
        if (
            guard.in_flight
            and guard.submission_clock is None
            and not guard.write_failed
        ):
            # Returning a result without consuming the permit proves no handoff.
            await guard.not_sent()
            return False
        if guard.write_failed or not self._sendable(target):
            # Some plugin handlers convert a callback error into a failed send.
            # A reservation or a newer unknown receipt must survive that conversion.
            return False
        if not self._online(target):
            self.aborted.add(item.id)
            if (
                not guard.in_flight
                and not guard.rejected
                and not result.terminal_rejected
            ):
                # A handler can report cancellation as a generic failure even
                # when it never submitted a part. Preserve the prior result.
                return False
        # The final body checkpoint owns completion. An aggregate success or a
        # missing-media cursor cannot turn an unconfirmed request into a receipt.
        if guard.completed or (guard.source_blocked and not guard.in_flight):
            # An expired source may already have retired this target's owner.
            return False
        error = guard.rejection_reason or result.error
        if guard.in_flight:
            status = TARGET_STATUS_UNCERTAIN
            error = "送达待核实，重发可能重复"
        elif (
            not result.actually_attempted or (guard.tracking and not guard.handed_off)
        ) and not guard.rejected:
            if not self.deadline_reached.is_set() and self._online(target):
                await self._stop(item.id, "not_sent", target.id)
            return False
        elif guard.terminal_rejected or result.terminal_rejected:
            status = TARGET_STATUS_REJECTED
        else:
            if not guard.rejected:
                self._require_handler(item, registration)
            status = TARGET_STATUS_FAILED
            if result.success:
                error = "缺少完整的正文送达回执"
        if error:
            self.reasons[item.id].append(error)
        await outcome(status, error)
        return (
            status == TARGET_STATUS_FAILED
            and not result.success
            and guard.tracking
            and result.actually_attempted
            and guard.can_retry()
        )


class _PartGuard:
    """Synchronous fast check plus an async checkpoint immediately before each transport call."""

    def __init__(self, execution, registration, item, target, lease, network, checks):
        self.execution = execution
        self.registration = registration
        self.item = item
        self.target = target
        self.lease = lease
        self.network = network
        self.checks = checks
        self.initial_check = False
        self.tracking = False
        self.handed_off = False
        self.at_all = False
        self.prefix = False
        self.offset = self.next_part = target.part_progress
        self.total: int | None = None
        self.fingerprint = ""
        self._reported_part: int | None = None
        self.attempt_id: int | None = None
        self.permit: SubmissionPermit | None = None
        self.reservation: LocalReservation | None = None
        self.submission_clock = None
        self.rejection_reason: str | None = None
        self.completed = False
        self.rejected = False
        self.terminal_rejected = False
        self.blocked = False
        self.source_blocked = False
        self.write_failed = False

    def __call__(self):
        return (
            not self.write_failed
            and self.execution.active.claim is not None
            and self.execution.active.claim.permits_send()
            and not self.blocked
            and self.execution._sendable(self.target)
            and self.execution._can_send(self.item, self.registration, self.target)
        )

    @property
    def in_flight(self) -> bool:
        return self.attempt_id is not None

    @property
    def part_key(self) -> str:
        if self.prefix and self.next_part == 0:
            return "prefix"
        return f"body:{self.next_part - int(self.prefix)}"

    def track_requests(self):
        self.tracking = True

    def can_retry(self, *, pending_rejection: bool = False) -> bool:
        # Switching bots, replacing expired media and retrying the same target
        # must not give the current segment a new budget.
        budget = self.execution.budgets[self.target.id]
        return (
            not self.terminal_rejected
            and budget.rejections + int(pending_rejection) < 2
            and budget.uploads <= 2
        )

    def claim_reauth(self) -> bool:
        budget = self.execution.budgets[self.target.id]
        if budget.reauthenticated:
            return False
        budget.reauthenticated = True
        return True

    @property
    def denied_accounts(self) -> set[str]:
        return self.execution.budgets[self.target.id].denied_accounts

    @property
    def retry_account(self) -> str | None:
        return self.execution.budgets[self.target.id].retry_account

    def bind_retry_account(self, account: str | None) -> None:
        # Unidentified accounts cannot safely resume a bound segment.
        self.execution.budgets[self.target.id].retry_account = account or ""

    def claim_upload(self) -> bool:
        budget = self.execution.budgets[self.target.id]
        budget.uploads += 1
        return budget.uploads <= 2

    def monotonic(self) -> float:
        return self.lease.limiter._clock()

    async def release_network(self):
        self.initial_check = False
        await self.network.aclose()
        await self.checks.aclose()

    @asynccontextmanager
    async def upload_slot(self):
        async with AsyncExitStack() as stack:
            try:
                await wait_with_abort(
                    lambda: stack.enter_async_context(
                        self.execution.dispatcher._uploads
                    ),
                    self.lease.abort_events,
                )
            except DispatchAbortedError:
                raise DeliveryCancelledError("推送目标已取消") from None
            if not self():
                raise DeliveryCancelledError("推送目标已取消")
            yield

    async def wait_for_role[T](self, query: Callable[[], Awaitable[T]]) -> T:
        # A rejected send may have kept its slot while we switch accounts.
        await self.release_network()

        async def lookup():
            async with self.execution.dispatcher._role_queries:
                if not self():
                    raise DeliveryCancelledError("推送目标已取消")
                return await query()

        try:
            return await wait_with_abort(lookup, self.lease.abort_events)
        except DispatchAbortedError:
            raise DeliveryCancelledError("推送目标已取消") from None

    async def wait_for_calling_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        try:
            await wait_with_abort(hook, self.lease.abort_events)
        except DispatchAbortedError:
            # NoneBot 会捕获钩子异常，交由紧随其后的 before_part 拒绝提交。
            return

    async def before_upload(self, *, revalidate: bool = True) -> None:
        """Check a media request after SDK readiness, without reserving a message."""
        run = self.execution
        guard = SubmissionPermit(
            run.batch_id,
            self.item,
            self.target,
            None,
            watch_policy=run.active.automatic,
        )
        try:
            while self() and not self.in_flight:
                if guard.waiting:
                    await wait_with_abort(guard.begin, self.lease.abort_events)
                else:
                    await guard.begin()
                current = await wait_with_abort(
                    lambda: run.store.get_claimed_target(
                        self.item.id, run.batch_id, self.target.id
                    ),
                    self.lease.abort_events,
                )
                if not guard.unchanged():
                    continue
                if (
                    current is None
                    or current.in_flight_part is not None
                    or current.part_progress != self.offset
                ):
                    break
                if run.active.automatic and current.submission_deadline is not None:
                    run.dispatcher.tighten_deadlines(
                        {run.batch_id: current.submission_deadline}
                    )
                if not self():
                    break
                # An older shared query could predate the upload slot or SDK login.
                if revalidate and not await self._validate_source():
                    break
                if not await self._subscribed():
                    break
                if guard.unchanged() and self():
                    return
        except DispatchAbortedError:
            pass
        raise DeliveryCancelledError("推送目标已取消")

    async def wait_for_lock(self, lock: asyncio.Lock) -> bool:
        """Wait for a passive reply without reserving a network slot or a part."""

        async def available():
            async with lock:
                pass

        await self.release_network()
        try:
            await wait_with_abort(available, self.lease.abort_events)
        except DispatchAbortedError:
            return False
        return self()

    def ready_to_submit(self) -> bool:
        return (
            self.permit is not None
            and self.lease.key
            == (self.target.channel, self.target.target_type, self.target.target_id)
            and self.permit.valid(self.attempt_id)
            and self.reservation is not None
            and self.reservation.pending()
            and self()
            and self.lease.remaining_wait() <= 0
        )

    def take_permit(self) -> bool:
        if not self.ready_to_submit() or not self.permit.take(self.attempt_id):
            return False
        self.reservation.forget()
        self.submission_clock = self.lease.capture_attempt()
        self.handed_off = True
        return True

    async def _validate_source(self, *, fresh=False):
        valid = await self.execution._valid(
            self.item,
            self.registration,
            self.target,
            fresh=fresh,
            since=monotonic(),
        )
        self.source_blocked = not valid
        return valid

    async def acquire_submission(self, *, checked: bool = False) -> bool:
        if not checked and not await self._validate_source():
            return False
        self.initial_check = await self.execution._acquire_network(
            self.network, self.target, self.checks
        )
        return self.initial_check

    async def _final_submission(self):
        try:
            return await wait_with_abort(
                lambda: self.execution._final_submission(
                    self.network, self.target, self._validate_source
                ),
                self.lease.abort_events,
            )
        finally:
            await self.checks.aclose()

    async def wait_before_part(self, delay: float = 0.0) -> bool:
        self.track_requests()
        if not self() or self.in_flight or not self.can_retry():
            return False
        try:
            if self.target.channel != CHANNEL_ONEBOT:
                # SDK readiness, file uploads and session lock waits precede submission.
                await self.release_network()
                await self.lease.wait(delay)
                return self()
            while delay > 0 or self.lease.remaining_wait() > 0:
                await self.release_network()
                await self.lease.wait(delay)
                delay = 0.0
                if not await self.acquire_submission():
                    return False
        except DispatchAbortedError:
            return False
        return self()

    async def _reserve(self) -> int | None:
        run = self.execution
        candidate = None

        def remember(attempt_id: int):
            nonlocal candidate
            candidate = attempt_id
            self.reservation = LocalReservation(
                run.batch_id, self.target.id, run.active.claim.token, attempt_id
            )
            self.reservation.remember()

        async def discard():
            async with run.dispatcher.session() as db, db.begin():
                await discard_unsubmitted(db, run.batch_id, self.target, candidate)

        try:
            return await wait_with_abort(
                lambda: run.store.reserve_part(
                    run.batch_id,
                    self.target.id,
                    self.offset,
                    run.epochs[self.target.id],
                    part_key=self.part_key,
                    on_reserved=remember,
                ),
                self.lease.abort_events,
            )
        except Exception, asyncio.CancelledError:
            # A cancelled COMMIT may already be durable. No permit exists yet.
            if candidate is not None:
                await self.release_network()
                await finish_handoff(retry_transaction(discard))
                self.reservation.forget()
            raise

    async def before_part(self):
        try:
            return await self._before_part()
        except DispatchAbortedError:
            return False

    async def _subscribed(self):
        if await self.execution._subscribed(self.registration, self.item, self.target):
            return True
        self.blocked = self.source_blocked = True
        await self.release_network()
        if self.in_flight:
            await self.not_sent()
        return False

    async def _before_part(self):
        run = self.execution
        retries = iter((0.05, 0.15))
        while await self.wait_before_part():
            if not self.initial_check:
                # Waiters for one shared revalidation must not exhaust send capacity.
                await self.release_network()

                if not await self.acquire_submission():
                    return False
            self.initial_check = False
            if not self():
                return False
            if self.lease.remaining_wait() > 0:
                continue
            if not await self._subscribed():
                return False
            self.reservation = None
            self.submission_clock = None
            try:
                self.attempt_id = await self._reserve()
            except OperationalError as exc:
                # A busy writer before the reservation exists is safe to retry.
                # Reacquire capacity and recheck all eligibility from scratch.
                delay = next(retries, None)
                if (
                    self.reservation is not None
                    or delay is None
                    or not sqlite_contention(exc)
                ):
                    raise
                await self.release_network()
                await wait_with_abort(
                    lambda: asyncio.sleep(delay), self.lease.abort_events
                )
                continue
            if self.attempt_id is None:
                return False
            try:
                self.permit = SubmissionPermit(
                    run.batch_id,
                    self.item,
                    self.target,
                    self.attempt_id,
                    watch_policy=run.active.automatic,
                )
                if self.permit.waiting:
                    # A slow writer must not occupy all transport slots. Discard
                    # the unused reservation and validate again after waking.
                    await self.release_network()
                    await wait_with_abort(self.permit.begin, self.lease.abort_events)
                    await self.not_sent()
                    continue
                await self.permit.begin()
                # Only the pre-transport reservation is cancellable. Once take_permit
                # hands off the request, the transport owns the real receipt.
                current = await wait_with_abort(
                    lambda: run.store.get_claimed_target(
                        self.item.id, run.batch_id, self.target.id, self.attempt_id
                    ),
                    self.lease.abort_events,
                )
                if current is not None:
                    if current.status == TARGET_STATUS_UNCERTAIN:
                        self.target.status = current.status
                    # A lost COMMIT reply may have suppressed the timer notification.
                    # Restore the persisted limit before the final source check.
                    if run.active.automatic and current.submission_deadline is not None:
                        run.dispatcher.tighten_deadlines(
                            {run.batch_id: current.submission_deadline}
                        )
                    if not await self._subscribed():
                        return False
                ready = (
                    current is not None
                    and self.ready_to_submit()
                    and await self._final_submission()
                    and self.ready_to_submit()
                )
            except Exception, asyncio.CancelledError:
                # We still own the reservation and no transport has been called.
                await self.not_sent()
                raise
            if ready:
                return True
            if self.source_blocked or current is None or not self():
                await self.not_sent()
                return False
            # Revalidate after any further wait, without leaving a false in-flight request.
            await self.not_sent()
        return False

    async def _write_receipt(self, receipt, clock, write):
        """Retry just this write. A lost acknowledgement can also mean success."""
        run = self.execution
        key = self.part_key
        written = None

        async def committed():
            if written is None:
                return False
            # The clock and receipt were part of the same transaction. Read
            # from a fresh session so a rollback cannot look like a commit.
            async with run.dispatcher.session() as db:
                return await recorded_receipt(
                    db, run.batch_id, self.target.id, written, key, receipt
                )

        async def persist():
            nonlocal written
            if await committed():
                return
            async with (
                run.dispatcher.session() as db,
                run.store.worker_transaction(db),
            ):
                if clock is not None:
                    await db.merge(clock)
                missing_id = await write(db)
                written = self.attempt_id if self.attempt_id is not None else missing_id

        try:
            await retry_transaction(persist, on_retry=self.release_network)
        except Exception:
            if not await committed():
                raise

    async def confirm_onebot_segment(self) -> None:
        # A per-segment X sender reports the same absolute cursor after the
        # SDK returns. Commit first so cancellation in a called hook is safe.
        if not self.in_flight:
            raise DeliveryCancelledError("分段缺少投递尝试")
        part = self.next_part + 1
        await self.checkpoint(part)
        self._reported_part = part

    async def checkpoint(self, next_part: int) -> None:
        if (
            not self.in_flight
            and next_part == self.next_part
            and next_part == self._reported_part
        ):
            self._reported_part = None
            return
        if next_part != self.next_part + 1 or self.blocked:
            raise ValueError("分段回执与发送顺序不一致")
        if not self.in_flight and self.part_key == "prefix":
            raise ValueError("群提醒前缀缺少发送尝试")
        self._reported_part = None
        await self.finish_part(
            next_part,
            receipt="confirmed" if self.in_flight else "missing",
            plan_fingerprint=self.fingerprint,
            total_parts=self.total,
            had_at_all_prefix=self.prefix,
        )

    async def finish_part(self, next_part, *, receipt, **details):
        work = self._finish_part(next_part, receipt=receipt, **details)
        if receipt in ("confirmed", "rejected"):
            await finish_handoff(work)
        else:
            await work

    async def _finish_part(self, next_part, *, receipt, **details):
        run = self.execution
        key = self.part_key
        delivered = receipt in ("confirmed", "rejected")
        if delivered and self.submission_clock is None:
            raise DeliveryCancelledError("分段未交接，不能登记协议回执")
        if receipt == "not_sent" and self.submission_clock is not None:
            raise DeliveryCancelledError("已交接的分段不能撤回")
        clock = self.submission_clock if delivered else None
        if receipt == "rejected":
            details["rejection_reason"] = self.rejection_reason
            details["terminal_rejected"] = self.terminal_rejected

        async def checkpoint(db=None, *, keep_in_flight=False):
            return await run.store.update_target_progress(
                self.item.id,
                self.target.target_type,
                self.target.target_id,
                part_progress=next_part,
                batch_id=run.batch_id,
                attempt_id=self.attempt_id,
                part_key=key,
                receipt=receipt,
                session=db,
                keep_in_flight=keep_in_flight,
                **details,
            )

        deadline = (
            asyncio.get_running_loop().time() + _RECEIPT_WRITE_TIMEOUT
            if delivered
            else None
        )
        try:
            async with asyncio.timeout_at(deadline):
                await self._write_receipt(receipt, clock, checkpoint)
        except Exception, asyncio.CancelledError:
            self.write_failed = True
            run.deferred.add(self.item.id)
            if delivered:
                # Even a late failure gets an independent reconciliation window.
                # COMMIT may already have succeeded. Only the original attempt
                # may keep its reservation for a later clock repair.
                async with asyncio.timeout(_RECEIPT_REPAIR_TIMEOUT):
                    await self.release_network()
                    async with (
                        run.dispatcher.session() as db,
                        run.store.worker_transaction(db),
                    ):
                        if not await recorded_receipt(
                            db,
                            run.batch_id,
                            self.target.id,
                            self.attempt_id,
                            key,
                            receipt,
                        ):
                            await checkpoint(db, keep_in_flight=True)
            raise
        if receipt == "not_sent":
            self.reservation.forget()
        self.attempt_id = None
        if receipt in ("confirmed", "rejected"):
            self.rejected = receipt == "rejected"
        if receipt in ("rejected", "not_sent"):
            return
        if receipt == "missing" and (
            self.target.status == TARGET_STATUS_UNCERTAIN or next_part == self.total
        ):
            # The store deliberately left its cursor on the unresolved request.
            self.blocked = True
            raise DeliveryCancelledError("正文媒体缺失，恢复素材后再核实放行")
        self.rejection_reason = None
        run.budgets.pop(self.target.id, None)
        self.offset = self.next_part = next_part
        self.blocked = next_part == self.total
        self.completed = self.blocked and receipt == "confirmed" and key != "prefix"
        if not self.blocked and self.target.status == TARGET_STATUS_UNCERTAIN:
            # Only the store knows which prior ambiguous attempt this resolved.
            async with asyncio.timeout_at(deadline):
                current = await run.store.get_claimed_target(
                    self.item.id, run.batch_id, self.target.id
                )
            if current is None:
                self.blocked = True
            else:
                self.target.status = current.status

    def remember_terminal_rejection(
        self, message: str, *, alternative: bool = False
    ) -> None:
        if self.in_flight and self.submission_clock is not None:
            self.remember_rejection(message)
            if not alternative or not self.can_retry(pending_rejection=True):
                self.terminal_rejected = self.blocked = True

    def remember_rejection(self, message: str) -> None:
        if self.in_flight and self.submission_clock is not None:
            self.rejection_reason = message

    async def not_sent(self, *, attempted=False, reauth=False):
        if self.in_flight and not self.write_failed:
            await self.finish_part(
                self.offset, receipt="rejected" if attempted else "not_sent"
            )
            if attempted and not reauth:
                self.execution.budgets[self.target.id].rejections += 1
