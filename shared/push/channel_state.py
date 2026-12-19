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
from typing import Any, Optional

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import select

from shared.adapter.bots import (
    is_console_bot,
    is_official_qq_bot,
    iter_official_bots,
    iter_onebot_bots,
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
        return bool(iter_onebot_bots())
    return False


def _connections(channel: str) -> tuple[Any, ...]:
    return tuple(
        iter_official_bots() if channel == CHANNEL_OFFICIAL_QQ else iter_onebot_bots()
    )


class ChannelAvailabilityService:
    """Persists and evaluates per-channel availability and recovery timestamps."""

    def __init__(self, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._clock = clock
        self._states: dict[str, ChannelAvailability] = {
            ch: ChannelAvailability(channel=ch, available=False)
            for ch in KNOWN_CHANNELS
        }
        # Channels that have completed at least one connect in the current process.
        self._connected_in_process: set[str] = set()
        self._instances: dict[str, tuple[Any, ...]] = {}
        self._lock = asyncio.Lock()
        self._disconnect_callbacks: list[ChannelDisconnectCallback] = []

    def _now(self) -> datetime:
        return ensure_utc(self._clock()) or utcnow()

    def register_disconnect_callback(
        self, callback: ChannelDisconnectCallback
    ) -> Callable[[], None]:
        if callback not in self._disconnect_callbacks:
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

    async def record_process_startup(self, *, at: datetime | None = None) -> None:
        """Mark all channels offline at process boot before bots connect.

        If the previous process crashed without shutdown hooks, persisted rows
        may still show ``available=True``; transitioning them offline here ensures
        the next bot connect records the true ``recovered_at`` timestamp.
        """
        now = ensure_utc(at) or self._now()
        async with self._lock:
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
            self._connected_in_process.clear()
            self._instances.clear()
            self._states.update(next_states)

    async def record_channel_connected(
        self,
        channel: str,
        *,
        at: datetime | None = None,
        verify_connected: bool = False,
    ) -> ChannelAvailability:
        """Record that a bot on *channel* connected and is ready to deliver."""
        now = ensure_utc(at) or self._now()
        async with self._lock:
            if verify_connected and not has_runtime_bots(channel):
                return self.get_state(channel)
            instances = _connections(channel) if verify_connected else ()
            if verify_connected and not self.connection_unchanged(channel):
                self._invalidate(channel, now)
            async with get_session() as session:
                async with session.begin():
                    row = await session.get(PushChannelState, channel)
                    was_available_here = (
                        channel in self._connected_in_process
                        and self._states.get(
                            channel, ChannelAvailability(channel, False)
                        ).available
                    )
                    if row is None:
                        row = PushChannelState(
                            channel=channel,
                            available=True,
                            unavailable_since=None,
                            recovered_at=now,
                            last_seen_available_at=now,
                            updated_at=now,
                        )
                        session.add(row)
                    else:
                        if not was_available_here or not row.available:
                            row.recovered_at = now
                        elif row.recovered_at is None:
                            row.recovered_at = now
                        row.available = True
                        row.last_seen_available_at = now
                        row.updated_at = now

                    # 未完成的断线持久化也不能让旧计划恢复发送资格。
                    row.epoch = max(row.epoch or 0, self.get_state(channel).epoch, 1)
                    state = ChannelAvailability(
                        epoch=row.epoch,
                        channel=channel,
                        available=True,
                        unavailable_since=ensure_utc(row.unavailable_since),
                        recovered_at=ensure_utc(row.recovered_at),
                        last_seen_available_at=ensure_utc(row.last_seen_available_at),
                    )
            self._states[channel] = state
            if verify_connected:
                self._instances[channel] = instances
            self._connected_in_process.add(channel)
            logger.info(
                "推送通道 {} 已就绪（恢复边界: {}）",
                channel,
                state.recovered_at.isoformat() if state.recovered_at else "N/A",
            )
            return state

    def connection_unchanged(self, channel: str) -> bool:
        previous = self._instances.get(channel)
        if not previous:
            return True
        current = _connections(channel)
        return any(bot is old for bot in current for old in previous)

    def _invalidate(self, channel, now):
        previous = self.get_state(channel)
        self._states[channel] = replace(
            previous,
            available=False,
            epoch=previous.epoch + int(previous.available),
            unavailable_since=now,
        )
        self._connected_in_process.discard(channel)
        self._instances.pop(channel, None)

    async def record_channel_disconnected(
        self,
        channel: str,
        *,
        at: datetime | None = None,
        still_connected: Optional[bool] = None,
    ) -> ChannelAvailability:
        """Mark *channel* unavailable if no remaining bots exist for that channel."""
        # NoneBot mutates its bot map before scheduling the hooks. Remember a gap
        # observed before lock contention and distinguish replacement from overlap.
        now = ensure_utc(at) or self._now()
        gap = still_connected is False or (
            still_connected is None
            and (
                not has_runtime_bots(channel) or not self.connection_unchanged(channel)
            )
        )
        if gap:
            self._invalidate(channel, now)
        async with self._lock:
            reconnected = (
                has_runtime_bots(channel)
                if still_connected is None
                else still_connected
            )
            if reconnected and not gap:
                if channel in self._instances:
                    self._instances[channel] = _connections(channel)
                return self.get_state(channel)
            if self.get_state(channel).available:
                self._invalidate(channel, now)
            async with get_session() as session:
                async with session.begin():
                    row = await session.get(PushChannelState, channel)
                    if row is None:
                        row = PushChannelState(
                            channel=channel,
                            available=False,
                            unavailable_since=now,
                            recovered_at=None,
                            last_seen_available_at=None,
                            updated_at=now,
                        )
                        session.add(row)
                    else:
                        if row.available or row.unavailable_since is None:
                            row.unavailable_since = now
                        row.available = False
                        row.updated_at = now

                    row.epoch = max(row.epoch or 0, self.get_state(channel).epoch, 1)
                    if reconnected:
                        row.available = True
                        row.recovered_at = row.last_seen_available_at = self._now()
                    state = ChannelAvailability(
                        epoch=row.epoch,
                        channel=channel,
                        available=row.available,
                        unavailable_since=ensure_utc(row.unavailable_since),
                        recovered_at=ensure_utc(row.recovered_at),
                        last_seen_available_at=ensure_utc(row.last_seen_available_at),
                    )
            self._states[channel] = state
            if reconnected:
                self._connected_in_process.add(channel)
                self._instances[channel] = _connections(channel)
            callbacks = list(self._disconnect_callbacks)

        logger.info("推送通道 {} 已结束旧连接", channel)
        for cb in callbacks:
            try:
                await cb(channel)
            except Exception:
                logger.opt(exception=True).warning(
                    "通知推送通道 {} 离线回调失败", channel
                )
        return state

    async def record_process_shutdown(self, *, at: datetime | None = None) -> None:
        """Persist offline state for all known channels during graceful shutdown."""
        now = ensure_utc(at) or self._now()
        for ch in KNOWN_CHANNELS:
            await self.record_channel_disconnected(ch, at=now, still_connected=False)

    def get_state(self, channel: str) -> ChannelAvailability:
        return self._states.get(
            channel, ChannelAvailability(channel=channel, available=False)
        )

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
_hooks_installed = False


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


def install_channel_lifecycle_hooks(driver: Any) -> None:
    """Register NoneBot connect/disconnect/shutdown hooks for channel tracking."""
    global _hooks_installed
    if _hooks_installed:
        return
    if not all(
        callable(getattr(driver, attr, None))
        for attr in ("on_bot_connect", "on_bot_disconnect", "on_shutdown")
    ):
        return
    _hooks_installed = True

    @driver.on_bot_connect
    async def _on_push_bot_connect(bot) -> None:
        channel = channel_for_bot(bot)
        if channel is None:
            return
        try:
            await get_channel_availability_service().record_channel_connected(
                channel, verify_connected=True
            )
        except Exception:
            logger.opt(exception=True).warning("记录推送通道 {} 连接状态失败", channel)

    @driver.on_bot_disconnect
    async def _on_push_bot_disconnect(bot) -> None:
        channel = channel_for_bot(bot)
        if channel is None:
            return
        try:
            await get_channel_availability_service().record_channel_disconnected(
                channel
            )
        except Exception:
            logger.opt(exception=True).warning("记录推送通道 {} 离线状态失败", channel)

    @driver.on_shutdown
    async def _on_push_shutdown() -> None:
        try:
            await get_channel_availability_service().record_process_shutdown()
        except Exception:
            logger.opt(exception=True).warning("关闭时记录推送通道离线状态失败")
