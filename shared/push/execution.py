"""Execute immutable batches with one pipeline per recipient."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from nonebot.log import logger

from shared.adapter.ids import normalize_target_id
from shared.db.defaults import utcnow
from shared.db.models import PushBatch
from shared.notify.delivery import DeliveryCancelledError
from shared.push import outbox
from shared.push.live_sources import route_live_item
from shared.push.permit import SubmissionPermit
from shared.push.rate_limiter import DispatchAbortedError, wait_with_abort
from shared.push.receipts import recorded_receipt
from shared.push.settlement import record_stop, settle_batch, settle_execution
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
    TARGET_STATUS_UNSUBSCRIBED,
)

from .contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
    resolve_effective_start,
)
from .tasks import finish_handoff

if TYPE_CHECKING:
    from .dispatcher import PushDispatcher, _ActiveBatchState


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
) -> T:
    """Retry a local transaction only. The transport must never be inside this callback."""
    for delay in (0.05, 0.15):
        try:
            return await write()
        except Exception:
            if on_retry is not None:
                await on_retry()
            await asyncio.sleep(delay)
    return await write()


@dataclass
class _PartBudget:
    rejections: int = 0
    reauthenticated: bool = False
    uploads: int = 0
    denied_accounts: set[str] = field(default_factory=set)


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
        self.interval = interval
        self.epochs: dict[int, int] = {}
        self.prepared: dict[int, asyncio.Task[PreparedPushMessage | None]] = {}
        self.remaining: dict[int, int] = defaultdict(int)
        self.reasons: dict[int, list[str]] = defaultdict(list)
        self.aborted: set[int] = set()
        self.stops: dict[int, dict[int, str]] = defaultdict(dict)
        self.finished: dict[int, str] = {}
        self.deferred: set[int] = set()
        self.budgets: dict[int, _PartBudget] = defaultdict(_PartBudget)
        self.finish_lock = asyncio.Lock()
        self.completed_count = self.failed_count = self.aborted_count = 0

    async def run(self):
        tasks = []
        try:
            self.epochs = await self.store.plan_epochs(self.batch_id)
            pipelines = defaultdict(list)
            for item_id in self.ids:
                item = await self.store.get_item(item_id)
                if item is None:
                    continue
                if item.source_plugin == PLUGIN_LIVE_MONITOR:
                    async with self.dispatcher.session() as db:
                        if not await route_live_item(db, item):
                            self.reasons[item_id].append(
                                "同号直播间存在冲突记录，等待核实"
                            )
                            continue
                # A message can have other pending recipients and even other active plans.
                item.current_batch_id = self.batch_id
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
            for work in pipelines.values():
                tasks.append(asyncio.create_task(self._pipeline(work)))
            await asyncio.gather(*tasks)
        except BaseException as exc:
            self.active.abort_event.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.opt(exception=True).error("批次 {} 执行异常", self.batch_id)
        finally:
            for item_id in list(self.prepared):
                await self._release_prepared(item_id)
            await self.finish()

    async def _release_prepared(self, item_id):
        task = self.prepared.pop(item_id, None)
        if task is not None:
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
        async with self.dispatcher.session() as db, db.begin():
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
                # Join preparation before writing stops. Its transaction may
                # still own the only SQLite writer while this task is cancelled.
                if self.stops.get(item_id):
                    await _retry_write(lambda: self._persist_stops(item_id))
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

    async def _persist_stops(self, item_id: int):
        async with self.dispatcher.session() as db, self.store.worker_transaction(db):
            if await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                for target_pk, reason in self.stops[item_id].items():
                    await record_stop(
                        db, self.batch_id, reason, item_id=item_id, target_pk=target_pk
                    )

    async def _stop(self, item_id: int, reason: str, target_pk: int | None = None):
        async with self.dispatcher.session() as db, self.store.worker_transaction(db):
            if await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                await record_stop(
                    db, self.batch_id, reason, item_id=item_id, target_pk=target_pk
                )

    async def _settle_item(self, item_id: int, aborted: bool) -> str | None:
        async with self.dispatcher.session() as db, self.store.worker_transaction(db):
            if not await outbox.lock_claim(db, self.batch_id, allow_legacy=False):
                self.active.abort_event.set()
                return None
            batch = await db.get(PushBatch, self.batch_id, with_for_update=True)
            if batch is None or batch.status != BATCH_STATUS_RUNNING:
                return None
            return await settle_execution(
                self.store,
                db,
                batch,
                item_id,
                utcnow(),
                stop="interrupted" if aborted and not self.stops.get(item_id) else None,
                reason="；".join(dict.fromkeys(self.reasons[item_id])) or None,
            )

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

    def _can_send(self, item, handler, target):
        if (
            not self._online(target)
            or self.dispatcher.get_handler(item.source_plugin) is not handler
        ):
            return False
        check = getattr(handler, "can_auto_send", None)
        return not self.active.automatic or check is None or check(item, target)

    def _stop_events(self, target):
        return self.active.abort_event, self.active.channel_abort_events[target.channel]

    async def _await_shared(self, task, target):
        # Cancelling one wait must not cancel a query or render for another channel.
        await wait_with_abort(lambda: asyncio.shield(task), self._stop_events(target))
        if not self._online(target):
            raise DispatchAbortedError("通道已变化")
        return task.result()

    async def _validate(self, item, handler, target, *, fresh=False):
        key = (item.id, id(handler), item.version)
        checks = self.dispatcher._checks
        waiters = self.dispatcher._check_waiters
        check = checks.get(key)
        if fresh or check is None or check.done():

            async def fetch():
                async with self.dispatcher._validation_slots:
                    try:
                        return await handler.validate_before_release(item)
                    except Exception:
                        logger.opt(exception=True).warning(
                            "无法核实推送消息 {}", item.id
                        )
                        return ReleaseValidationResult(
                            "unverifiable", "当前状态无法核实"
                        )

            check = checks[key] = asyncio.create_task(fetch())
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
                if checks.get(key) is check:
                    del checks[key]
                if not check.done():
                    check.cancel()
                    await asyncio.gather(check, return_exceptions=True)

    async def _valid(self, item, handler, target=None, *, fresh=False):
        validation = await self._validate(item, handler, target, fresh=fresh)
        if validation.status == "valid":
            return True
        reason = validation.reason or "暂时无法核实"
        self.reasons[item.id].append(reason)
        if validation.status == "expired":
            await finish_handoff(
                self.store.expire_item(
                    item.id, reason=reason, actor=self.actor, batch_id=self.batch_id
                )
            )
        else:
            await self._stop(item.id, "unverifiable", target.id if target else None)
        return False

    async def _acquire_network(
        self, stack: AsyncExitStack, target, *, upload: bool = False
    ) -> bool:
        """Return whether capacity was available without yielding to another task."""
        network = self.dispatcher._uploads if upload else self.dispatcher._network
        events = self._stop_events(target)
        if not network.locked() and not any(event.is_set() for event in events):
            await stack.enter_async_context(network)
            return True
        await wait_with_abort(lambda: stack.enter_async_context(network), events)
        return False

    async def _prepare(self, item):

        # Last-waiter cancellation must let a local SQLite write finish before
        # the same batch tries to take the writer lock for settlement.
        if not await finish_handoff(
            self.store.mark_sending(item.id, batch_id=self.batch_id)
        ):
            return None
        handler = self.dispatcher.get_handler(item.source_plugin)
        if handler is None:
            self.reasons[item.id].append("未注册推送处理器")
            return None
        if not await self._valid(item, handler):
            return None
        async with self.dispatcher._preparation_slots:
            groups, users = await handler.get_active_targets(item.source_key)
            eligible = [
                t
                for t in item.targets
                if t.id in self.epochs
                and self._sendable(t)
                and t.target_id in (groups if t.target_type == "group" else users)
            ]

            def ready():
                return any(self._can_send(item, handler, t) for t in eligible)

            if not ready():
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
                        (
                            self.active.abort_event,
                            self.active.channel_abort_events[target.channel],
                        ),
                    )
                    await self._deliver(item, target)
            except DispatchAbortedError:
                self.aborted.add(item.id)
            except asyncio.CancelledError:
                self.aborted.add(item.id)
                raise
            except Exception:
                logger.opt(exception=True).warning("推送消息 {} 暂时无法处理", item.id)
                self.reasons[item.id].append("执行失败，等待重新确认")
            finally:
                if item.id in self.aborted and not self._online(target):
                    lost = self.active.channel_abort_events[target.channel].is_set()
                    self.stops[item.id][target.id] = (
                        "channel_lost" if lost else "interrupted"
                    )
                self.remaining[item.id] -= 1
                if not self.remaining[item.id]:
                    await self._release_prepared(item.id)
                    await self._finish_item(item.id)

    async def _deliver(self, item, target):
        if not self._online(target):
            self.aborted.add(item.id)
            self.reasons[item.id].append("通道离线或连接已变化")
            return
        if item.id not in self.prepared:
            self.prepared[item.id] = asyncio.create_task(self._prepare(item))
        prepared = await self._await_shared(self.prepared[item.id], target)
        handler = self.dispatcher.get_handler(item.source_plugin)
        if handler is None:
            return
        if prepared is None:
            if not await self._subscribed(handler, item, target):
                await self._unsubscribe(item, target)
            return
        async with self.dispatcher.rate_limiter.acquire_slot(
            target.channel,
            target.target_type,
            target.target_id,
            mode="auto" if self.active.automatic else "manual",
            interval_seconds=self.interval,
            auto_rate_limit_enabled=self.active.auto_rate_limit_enabled,
            abort_events=self._stop_events(target),
            session=self.dispatcher.session,
        ) as lease:
            if not self._online(target):
                raise DispatchAbortedError("通道已变化")
            if not await self._valid(item, handler, target):
                return
            current = await self.store.get_claimed_target(
                item.id, self.batch_id, target.id
            )
            if current is None or not self._sendable(current):
                return
            if not await self._subscribed(handler, item, current):
                await self._unsubscribe(item, current)
                return
            async with AsyncExitStack() as network:
                guard = _PartGuard(self, handler, item, current, lease, network)
                # OneBot submits a plain first message without an intervening upload.
                # Reuse the shared post-slot validation only on that immediate path.
                if target.channel == CHANNEL_ONEBOT:
                    immediate = await self._acquire_network(network, target)
                    guard.initial_check = immediate and not self.at_all
                if not guard():
                    self.aborted.add(item.id)
                    return
                return await self._send(item, current, handler, prepared, guard, lease)

    async def _subscribed(self, handler, item, target):
        groups, users = await handler.get_active_targets(item.source_key)
        return target.target_id in (groups if target.target_type == "group" else users)

    async def _unsubscribe(self, item, target):
        await self.store.mark_target_outcome(
            item.id,
            target.target_type,
            target.target_id,
            batch_id=self.batch_id,
            status=TARGET_STATUS_UNSUBSCRIBED,
            error="目标已取消订阅或停用",
        )

    async def _send(self, item, target, handler, prepared, guard, lease):
        from shared.push.legacy_compat import legacy_x_layout_matches
        from shared.push.media import onebot_body_fingerprint

        if not legacy_x_layout_matches(item, target, prepared, at_all=self.at_all):
            self.reasons[item.id].append(
                "旧 X 群提醒与正文的分段位置无法核实，暂停续发"
            )
            return False
        start, _ = resolve_effective_start(target, at_all=self.at_all)
        fingerprint = prepared.body_fingerprint()
        compatible = prepared.compatible_fingerprints
        if target.channel == CHANNEL_ONEBOT:
            actual = onebot_body_fingerprint(prepared.payload, fingerprint)
            if actual != fingerprint:
                # A degraded post can only settle an identical earlier degradation.
                if (
                    target.status == TARGET_STATUS_UNCERTAIN
                    and target.plan_fingerprint != actual
                ):
                    self.reasons[item.id].append(
                        "待核实消息的媒体已变化，请恢复原文件后再放行"
                    )
                    return False
                fingerprint = actual
                compatible = frozenset()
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
        if target.part_progress and at_all and not prefix:
            self.reasons[item.id].append("群提醒布局发生变化，无法核实原分段")
            return False
        # Dropping a prefix renumbers the wire cursor, not the reserved DB offset.
        guard.prefix = prefix
        guard.offset = target.part_progress
        guard.next_part = start
        guard.total = total
        guard.blocked = total is not None and start >= total
        if not await self.store.freeze_render(
            target.id,
            self.batch_id,
            target.part_progress,
            fingerprint,
            compatible_fingerprints=compatible,
            total_parts=total,
            prefix=prefix,
            frozen_segments=prepared.frozen_segments,
        ):
            self.reasons[item.id].append("无法核实原分段计划或正文段数，已停止发送")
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
            clock = lease.capture_attempt() if guard.in_flight else None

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
        except DeliveryCancelledError as exc:
            result = TargetSendResult(
                success=False, error=str(exc), actually_attempted=False
            )
        except Exception as exc:
            logger.opt(exception=True).error("发送消息 {} 失败", item.id)
            result = TargetSendResult(success=False, error=str(exc))
        except asyncio.CancelledError:
            if guard.in_flight and not guard.write_failed:
                # Settlement closes the ambiguous reservation in the same
                # transaction as its audit, unlike an observed transport timeout.
                lease.mark_sent()
            raise
        if guard.write_failed or not self._sendable(target):
            # Some plugin handlers convert a callback error into a failed send.
            # A reservation or a newer unknown receipt must survive that conversion.
            return False
        if not self._online(target):
            self.aborted.add(item.id)
            if not (guard.in_flight or guard.rejected or result.terminal_rejected):
                return False
        # The final body checkpoint owns completion. An aggregate success or a
        # missing-media cursor cannot turn an unconfirmed request into a receipt.
        if guard.completed:
            return False
        error = guard.rejection_reason or result.error
        if guard.in_flight:
            status = TARGET_STATUS_UNCERTAIN
            error = "送达待核实，重发可能重复"
        elif not result.actually_attempted and not (
            guard.unsubscribed or guard.rejected
        ):
            await self._stop(item.id, "not_sent", target.id)
            return False
        elif guard.terminal_rejected or result.terminal_rejected:
            status = TARGET_STATUS_REJECTED
        elif guard.unsubscribed:
            status = TARGET_STATUS_UNSUBSCRIBED
        else:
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

    def __init__(self, execution, handler, item, target, lease, network):
        self.execution = execution
        self.handler = handler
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
        self.rejection_reason: str | None = None
        self.completed = False
        self.rejected = False
        self.terminal_rejected = False
        self.blocked = False
        self.unsubscribed = False
        self.write_failed = False

    def __call__(self):
        return (
            not self.write_failed
            and self.execution.active.claim is not None
            and self.execution.active.claim.permits_send()
            and not self.blocked
            and self.execution._sendable(self.target)
            and self.execution._can_send(self.item, self.handler, self.target)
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
                await self.execution._acquire_network(stack, self.target, upload=True)
            except DispatchAbortedError:
                raise DeliveryCancelledError("推送目标已取消") from None
            if not self():
                raise DeliveryCancelledError("推送目标已取消")
            yield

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
                current = await run.store.get_claimed_target(
                    self.item.id, run.batch_id, self.target.id
                )
                if not guard.unchanged():
                    continue
                if (
                    current is None
                    or current.in_flight_part is not None
                    or current.part_progress != self.offset
                    or not self()
                ):
                    break
                # An older shared query could predate the upload slot or SDK login.
                if revalidate and not await run._valid(
                    self.item, self.handler, self.target, fresh=True
                ):
                    break
                subscribed = await run._subscribed(self.handler, self.item, current)
                if not guard.unchanged():
                    continue
                if not subscribed:
                    self.unsubscribed = True
                    break
                if self():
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
            self.in_flight
            and self()
            and self.lease.remaining_wait() <= 0
            and (self.permit is None or self.permit.valid(self.attempt_id))
        )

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
                await self.execution._acquire_network(self.network, self.target)
        except DispatchAbortedError:
            return False
        return self()

    async def before_part(self):
        run = self.execution
        while await self.wait_before_part():
            if not self.initial_check:
                # Waiters for one shared revalidation must not exhaust send capacity.
                await self.release_network()
                if not await run._valid(self.item, self.handler, self.target):
                    return False
                if not await run._acquire_network(self.network, self.target):
                    # Capacity was queued. Revalidate outside the slot before reserving.
                    await self.release_network()
                    continue
            self.initial_check = False
            if not self():
                return False
            if self.lease.remaining_wait() > 0:
                continue
            if not await run._subscribed(self.handler, self.item, self.target):
                self.unsubscribed = True
                return False
            self.attempt_id = await run.store.reserve_part(
                run.batch_id,
                self.target.id,
                self.offset,
                run.epochs[self.target.id],
                part_key=self.part_key,
            )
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
                    await self.release_network()
                    await wait_with_abort(self.permit.begin, self.lease.abort_events)
                    await self.not_sent()
                    continue
                await self.permit.begin()
                self.unsubscribed = not await run._subscribed(
                    self.handler, self.item, self.target
                )
                current = await run.store.get_claimed_target(
                    self.item.id, run.batch_id, self.target.id, self.attempt_id
                )
                if current is not None and current.status == TARGET_STATUS_UNCERTAIN:
                    self.target.status = current.status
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
            await _retry_write(persist, on_retry=self.release_network)
        except Exception:
            if not await committed():
                raise

    async def finish_part(self, next_part, *, receipt, **details):
        run = self.execution
        key = self.part_key
        clock = (
            self.lease.capture_attempt()
            if receipt in ("confirmed", "rejected")
            else None
        )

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

        try:
            await self._write_receipt(receipt, clock, checkpoint)
        except Exception, asyncio.CancelledError:
            self.write_failed = True
            run.deferred.add(self.item.id)
            if receipt in ("confirmed", "rejected"):
                # The clock table alone may be blocked. A retained reservation
                # lets recovery rebuild the deadline without replaying the part.
                async with (
                    run.dispatcher.session() as db,
                    run.store.worker_transaction(db),
                ):
                    if not await recorded_receipt(
                        db, run.batch_id, self.target.id, self.attempt_id, key, receipt
                    ):
                        await checkpoint(db, keep_in_flight=True)
            raise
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
        if self.in_flight:
            self.remember_rejection(message)
            if not alternative or not self.can_retry(pending_rejection=True):
                self.terminal_rejected = self.blocked = True

    def remember_rejection(self, message: str) -> None:
        if self.in_flight:
            self.rejection_reason = message

    async def not_sent(self, *, attempted=False, reauth=False):
        if self.in_flight and not self.write_failed:
            await self.finish_part(
                self.offset, receipt="rejected" if attempted else "not_sent"
            )
            if attempted and not reauth:
                self.execution.budgets[self.target.id].rejections += 1
