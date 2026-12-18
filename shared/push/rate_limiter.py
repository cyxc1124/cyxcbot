"""Cross-plugin per-target rate limiter with auto-push priority and abort support.

Key invariants (#458):
- Shared clock per ``(channel, target_type, target_id)`` across dynamic, live,
  and X monitors as well as across manual release batches.
- Manual batch releases ALWAYS enforce a positive interval (>= 1s, default 15s).
- Auto-pushes obey the interval when ``auto_rate_limit_enabled`` is True OR when
  interleaved with a manual release on the same target.
- Waiters for the same target prioritize auto-pushes over queued manual releases
  so historical backlogs cannot starve live updates.
- Intervals are measured from actual send completion time (no catch-up bursts).
- Different targets are fully independent and never block each other or polling.
- Command replies and link parser replies do NOT use this limiter.
"""

from __future__ import annotations

import asyncio
import heapq
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal, Optional

from shared.push.settings import DEFAULT_PUSH_TARGET_INTERVAL_SECONDS

TargetKey = tuple[str, str, str]  # (channel, target_type, target_id)
SendMode = Literal["auto", "manual"]


class DispatchAbortedError(RuntimeError):
    """Raised when a queued rate-limit wait is cancelled by batch abort or channel offline."""


@dataclass
class _TargetClockState:
    last_sent_at: Optional[float] = None
    last_manual_sent_at: Optional[float] = None
    busy: bool = False
    active_manual_count: int = 0
    # Min-heap of (priority, seq, ready_event) where auto=0, manual=1.
    waiters: list[tuple[int, int, asyncio.Event]] = field(default_factory=list)


class SlotLease:
    """Handle yielded inside ``TargetRateLimiter.acquire_slot``."""

    def __init__(self) -> None:
        self._sent = False

    @property
    def sent(self) -> bool:
        return self._sent

    def mark_sent(self) -> None:
        """Record that an actual send took place so the target clock advances."""
        self._sent = True


class TargetRateLimiter:
    """Per-target cross-plugin send rate limiter."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._targets: dict[TargetKey, _TargetClockState] = {}
        self._seq = 0

    def reset(self) -> None:
        """Clear all target clocks (primarily for tests)."""
        self._targets.clear()
        self._seq = 0

    def _state_for(self, key: TargetKey) -> _TargetClockState:
        state = self._targets.get(key)
        if state is None:
            state = _TargetClockState()
            self._targets[key] = state
        return state

    def last_sent_at(
        self, channel: str, target_type: str, target_id: str
    ) -> Optional[float]:
        state = self._targets.get((channel, target_type, target_id))
        return state.last_sent_at if state else None

    async def _sleep_with_abort(
        self,
        delay: float,
        abort_events: tuple[asyncio.Event, ...],
    ) -> None:
        if delay <= 0:
            return
        if any(ev.is_set() for ev in abort_events):
            raise DispatchAbortedError("发送等待已中止")
        if not abort_events:
            await self._sleep(delay)
            return

        sleep_task = asyncio.create_task(self._sleep(delay))
        abort_tasks = [asyncio.create_task(ev.wait()) for ev in abort_events]
        try:
            done, pending = await asyncio.wait(
                [sleep_task, *abort_tasks],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if any(ev.is_set() for ev in abort_events):
                raise DispatchAbortedError("发送等待已中止")
            if sleep_task in done:
                sleep_task.result()
        finally:
            for task in (sleep_task, *abort_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sleep_task, *abort_tasks, return_exceptions=True)

    async def _wait_for_turn(
        self,
        state: _TargetClockState,
        *,
        priority: int,
        abort_events: tuple[asyncio.Event, ...],
    ) -> None:
        if not state.busy:
            state.busy = True
            return

        if any(ev.is_set() for ev in abort_events):
            raise DispatchAbortedError("发送队列已中止")

        self._seq += 1
        ready = asyncio.Event()
        entry = (priority, self._seq, ready)
        heapq.heappush(state.waiters, entry)

        ready_task = asyncio.create_task(ready.wait())
        abort_tasks = [asyncio.create_task(ev.wait()) for ev in abort_events]
        turn_released = False
        try:
            _, pending = await asyncio.wait(
                [ready_task, *abort_tasks],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

            if not ready.is_set():
                # Cancelled or aborted before granted turn; remove waiter entry.
                try:
                    state.waiters.remove(entry)
                    heapq.heapify(state.waiters)
                except ValueError:
                    pass
                raise DispatchAbortedError("发送等待已中止")

            if any(ev.is_set() for ev in abort_events):
                self._release_turn(state)
                turn_released = True
                raise DispatchAbortedError("发送等待已中止")
        except BaseException:
            if ready.is_set():
                # Hand off turn if woken right as cancellation or abort hit.
                if not turn_released:
                    self._release_turn(state)
                    turn_released = True
            else:
                try:
                    state.waiters.remove(entry)
                    heapq.heapify(state.waiters)
                except ValueError:
                    pass
            raise
        finally:
            for task in (ready_task, *abort_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ready_task, *abort_tasks, return_exceptions=True)

    @staticmethod
    def _release_turn(state: _TargetClockState) -> None:
        if state.waiters:
            _, _, next_ready = heapq.heappop(state.waiters)
            next_ready.set()
        else:
            state.busy = False

    def _effective_interval(
        self,
        state: _TargetClockState,
        *,
        mode: SendMode,
        interval_seconds: float,
        auto_rate_limit_enabled: bool,
    ) -> float:
        positive_interval = max(1.0, float(interval_seconds))
        if mode == "manual":
            return positive_interval
        if auto_rate_limit_enabled:
            return positive_interval
        # Auto-push interleaved with a manual release must still respect the interval.
        if state.active_manual_count > 0:
            return positive_interval
        if state.last_manual_sent_at is not None:
            now = self._clock()
            if now - state.last_manual_sent_at < positive_interval:
                return positive_interval
        return 0.0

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
    ) -> AsyncIterator[SlotLease]:
        """Acquire a rate-limited send slot for one target across all plugins."""
        key: TargetKey = (channel, target_type, str(target_id))
        state = self._state_for(key)
        priority = 0 if mode == "auto" else 1

        if mode == "manual":
            state.active_manual_count += 1
        acquired = False
        lease = SlotLease()
        try:
            await self._wait_for_turn(
                state, priority=priority, abort_events=abort_events
            )
            acquired = True

            required_gap = self._effective_interval(
                state,
                mode=mode,
                interval_seconds=interval_seconds,
                auto_rate_limit_enabled=auto_rate_limit_enabled,
            )
            if required_gap > 0 and state.last_sent_at is not None:
                now = self._clock()
                wait = required_gap - (now - state.last_sent_at)
                if wait > 0:
                    await self._sleep_with_abort(wait, abort_events)

            if any(ev.is_set() for ev in abort_events):
                raise DispatchAbortedError("发送已中止")

            yield lease
        finally:
            if lease.sent:
                sent_time = self._clock()
                state.last_sent_at = sent_time
                if mode == "manual":
                    state.last_manual_sent_at = sent_time
            if mode == "manual":
                state.active_manual_count = max(0, state.active_manual_count - 1)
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
