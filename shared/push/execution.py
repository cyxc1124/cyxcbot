"""Execute immutable batches with one pipeline per recipient."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import TYPE_CHECKING

from nonebot.log import logger
from sqlalchemy import update

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
)
from shared.push.rate_limiter import (
    DispatchAbortedError,
)
from shared.push.types import (
    ACTION_PUSH,
    ACTION_RELEASE,
    BATCH_STATUS_ABORTED,
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_FAILED,
    BATCH_STATUS_PARTIAL,
    BATCH_STATUS_RUNNING,
    OUTCOME_SUCCESS,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
    DeliveryRecordInput,
    TargetRecordSnapshot,
    ensure_utc,
)

from .contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
    resolve_effective_start,
)

if TYPE_CHECKING:
    from .dispatcher import PushDispatcher, _ActiveBatchState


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
        self.finished: set[int] = set()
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
                # A message can have other pending recipients and even other active plans.
                item.current_batch_id = self.batch_id
                for t in item.targets:
                    if (
                        t.id in self.epochs
                        and t.owner_batch_id == self.batch_id
                        and t.status in SENDABLE_TARGET_STATUSES
                    ):
                        pipelines[t.channel, t.target_type, t.target_id].append(
                            (item, t)
                        )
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
            for item_id in self.ids:
                if item_id not in self.finished:
                    await self._finish_item(item_id)
            if self.active.abort_event.is_set():
                status = BATCH_STATUS_ABORTED
            elif self.completed_count == len(self.ids):
                status = BATCH_STATUS_COMPLETED
            elif self.completed_count:
                status = BATCH_STATUS_PARTIAL
            else:
                status = BATCH_STATUS_FAILED
            await self._progress(status)

    async def _progress(self, status=None):
        now = utcnow()
        fields = dict(
            completed_items=self.completed_count,
            failed_items=self.failed_count,
            aborted_items=self.aborted_count,
            updated_at=now,
        )
        if status is not None:
            fields.update(status=status, finished_at=now)
        async with self.dispatcher.session() as db, db.begin():
            await db.execute(
                update(PushBatch)
                .where(
                    PushBatch.id == self.batch_id,
                    PushBatch.status == BATCH_STATUS_RUNNING,
                )
                .values(**fields)
            )

    async def _finish_item(self, item_id: int):
        async with self.finish_lock:
            if item_id in self.finished:
                return
            aborted = item_id in self.aborted or self.active.abort_event.is_set()
            reason = "；".join(dict.fromkeys(self.reasons[item_id])) or (
                "批次已中止" if aborted else None
            )
            async with self.dispatcher.session() as db, db.begin():
                res = await self.store.finalize_item_after_attempt(
                    item_id,
                    batch_id=self.batch_id,
                    aborted=aborted,
                    reason=reason,
                    session=db,
                )
                item = await self.store.get_item(item_id, session=db)
                # Expiration revokes new sends, but cannot retract a call already on the wire.
                if res is None and item is not None and item.status == "expired":
                    late = [
                        t for t in item.targets if t.owner_batch_id == self.batch_id
                    ]
                    for target in late:
                        target.owner_batch_id = None
                    if any(
                        t.status == TARGET_STATUS_SENT or t.part_progress > 0
                        for t in late
                    ):
                        res = (item.status, "partial")
                        reason = "事件失效前已发出的请求收到回执"
                if res is not None:
                    _, outcome = res
                    auto = self.active.automatic
                    await self.store.record_delivery(
                        DeliveryRecordInput(
                            trigger_mode=TRIGGER_MODE_AUTO
                            if auto
                            else TRIGGER_MODE_MANUAL,
                            action=ACTION_PUSH if auto else ACTION_RELEASE,
                            outcome=outcome,
                            platform=item.platform,
                            source_plugin=item.source_plugin,
                            event_type=item.event_type,
                            source_key=item.source_key,
                            source_name=item.source_name,
                            event_id=item.event_id,
                            event_time=ensure_utc(item.event_time),
                            summary=item.summary,
                            source_url=item.source_url,
                            actor=self.actor,
                            queue_item_id=item_id,
                            batch_id=self.batch_id,
                            reason=reason,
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
                                for t in item.targets
                                if t.id in self.epochs
                            ),
                        ),
                        session=db,
                    )
            self.finished.add(item_id)
            if res is not None and res[1] == OUTCOME_SUCCESS:
                self.completed_count += 1
            elif aborted and res is not None:
                self.aborted_count += 1
            else:
                self.failed_count += 1
            await self._progress()

    def _online(self, target):
        state = self.dispatcher.channel_service.get_state(target.channel)
        return (
            state.available
            and self.dispatcher.channel_service.connection_unchanged(target.channel)
            and state.epoch == self.epochs[target.id]
            and not self.active.abort_event.is_set()
            and not self.active.channel_abort_events[target.channel].is_set()
        )

    async def _validate(self, item, handler):
        key = (item.id, id(handler), item.version)
        check = self.dispatcher._checks.get(key)
        if check is None or check.done():

            async def fetch():
                try:
                    return await handler.validate_before_release(item)
                except Exception:
                    logger.opt(exception=True).warning("无法核实推送消息 {}", item.id)
                    return ReleaseValidationResult("unverifiable", "当前状态无法核实")
                finally:
                    self.dispatcher._checks.pop(key, None)

            check = asyncio.create_task(fetch())
            self.dispatcher._checks[key] = check
        # Only overlap in-flight queries. A recipient waking up later must check again.
        return await asyncio.shield(check)

    async def _valid(self, item, handler):
        validation = await self._validate(item, handler)
        if validation.status == "valid":
            return True
        reason = validation.reason or "暂时无法核实"
        self.reasons[item.id].append(reason)
        if validation.status == "expired":
            await self.store.expire_item(
                item.id, reason=reason, actor=self.actor, batch_id=self.batch_id
            )
        return False

    async def _prepare(self, item):
        if not await self.store.mark_sending(item.id, batch_id=self.batch_id):
            return None
        handler = self.dispatcher.get_handler(item.source_plugin)
        if handler is None:
            self.reasons[item.id].append("未注册推送处理器")
            return None
        async with self.dispatcher._network:
            if not await self._valid(item, handler):
                return None
            groups, users = await handler.get_active_targets(item.source_key)
            if not any(
                t.id in self.epochs
                and t.target_id in (groups if t.target_type == "group" else users)
                for t in item.targets
            ):
                return None
            prepared = await handler.prepare_message(item, at_all=self.at_all)
            if prepared.media_status and (
                prepared.media_status,
                prepared.media_note,
            ) != (item.media_status, item.media_note):
                await self.store.update_item_media(
                    item.id,
                    media_status=prepared.media_status,
                    media_note=prepared.media_note,
                    batch_id=self.batch_id,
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
                    await asyncio.sleep(1)
                    await self._deliver(item, target)
            except DispatchAbortedError:
                self.aborted.add(item.id)
            except Exception:
                logger.opt(exception=True).warning("推送消息 {} 暂时无法处理", item.id)
                self.reasons[item.id].append("执行失败，等待重新确认")
            finally:
                self.remaining[item.id] -= 1
                if not self.remaining[item.id]:
                    await self._finish_item(item.id)

    async def _deliver(self, item, target):
        if not self._online(target):
            self.aborted.add(item.id)
            self.reasons[item.id].append("通道离线或连接已变化")
            return
        if item.id not in self.prepared:
            self.prepared[item.id] = asyncio.create_task(self._prepare(item))
        prepared = await self.prepared[item.id]
        handler = self.dispatcher.get_handler(item.source_plugin)
        if handler is None:
            return
        if prepared is None:
            if not await self._subscribed(handler, item, target):
                await self._unsubscribe(item, target)
            return
        events = (
            self.active.abort_event,
            self.active.channel_abort_events[target.channel],
        )
        async with self.dispatcher.rate_limiter.acquire_slot(
            target.channel,
            target.target_type,
            target.target_id,
            mode="auto" if self.active.automatic else "manual",
            interval_seconds=self.interval,
            auto_rate_limit_enabled=self.active.auto_rate_limit_enabled,
            abort_events=events,
        ) as lease:
            async with self.dispatcher._network:
                if not self._online(target):
                    raise DispatchAbortedError("通道已变化")
                handler = self.dispatcher.get_handler(item.source_plugin)
                if handler is None or not await self._valid(item, handler):
                    return
                current = await self.store.get_claimed_target(
                    item.id, self.batch_id, target.id
                )
                if current is None:
                    return
                if not await self._subscribed(handler, item, current):
                    await self._unsubscribe(item, current)
                    return
                guard = _PartGuard(self, handler, item, current)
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
        start, dropped = resolve_effective_start(target, at_all=self.at_all)
        fingerprint = prepared.body_fingerprint()
        if start and not (
            (
                target.plan_fingerprint
                and (
                    target.plan_fingerprint == fingerprint
                    or target.plan_fingerprint in prepared.compatible_fingerprints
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
        if not await self.store.freeze_render(
            target.id, self.batch_id, target.part_progress, fingerprint
        ):
            return False

        async def checkpoint(next_part: int):
            await self.store.update_target_progress(
                item.id,
                target.target_type,
                target.target_id,
                part_progress=next_part,
                plan_fingerprint=fingerprint,
                total_parts=total,
                had_at_all_prefix=prefix,
                batch_id=self.batch_id,
            )
            guard.offset = next_part
            guard.in_flight = False
            guard.progressed = True
            lease.mark_sent()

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
        except Exception as exc:
            logger.opt(exception=True).error("发送消息 {} 失败", item.id)
            result = TargetSendResult(success=False, error=str(exc))
        if result.actually_attempted:
            lease.mark_sent()
        progressed = (
            result.success
            or guard.progressed
            or (
                result.actually_attempted
                and result.part_progress is not None
                and result.part_progress > start
            )
        )
        if not self._online(target):
            self.aborted.add(item.id)
        error = result.error
        if result.success:
            status = TARGET_STATUS_SENT
        elif guard.in_flight:
            status = TARGET_STATUS_UNCERTAIN
            error = "送达待核实，重发可能重复"
        elif result.terminal_rejected:
            status = TARGET_STATUS_REJECTED
        elif guard.unsubscribed:
            status = TARGET_STATUS_UNSUBSCRIBED
        else:
            status = TARGET_STATUS_FAILED
        if error:
            self.reasons[item.id].append(error)
        await self.store.mark_target_outcome(
            item.id,
            target.target_type,
            target.target_id,
            status=status,
            part_progress=result.part_progress,
            total_parts=(result.total_parts or total)
            if progressed or not dropped
            else None,
            had_at_all_prefix=prefix if progressed else None,
            plan_fingerprint=fingerprint,
            error=error,
            batch_id=self.batch_id,
        )

        return status == TARGET_STATUS_FAILED and result.actually_attempted


class _PartGuard:
    """Synchronous fast check plus an async checkpoint immediately before each transport call."""

    def __init__(self, execution, handler, item, target):
        self.execution = execution
        self.handler = handler
        self.item = item
        self.target = target
        self.offset = target.part_progress
        self.in_flight = False
        self.progressed = False
        self.unsubscribed = False

    def __call__(self):
        if not self.execution._online(self.target):
            return False
        if (
            self.execution.dispatcher.get_handler(self.item.source_plugin)
            is not self.handler
        ):
            return False
        if self.execution.active.automatic:
            check = getattr(self.handler, "can_auto_send", None)
            if check is not None and not check(self.item, self.target):
                return False
        return True

    async def before_part(self):
        if not self() or self.in_flight:
            return False
        run = self.execution
        if not await run._valid(self.item, self.handler):
            return False
        if not await run._subscribed(self.handler, self.item, self.target):
            self.unsubscribed = True
            return False
        if not await run.store.reserve_part(
            run.batch_id, self.target.id, self.offset, run.epochs[self.target.id]
        ):
            return False
        self.in_flight = True
        self.unsubscribed = not await run._subscribed(
            self.handler, self.item, self.target
        )
        current = await run.store.get_claimed_target(
            self.item.id, run.batch_id, self.target.id
        )
        if self.unsubscribed or current is None or not self():
            await self.not_sent()
            return False
        return True

    async def not_sent(self):
        if self.in_flight:
            await self.execution.store.update_target_progress(
                self.item.id,
                self.target.target_type,
                self.target.target_id,
                part_progress=self.offset,
                batch_id=self.execution.batch_id,
            )
            self.in_flight = False
