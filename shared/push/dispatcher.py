"""Automatic and manual dispatch over committed recipient plans."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from time import monotonic
from typing import Optional
from uuid import uuid4

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import and_, case, event, exists, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import with_expression
from sqlalchemy.util import await_only

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushDecision,
    PushDeliveryRecord,
    PushDispatchJob,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.channel_state import (
    ChannelAvailabilityService,
    get_channel_availability_service,
)
from shared.push.decisions import (
    DYNAMIC_SCOPE,
    _event_key,
    _sources,
)
from shared.push.ingestion import same_event
from shared.push.permit import pending_abort, wait_pending_abort
from shared.push.pin_origins import PendingPinChange
from shared.push.policy import effective_deadline
from shared.push.publications import PublicationCorrections
from shared.push.queue_store import (
    PushQueueStore,
    get_push_queue_store,
    select_counted_page,
)
from shared.push.rate_limiter import (
    DispatchAbortedError,
    TargetRateLimiter,
    get_target_rate_limiter,
    wait_with_abort,
)
from shared.push.roster import legacy_request
from shared.push.settings import (
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    is_dynamic_post,
    online_deadline,
    validate_push_target_interval,
)
from shared.push.stops import record_batch_abort, record_stop
from shared.push.types import (
    ACTION_EXPIRE,
    ACTION_IGNORE,
    BATCH_STATUS_RUNNING,
    EVENT_TYPE_PINNED,
    KNOWN_CHANNELS,
    QUEUE_STATUS_IGNORED,
    QUEUE_STATUS_PENDING,
    REASON_OFFLINE_BACKLOG,
    REASON_ONLINE_TIMEOUT,
    SENDABLE_TARGET_STATUSES,
    TRIGGER_MODE_AUTO,
    TRIGGER_MODE_MANUAL,
    PushEnqueueRequest,
    ensure_utc,
)

from . import approvals, outbox
from .after_commit import on_commit
from .approvals import ReleaseBatchResult as ReleaseBatchResult
from .approvals import StagedEvent as StagedEvent
from .collection import CollectionContext, original_targets
from .contracts import PreparedPushMessage as PreparedPushMessage
from .contracts import PushPluginHandler as PushPluginHandler
from .contracts import ReleaseValidationResult as ReleaseValidationResult
from .contracts import TargetSendResult as TargetSendResult
from .contracts import resolve_effective_start as resolve_effective_start
from .execution import BatchExecution, check_deadline
from .subscriptions import capture_subscriptions
from .tasks import finish_handoff, retry_transaction, sqlite_contention

_STAGED_AUTO = "push.staged_auto"
_SWEEP_WARNING_INTERVAL = 60
_INTERVAL_WARNING_PERIOD = 60


@dataclass(frozen=True, eq=False)
class _HandlerRegistration:
    """Unregistering invalidates pending checks even if the same plugin returns."""

    handler: PushPluginHandler


async def _item_records(session: AsyncSession, item_id: int, event_id: str | None):
    record = PushDeliveryRecord
    linked = record.queue_item_id == item_id
    if not event_id:
        return linked
    item = await session.get(PushQueueItem, item_id)
    if (
        item is None
        or item.event_type == EVENT_TYPE_PINNED
        or item.event_id != event_id.strip()
    ):
        return linked

    # After cleanup a sibling no longer appears in the queue and its linked
    # records have a NULL foreign key. Its recipient decisions survive.
    sibling = (
        exists()
        .where(same_event(PushQueueItem, item), PushQueueItem.id != item_id)
        .correlate(None)
    )
    # Live aliases can share both a recipient and a truncated summary, but
    # their subscription identities belong to different source keys.
    event_identity = (item.platform, item.event_type, item.source_key, item.event_id)
    target = PushQueueTarget
    own_targets = select(
        target.target_type + ":" + target.target_id, target.subscription_id
    ).where(target.item_id == item_id)
    own_recipient = tuple_(PushDecision.target_key, PushDecision.subscription_id).in_(
        own_targets
    )
    own_ignore = and_(
        PushDecision.target_key == "*",
        PushDecision.decision == QUEUE_STATUS_IGNORED,
        item.status == QUEUE_STATUS_IGNORED,
    )
    # The full capture roster is eligibility evidence, not a sibling's receipt.
    foreign_decision = exists().where(
        PushDecision.decision != DYNAMIC_SCOPE,
        PushDecision.event_key.in_(_sources(*event_identity)),
        or_(
            PushDecision.event_key != _event_key(*event_identity),
            ~or_(own_recipient, own_ignore),
        ),
    )
    # Legacy rows have no snapshot key. Require all evidence they carry to
    # agree, before pagination, so a conflicting record cannot crowd out a
    # valid one. Decode the text column consistently on SQLite and PostgreSQL.
    candidates = await session.execute(
        select(record.id, record.targets_json, record.target_total).where(
            record.queue_item_id.is_(None),
            same_event(record, item),
            record.batch_id.is_(None),
            record.action.not_in((ACTION_IGNORE, ACTION_EXPIRE)),
            or_(record.summary == "", record.summary == item.summary),
            ~sibling,
            ~foreign_decision,
        )
    )
    rows = candidates.all()
    if not rows:
        return linked
    recipients = set(
        await session.execute(
            select(target.channel, target.target_type, target.target_id).where(
                target.item_id == item_id
            )
        )
    )
    matches = [
        key for key, raw, count in rows if _matching_targets(raw, count, recipients)
    ]
    return or_(linked, record.id.in_(matches))


def _matching_targets(raw, count, recipients):
    try:
        targets = json.loads(raw)
    except TypeError, ValueError, RecursionError:
        return False
    if not isinstance(targets, list) or len(targets) != count:
        return False
    for target in targets:
        if not isinstance(target, dict):
            return False
        key = tuple(target.get(k) for k in ("channel", "target_type", "target_id"))
        if not all(isinstance(k, str) for k in key) or key not in recipients:
            return False
    return True


@dataclass
class _ActiveBatchState:
    batch_id: int
    abort_event: asyncio.Event
    channel_abort_events: dict[str, asyncio.Event]
    task: Optional[asyncio.Task] = None
    claim: outbox.Claim | None = None
    automatic: bool = False
    auto_rate_limit_enabled: bool = False
    auto_deadline_at: datetime | None = None
    deadline_reached: asyncio.Event = field(default_factory=asyncio.Event)
    initialized: bool = False
    initial_channels: set[str] = field(default_factory=set)
    channels_lost: bool = False

    def check_initial_channels(self) -> None:
        # Once pipelines start, each owns its channel wait and any outstanding receipt.
        if (
            not self.initialized
            and self.initial_channels
            and all(
                self.channel_abort_events[ch].is_set() for ch in self.initial_channels
            )
        ):
            self.channels_lost = True
            self.abort_event.set()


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
        self._handlers: dict[str, _HandlerRegistration] = {}
        self.publications = PublicationCorrections(self)
        self.x_uncommitted_pages: dict[str, dict[str, str]] = {}
        self.pending_pin_changes: dict[str, PendingPinChange] = {}
        self._active_batches: dict[int, _ActiveBatchState] = {}
        self._run_id = uuid4().hex
        self._sweeper: asyncio.Task | None = None
        self._deadlines: dict[
            int, tuple[datetime, asyncio.TimerHandle, str | None]
        ] = {}
        self._reapers: set[asyncio.Task] = set()
        self._validation_slots = {
            ch: asyncio.Semaphore(16) for ch in (*KNOWN_CHANNELS, None)
        }
        # A second check after a delayed grant owns a transport slot.
        self._final_checks = {ch: asyncio.Semaphore(2) for ch in KNOWN_CHANNELS}
        self._preparation_slots = asyncio.Semaphore(16)
        self._preparation_changed = asyncio.Event()
        # No single class of renders (including dual-channel messages) may
        # consume the entire shared preparation budget.
        self._channel_preparation = {
            ch: asyncio.Semaphore(15) for ch in (*KNOWN_CHANNELS, None)
        }
        self._check_waiters: dict[asyncio.Task, int] = {}
        self._check_started: dict[asyncio.Task, float] = {}

        self._closing = False
        self._last_interval_warning: float | None = None
        self._approval_lock = asyncio.Lock()
        self._checks: dict[tuple[int, int, int, str | None], asyncio.Task] = {}
        # Leave room for a healthy peer even when a channel stops replying.
        self._channel_network = {ch: asyncio.Semaphore(15) for ch in KNOWN_CHANNELS}
        self._network = asyncio.Semaphore(16)
        self._network_turn = asyncio.Lock()
        self._validated_turn = asyncio.Lock()
        self._uploads = asyncio.Semaphore(16)
        self._role_queries = asyncio.Semaphore(16)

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
        if self.get_handler(source_plugin) is not handler:
            self._handlers[source_plugin] = _HandlerRegistration(handler)

    def unregister_handler(self, source_plugin: str) -> None:
        self._handlers.pop(source_plugin, None)

    def get_handler(self, source_plugin: str) -> Optional[PushPluginHandler]:
        registration = self._handlers.get(source_plugin)
        return registration.handler if registration else None

    async def on_channel_disconnected(self, channel: str) -> None:
        """Stop waiting/sending on *channel* immediately for all active batches."""
        for active in list(self._active_batches.values()):
            ev = active.channel_abort_events.get(channel)
            if ev is not None:
                ev.set()
                active.check_initial_channels()

    def _resolve_interval(self, interval_seconds: Optional[int]) -> int:
        if interval_seconds is not None:
            return validate_push_target_interval(interval_seconds)
        try:
            from shared.config.service import get_config_service

            snap = get_config_service().get_snapshot()
            interval = validate_push_target_interval(
                int(snap.push_target_interval_seconds)
            )
        except Exception as exc:
            now = monotonic()
            if (
                self._last_interval_warning is None
                or now - self._last_interval_warning >= _INTERVAL_WARNING_PERIOD
            ):
                self._last_interval_warning = now
                logger.warning(
                    "读取推送目标间隔失败（{}），回退到默认值 {} 秒",
                    type(exc).__name__,
                    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
                )
            return DEFAULT_PUSH_TARGET_INTERVAL_SECONDS
        if self._last_interval_warning is not None:
            self._last_interval_warning = None
            logger.info("推送目标间隔读取已恢复，当前为 {} 秒", interval)
        return interval

    def _epochs(self) -> dict[str, int]:
        return {
            name: state.epoch
            for name, state in self.channel_service.snapshot_all().items()
            if state.available
        }

    async def begin_collection(
        self, source_plugin: str, source_key: str, groups, users
    ) -> CollectionContext:
        """Capture once, before the first source await, never at page completion."""
        started = utcnow()
        epochs = tuple(self._epochs().items())
        scope = await capture_subscriptions(source_plugin, source_key, groups, users)
        return CollectionContext(
            self._run_id,
            source_plugin,
            source_key,
            started,
            epochs,
            tuple(scope.items()),
        )

    def start(self) -> None:
        """Only started by the ready hook, after old plans have been recovered."""
        if not self._closing and (not self._sweeper or self._sweeper.done()):
            self._sweeper = asyncio.create_task(self._sweep(), name="push-reconcile")

    async def _sweep(self) -> None:
        failures = 0
        first_failure = last_warning = 0.0
        while not self._closing:
            try:
                failure = await self.reconcile()
            except Exception as exc:
                failure = type(exc).__name__
                if not failures:
                    logger.opt(exception=True).warning("无法检查未结推送任务，稍后重试")
            else:
                if failure and not failures:
                    logger.warning("未结推送任务巡检异常，{}，稍后重试", failure)
            if failure:
                failures += 1
                now = monotonic()
                if failures == 1:
                    first_failure = last_warning = now
                elif now - last_warning >= _SWEEP_WARNING_INTERVAL:
                    last_warning = now
                    logger.warning(
                        "未结推送任务巡检连续失败 {} 次，最近一轮为 {}",
                        failures,
                        failure,
                    )
            else:
                if failures:
                    logger.info(
                        "未结推送任务巡检已恢复，此前连续失败 {} 次，持续 {:.0f} 秒",
                        failures,
                        monotonic() - first_failure,
                    )
                    failures = 0
            await asyncio.sleep(3)

    async def restore_deadlines(
        self, session: AsyncSession, *, sweeping: bool = False
    ) -> None:
        """Republish committed cutoffs even if the original commit reply was lost."""
        job = PushDispatchJob
        rows = await session.execute(
            select(job.batch_id, job.auto_deadline_at).where(
                job.run_id == self._run_id,
                job.phase.in_((outbox.READY, outbox.CLAIMED)),
                job.auto_deadline_at.is_not(None),
            )
        )
        deadlines = {}
        for bid, deadline in rows:
            if sweeping:
                # 到期任务由本轮 due_jobs 按回执租约回收，避免再启动零延时回收。
                # 活跃执行者仍需独立记录截止，不能接管尚在等待的回执。
                active = self._active_batches.get(bid)
                if not (active and active.claim) and ensure_utc(deadline) <= utcnow():
                    continue
            deadlines[bid] = deadline
        self.tighten_deadlines(deadlines)

    def _cancel_deadline(self, bid):
        timer = self._deadlines.pop(bid, None)
        if timer:
            timer[1].cancel()

    def tighten_deadlines(
        self, deadlines: dict[int, datetime], *, ticket: str | None = None
    ) -> None:
        """Publish committed limits before another submission can run."""
        if self._closing:
            return
        for bid, deadline in deadlines.items():
            deadline = ensure_utc(deadline)
            if deadline is None:
                continue
            deadline = effective_deadline(bid, deadline)
            active = self._active_batches.get(bid)
            if active is not None:
                if active.auto_deadline_at is not None:
                    deadline = min(deadline, active.auto_deadline_at)
                active.auto_deadline_at = deadline
                check_deadline(active)
            current = self._deadlines.get(bid)
            if current and current[0] <= deadline and ticket in (None, current[2]):
                continue
            owner = ticket or (current[2] if current else None)
            self._cancel_deadline(bid)
            timer = asyncio.get_running_loop().call_later(
                max(0, (deadline - utcnow()).total_seconds()),
                self._deadline_due,
                bid,
                owner,
            )
            self._deadlines[bid] = deadline, timer, owner

    def _deadline_due(self, bid, ticket=None):
        current = self._deadlines.get(bid)
        if current is None or current[2] != ticket:
            return
        deadline, _, _ = self._deadlines.pop(bid)
        if deadline > utcnow():
            # Event-loop timers are monotonic. Check wall time again on wake.
            self.tighten_deadlines({bid: deadline}, ticket=ticket)
            return
        active = self._active_batches.get(bid)
        if active is not None:
            check_deadline(active)
        if active and active.claim and active.deadline_reached.is_set():
            # A submitted request may take much longer than the remaining
            # deadline. Save the observation without taking over its receipt.
            work = self._record_deadline(active.claim, deadline)
        else:
            work = self._recover_due(bid)
        task = asyncio.create_task(work, name=f"push-timeout-{bid}")
        self._reapers.add(task)
        task.add_done_callback(self._reapers.discard)

    async def _record_deadline(self, claim: outbox.Claim, deadline: datetime) -> None:
        try:
            async with self.session() as db, db.begin():
                if await outbox.lock_claim(db, claim.batch_id, claim.token):
                    await record_stop(
                        db,
                        claim.batch_id,
                        "deadline",
                        now=deadline,
                        channel_service=self.channel_service,
                    )
        except Exception:
            logger.opt(exception=True).warning(
                "记录批次 {} 截止失败，结算时重试", claim.batch_id
            )

    async def _recover_due(self, bid, *, shutdown=False, summarize=False) -> str | None:
        try:
            # Recovery revokes the old worker, which can cancel its own last
            # read. Finish the local settlement transaction before propagating it.
            await finish_handoff(
                self._finalize_orphaned_aborted_batch(bid, staged_only=shutdown)
            )
        except Exception as exc:
            if summarize:
                return type(exc).__name__
            logger.opt(exception=True).warning(
                "回收推送批次 {} 失败，保留待后续恢复", bid
            )
        return None

    def awaiting_predecessor(self, now: datetime):
        """Read-only SQL predicate for the current run's ordered handoffs."""
        return (
            outbox.predecessor_query(PushBatch.id, now, run_id=self._run_id)
            .correlate(PushBatch)
            .exists()
        )

    async def reconcile(self, *, shutdown=False) -> str | None:
        """Return a bounded failure summary, without stopping at the first bad batch."""
        # A missed handoff is not permission to send history. A ready job
        # whose ticket was never presented is returned to manual review.
        # Advance even when one row cannot settle. Stop at this pass's high
        # water mark so new work cannot keep a shutdown scan open indefinitely.
        after = 0
        failures = 0
        async with self.session() as db:
            if not shutdown:
                await self.restore_deadlines(db, sweeping=True)
            last = await db.scalar(select(func.max(PushDispatchJob.batch_id))) or 0
        summary = None
        try:
            while after < last:
                async with self.session() as db:
                    due = await outbox.due_jobs(
                        db, self._run_id, shutdown=shutdown, after_id=after
                    )
                if not due:
                    break
                for bid in due:
                    if bid > last:
                        break
                    error = await self._recover_due(
                        bid, shutdown=shutdown, summarize=True
                    )
                    if error:
                        failures += 1
                        summary = f"{failures} 个批次回收失败，最近失败的是批次 {bid}（{error}）"
                after = due[-1]
        except (Exception, asyncio.CancelledError) as exc:
            if not summary:
                raise
            summary += f"，后续扫描中断（{type(exc).__name__}）"
            # A cancelled or closing scan has no next sweep to report its progress.
            if shutdown or isinstance(exc, asyncio.CancelledError):
                logger.warning("{}，保留待后续恢复", summary)
                raise

        if shutdown and summary:
            logger.warning("关闭时{}，保留待后续恢复", summary)
        return summary

    async def _finalize_orphaned_aborted_batch(
        self, batch_id, *, staged_only=False, local_only=True
    ):
        async with self.session() as db, db.begin():
            active = self._active_batches.get(batch_id)
            token = None
            if active and active.claim and active.task and not active.task.done():
                check_deadline(active)
                token = active.claim.token
            claim = await outbox.take_for_recovery(
                db,
                batch_id,
                self._run_id,
                cancel_ready=staged_only,
                live_token=token,
                run_id=self._run_id if local_only else None,
            )
            if claim is not None:
                active = self._active_batches.get(batch_id)
                if active is not None:
                    active.abort_event.set()
                await self.store.recover_interrupted_items(
                    session=db,
                    batch_id=batch_id,
                    claim_token=claim.token,
                    channels_lost=active is not None and active.channels_lost,
                )
        if claim is not None:
            self._cancel_deadline(batch_id)

    async def stage_event(
        self,
        request: PushEnqueueRequest,
        *,
        session,
        auto_targets,
        interval_seconds=None,
        auto_rate_limit_enabled: bool | None = None,
        reopen_terminal=False,
        epochs=None,
        collection: CollectionContext | None = None,
    ) -> StagedEvent:
        from shared.config.service import get_config_service
        from shared.push.policy import read_policy, stricter_timeout

        # The policy lock can outlive a connection. Never promote a candidate
        # onto a replacement connection, even if the event clock is ahead.
        admission = {}
        if collection is not None:
            request = collection.bind(request)
            if collection.run_id == self._run_id:
                admission = dict(collection.epochs)
        if epochs is not None:
            admission = {
                ch: epoch for ch, epoch in admission.items() if epochs.get(ch) == epoch
            }
        # Previously queued work never receives a new online approval.
        auto_targets = (
            set() if legacy_request(request) else original_targets(auto_targets)
        )
        snapshot = await read_policy(session, lock=bool(auto_targets))
        config = get_config_service()
        config.observe_push_policy(snapshot)
        interval_seconds, auto_rate_limit_enabled = snapshot.automatic_rate(
            config.push_auto_interval,
            interval=self._resolve_interval(
                snapshot.push_target_interval_seconds
                if interval_seconds is None
                else interval_seconds
            ),
            enabled=auto_rate_limit_enabled,
        )

        # Source eligibility is an upper bound. A reconnect after polling or a
        # late render must never promote historical posts to automatic delivery.
        deadline = None
        if auto_targets:
            approved = set()
            reason = request.enqueue_reason
            # A pin can refer to a years-old post. Only a collected, current
            # observation can supply its clock, never a stored publication time.
            pin_observation = (
                request.event_type == EVENT_TYPE_PINNED
                and collection is not None
                and request.pin_round is not None
                and request.observed_at == collection.started_at
            )
            for target in request.targets:
                key = (target.target_type, target.target_id)
                if key not in auto_targets:
                    continue
                channel = target.resolved_channel()
                decision = self.channel_service.decide_for_channel(
                    channel,
                    collection.started_at if pin_observation else request.event_time,
                    event_time_reliable=pin_observation or request.event_time_reliable,
                )
                if (
                    decision.action == "auto"
                    and admission.get(channel)
                    == self.channel_service.get_state(channel).epoch
                ):
                    approved.add(key)
                elif not reason:
                    reason = decision.reason or REASON_OFFLINE_BACKLOG
            if approved and is_dynamic_post(request):
                # Committed limits apply immediately. A relaxation also requires
                # a successful reload, even if a callback failed after load().
                minutes = stricter_timeout(
                    config.push_active_timeout,
                    snapshot.dynamic_online_push_timeout_minutes,
                )
                deadline = online_deadline(request, minutes)
            if deadline is not None and utcnow() >= deadline:
                approved.clear()
                reason = reason or REASON_ONLINE_TIMEOUT
            auto_targets = approved
            if reason != request.enqueue_reason:
                request = replace(request, enqueue_reason=reason)
        staged = await approvals.stage_event(
            self.store,
            request,
            session=session,
            run_id=self._run_id,
            auto_targets=auto_targets,
            interval_seconds=interval_seconds,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
            auto_deadline_at=deadline,
            reopen_terminal=reopen_terminal,
            epochs=admission,
            closing=lambda: self._closing,
        )
        if staged.ticket:
            db = session.sync_session
            if not event.contains(db, "after_transaction_end", self._cursor_ended):
                event.listen(db, "after_transaction_end", self._cursor_ended)
            caller = asyncio.current_task()

            def publish():
                staged.committed.set()
                if self._closing or caller.cancelling():
                    db.info.setdefault(_STAGED_AUTO, []).append(
                        (self, staged.batch_id, staged.ticket)
                    )
                elif deadline is not None:
                    self.tighten_deadlines(
                        {staged.batch_id: deadline}, ticket=staged.ticket
                    )

            on_commit(session, publish)
        return staged

    @staticmethod
    def _cursor_ended(db, transaction):
        if transaction.parent is not None:
            return
        # Fast path only. A killed caller is also covered by the persisted deadline.
        late = db.info.pop(_STAGED_AUTO, ())
        if late:
            await_only(finish_handoff(PushDispatcher._return_unstarted(late)))

    @staticmethod
    async def _return_unstarted(late):
        for dispatcher, bid, ticket in late:
            try:
                # Nested rollbacks may reuse a numeric id. Match the ticket issued
                # by the original transaction, not an expired ORM object's identity.
                async with dispatcher.session() as db:
                    current = await db.scalar(
                        select(PushDispatchJob.claim_token).where(
                            PushDispatchJob.batch_id == bid,
                            PushDispatchJob.phase == outbox.READY,
                            PushDispatchJob.run_id == dispatcher._run_id,
                        )
                    )
                if current == ticket:
                    await dispatcher._finalize_orphaned_aborted_batch(
                        bid, staged_only=True
                    )
            except Exception:
                logger.opt(exception=True).warning("批次 {} 等待执行权巡检", bid)

    def start_auto(self, event: StagedEvent) -> asyncio.Task | None:
        timer = self._deadlines.get(event.batch_id)
        if (
            event.batch_id is None
            or not event.ticket
            or not event.committed.is_set()
            or (timer and timer[2] not in (None, event.ticket))
        ):
            return None
        return self._launch(event.batch_id, event.ticket, automatic=True)

    async def release_items(
        self,
        item_ids: list[int],
        *,
        actor="admin",
        at_all=False,
        interval_seconds=None,
        wait_for_completion=False,
        expected_versions=None,
        expected_interval_seconds=None,
        command_id=None,
        allow_uncertain=False,
        require_handler: bool = False,
    ) -> ReleaseBatchResult:
        if not item_ids or (self._closing and not command_id):
            return approvals.closed_result(
                list(dict.fromkeys(item_ids)),
                self._resolve_interval(interval_seconds),
                at_all,
            )

        async def approve():
            async with self._approval_lock:
                result = await approvals.approve_release(
                    self.store,
                    self.session,
                    item_ids,
                    run_id=self._run_id,
                    actor=actor,
                    at_all=at_all,
                    interval_seconds=interval_seconds,
                    resolve_interval=self._resolve_interval,
                    expected_versions=expected_versions,
                    expected_interval_seconds=expected_interval_seconds,
                    command_id=command_id,
                    allow_uncertain=allow_uncertain,
                    handler_available=(
                        lambda plugin: self.get_handler(plugin) is not None
                    )
                    if require_handler
                    else None,
                    epochs=self._epochs(),
                    closing=lambda: self._closing,
                )
                if result.ticket:
                    if self._closing:
                        # A COMMIT reply can arrive after the shutdown scan.
                        await self._return_unstarted(
                            [(self, result.batch_id, result.ticket)]
                        )
                    else:
                        self._launch(result.batch_id, result.ticket, automatic=False)
                return replace(result, ticket=None)

        result = await finish_handoff(approve())
        if wait_for_completion and result.batch_id is not None:
            await self.wait_for_batch(result.batch_id)
            batch = await self.get_batch(result.batch_id)
            if batch:
                result = replace(result, batch_status=batch.status)
        return result

    def _launch(self, bid, ticket, *, automatic):
        existing = self._active_batches.get(bid)
        if existing and existing.task:
            return existing.task
        active = _ActiveBatchState(
            bid,
            asyncio.Event(),
            {ch: asyncio.Event() for ch in KNOWN_CHANNELS},
            automatic=automatic,
        )
        self._active_batches[bid] = active
        task = asyncio.create_task(
            self._run_batch(active, ticket), name=f"push-batch-{bid}", eager_start=True
        )
        active.task = task
        return task

    async def _claim_plan(self, active, ticket):
        """Both trigger modes take one durable job, never a list from a caller."""
        await wait_pending_abort(active.batch_id)
        if not ticket or self._closing or active.abort_event.is_set():
            return None
        bid = active.batch_id
        async with self.session() as db, self.store.worker_transaction(db):
            claim = await outbox.take_job(
                db, bid, self._run_id, self._run_id, ticket=ticket
            )
            if not claim:
                if active.automatic and await db.scalar(
                    select(PushDispatchJob.batch_id).where(
                        PushDispatchJob.batch_id == bid,
                        PushDispatchJob.phase == outbox.READY,
                        PushDispatchJob.run_id == self._run_id,
                        PushDispatchJob.claim_token == ticket,
                        PushDispatchJob.auto_deadline_at <= outbox.utcnow(),
                    )
                ):
                    active.deadline_reached.set()
                return None
            active.claim = claim
        # Do not hold the writer lock while reading the immutable plan.
        if claim.auto_deadline_at is not None:
            self.tighten_deadlines({bid: claim.auto_deadline_at}, ticket=ticket)

        async def read():
            # Arm cancellation before fetching items. Include disconnects during
            # approval or claim, even if the same channel is already online again.
            async with self.session() as db:
                channels = (
                    await db.execute(outbox.plan_channels(bid).distinct())
                ).all()
            for channel, epoch in channels:
                active.initial_channels.add(channel)
                state = self.channel_service.get_state(channel)
                if not state.available or state.epoch != epoch:
                    active.channel_abort_events[channel].set()
            active.check_initial_channels()
            if active.abort_event.is_set():
                raise DispatchAbortedError("批次或通道已中止")
            return await self._read_plan(active)

        return await wait_with_abort(
            read, (active.abort_event, active.deadline_reached)
        )

    async def _read_plan(self, active):
        bid = active.batch_id
        async with self.session() as db:
            job = await db.get(PushDispatchJob, bid)
            batch = await db.get(PushBatch, bid)
            ids = await outbox.plan_items(db, bid)
            if len(ids) != batch.total_items or not ids:
                raise RuntimeError("投递计划成员不完整")
            active.automatic = batch.trigger_mode == TRIGGER_MODE_AUTO
            active.auto_rate_limit_enabled = job.auto_rate_limit_enabled
            if job.auto_deadline_at is not None:
                self.tighten_deadlines({bid: job.auto_deadline_at})
            return ids, batch.created_by, batch.at_all, batch.interval_seconds

    async def _heartbeat(self, active):
        while True:
            await asyncio.sleep(outbox.LEASE.total_seconds() / 3)
            if active.channels_lost:
                return
            try:
                async with self.session() as db, self.store.worker_transaction(db):
                    live = await outbox.renew(db, active.claim)
                    abort = await db.scalar(
                        select(PushBatch.abort_requested).where(
                            PushBatch.id == active.batch_id
                        )
                    )
                if live:
                    active.claim = live
                    if live.auto_deadline_at is not None:
                        self.tighten_deadlines({active.batch_id: live.auto_deadline_at})
                    if abort:
                        # Stop new submissions while retaining ownership of actual
                        # requests until their receipt or shutdown timeout.
                        active.abort_event.set()
                    continue
            except Exception:
                logger.opt(exception=True).warning(
                    "推送批次 {} 续期失败，停止提交", active.batch_id
                )
            active.abort_event.set()
            return

    async def _release(self, active, *, recover):
        if active.claim:
            async with self.session() as db, db.begin():
                await outbox.retire_claim(db, active.claim)
        if recover:
            await self._finalize_orphaned_aborted_batch(
                active.batch_id, staged_only=True
            )

    async def _release_after_batch(self, active):
        # 在交接任务内处理释放失败，避免覆盖等待事务结束期间收到的取消。
        try:
            await self._release(active, recover=not active.initialized)
        except Exception as exc:
            logger.warning(
                "推送批次 {} 释放执行权阶段失败（{}），等待后续恢复",
                active.batch_id,
                type(exc).__name__,
            )

    async def _run_batch(self, active, ticket):
        heartbeat = None
        complete = False
        try:
            params = await finish_handoff(self._claim_plan(active, ticket))
            if params is None:
                if self._closing or active.abort_event.is_set():
                    await self._finalize_orphaned_aborted_batch(
                        active.batch_id, staged_only=True
                    )
                elif active.deadline_reached.is_set():
                    await self._recover_due(active.batch_id)
                return
            if self._closing:
                active.abort_event.set()
            heartbeat = asyncio.create_task(
                self._heartbeat(active), name=f"push-lease-{active.batch_id}"
            )
            with outbox.executing(active.claim):
                execution = BatchExecution(self, active, *params)
                await execution.run()
                complete = not execution.deferred
        except DispatchAbortedError:
            # Initialization was read-only. Recover the entire persisted plan
            # without repeating the blocked read or auditing a partial target list.
            pass
        except Exception:
            logger.opt(exception=True).error("推送批次 {} 等待恢复", active.batch_id)
        finally:
            if active.claim:
                self._cancel_deadline(active.batch_id)
            if heartbeat:
                heartbeat.cancel()
            try:
                if not complete and active.claim:
                    await finish_handoff(self._release_after_batch(active))
            finally:
                self._active_batches.pop(active.batch_id, None)
                if heartbeat:
                    await asyncio.gather(heartbeat, return_exceptions=True)

    async def abort_batch(
        self, batch_id: int, *, actor="admin", wait_for_completion: bool = True
    ) -> Optional[PushBatch]:
        """Stop submission durably. Only local callers normally wait for receipts."""
        requested_at = utcnow()

        async def request():
            async with self.session() as db, db.begin():
                # Take locks in claim order. An unclaimed job can be swept
                # immediately. Never shorten the lease of a live receipt owner.
                await db.execute(
                    update(PushDispatchJob)
                    .where(
                        PushDispatchJob.batch_id == batch_id,
                        PushDispatchJob.phase == outbox.READY,
                        exists().where(
                            PushBatch.id == batch_id,
                            PushBatch.status == BATCH_STATUS_RUNNING,
                            PushBatch.abort_requested.is_(False),
                        ),
                    )
                    .values(expires_at=utcnow())
                )
                changed = await db.execute(
                    update(PushBatch)
                    .where(
                        PushBatch.id == batch_id,
                        PushBatch.status == BATCH_STATUS_RUNNING,
                        PushBatch.abort_requested.is_(False),
                    )
                    .values(
                        abort_requested=True,
                        error=f"{actor or 'admin'} 已请求中止",
                        updated_at=utcnow(),
                    )
                )
                # Repeated requests still drain the same outstanding receipts.
                if not changed.rowcount and not await db.scalar(
                    select(PushBatch.abort_requested).where(
                        PushBatch.id == batch_id,
                        PushBatch.status == BATCH_STATUS_RUNNING,
                    )
                ):
                    return False
                await record_batch_abort(
                    db, batch_id, requested_at, channel_service=self.channel_service
                )
                if await db.get(PushDispatchJob, batch_id) is None:
                    # Legacy empty plans have no worker or receipts to drain.
                    await db.execute(
                        update(PushBatch)
                        .where(PushBatch.id == batch_id, PushBatch.total_items == 0)
                        .values(status="aborted", finished_at=utcnow())
                    )
            active = self._active_batches.get(batch_id)
            if active:
                active.abort_event.set()
            return True

        # A pending request blocks submission. Only a committed abort can
        # stop the worker, including one still waiting to claim its job.
        with pending_abort(batch_id):
            accepted = await finish_handoff(request())
        if accepted and wait_for_completion:
            await self.wait_for_batch(batch_id)
            # The abort is durable. Retry only the idempotent recovery of an
            # orphan, which rechecks job ownership in a fresh transaction.
            await retry_transaction(
                lambda: self._finalize_orphaned_aborted_batch(
                    batch_id, staged_only=True, local_only=False
                ),
                retryable=sqlite_contention,
            )
        return await self.get_batch(batch_id)

    async def wait_for_batch(self, batch_id: int) -> None:
        active = self._active_batches.get(batch_id)
        if active and active.task:
            await asyncio.shield(asyncio.gather(active.task, return_exceptions=True))

    def stop_delivery(self) -> None:
        """Synchronously retire this runtime. Only a fresh runtime may resume."""
        self._closing = True
        for entry in self._active_batches.values():
            entry.abort_event.set()
        for bid in list(self._deadlines):
            self._cancel_deadline(bid)

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, timeout)
        self.stop_delivery()
        if self._reapers:
            await asyncio.gather(*self._reapers, return_exceptions=True)
        if self._sweeper:
            self._sweeper.cancel()
            await asyncio.gather(self._sweeper, return_exceptions=True)
        # A slow approval and outstanding protocol receipts share one deadline.
        # Only time out the lock waiter, never cancel an ambiguous COMMIT.
        try:
            async with asyncio.timeout_at(deadline), self._approval_lock:
                pass
        except TimeoutError:
            pass
        tasks = [a.task for a in self._active_batches.values() if a.task]
        if tasks:
            _, pending = await asyncio.wait(
                tasks, timeout=max(0, deadline - loop.time())
            )
            for task in pending:
                if not task.cancelling():
                    task.cancel()
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
        checks = list(self._checks.values())
        for task in checks:
            task.cancel()
        await asyncio.gather(*checks, return_exceptions=True)
        await self.reconcile(shutdown=True)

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
        before_id: Optional[int] = None,
        limit: int = 20,
    ) -> list[PushBatch]:
        async with get_session() as session:
            stmt = (
                select(PushBatch)
                .where(PushBatch.trigger_mode == TRIGGER_MODE_MANUAL)
                .order_by(PushBatch.id.desc())
                .limit(max(1, min(100, limit)))
            )
            if status:
                stmt = stmt.where(PushBatch.status == status)
            if before_id is not None:
                stmt = stmt.where(PushBatch.id < before_id)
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
        session: AsyncSession | None = None,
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
        if queue_item_id is None and event_id:
            conditions.append(PushDeliveryRecord.event_id == event_id.strip())
        if search:
            keyword = search.strip()
            conditions.append(
                or_(
                    PushDeliveryRecord.source_name.icontains(keyword, autoescape=True),
                    PushDeliveryRecord.source_key.icontains(keyword, autoescape=True),
                    PushDeliveryRecord.summary.icontains(keyword, autoescape=True),
                )
            )
        if start_time is not None:
            conditions.append(PushDeliveryRecord.created_at >= ensure_utc(start_time))
        if end_time is not None:
            conditions.append(PushDeliveryRecord.created_at <= ensure_utc(end_time))

        async with get_session() if session is None else nullcontext(session) as db:
            if queue_item_id is not None:
                conditions.append(await _item_records(db, queue_item_id, event_id))
            order = (PushDeliveryRecord.created_at.desc(), PushDeliveryRecord.id.desc())
            stmt = (
                select_counted_page(
                    PushDeliveryRecord, conditions, order, page, page_size
                )
                .add_columns(PushQueueItem.status)
                .outerjoin(
                    PushQueueItem,
                    PushDeliveryRecord.queue_item_id == PushQueueItem.id,
                )
            )
            online = [
                key
                for key, state in self.channel_service.snapshot_all().items()
                if state.available
            ]
            target = PushQueueTarget
            available = exists().where(
                target.item_id == PushQueueItem.id,
                target.channel.in_(online),
                target.status.in_(SENDABLE_TARGET_STATUSES),
                target.owner_batch_id.is_(None),
                target.in_flight_part.is_(None),
            )
            stmt = stmt.options(
                with_expression(
                    PushDeliveryRecord.queue_item_version, PushQueueItem.version
                ),
                with_expression(PushDeliveryRecord.has_available_target, available),
            )
            if queue_item_id is None:
                # Detail already has the snapshot. For a history page, capture
                # pending content in this same read, then check files off-loop.
                stmt = stmt.options(
                    with_expression(
                        PushDeliveryRecord.pending_payload,
                        case(
                            (
                                PushQueueItem.status == QUEUE_STATUS_PENDING,
                                PushQueueItem.payload_json,
                            )
                        ),
                    )
                )
            rows = (await db.execute(stmt)).all()
            total = rows[0].total
            result: list[tuple[PushDeliveryRecord, Optional[str]]] = []
            for rec, _, item_status in rows:
                if rec is not None:
                    if session is None:
                        db.expunge(rec)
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
