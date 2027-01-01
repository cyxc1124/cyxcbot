"""Cross-plugin per-target rate limiter with auto-push priority and abort support.

Key invariants (#458):
- Shared clock per ``(channel, target_type, target_id)`` across dynamic, live,
  and X monitors as well as across manual release batches.
- Manual batch releases ALWAYS enforce a positive interval (>= 1s, default 15s).
- Auto-pushes obey the interval when ``auto_rate_limit_enabled`` is True OR when
  interleaved with a manual release on the same target.
- The first automatic waiter gets priority over queued manual releases.
  Alternate while both queues have work, preserving FIFO order within each.
- Intervals are measured from actual send completion time (no catch-up bursts).
- Different targets are fully independent and never block each other or polling.
- Command and link parser replies share only the QQ protocol minimum. Their
  completion times never advance the business interval or overwrite a manual deadline.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Optional

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import exists, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from shared.adapter.ids import normalize_target_id
from shared.db.defaults import utcnow
from shared.db.models import PushQueueTarget, PushTargetClock
from shared.push.settings import DEFAULT_PUSH_TARGET_INTERVAL_SECONDS
from shared.push.tasks import finish_handoff, retry_transaction, sqlite_contention
from shared.push.types import CHANNEL_OFFICIAL_QQ, ensure_utc

TargetKey = tuple[str, str, str]  # (channel, target_type, target_id)
SendMode = Literal["auto", "manual"]
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


# Separate rows in the same clock table keep the business deadline intact.
_OFFICIAL_REPLY_CLOCK = "official_qq_reply"
_REPLY_WARNING_INTERVAL = 60.0


@dataclass(frozen=True)
class _ReplyWriteFailures:
    count: int
    last_warning: float


class DispatchAbortedError(RuntimeError):
    """Raised when a queued rate-limit wait is cancelled by batch abort or channel offline."""


async def wait_with_abort[T](
    wait: Callable[[], Awaitable[T]], abort_events: tuple[asyncio.Event, ...]
) -> T:
    """Race a wait against shutdown and channel loss, including simultaneous wakeups."""
    if any(ev.is_set() for ev in abort_events):
        raise DispatchAbortedError("发送等待已中止")
    if not abort_events:
        return await wait()
    pending = asyncio.ensure_future(wait())
    tasks = [pending, *(asyncio.create_task(ev.wait()) for ev in abort_events)]
    try:
        finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if any(ev.is_set() for ev in abort_events):
        raise DispatchAbortedError("发送等待已中止")
    for signal in finished:
        if signal is not pending:
            # Propagate errors from a failed event waiter. The cancelled
            # operation itself would only report CancelledError.
            signal.result()
            raise DispatchAbortedError("发送等待已中止")
    return pending.result()


@dataclass
class _TargetClockState:
    last_sent_at: Optional[float] = None
    last_reply_at: float | None = None
    manual_deadline: Optional[float] = None
    busy: bool = False
    manual_intervals: list[float] = field(default_factory=list)
    # Only the current owner can be sleeping on a queued manual interval.
    interval_removed: asyncio.Event | None = None
    waiters: dict[SendMode, deque[asyncio.Event]] = field(default_factory=dict)
    next_mode: SendMode = "auto"


@dataclass
class SlotLease:
    """Keep one target exclusive while spacing each actual request independently."""

    limiter: TargetRateLimiter
    key: TargetKey
    state: _TargetClockState
    mode: SendMode
    interval_seconds: float
    auto_rate_limit_enabled: bool
    abort_events: tuple[asyncio.Event, ...]
    session: SessionFactory | None
    # Only active automatic sends consult the live floor. A relaxation can
    # never reduce the immutable interval already approved for this lease.
    live_interval: Callable[[], float] | None = None
    interval_changed: Callable[[], asyncio.Event] | None = None
    _sent: bool = False
    _waited_until: float = float("-inf")

    @property
    def sent(self) -> bool:
        return self._sent

    def mark_sent(self) -> None:
        """Advance the clock at actual transport handoff, even for uncertain receipts."""
        self._sent = True
        self._waited_until = float("-inf")
        self.state.last_sent_at = self.limiter._clock()
        self.state.manual_deadline = (
            self.state.last_sent_at + self.interval_seconds
            if self.mode == "manual"
            else None
        )

    def capture_attempt(self) -> PushTargetClock:
        """Freeze handoff time once, even if saving the receipt takes several transactions."""
        self.mark_sent()
        now = self.limiter._wall_clock()
        channel, target_type, target_id = self.key
        return PushTargetClock(
            channel=channel,
            target_type=target_type,
            target_id=target_id,
            last_sent_at=now,
            manual_deadline=now + timedelta(seconds=self.interval_seconds)
            if self.mode == "manual"
            else None,
        )

    async def record_attempt(self, db: AsyncSession | None = None) -> None:
        row = self.capture_attempt()
        if db is not None:
            await db.merge(row)
        elif self.session is not None:
            async with self.session() as session, session.begin():
                await session.merge(row)

    async def restore(self) -> None:
        # Only wall time survives restart. Use monotonic elapsed time within a process.
        if self.session is None or self.state.last_sent_at is not None:
            return
        session = self.session

        async def read():
            if any(signal.is_set() for signal in self.abort_events):
                raise DispatchAbortedError("恢复发送间隔时已中止")
            await finish_handoff(self._read_clocks(session))

        await retry_transaction(read, retryable=sqlite_contention)

    async def _read_clocks(self, session: SessionFactory) -> None:
        async with session() as db:
            if self.key[0] == CHANNEL_OFFICIAL_QQ:
                reply = await db.get(
                    PushTargetClock, (_OFFICIAL_REPLY_CLOCK, *self.key[1:])
                )
                if reply is not None:
                    self.state.last_reply_at = self.limiter._restore_monotonic(
                        reply.last_sent_at
                    )
            saved = await db.get(PushTargetClock, self.key)
            if saved is None:
                return
            self.restore_sent(saved)

    def restore_sent(self, saved: PushTargetClock) -> None:
        last = ensure_utc(saved.last_sent_at)
        self.state.last_sent_at = self.limiter._restore_monotonic(last)
        if saved.manual_deadline is not None:
            gap = (ensure_utc(saved.manual_deadline) - last).total_seconds()
            self.state.manual_deadline = self.state.last_sent_at + gap

    def remaining_wait(self) -> float:
        gap = self.limiter._effective_interval(
            self.state,
            mode=self.mode,
            interval_seconds=self.interval_seconds,
            auto_rate_limit_enabled=self.auto_rate_limit_enabled,
        )
        if self.live_interval is not None:
            gap = max(gap, self.live_interval())
        now = max(self._waited_until, self.limiter._clock())
        remaining = 0.0
        if self.key[0] == CHANNEL_OFFICIAL_QQ:
            # The adapter's in-process clock is empty immediately after a restart.
            from shared.adapter.outbound import _OFFICIAL_MIN_INTERVAL

            gap = max(gap, _OFFICIAL_MIN_INTERVAL)
            if self.state.last_reply_at is not None:
                remaining = max(
                    0.0, self.state.last_reply_at + _OFFICIAL_MIN_INTERVAL - now
                )
        if gap > 0 and self.state.last_sent_at is not None:
            remaining = max(remaining, self.state.last_sent_at + gap - now)
        return remaining

    async def wait(self, delay: float = 0.0) -> None:
        # A cancelled queued manual send can shorten the business interval,
        # but never the transport backoff or a completed send's deadline.
        not_before = max(self._waited_until, self.limiter._clock()) + delay
        while True:
            # Subscribe before sampling the interval. A publication sets the
            # previous event, so a change just before sleeping cannot be lost.
            changed = self.interval_changed() if self.interval_changed else None
            now = max(self._waited_until, self.limiter._clock())
            remaining = max(not_before - now, self.remaining_wait())
            if remaining <= 0:
                break
            events = self.abort_events
            if changed is not None:
                events = (*events, changed)
            if len(self.state.manual_intervals) > int(self.mode == "manual"):
                self.state.interval_removed = asyncio.Event()
                events = (*events, self.state.interval_removed)
            try:
                await self.limiter._sleep_with_abort(remaining, events)
            except DispatchAbortedError:
                if any(ev.is_set() for ev in self.abort_events):
                    raise
                # A policy publication or a removed manual waiter only
                # invalidates the old deadline. No time credit for this wake.
                continue
            finally:
                self.state.interval_removed = None
            # Injected clocks need not advance when a sleep completes.
            self._waited_until = now + remaining
        if any(ev.is_set() for ev in self.abort_events):
            raise DispatchAbortedError("发送已中止")


class TargetRateLimiter:
    """Per-target cross-plugin send rate limiter."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._targets: dict[TargetKey, _TargetClockState] = {}
        self._reply_db_retry_at = 0.0
        self._reply_write_failures: _ReplyWriteFailures | None = None

    def reset(self) -> None:
        """Clear all target clocks (primarily for tests)."""
        self._targets.clear()
        self._reply_db_retry_at = 0.0
        self._reply_write_failures = None

    def _state_for(self, key: TargetKey) -> _TargetClockState:
        state = self._targets.get(key)
        if state is None:
            state = _TargetClockState()
            self._targets[key] = state
        return state

    async def prioritize_ready(
        self,
        keys: list[TargetKey],
        session: SessionFactory,
        *,
        mode: SendMode,
        interval_seconds: float,
        auto_rate_limit_enabled: bool,
        live_interval: Callable[[], float] | None,
    ) -> None:
        """Preview cold clocks for large batches without taking or modifying leases."""
        cold = []
        for key in keys:
            state = self._targets.get(key)
            if state is None or (not state.busy and state.last_sent_at is None):
                cold.append(key)
                if key[0] == CHANNEL_OFFICIAL_QQ:
                    cold.append((_OFFICIAL_REPLY_CLOCK, *key[1:]))
        saved = {}
        if cold:
            c = PushTargetClock
            async with session() as db:
                for start in range(0, len(cold), 300):
                    rows = await db.scalars(
                        select(c).where(
                            tuple_(c.channel, c.target_type, c.target_id).in_(
                                cold[start : start + 300]
                            )
                        )
                    )
                    for row in rows:
                        saved[row.channel, row.target_type, row.target_id] = row

        def delay(key):
            state = self._targets.get(key)
            if state and state.busy:
                return float("inf")
            if state is None or state.last_sent_at is None:
                state = _TargetClockState()
                if key[0] == CHANNEL_OFFICIAL_QQ:
                    reply = saved.get((_OFFICIAL_REPLY_CLOCK, *key[1:]))
                    if reply is not None:
                        state.last_reply_at = self._restore_monotonic(
                            reply.last_sent_at
                        )
            preview = SlotLease(
                self,
                key,
                state,
                mode,
                interval_seconds,
                auto_rate_limit_enabled,
                (),
                None,
                live_interval,
            )
            if state.last_sent_at is None and key in saved:
                preview.restore_sent(saved[key])
            return preview.remaining_wait()

        keys.sort(key=delay)

    def last_sent_at(
        self, channel: str, target_type: str, target_id: str
    ) -> Optional[float]:
        state = self._targets.get(
            (channel, target_type, normalize_target_id(target_id))
        )
        return state.last_sent_at if state else None

    def _restore_monotonic(self, when: datetime) -> float:
        elapsed = max(0.0, (self._wall_clock() - ensure_utc(when)).total_seconds())
        return self._clock() - elapsed

    async def official_reply_delay(
        self, target_type: str, target_id: str, interval: float
    ) -> float:
        """Check both previous-process clocks, even before interrupted jobs are settled."""
        if self._clock() < self._reply_db_retry_at:
            return interval
        target_id = normalize_target_id(target_id)
        state = self._targets.get((CHANNEL_OFFICIAL_QQ, target_type, target_id))
        t = PushQueueTarget
        c = PushTargetClock
        # An active local lease can reserve before it acquires the adapter lock.
        # That reservation is still revocable. Only startup orphans need protection.
        pending = exists().where(
            t.channel == CHANNEL_OFFICIAL_QQ,
            t.target_type == target_type,
            t.target_id == target_id,
            t.in_flight_part.is_not(None),
        )
        try:
            async with get_session() as db:
                last, interrupted = (
                    await db.execute(
                        select(
                            func.max(c.last_sent_at),
                            False if state and state.busy else pending,
                        ).where(
                            c.channel.in_((CHANNEL_OFFICIAL_QQ, _OFFICIAL_REPLY_CLOCK)),
                            c.target_type == target_type,
                            c.target_id == target_id,
                        )
                    )
                ).one()
        except Exception:
            self._reply_db_retry_at = self._clock() + interval
            raise
        if interrupted:
            return interval
        if last is None:
            return 0.0
        return max(0.0, self._restore_monotonic(last) + interval - self._clock())

    async def record_official_reply(
        self, target_type: str, target_id: str, interval: float
    ) -> None:
        """Best effort only. A failed clock write must not cause a duplicate reply."""
        if self._clock() < self._reply_db_retry_at:
            return
        row = PushTargetClock(
            channel=_OFFICIAL_REPLY_CLOCK,
            target_type=target_type,
            target_id=normalize_target_id(target_id),
            last_sent_at=self._wall_clock(),
        )
        previous = self._reply_write_failures
        try:
            async with asyncio.timeout(interval), get_session() as db, db.begin():
                await db.merge(row)
        except Exception as exc:
            now = self._clock()
            self._reply_db_retry_at = now + interval
            current = self._reply_write_failures
            count = current.count + 1 if current else 1
            if current is None or now - current.last_warning >= _REPLY_WARNING_INTERVAL:
                self._reply_write_failures = _ReplyWriteFailures(count, now)
                logger.warning(
                    "官方 QQ 回复时钟暂时无法写入，累计失败 {} 次，最近原因={}，继续使用进程内协议间隔",
                    count,
                    type(exc).__name__,
                )
            else:
                self._reply_write_failures = _ReplyWriteFailures(
                    count, current.last_warning
                )
        else:
            # 其他目标可并发写入。旧事务迟到的成功不能清除期间发生的新故障。
            if previous is not None and self._reply_write_failures is previous:
                self._reply_write_failures = None
                logger.info(
                    "官方 QQ 回复时钟写入已恢复，此前累计失败 {} 次", previous.count
                )

    async def _sleep_with_abort(
        self,
        delay: float,
        abort_events: tuple[asyncio.Event, ...],
    ) -> None:
        if delay <= 0:
            return
        await wait_with_abort(lambda: self._sleep(delay), abort_events)

    async def _wait_for_turn(
        self,
        state: _TargetClockState,
        *,
        mode: SendMode,
        abort_events: tuple[asyncio.Event, ...],
    ) -> None:
        if not state.busy:
            state.busy = True
            return

        if any(ev.is_set() for ev in abort_events):
            raise DispatchAbortedError("发送队列已中止")

        ready = asyncio.Event()
        queue = state.waiters.setdefault(mode, deque())
        queue.append(ready)

        try:
            # Include waiter cleanup in the handoff. Cancellation during cleanup
            # must still pass the recipient turn on to the next waiter.
            await wait_with_abort(ready.wait, abort_events)
        except BaseException:
            if ready.is_set():
                self._release_turn(state)
            else:
                queue.remove(ready)
                if not queue:
                    del state.waiters[mode]
            raise

    @staticmethod
    def _release_turn(state: _TargetClockState) -> None:
        if not state.waiters:
            state.busy = False
            state.next_mode = "auto"
            return
        mode = state.next_mode
        if mode not in state.waiters:
            mode = next(iter(state.waiters))
        queue = state.waiters[mode]
        queue.popleft().set()
        if not queue:
            del state.waiters[mode]
        state.next_mode = "manual" if mode == "auto" else "auto"

    def _effective_interval(
        self,
        state: _TargetClockState,
        *,
        mode: SendMode,
        interval_seconds: float,
        auto_rate_limit_enabled: bool,
    ) -> float:
        positive_interval = max(1.0, float(interval_seconds))
        required = (
            positive_interval if mode == "manual" or auto_rate_limit_enabled else 0.0
        )
        # Manual plans keep their approved spacing even if an older automatic
        # plan was prepared with a shorter interval before configuration reload.
        if state.manual_intervals:
            required = max(required, positive_interval, max(state.manual_intervals))
        if state.manual_deadline is not None and state.last_sent_at is not None:
            required = max(required, state.manual_deadline - state.last_sent_at)
        return required

    @asynccontextmanager
    async def acquire_slot(
        self,
        channel: str,
        target_type: str,
        target_id: str,
        *,
        mode: SendMode,
        interval_seconds: float = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
        auto_rate_limit_enabled: bool = False,
        abort_events: tuple[asyncio.Event, ...] = (),
        session: SessionFactory | None = None,
        live_interval: Callable[[], float] | None = None,
        interval_changed: Callable[[], asyncio.Event] | None = None,
    ) -> AsyncIterator[SlotLease]:
        """Acquire a rate-limited send slot for one target across all plugins."""
        key: TargetKey = (channel, target_type, normalize_target_id(target_id))
        state = self._state_for(key)

        if mode == "manual":
            state.manual_intervals.append(interval_seconds)
        acquired = False
        lease = SlotLease(
            self,
            key,
            state,
            mode,
            max(1.0, float(interval_seconds)),
            auto_rate_limit_enabled,
            abort_events,
            session,
            live_interval=live_interval,
            interval_changed=interval_changed,
        )
        try:
            await self._wait_for_turn(state, mode=mode, abort_events=abort_events)
            acquired = True

            await wait_with_abort(lease.restore, abort_events)
            await lease.wait()
            yield lease
        finally:
            if mode == "manual":
                state.manual_intervals.remove(interval_seconds)
                if state.interval_removed is not None:
                    state.interval_removed.set()
            if acquired:
                self._release_turn(state)


_limiter_instance: Optional[TargetRateLimiter] = None


def get_target_rate_limiter() -> TargetRateLimiter:
    global _limiter_instance
    if _limiter_instance is None:
        _limiter_instance = TargetRateLimiter()
    return _limiter_instance


def set_target_rate_limiter(limiter: Optional[TargetRateLimiter]) -> None:
    """Override singleton (for isolated testing)."""
    global _limiter_instance
    _limiter_instance = limiter
