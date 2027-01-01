"""Track independent channel availability and recovery boundaries.

OneBot V11 and Official QQ Bot track availability separately:
- A single-message send failure does NOT mark a channel unavailable.
- Disconnecting one of multiple OneBot bots does NOT mark OneBot unavailable.
- Process restart resets in-memory availability so the first connect per channel
  records a fresh ``recovered_at`` timestamp even after an unclean crash/SIGKILL.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from time import monotonic
from typing import Any, Optional

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import select

from shared.adapter.bots import (
    is_console_bot,
    is_official_qq_bot,
    iter_official_bots,
    iter_onebot_bots,
    onebot_push_available,
)
from shared.db.defaults import utcnow
from shared.db.models import PushChannelState
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    KNOWN_CHANNELS,
    REASON_CHANNEL_OFFLINE,
    REASON_OFFLINE_BACKLOG,
    REASON_UNRELIABLE_EVENT_TIME,
    ChannelAvailability,
    DeliveryDecision,
    PlannedTarget,
    channel_for_target_id,
    ensure_utc,
)

ChannelDisconnectCallback = Callable[[str], Awaitable[None]]
_STARTUP_WARNING_INTERVAL = 60


class RuntimePhase(StrEnum):
    INITIALIZING = "initializing"
    RECOVERING = "recovering"
    READY = "ready"
    STOPPING = "stopping"
    CLOSED = "closed"


def channel_for_bot(bot: Any) -> Optional[str]:
    """Classify a connected NoneBot bot into its push channel, or None for console."""
    if is_console_bot(bot):
        return None
    if is_official_qq_bot(bot):
        return CHANNEL_OFFICIAL_QQ
    return CHANNEL_ONEBOT


def has_runtime_bots(channel: str) -> bool:
    """Check whether NoneBot currently has at least one connected bot for *channel*."""
    if channel == CHANNEL_OFFICIAL_QQ:
        return bool(iter_official_bots())
    if channel == CHANNEL_ONEBOT:
        return any(onebot_push_available(bot) for bot in iter_onebot_bots())
    return False


def _connections(channel: str) -> tuple[Any, ...]:
    return tuple(
        iter_official_bots()
        if channel == CHANNEL_OFFICIAL_QQ
        else filter(onebot_push_available, iter_onebot_bots())
    )


class ChannelAvailabilityService:
    """Persists and evaluates per-channel availability and recovery timestamps."""

    def __init__(self, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._clock = clock
        self._states: dict[str, ChannelAvailability] = {
            ch: ChannelAvailability(channel=ch, available=False)
            for ch in KNOWN_CHANNELS
        }
        # Channels observed online in this process, including uncommitted connects.
        self._connected_in_process: set[str] = set()
        self._instances: dict[str, tuple[Any, ...]] = {}
        self._pending: dict[str, ChannelAvailability] = {}
        self._losses: dict[str, tuple[int, datetime]] = {}
        self._retries: dict[str, asyncio.Task[None]] = {}
        self._phase = RuntimePhase.INITIALIZING
        self._on_ready: Callable[[], None] | None = None
        self._on_stopping: Callable[[], asyncio.Future | None] | None = None
        self._draining: asyncio.Future | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._startup: Callable[[], Awaitable[None]] | None = None
        self._startup_task: asyncio.Task[None] | None = None
        self._startup_retry: asyncio.Task | None = None
        self._startup_failures = 0
        self._last_startup_warning = 0.0
        self._waiting_connections: set[str] = set()
        self._disconnect_callbacks: list[ChannelDisconnectCallback] = []
        self._notifications: set[asyncio.Task[None]] = set()

    def _now(self) -> datetime:
        return ensure_utc(self._clock()) or utcnow()

    def register_disconnect_callback(
        self, callback: ChannelDisconnectCallback
    ) -> Callable[[], None]:
        if not self.stopping and callback not in self._disconnect_callbacks:
            self._disconnect_callbacks.append(callback)

        def unregister() -> None:
            try:
                self._disconnect_callbacks.remove(callback)
            except ValueError:
                pass

        return unregister

    def reset_memory(self) -> None:
        """Reset in-memory cache (primarily for tests simulating a process restart)."""
        self._states = {
            ch: ChannelAvailability(channel=ch, available=False)
            for ch in KNOWN_CHANNELS
        }
        self._connected_in_process.clear()
        self._instances.clear()
        self._pending.clear()
        self._losses.clear()
        for task in self._retries.values():
            task.cancel()
        self._retries.clear()

    def has_recorded_lifecycle(self) -> bool:
        """Return True once startup or any bot connect/disconnect updated state."""
        return any(
            st.available
            or st.unavailable_since is not None
            or st.recovered_at is not None
            or st.last_seen_available_at is not None
            for st in self._states.values()
        )

    async def load_from_db(self) -> dict[str, ChannelAvailability]:
        """Load persisted channel availability rows into memory."""
        async with self._lock:
            async with get_session() as session:
                rows = (await session.scalars(select(PushChannelState))).all()
                if self.stopping:
                    return self.snapshot_all()
                for row in rows:
                    self._states[row.channel] = ChannelAvailability(
                        channel=row.channel,
                        available=bool(row.available),
                        epoch=row.epoch,
                        unavailable_since=ensure_utc(row.unavailable_since),
                        recovered_at=ensure_utc(row.recovered_at),
                        last_seen_available_at=ensure_utc(row.last_seen_available_at),
                    )
            return dict(self._states)

    @property
    def phase(self) -> RuntimePhase:
        return self._phase

    @property
    def ready(self) -> bool:
        return self._phase is RuntimePhase.READY

    @property
    def stopping(self) -> bool:
        return self._phase in (RuntimePhase.STOPPING, RuntimePhase.CLOSED)

    async def initialize_queue(
        self,
        recover: Callable[[], Awaitable[None]],
        *,
        on_ready: Callable[[], None] | None = None,
        on_stopping: Callable[[], asyncio.Future | None] | None = None,
    ) -> bool:
        """One process owns recovery, including attempts started by bot hooks."""
        if self._phase is RuntimePhase.INITIALIZING:
            self._phase = RuntimePhase.RECOVERING
            self.reset_memory()
            self._startup = recover
            self._on_ready = on_ready
            self._on_stopping = on_stopping
        return await self._ensure_started()

    async def _ensure_started(self) -> bool:
        if self._startup is None:
            return self.ready
        if self._startup_task is None:
            self._startup_task = asyncio.create_task(
                self._recover(self._startup), name="push-startup-attempt"
            )
        try:
            # Cancelling one connection hook must not interrupt the transaction
            # or leave a shared configuration reload running without its owner.
            await asyncio.shield(self._startup_task)
        except asyncio.CancelledError:
            if self.stopping and not asyncio.current_task().cancelling():
                return False
            raise
        return self.ready

    async def _recover(self, recover: Callable[[], Awaitable[None]]) -> None:
        try:
            stage = "恢复配置与队列"
            try:
                await recover()
                if self.stopping:
                    return
                self._phase = RuntimePhase.READY
                if self._on_ready is not None:
                    stage = "启动调度器"
                    self._on_ready()
            except Exception as exc:
                if self.stopping:
                    return
                self._phase = RuntimePhase.RECOVERING
                self._startup_failures += 1
                now = monotonic()
                if (
                    self._startup_failures == 1
                    or now - self._last_startup_warning >= _STARTUP_WARNING_INTERVAL
                ):
                    self._last_startup_warning = now
                    logger.warning(
                        "推送队列尚未恢复，保持离线并等待重试。累计失败 {} 次，最近阶段={}，原因={}",
                        self._startup_failures,
                        stage,
                        type(exc).__name__,
                    )
                return
            if self.stopping:
                return
            self._startup = None
            self._on_ready = None
            # Connections observed during a failed boot must be verified anew.
            # Treat events before recovery completed as offline backlog.
            for channel in list(self._waiting_connections):
                if self.stopping:
                    return
                self._waiting_connections.discard(channel)
                if has_runtime_bots(channel):
                    try:
                        await self._record(
                            channel, self._now(), connected=None, refresh=True
                        )
                    except Exception as exc:
                        logger.warning(
                            "推送通道 {} 恢复写入失败（{}）",
                            channel,
                            type(exc).__name__,
                        )
            if not self.stopping:
                if self._startup_failures:
                    logger.info(
                        "推送队列启动恢复完成，此前累计失败 {} 次",
                        self._startup_failures,
                    )
                    self._startup_failures = 0
                else:
                    logger.info("推送队列启动恢复完成")
        finally:
            self._startup_task = None
            if self._startup is not None and self._startup_retry is None:
                self._startup_retry = asyncio.create_task(
                    self._retry_startup(), name="push-startup-recovery"
                )

    async def _retry_startup(self) -> None:
        delay = 0.25
        try:
            while self._startup is not None and not self.stopping:
                await asyncio.sleep(delay)
                if await self._ensure_started():
                    return
                delay = min(delay * 2, 30.0)
        finally:
            self._startup_retry = None

    async def record_process_startup(self, *, at: datetime | None = None) -> None:
        """Mark all channels offline at process boot before bots connect.

        If the previous process crashed without shutdown hooks, persisted rows
        may still show ``available=True``; transitioning them offline here ensures
        the next bot connect records the true ``recovered_at`` timestamp.
        """
        now = ensure_utc(at) or self._now()
        async with self._lock:
            if self.stopping:
                return
            self.reset_memory()
            next_states: dict[str, ChannelAvailability] = {}
            async with get_session() as session:
                async with session.begin():
                    rows = (await session.scalars(select(PushChannelState))).all()
                    by_channel = {row.channel: row for row in rows}
                    for ch in KNOWN_CHANNELS:
                        row = by_channel.get(ch)
                        if row is None:
                            row = PushChannelState(
                                channel=ch,
                                available=False,
                                unavailable_since=now,
                                recovered_at=None,
                                last_seen_available_at=None,
                                updated_at=now,
                            )
                            session.add(row)
                        else:
                            if row.available or row.unavailable_since is None:
                                row.unavailable_since = (
                                    ensure_utc(row.last_seen_available_at) or now
                                )
                            row.available = False
                            row.updated_at = now
                        row.epoch = (row.epoch or 0) + 1
                        next_states[ch] = ChannelAvailability(
                            epoch=row.epoch,
                            channel=ch,
                            available=False,
                            unavailable_since=ensure_utc(row.unavailable_since),
                            recovered_at=ensure_utc(row.recovered_at),
                            last_seen_available_at=ensure_utc(
                                row.last_seen_available_at
                            ),
                        )
            if not self.stopping:
                self._states.update(next_states)

    async def record_channel_connected(
        self,
        channel: str,
        *,
        at: datetime | None = None,
        verify_connected: bool = False,
    ) -> ChannelAvailability:
        """Record that a bot on *channel* connected and is ready to deliver."""
        if self.stopping:
            return self.get_state(channel)
        if self._startup is not None:
            if verify_connected:
                self._waiting_connections.add(channel)
            if not await self._ensure_started() or verify_connected:
                return self.get_state(channel)
        return await self._record(
            channel,
            ensure_utc(at) or self._now(),
            connected=None if verify_connected else True,
            refresh=True,
        )

    async def record_channel_disconnected(
        self,
        channel: str,
        *,
        at: datetime | None = None,
        still_connected: Optional[bool] = None,
    ) -> ChannelAvailability:
        """Mark the channel offline only when no continuous connection remains."""
        if self._startup is not None:
            if still_connected is False or not has_runtime_bots(channel):
                self._waiting_connections.discard(channel)
            return self.get_state(channel)
        if self.stopping or still_connected is True:
            return self.get_state(channel)
        return await self._record(
            channel, ensure_utc(at) or self._now(), connected=still_connected
        )

    def lost_at(self, channel: str, epoch: int) -> datetime | None:
        """Only a live observation can date the end of this specific generation."""
        loss = self._losses.get(channel)
        return loss[1] if loss and loss[0] == epoch else None

    def connection_unchanged(self, channel: str) -> bool:
        previous = self._instances.get(channel)
        if not previous:
            return True
        return any(bot is old for bot in _connections(channel) for old in previous)

    def _observe(
        self,
        channel: str,
        now: datetime,
        *,
        connected: bool | None = None,
        refresh: bool = False,
    ) -> bool:
        """Capture the latest transition synchronously. Return whether to abort old plans."""
        published = self._states.get(
            channel, ChannelAvailability(channel=channel, available=False)
        )
        target = self._pending.get(channel, published)
        replaced = False
        if connected is None:
            previous = self._instances.get(channel)
            connected = has_runtime_bots(channel)
            current = _connections(channel) if connected else ()
            if previous:
                replaced = not any(bot is old for bot in current for old in previous)
            self._instances[channel] = current
        else:
            self._instances.pop(channel, None)

        # Invalidate before waiting for any SQL. A retry must never resurrect the
        # old generation, even if the previous connect is still committing.
        abort = False
        if target.available and (not connected or replaced):
            abort = published.available
            if abort:
                # Reconnects can coalesce while the first write waits for SQL.
                self._losses[channel] = published.epoch, now
            target = replace(
                target, available=False, epoch=target.epoch + 1, unavailable_since=now
            )
            self._states[channel] = replace(
                published, available=False, epoch=target.epoch, unavailable_since=now
            )
            self._pending[channel] = target
            self._connected_in_process.discard(channel)

        if connected and (refresh or not target.available):
            continuous = target.available and channel in self._connected_in_process
            self._pending[channel] = replace(
                target,
                available=True,
                epoch=max(target.epoch, 1),
                recovered_at=target.recovered_at
                if continuous and target.recovered_at
                else now,
                last_seen_available_at=now,
            )
            self._connected_in_process.add(channel)
        elif not connected and target.unavailable_since is None:
            self._pending[channel] = replace(target, unavailable_since=now)
        return abort

    async def _record(
        self,
        channel: str,
        now: datetime,
        *,
        connected: bool | None,
        refresh: bool = False,
    ) -> ChannelAvailability:
        if self._observe(channel, now, connected=connected, refresh=refresh):
            try:
                await self._notify_disconnected(channel)
            except asyncio.CancelledError:
                # The hook's caller can go away while the notification drains.
                if not self.stopping:
                    await self._reconcile(channel)
                raise
            if self.stopping:
                return self.get_state(channel)
        return await self._reconcile(channel)

    async def _reconcile(self, channel: str) -> ChannelAvailability:
        abort = False
        try:
            async with self._lock:
                # NoneBot updates its bot map before scheduling hooks. A handoff
                # observed before waiting may no longer hold inside the lock.
                if channel in self._instances:
                    abort = self._observe(channel, self._now())
                target = self._pending.get(channel)
                if target is None:
                    return self.get_state(channel)

                try:
                    state = await self._persist(target)
                finally:
                    if channel in self._instances:
                        abort |= self._observe(channel, self._now())
                if self._pending.get(channel) is target:
                    self._pending.pop(channel)
                    self._states[channel] = state
                    if state.available:
                        logger.info(
                            "推送通道 {} 已就绪（恢复边界: {}）",
                            channel,
                            state.recovered_at,
                        )
                return self.get_state(channel)
        finally:
            # An error or a newer observation during commit leaves work pending.
            if (
                not self.stopping
                and channel in self._instances
                and channel in self._pending
                and channel not in self._retries
            ):
                self._retries[channel] = asyncio.create_task(self._retry(channel))
            if abort:
                await self._notify_disconnected(channel)

    async def _persist(self, target: ChannelAvailability) -> ChannelAvailability:
        async with get_session() as session, session.begin():
            row = await session.get(PushChannelState, target.channel)
            if row is None:
                row = PushChannelState(channel=target.channel)
                session.add(row)
            loss = self._losses.get(target.channel)
            old_epoch = row.epoch
            row.available = target.available
            row.epoch = max(row.epoch or 0, target.epoch, 1)
            row.unavailable_since = target.unavailable_since or row.unavailable_since
            row.recovered_at = target.recovered_at or row.recovered_at
            row.last_seen_available_at = (
                target.last_seen_available_at or row.last_seen_available_at
            )
            row.updated_at = self._now()
            if loss and old_epoch == loss[0] and target.epoch > loss[0]:
                from shared.push.stops import record_stop

                await record_stop(
                    session,
                    None,
                    "channel_lost",
                    disconnected=(target.channel, loss[0]),
                    now=loss[1],
                    channel_service=self,
                )
            return replace(
                target,
                epoch=row.epoch,
                unavailable_since=ensure_utc(row.unavailable_since),
                recovered_at=ensure_utc(row.recovered_at),
                last_seen_available_at=ensure_utc(row.last_seen_available_at),
            )

    async def _retry(self, channel: str) -> None:
        delay = 0.25
        try:
            while channel in self._pending and not self.stopping:
                await asyncio.sleep(delay)
                if (
                    channel not in self._pending
                    or channel not in self._instances
                    or self.stopping
                ):
                    return
                try:
                    await self._reconcile(channel)
                except Exception as exc:
                    logger.warning(
                        "重试记录推送通道 {} 状态失败（{}）",
                        channel,
                        type(exc).__name__,
                    )
                delay = min(delay * 2, 30.0)
        finally:
            if self._retries.get(channel) is asyncio.current_task():
                self._retries.pop(channel)

    async def _notify_disconnected(self, channel: str) -> None:
        if self.stopping:
            return
        task = asyncio.create_task(self._run_disconnect_callbacks(channel))
        self._notifications.add(task)
        task.add_done_callback(self._notifications.discard)
        await asyncio.shield(task)

    async def _run_disconnect_callbacks(
        self, channel: str, *, shutdown: bool = False
    ) -> None:
        logger.info("推送通道 {} 已结束旧连接", channel)
        for cb in list(self._disconnect_callbacks):
            if self.stopping and not shutdown:
                return
            try:
                await cb(channel)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                logger.warning("推送通道 {} 离线回调已取消", channel)
            except Exception:
                logger.opt(exception=True).warning(
                    "通知推送通道 {} 离线回调失败", channel
                )

    def begin_shutdown(self) -> None:
        """Fence all recovery entry points before the dispatcher starts draining."""
        if self.stopping:
            return
        self._phase = RuntimePhase.STOPPING
        self._startup = None
        self._on_ready = None
        self._waiting_connections.clear()
        if self._startup_task is not None:
            self._startup_task.cancel()
        if self._on_stopping is not None:
            self._draining = self._on_stopping()
            self._on_stopping = None

    async def record_process_shutdown(self, *, at: datetime | None = None) -> None:
        """Concurrent shutdown callers join a single process-owned drain."""
        self.begin_shutdown()
        if self._shutdown_task is None:
            now = ensure_utc(at) or self._now()
            self._shutdown_task = asyncio.create_task(
                self._close(now), name="push-shutdown"
            )
        await asyncio.shield(self._shutdown_task)

    async def _close(self, now: datetime) -> None:
        aborted = [
            ch for ch in KNOWN_CHANNELS if self._observe(ch, now, connected=False)
        ]
        tasks: list[asyncio.Future] = list(self._retries.values())
        if self._startup_retry is not None:
            tasks.append(self._startup_retry)
        for task in tasks:
            task.cancel()
        if self._startup_task is not None:
            tasks.append(self._startup_task)
        if self._draining is not None:
            tasks.append(self._draining)
        tasks.extend(self._notifications)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._retries.clear()
        self._startup_retry = self._startup_task = self._draining = None
        try:
            for ch in aborted:
                await self._run_disconnect_callbacks(ch, shutdown=True)
            for ch in KNOWN_CHANNELS:
                await self._reconcile(ch)
        finally:
            self._disconnect_callbacks.clear()
            self._phase = RuntimePhase.CLOSED

    def get_state(self, channel: str) -> ChannelAvailability:
        state = self._states.get(
            channel, ChannelAvailability(channel=channel, available=False)
        )
        if state.available and self.stopping:
            return replace(state, available=False)
        return state

    def is_available(self, channel: str) -> bool:
        return self.get_state(channel).available

    def snapshot_all(self) -> dict[str, ChannelAvailability]:
        return {ch: self.get_state(ch) for ch in KNOWN_CHANNELS}

    def decide_for_channel(
        self,
        channel: str,
        event_time: Optional[datetime],
        *,
        event_time_reliable: bool = True,
    ) -> DeliveryDecision:
        """Decide whether an event on *channel* can auto-push or must queue."""
        if not event_time_reliable or event_time is None:
            return DeliveryDecision(action="queue", reason=REASON_UNRELIABLE_EVENT_TIME)

        normalized_event_time = ensure_utc(event_time)
        assert normalized_event_time is not None
        state = self.get_state(channel)
        if not state.available:
            return DeliveryDecision(action="queue", reason=REASON_CHANNEL_OFFLINE)
        if (
            state.recovered_at is not None
            and normalized_event_time < state.recovered_at
        ):
            return DeliveryDecision(action="queue", reason=REASON_OFFLINE_BACKLOG)
        return DeliveryDecision(action="auto", reason="")

    def partition_targets(
        self,
        group_ids: list[str],
        user_ids: list[str],
        event_time: Optional[datetime],
        *,
        event_time_reliable: bool = True,
    ) -> tuple[list[str], list[str], list[tuple[PlannedTarget, str]]]:
        """Split planned recipients into auto-push targets vs queued targets per channel."""
        auto_groups: list[str] = []
        auto_users: list[str] = []
        queued: list[tuple[PlannedTarget, str]] = []

        for gid in group_ids:
            ch = channel_for_target_id(gid)
            decision = self.decide_for_channel(
                ch, event_time, event_time_reliable=event_time_reliable
            )
            if decision.action == "auto":
                auto_groups.append(gid)
            else:
                queued.append(
                    (
                        PlannedTarget(target_type="group", target_id=gid, channel=ch),
                        decision.reason,
                    )
                )

        for uid in user_ids:
            ch = channel_for_target_id(uid)
            decision = self.decide_for_channel(
                ch, event_time, event_time_reliable=event_time_reliable
            )
            if decision.action == "auto":
                auto_users.append(uid)
            else:
                queued.append(
                    (
                        PlannedTarget(target_type="user", target_id=uid, channel=ch),
                        decision.reason,
                    )
                )

        return auto_groups, auto_users, queued


_service_instance: Optional[ChannelAvailabilityService] = None
_hooks_installed: tuple[Any, ChannelAvailabilityService] | None = None


def get_channel_availability_service() -> ChannelAvailabilityService:
    global _service_instance
    if _service_instance is None:
        _service_instance = ChannelAvailabilityService()
    return _service_instance


def set_channel_availability_service(
    service: Optional[ChannelAvailabilityService],
) -> None:
    """Override singleton (for isolated testing)."""
    global _service_instance
    _service_instance = service


_heartbeat_installed = False


async def _on_push_heartbeat(bot, event) -> None:
    from nonebot.adapters.onebot.v11.event import HeartbeatMetaEvent

    if not isinstance(event, HeartbeatMetaEvent) or not _hooks_installed:
        return
    channels = _hooks_installed[1]
    # Ignore a delayed event from a retired instance, even for the same self_id.
    if channels.stopping or not any(active is bot for active in iter_onebot_bots()):
        return
    online = event.status.online and event.status.good
    if online == onebot_push_available(bot):
        return
    bot._cyxcbot_push_online = online
    try:
        if online:
            await channels.record_channel_connected(
                CHANNEL_ONEBOT, verify_connected=True
            )
        else:
            await channels.record_channel_disconnected(CHANNEL_ONEBOT)
    except Exception:
        logger.opt(exception=True).warning("记录 OneBot 心跳可用状态失败")


def install_channel_lifecycle_hooks(
    driver: Any, *, service: ChannelAvailabilityService | None = None
) -> None:
    """Register NoneBot connect/disconnect/shutdown hooks for channel tracking."""
    global _hooks_installed, _heartbeat_installed
    if not all(
        callable(getattr(driver, attr, None))
        for attr in ("on_bot_connect", "on_bot_disconnect", "on_shutdown")
    ):
        return
    channels = service or get_channel_availability_service()
    if (
        _hooks_installed
        and _hooks_installed[0] is driver
        and _hooks_installed[1] is channels
    ):
        return
    _hooks_installed = (driver, channels)
    if not _heartbeat_installed:
        from nonebot.message import event_preprocessor

        event_preprocessor(_on_push_heartbeat)
        _heartbeat_installed = True

    @driver.on_bot_connect
    async def _on_push_bot_connect(bot) -> None:
        channel = channel_for_bot(bot)
        if channel is None:
            return
        try:
            await channels.record_channel_connected(channel, verify_connected=True)
        except Exception:
            logger.opt(exception=True).warning("记录推送通道 {} 连接状态失败", channel)

    @driver.on_bot_disconnect
    async def _on_push_bot_disconnect(bot) -> None:
        channel = channel_for_bot(bot)
        if channel is None:
            return
        try:
            await channels.record_channel_disconnected(channel)
        except Exception:
            logger.opt(exception=True).warning("记录推送通道 {} 离线状态失败", channel)

    @driver.on_shutdown
    async def _on_push_shutdown() -> None:
        try:
            await channels.record_process_shutdown()
        except Exception:
            logger.opt(exception=True).warning("关闭时记录推送通道离线状态失败")
