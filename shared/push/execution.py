"""Execute immutable batches with one pipeline per recipient."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING

from nonebot.log import logger
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from shared.adapter.ids import normalize_target_id
from shared.db.defaults import utcnow
from shared.db.models import PushBatch, PushDeliveryRecord, PushDispatchJob
from shared.notify.delivery import DeliveryCancelledError
from shared.push import outbox
from shared.push.lifecycle import TIMEOUT_REASON
from shared.push.live_sources import route_live_item
from shared.push.media import EMPTY_MEDIA_NOTE, empty_materialized_body
from shared.push.permit import LocalReservation, SubmissionPermit, read_current_policy
from shared.push.rate_limiter import DispatchAbortedError, wait_with_abort
from shared.push.receipts import discard_unsubmitted, interrupt_attempts
from shared.push.recovery import _audit_result, _expired_receipts
from shared.push.settings import is_dynamic_post
from shared.push.settlement import (
    counted_outcome,
    finalize_item,
    interrupt_target,
    restore_interrupted_clocks,
    settle_batch,
)
from shared.push.types import (
    ACTION_PUSH,
    ACTION_RELEASE,
    BATCH_STATUS_RUNNING,
    CHANNEL_ONEBOT,
    OUTCOME_ABORTED,
    OUTCOME_EXPIRED,
    OUTCOME_SUCCESS,
    PLUGIN_LIVE_MONITOR,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    REASON_CHANNEL_OFFLINE,
    REASON_ONLINE_TIMEOUT,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
    ensure_utc,
)

from .contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
    resolve_effective_start,
)
from .tasks import bounded_priority, finish_handoff, sqlite_contention

if TYPE_CHECKING:
    from .dispatcher import PushDispatcher, _ActiveBatchState, _HandlerRegistration


_prepare_check: ContextVar[Callable[[], bool] | None] = ContextVar(
    "push_prepare_check", default=None
)


def can_prepare_push() -> bool:
    """Recheck the plan after a plugin has waited for a renderer."""
    check = _prepare_check.get()
    return check is None or check()


async def _retry_write[T](
    write: Callable[[], Awaitable[T]],
    *,
    on_retry: Callable[[], Awaitable[None]] | None = None,
    retryable: Callable[[Exception], bool] | None = None,
) -> T:
    """Retry a local transaction only. The transport must never be inside this callback."""
    for delay in (0.05, 0.15):
        try:
            return await write()
        except Exception as exc:
            if retryable is not None and not retryable(exc):
                raise
            if on_retry is not None:
                await on_retry()
            await asyncio.sleep(delay)
    return await write()


class _HandlerChanged(DeliveryCancelledError):
    """Discard decisions from a plugin that no longer owns this registration."""


@dataclass
class _PartBudget:
    rejections: int = 0
    reauthenticated: bool = False
    uploads: int = 0
    denied_accounts: set[str] = field(default_factory=set)
    throttled_account: str | None = None


def check_deadline(active: _ActiveBatchState) -> None:
    deadline = active.auto_deadline_at
    if deadline is not None and deadline <= utcnow():
        active.deadline_reached.set()


_PIPELINES_PER_CHANNEL = 32


def _live_auto_interval() -> float:
    from shared.config.service import get_config_service

    config = get_config_service()
    if (
        config.push_effective_version is not None
        and config.push_effective["push_auto_rate_limit_enabled"]
    ):
        return config.push_effective["push_target_interval_seconds"]
    return 0.0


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
        self.validation_channels: dict[int, str | None] = {}
        self.prepared: dict[
            int,
            tuple[
                _HandlerRegistration | None, asyncio.Task[PreparedPushMessage | None]
            ],
        ] = {}
        self.remaining: dict[int, int] = defaultdict(int)
        self.reasons: dict[int, list[str]] = defaultdict(list)
        self.aborted: set[int] = set()
        self.disconnected: set[int] = set()
        self.deadline_reached = active.deadline_reached
        self.finished: dict[int, str] = {}
        self.deferred: set[int] = set()
        self.budgets: dict[int, _PartBudget] = defaultdict(_PartBudget)
        self.finish_lock = asyncio.Lock()
        self._channel_turn = defaultdict(asyncio.Lock)
        self._channel_checks = defaultdict(lambda: asyncio.Semaphore(2))
        self._lease_count: dict[int, int] = defaultdict(int)
        self._lease_group: dict[int, asyncio.Event] = defaultdict(asyncio.Event)
        self._batch_turn = asyncio.Lock()
        self._batch_validated_turn = asyncio.Lock()
        self.completed_count = self.failed_count = self.aborted_count = 0

    async def _initialize(self):
        self.epochs = await self.store.plan_epochs(self.batch_id)
        if self.active.automatic:
            async with self.dispatcher.session() as db:
                deadline = await db.scalar(
                    select(PushDispatchJob.auto_deadline_at).where(
                        PushDispatchJob.batch_id == self.batch_id
                    )
                )
            if deadline is not None:
                self.dispatcher.tighten_deadlines({self.batch_id: deadline})
        pipelines = defaultdict(list)
        for item_id in self.ids:
            item = await self.store.get_item(item_id)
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
                await self.dispatcher.rate_limiter.prioritize_ready(
                    keys, self.dispatcher.session, **self.rate_options
                )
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
        await _retry_write(lambda: self._progress(status=True))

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
        async with self.finish_lock:
            if item_id in self.finished or item_id in self.deferred:
                return
            aborted = item_id in self.aborted or self.active.abort_event.is_set()
            try:
                outcome = await _retry_write(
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
            self.finished[item_id] = outcome
            if outcome == OUTCOME_SUCCESS:
                self.completed_count += 1
            elif outcome == OUTCOME_ABORTED:
                self.aborted_count += 1
            else:
                self.failed_count += 1
            await _retry_write(self._progress)

    async def _settle_item(self, item_id: int, aborted: bool) -> str | None:
        reason = "；".join(dict.fromkeys(self.reasons[item_id])) or None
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
            aborted = aborted or batch.abort_requested
            res = await finalize_item(
                db,
                item_id,
                utcnow(),
                claim_token=None,
                batch_id=self.batch_id,
                aborted=aborted,
                reason=reason,
            )
            item = res.item if res else await self.store.get_item(item_id, session=db)
            # Expiration releases non-flight recipients, including those
            # whose responses were already persisted before invalidation.
            members = [t for t in item.targets if t.id in self.epochs] if item else []
            action = ACTION_PUSH if self.active.automatic else ACTION_RELEASE
            if res is None:
                # The previous commit may have succeeded despite losing its reply.
                audit = PushDeliveryRecord
                record = (
                    await db.execute(
                        select(audit.outcome, audit.counted_as_aborted)
                        .where(
                            audit.batch_id == self.batch_id,
                            audit.queue_item_id == item_id,
                            audit.action == action,
                        )
                        .order_by(audit.id.desc())
                        .limit(1)
                    )
                ).first()
                if record is not None:
                    return counted_outcome(*record)
                if item is None or item.status != QUEUE_STATUS_EXPIRED:
                    return None
                result = await self._settle_expired(db, batch, members)
                if result is None:
                    return counted_outcome(OUTCOME_EXPIRED, batch.abort_requested)
                outcome, counted, reason = result
            else:
                outcome, counted = res.outcome, res.counted_as_aborted
                # can_submit can reject an expired DB plan before an in-memory
                # deadline notification. Record the actual reason under the job lock.
                if (
                    self.active.automatic
                    and outcome != OUTCOME_SUCCESS
                    and not self.deadline_reached.is_set()
                ):
                    cutoff = ensure_utc(
                        await db.scalar(
                            select(PushDispatchJob.auto_deadline_at).where(
                                PushDispatchJob.batch_id == self.batch_id
                            )
                        )
                    )
                    if cutoff is not None and cutoff <= utcnow():
                        self.deadline_reached.set()
                if (
                    self.active.automatic
                    and item.status == QUEUE_STATUS_PENDING
                    and not item.enqueue_reason
                ):
                    if self.deadline_reached.is_set() and outcome != OUTCOME_SUCCESS:
                        item.enqueue_reason = REASON_ONLINE_TIMEOUT
                    elif item_id in self.disconnected:
                        item.enqueue_reason = REASON_CHANNEL_OFFLINE
                if self.deadline_reached.is_set() and outcome != OUTCOME_SUCCESS:
                    reason = item.status_reason = (
                        f"{TIMEOUT_REASON}；{reason}" if reason else TIMEOUT_REASON
                    )
                if counted and not reason and outcome != OUTCOME_SUCCESS:
                    reason = item.status_reason = (
                        "管理员请求中止，未继续发送"
                        if batch.abort_requested
                        else "批次已中止"
                    )
            await self.store.record_delivery(
                self.store._item_record(
                    item,
                    members,
                    trigger_mode=TRIGGER_MODE_AUTO
                    if self.active.automatic
                    else TRIGGER_MODE_MANUAL,
                    action=action,
                    outcome=outcome,
                    counted_as_aborted=counted,
                    unfinished=res.unfinished if res else frozenset(),
                    actor=self.actor,
                    batch_id=self.batch_id,
                    reason=reason,
                ),
                session=db,
            )
            return counted_outcome(outcome, counted)

    async def _settle_expired(self, db, batch, members):
        if not members:
            return None
        late = [t for t in members if t.owner_batch_id == batch.id]
        # Expiration can only revoke future submissions. Use the same body
        # evidence and interruption rules as recovery for outstanding requests.
        pending = [t for t in late if t.in_flight_part is not None]
        unknown = False
        if pending:
            facts = await interrupt_attempts(db, batch.id, [t.id for t in pending])
            intervals = {}
            for target in pending:
                unknown |= interrupt_target(
                    target, batch, intervals, facts.get(target.id)
                )
            await restore_interrupted_clocks(db, utcnow(), intervals)
        receipts = await _expired_receipts(db, [members[0].item_id], batch.id)
        result = _audit_result(members, batch, True, unknown, None, receipts)
        for target in late:
            target.owner_batch_id = None
        return result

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
    async def _decision(self, item, registration, target):
        # A write can wait on the database after plugin validation returned.
        # Roll back obsolete decisions without ever discarding transport receipts.
        async with self.dispatcher.session() as db, db.begin():
            self._require_handler(item, registration)
            yield db
            await db.flush()
            self._require_handler(item, registration)
            if self.active.abort_event.is_set() or (
                target is not None and not self._online(target)
            ):
                raise DispatchAbortedError("批次或通道已中止")

    def _can_send(self, item, registration, target):
        if (
            not self._online(target)
            or self.dispatcher._handlers.get(item.source_plugin) is not registration
        ):
            return False
        if not self.active.automatic:
            return True
        check_deadline(self.active)
        if self.deadline_reached.is_set():
            return False
        from shared.config.service import get_config_service

        if get_config_service().push_policy_pending:
            if not self.reasons[item.id]:
                self.reasons[item.id].append("推送设置尚未完成热重载，等待管理员确认")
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

    async def _validate(self, item, registration, target, *, fresh, since):
        async def fetch():
            handler = self._require_handler(item, registration)
            try:
                return await handler.validate_before_release(item)
            except Exception:
                logger.opt(exception=True).warning("无法核实推送消息 {}", item.id)
                return ReleaseValidationResult("unverifiable", "当前状态无法核实")

        if fresh:
            # The caller already owns bounded post-grant capacity. An older
            # in-flight check may describe the source before the slot was granted.
            return await fetch()

        channel = self.validation_channels[item.id]
        key = (item.id, id(registration), item.version, channel)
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
        reason = validation.reason or "暂时无法核实"
        if validation.status == "expired":

            async def expire():
                async with self._decision(item, registration, target) as db:
                    await self.store.expire_item(
                        item.id,
                        reason=reason,
                        actor=self.actor,
                        batch_id=self.batch_id,
                        session=db,
                    )

            await finish_handoff(expire())
        self.reasons[item.id].append(reason)
        return False

    @asynccontextmanager
    async def _submission_turn(self):
        # At most one waiter per batch in the dispatcher's FIFO. Do not keep
        # either queue locked for the full duration of a remote status check.
        turn = self.dispatcher._network_turn
        async with self._batch_turn:
            await turn.acquire()
        try:
            async with self.dispatcher._network:
                pass
        except BaseException:
            turn.release()
            raise
        with bounded_priority(turn):
            yield

    async def _acquire_network(
        self, stack: AsyncExitStack, target, revalidate: Callable[..., Awaitable[bool]]
    ) -> bool:
        """Queue for a recheck, then keep FIFO ordering among validated batches."""
        events = self._stop_events(target)
        channel = self.dispatcher._channel_network[target.channel]
        channel_turn = self._channel_turn[target.channel]
        network = self.dispatcher._network
        turn = self.dispatcher._validated_turn
        if (
            not channel.locked()
            and not channel_turn.locked()
            and not self.dispatcher._network_turn.locked()
            and not turn.locked()
            and not network.locked()
            and not any(ev.is_set() for ev in events)
        ):
            await stack.enter_async_context(channel)
            await stack.enter_async_context(network)
            return True

        async def wait_for_turn():
            # Preview both grants without spending either during source I/O.
            # A single batch may not fill all validation slots with slow checks.
            async with self._channel_checks[target.channel]:
                async with channel_turn, channel:
                    pass
                async with self._submission_turn():
                    if not await revalidate():
                        return False
                    if (
                        not channel.locked()
                        and not turn.locked()
                        and not network.locked()
                    ):
                        await stack.enter_async_context(channel)
                        await stack.enter_async_context(network)
                        return True

            # After losing either slot, join the validated queue once. At most
            # two post-grant checks per protocol may hold transport capacity.
            async with self.dispatcher._final_checks[target.channel]:
                async with channel_turn:
                    await stack.enter_async_context(channel)
                async with self._batch_validated_turn, turn:
                    await stack.enter_async_context(network)
                return await revalidate(fresh=True)

        return await wait_with_abort(wait_for_turn, events)

    async def _check_render_deadline(self, item) -> bool:
        if not self.active.automatic or not is_dynamic_post(item):
            return True

        async def read_deadline():
            # The commit notification can stop this worker while it waits for
            # a stable read. Do not open another connection once it has fired.
            if self.deadline_reached.is_set():
                return None
            async with self.dispatcher.session() as db:
                return await db.scalar(
                    select(PushDispatchJob.auto_deadline_at).where(
                        PushDispatchJob.batch_id == self.batch_id
                    )
                )

        deadline = await read_current_policy(read_deadline)
        if deadline is not None:
            self.dispatcher.tighten_deadlines({self.batch_id: deadline})
        check_deadline(self.active)
        return not self.deadline_reached.is_set()

    async def _prepare(self, item, registration):

        # Last-waiter cancellation must let a local SQLite write finish before
        # the same batch tries to take the writer lock for settlement.
        if not await finish_handoff(
            self.store.mark_sending(item.id, batch_id=self.batch_id)
        ):
            return None
        if not await self._valid(item, registration):
            return None
        async with (
            self.dispatcher._channel_preparation[self.validation_channels[item.id]],
            self.dispatcher._preparation_slots,
        ):
            handler = self._require_handler(item, registration)
            groups, users = await self._active_targets(item, registration)
            eligible = [
                t
                for t in item.targets
                if t.id in self.epochs
                and self._sendable(t)
                and t.target_id in (groups if t.target_type == "group" else users)
            ]

            def ready():
                return any(self._can_send(item, registration, t) for t in eligible)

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
            except Exception:
                logger.opt(exception=True).warning("推送消息 {} 暂时无法处理", item.id)
                self.reasons[item.id].append("执行失败，等待重新确认")
            finally:
                self.remaining[item.id] -= 1
                if not self._online(target) and not self.active.abort_event.is_set():
                    self.disconnected.add(item.id)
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
            registration = self.dispatcher._handlers.get(item.source_plugin)
            self.prepared[item.id] = (
                registration,
                asyncio.create_task(self._prepare(item, registration)),
            )
        registration, task = self.prepared[item.id]
        try:
            prepared = await self._await_shared(task, target)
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
        if prepared is None:
            if not await self._subscribed(registration, item, target):
                await self._unsubscribe(item, target, registration)
            return
        async with self.dispatcher.rate_limiter.acquire_slot(
            target.channel,
            target.target_type,
            target.target_id,
            **self.rate_options,
            abort_events=self._stop_events(target),
            session=self.dispatcher.session,
        ) as lease:
            eligible = await self._lease_ready(item.id)
            if not self._online(target):
                raise DispatchAbortedError("通道已变化")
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
                await self._unsubscribe(item, current, registration)
                return
            async with AsyncExitStack() as network:
                guard = _PartGuard(self, registration, item, current, lease, network)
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

    async def _active_targets(self, item, registration):
        handler = self._require_handler(item, registration)
        targets = await handler.get_active_targets(item.source_key)
        self._require_handler(item, registration)
        return targets

    async def _subscribed(self, registration, item, target):
        groups, users = await wait_with_abort(
            lambda: self._active_targets(item, registration),
            self._stop_events(target),
        )
        return target.target_id in (groups if target.target_type == "group" else users)

    async def _unsubscribe(self, item, target, registration):
        async with self._decision(item, registration, target) as db:
            await self.store.mark_target_outcome(
                item.id,
                target.target_type,
                target.target_id,
                batch_id=self.batch_id,
                status=TARGET_STATUS_UNSUBSCRIBED,
                error="目标已取消订阅或停用",
                session=db,
            )

    async def _send(self, item, target, registration, prepared, guard, lease):
        from shared.push.media import onebot_body_fingerprint, restored_onebot_body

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
        total = body_parts + int(prefix) if body_parts is not None else None
        # Dropping a prefix renumbers the wire cursor, not the reserved DB offset.
        guard.prefix = prefix
        guard.offset = target.part_progress
        guard.next_part = start
        guard.total = total
        guard.blocked = total is not None and start >= total

        async def bind_render():
            return await self.store.freeze_render(
                target.id,
                self.batch_id,
                target.part_progress,
                fingerprint,
                compatible_fingerprints=compatible,
                restored_from=restored_from,
                total_parts=total,
            )

        # Each attempt starts a new transaction and checks the original owner,
        # offset and fingerprint. Neither rendering nor delivery is replayed.
        if not await _retry_write(
            bind_render, retryable=sqlite_contention, on_retry=guard.release_network
        ):
            self.reasons[item.id].append("无法核实原分段计划或投递回执，已停止发送")
            return False

        async def checkpoint(next_part: int):
            if next_part != guard.next_part + 1 or guard.blocked:
                raise ValueError("分段回执与发送顺序不一致")
            if not guard.in_flight and guard.part_key == "prefix":
                raise ValueError("群提醒前缀缺少发送尝试")
            await guard.finish_part(
                next_part,
                receipt="confirmed" if guard.in_flight else "missing",
                plan_fingerprint=fingerprint,
                total_parts=total,
                had_at_all_prefix=prefix,
            )

        async def outcome(status: str, error: str | None):
            if guard.in_flight:
                guard.reservation.forget()
            clock = lease.capture_attempt() if guard.in_flight else None

            async def persist():
                async with (
                    self.dispatcher.session() as db,
                    self.store.worker_transaction(db),
                ):
                    if clock is not None:
                        await db.merge(clock)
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
                await _retry_write(persist)
            except Exception, asyncio.CancelledError:
                # Recovery needs the reservation to reconstruct an unwritten clock.
                self.deferred.add(item.id)
                raise

        handler = self._require_handler(item, registration)
        try:
            result = await handler.send_to_target(
                item,
                prepared,
                target,
                at_all=at_all,
                effective_start=start,
                on_part_sent=checkpoint,
                can_send=guard,
            )
        except _HandlerChanged:
            raise
        except (DeliveryCancelledError, DispatchAbortedError) as exc:
            result = TargetSendResult(
                success=False, error=str(exc), actually_attempted=False
            )
        except Exception as exc:
            logger.opt(exception=True).error("发送消息 {} 失败", item.id)
            result = TargetSendResult(success=False, error=str(exc))
        except asyncio.CancelledError:
            if guard.in_flight and not guard.write_failed:
                # Let settlement close the interrupted reservation atomically
                # with its audit. A completed timeout is a different outcome.
                guard.reservation.forget()
                lease.mark_sent()
                self.reasons[item.id].append("送达待核实，重发可能重复")
            raise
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
        error = result.error
        if guard.in_flight or (
            target.status == TARGET_STATUS_UNCERTAIN and not guard.unsubscribed
        ):
            # A failed retry before its first acknowledgement cannot resolve the prior attempt.
            status = TARGET_STATUS_UNCERTAIN
            error = "送达待核实，重发可能重复"
        elif result.terminal_rejected:
            status = TARGET_STATUS_REJECTED
        elif guard.unsubscribed:
            await self._unsubscribe(item, target, registration)
            return False
        else:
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

    def __init__(self, execution, registration, item, target, lease, network):
        self.execution = execution
        self.registration = registration
        self.item = item
        self.target = target
        self.lease = lease
        self.network = network
        self.initial_check = False
        self.tracking = False
        self.prefix = False
        self.offset = self.next_part = target.part_progress
        self.total: int | None = None
        self.attempt_id: int | None = None
        self.permit: SubmissionPermit | None = None
        self.reservation: LocalReservation | None = None
        self.completed = False
        self.rejected = False
        self.blocked = False
        self.source_blocked = False
        self.unsubscribed = False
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

    def can_retry(self) -> bool:
        # Switching bots, replacing expired media and retrying the same target
        # must not give the current segment a new budget.
        budget = self.execution.budgets[self.target.id]
        return budget.rejections < 2 and budget.uploads <= 2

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
    def throttled_account(self) -> str | None:
        return self.execution.budgets[self.target.id].throttled_account

    def bind_throttled_account(self, account: str | None) -> None:
        # Unidentified accounts cannot safely resume a throttled segment.
        self.execution.budgets[self.target.id].throttled_account = account or ""

    def claim_upload(self) -> bool:
        budget = self.execution.budgets[self.target.id]
        budget.uploads += 1
        return budget.uploads <= 2

    def monotonic(self) -> float:
        return self.lease.limiter._clock()

    async def release_network(self):
        self.initial_check = False
        await self.network.aclose()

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
            and self.permit.valid(self.attempt_id)
            and self()
            and self.lease.remaining_wait() <= 0
        )

    def take_permit(self) -> bool:
        if not self.ready_to_submit() or not self.permit.take(self.attempt_id):
            return False
        self.reservation.forget()
        return True

    async def acquire_submission(self, *, checked: bool = False) -> bool:
        async def validate(*, fresh=False):
            valid = await self.execution._valid(
                self.item,
                self.registration,
                self.target,
                fresh=fresh,
                since=monotonic(),
            )
            self.source_blocked = not valid
            return valid

        if not checked and not await validate():
            return False
        self.initial_check = await self.execution._acquire_network(
            self.network, self.target, validate
        )
        return self.initial_check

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
                await finish_handoff(_retry_write(discard))
                self.reservation.forget()
            raise

    async def before_part(self):
        try:
            return await self._before_part()
        except DispatchAbortedError:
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
            if not await run._subscribed(self.registration, self.item, self.target):
                self.unsubscribed = True
                return False
            self.reservation = None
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
                self.unsubscribed = not await run._subscribed(
                    self.registration, self.item, self.target
                )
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
                    # Recheck the persisted limit at handoff, after the final await.
                    if run.active.automatic and current.submission_deadline is not None:
                        run.dispatcher.tighten_deadlines(
                            {run.batch_id: current.submission_deadline}
                        )
                ready = (
                    not self.unsubscribed
                    and current is not None
                    and self.ready_to_submit()
                )
            except Exception, asyncio.CancelledError:
                # We still own the reservation and no transport has been called.
                await self.not_sent()
                raise
            if ready:
                return True
            if self.unsubscribed or current is None or not self():
                await self.not_sent()
                return False
            # Revalidate after any further wait, without leaving a false in-flight request.
            await self.not_sent()
        return False

    async def finish_part(self, next_part, *, receipt, **details):
        async def record_known_receipt():
            # The send deadline cancels requests that still lack a response.
            # Give an already known receipt a separate, finite write window.
            async with asyncio.timeout(12):
                await self._finish_part(next_part, receipt=receipt, **details)

        if receipt in ("confirmed", "rejected"):
            await finish_handoff(record_known_receipt())
        else:
            await self._finish_part(next_part, receipt=receipt, **details)

    async def _finish_part(self, next_part, *, receipt, **details):
        run = self.execution
        key = self.part_key
        if receipt in ("confirmed", "rejected"):
            self.reservation.forget()
        clock = (
            self.lease.capture_attempt()
            if receipt in ("confirmed", "rejected")
            else None
        )

        async def checkpoint(db=None, *, keep_in_flight=False):
            await run.store.update_target_progress(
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

        async def persist():
            async with (
                run.dispatcher.session() as db,
                run.store.worker_transaction(db),
            ):
                if clock is not None:
                    await db.merge(clock)
                await checkpoint(db)

        try:
            await _retry_write(persist, on_retry=self.release_network)
        except (Exception, asyncio.CancelledError) as exc:
            self.write_failed = True
            run.deferred.add(self.item.id)
            if not isinstance(exc, asyncio.CancelledError) and receipt in (
                "confirmed",
                "rejected",
            ):
                # The clock table alone may be blocked. A retained reservation
                # lets recovery rebuild the deadline without replaying the part.
                await checkpoint(keep_in_flight=True)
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
        run.budgets.pop(self.target.id, None)
        self.offset = self.next_part = next_part
        self.blocked = next_part == self.total
        self.completed = self.blocked and receipt == "confirmed" and key != "prefix"
        if not self.blocked and self.target.status == TARGET_STATUS_UNCERTAIN:
            # Only the store knows which prior ambiguous attempt this resolved.
            current = await run.store.get_claimed_target(
                self.item.id, run.batch_id, self.target.id
            )
            if current is None:
                self.blocked = True
            else:
                self.target.status = current.status

    async def not_sent(self, *, attempted=False, reauth=False):
        if self.in_flight and not self.write_failed:
            await self.finish_part(
                self.offset, receipt="rejected" if attempted else "not_sent"
            )
            if attempted and not reauth:
                self.execution.budgets[self.target.id].rejections += 1
