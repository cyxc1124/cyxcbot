"""直播监控运行时状态的 DB 持久化。"""

import asyncio
import json
from collections import defaultdict
from functools import partial
from typing import Callable, Dict

from nonebot_plugin_orm import get_session
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.adapter.ids import normalize_target_id, normalize_target_ids
from shared.db.models import LiveMonitorState, PushSubscriptionState
from shared.notify.delivery import (
    PendingDelivery,
    pending_observed_at,
    retain_recipients,
    valid_snapshot_time,
)
from shared.push.live_sources import (
    live_session_id,
    live_state_scope,
    live_stops,
    merge_live_states,
    preserve_live_stops,
)
from shared.push.permit import SubmissionGuard, invalidate, live_recipient
from shared.push.subscriptions import canonical_scope, pending_members
from shared.push.types import (
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    PLUGIN_LIVE_MONITOR,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo

from .models import LiveRoomState


async def _locked_live_state(
    session: AsyncSession, room_id: str
) -> LiveMonitorState | None:
    # SQLite 忽略 FOR UPDATE。先取得写锁并返回当前行，防止读写间覆盖刚落库的回执。
    if session.get_bind().dialect.name == "sqlite":
        return await session.scalar(
            update(LiveMonitorState)
            .where(LiveMonitorState.room_id == room_id)
            .values(updated_at=LiveMonitorState.updated_at)
            .returning(LiveMonitorState)
            .execution_options(synchronize_session=False)
        )
    return await session.get(LiveMonitorState, room_id, with_for_update=True)


def _session_ledger(row: LiveMonitorState, state: LiveRoomState) -> dict:
    if (row.start_time or 0) != state.start_time:
        return {}
    data = json.loads(row.pending_notifications or "{}")
    # 同场次由队列和插件共用这一列，插件只负责替换待重试部分。
    for status in ("start", "end"):
        previous = data.get(f"pending_{status}_delivery") or {}
        if not getattr(state, f"pending_{status}_delivery") and previous.get(
            "in_flight"
        ):
            # 最后一个收件人的结果未能保存，恢复时即使待发名单已空也要保留止发依据。
            data.setdefault(f"{status}_stopped", {})[previous["in_flight"]] = (
                "uncertain"
            )
        for suffix in ("", "_groups", "_users", "_delivery", "_observed_at"):
            data.pop(f"pending_{status}{suffix}", None)
    if data.keys() <= {"last_live_room_info", "last_live_user_info"}:
        return {}
    return data


def _record_outcomes(data: dict, status: str, delivery: PendingDelivery) -> None:
    # 台账用于同场止发。旧直发不能用当前订阅 ID 补造开播时的下播接收资格。
    for name, outcome in delivery.outcomes.items():
        if outcome == "sent":
            kind, _, target = name.partition(":")
            delivered = data.setdefault(f"{status}_delivered_{kind}s", [])
            if target not in delivered:
                delivered.append(target)
        else:
            data.setdefault(f"{status}_stopped", {})[name] = outcome


def _restore_pending(
    state: LiveRoomState,
    status: str,
    data: dict,
    subscription: PushSubscriptionState | None,
    stopped: set[str],
) -> None:
    prefix = f"pending_{status}"
    active = data.get(prefix, False)
    groups, users = data.get(f"{prefix}_groups", []), data.get(f"{prefix}_users", [])
    raw = data.get(f"{prefix}_delivery")
    delivery = PendingDelivery.from_data(raw) if raw else None
    if delivery is not None:
        if groups or users:
            delivery.groups = normalize_target_ids(delivery.groups)
            delivery.users = normalize_target_ids(delivery.users)
            retain_recipients(
                delivery, normalize_target_ids(groups), normalize_target_ids(users)
            )
        groups, users = delivery.groups, delivery.users
    elif active and not (groups or users) and subscription is not None:
        # 只有标记、没有快照的旧版本曾重试全名单。仅原库连续订阅的空身份可恢复。
        members = canonical_scope((subscription.members or {}).items())
        groups = [
            key[6:]
            for key, identity in members.items()
            if key.startswith("group:") and identity == ""
        ]
        users = [
            key[5:]
            for key, identity in members.items()
            if key.startswith("user:") and identity == ""
        ]
    groups, users = _eligible_members(
        data, status, state.start_time, subscription, groups, users, stopped
    )
    if delivery is not None:
        delivery.groups, delivery.users = groups, users
    # 没有消息体的空名单不能落入按现有映射重新生成的分支。
    setattr(state, prefix, bool(active and (delivery or groups or users)))
    setattr(state, f"{prefix}_groups", groups)
    setattr(state, f"{prefix}_users", users)
    setattr(state, f"{prefix}_delivery", delivery)
    setattr(state, f"{prefix}_observed_at", _observed_at(data, status))


def _observed_at(data: dict, status: str) -> float | None:
    delivery = data.get(f"pending_{status}_delivery")
    if delivery:
        return pending_observed_at(delivery)
    return valid_snapshot_time(data.get(f"pending_{status}_observed_at"))


def _eligible_members(
    data: dict,
    status: str,
    start_time: int | None,
    subscription: PushSubscriptionState | None,
    groups: list[str],
    users: list[str],
    stopped: set[str],
) -> tuple[list[str], list[str]]:
    if "*" in stopped:
        return [], []
    start = (data.get("last_live_room_info") or {}).get("live_start_time")
    return pending_members(
        subscription,
        [g for g in groups if f"group:{normalize_target_id(g)}" not in stopped],
        [u for u in users if f"user:{normalize_target_id(u)}" not in stopped],
        observed_at=_observed_at(data, status),
        event_time=valid_snapshot_time(start)
        if status == "start" and start == start_time
        else None,
    )


class LiveHandoff:
    """Read after the in-flight checkpoint, then guard the SDK handoff without a DB lock."""

    def __init__(
        self,
        room_id: str,
        session_id: str | None,
        status: str,
        kind: str,
        target: str,
        active: Callable[[], bool],
    ):
        self.room_id = room_id
        self.session_id = session_id
        self.status = status
        self.member = f"{kind}:{normalize_target_id(target)}"
        self.active = active
        source = (PLUGIN_LIVE_MONITOR, room_id)
        recipient = live_recipient(
            room_id,
            EVENT_TYPE_LIVE_START if status == "start" else EVENT_TYPE_LIVE_END,
            session_id or "",
            self.member,
        )
        self.guard = SubmissionGuard(
            (
                ("source", source),
                ("membership", (*source, self.member)),
                ("live_room", recipient[0]),
                ("live_member", recipient),
                ("live_member", (*recipient[:3], "*")),
            )
        )
        self.allowed = False

    def __call__(self) -> bool:
        return self.allowed and self.active() and self.guard.unchanged()

    async def refresh(self) -> None:
        while self.active():
            await self.guard.begin()
            async with get_session() as db:
                self.allowed = await self._eligible(db)
            if self.guard.unchanged():
                return
        self.allowed = False

    async def _eligible(self, db: AsyncSession) -> bool:
        row = await db.get(LiveMonitorState, self.room_id)
        if row is None:
            return False
        data = json.loads(row.pending_notifications or "{}")
        if live_session_id(row, data) != self.session_id:
            return False
        pending = data.get(f"pending_{self.status}_delivery") or {}
        if pending.get("in_flight") != self.member:
            return False
        subscription = await db.get(
            PushSubscriptionState, (PLUGIN_LIVE_MONITOR, self.room_id)
        )
        stopped = await live_stops(db, row, data, self.status)
        kind, _, target = self.member.partition(":")
        groups, users = _eligible_members(
            data,
            self.status,
            row.start_time,
            subscription,
            [target] if kind == "group" else [],
            [target] if kind == "user" else [],
            stopped,
        )
        return bool(groups or users)


class LiveMonitorStateStore:
    """负责 LiveMonitor 运行时状态的加载、持久化与删除。"""

    def __init__(self):
        self._persist_locks = defaultdict(asyncio.Lock)

    async def load(
        self,
        room_states: Dict[str, LiveRoomState],
        room_ids: list[str],
    ) -> None:
        if not room_ids:
            return

        async with get_session() as session:
            async with session.begin():
                rows = (
                    await session.execute(
                        select(LiveMonitorState, PushSubscriptionState)
                        .outerjoin(
                            PushSubscriptionState,
                            (PushSubscriptionState.source_plugin == PLUGIN_LIVE_MONITOR)
                            & (
                                PushSubscriptionState.source_key
                                == LiveMonitorState.room_id
                            ),
                        )
                        .where(live_state_scope(room_ids))
                        .order_by(LiveMonitorState.room_id)
                        .with_for_update(of=LiveMonitorState)
                    )
                ).all()
                by_room_id = {row.room_id: row for row, _ in rows}
                memberships = {row.room_id: membership for row, membership in rows}
                await merge_live_states(session, by_room_id, room_ids)

                for room_id in room_ids:
                    row = by_room_id.get(room_id)
                    if row and room_id in room_states:
                        state = room_states[room_id]
                        if row.previous_status:
                            try:
                                state.previous_status = LiveStatus[row.previous_status]
                            except KeyError:
                                pass
                        if row.start_time:
                            state.start_time = row.start_time
                        data = json.loads(row.pending_notifications or "{}")
                        for status in ("start", "end"):
                            stopped = (
                                await live_stops(session, row, data, status)
                                if data.get(f"pending_{status}")
                                else set()
                            )
                            _restore_pending(
                                state, status, data, memberships[room_id], stopped
                            )
                        room = data.get("last_live_room_info")
                        if room:
                            room["live_status"] = LiveStatus(room["live_status"])
                            state.last_live_room_info = RoomInfo(**room)
                        user = data.get("last_live_user_info")
                        if user:
                            state.last_live_user_info = UserInfo(**user)

    async def persist(
        self,
        room_id: str,
        state: LiveRoomState,
        *,
        check_still_valid: Callable[[], bool] | None = None,
    ) -> None:
        if check_still_valid is not None and not check_still_valid():
            return
        async with self._persist_locks[room_id]:
            async with get_session() as session:
                async with session.begin():
                    invalidate(session, live_room=room_id)
                    row = await _locked_live_state(session, room_id)
                    if check_still_valid is not None and not check_still_valid():
                        return
                    if row and row.start_time and row.start_time > state.start_time:
                        return
                    if not row:
                        row = LiveMonitorState(room_id=room_id)
                        session.add(row)
                    elif (row.start_time or 0) != state.start_time:
                        await preserve_live_stops(session, row)
                        row.pending_notifications = "{}"
                    data = _session_ledger(row, state)
                    row.previous_status = (
                        state.previous_status.name if state.previous_status else None
                    )
                    row.start_time = state.start_time or None
                    if state.user_info:
                        row.streamer_name = state.user_info.name
                    if state.pending_start or state.pending_end:
                        for status in ("start", "end"):
                            for suffix in ("", "_groups", "_users"):
                                name = f"pending_{status}{suffix}"
                                data[name] = getattr(state, name)
                            delivery = getattr(state, f"pending_{status}_delivery")
                            observed = getattr(state, f"pending_{status}_observed_at")
                            if (
                                observed is not None
                                and not delivery
                                and data[f"pending_{status}"]
                            ):
                                data[f"pending_{status}_observed_at"] = observed
                            if delivery:
                                _record_outcomes(data, status, delivery)
                            data[f"pending_{status}_delivery"] = (
                                delivery.to_data() if delivery else None
                            )
                        if state.last_live_room_info:
                            data["last_live_room_info"] = (
                                state.last_live_room_info.to_dict()
                            )
                        if state.last_live_user_info:
                            data["last_live_user_info"] = (
                                state.last_live_user_info.to_dict()
                            )
                    await preserve_live_stops(session, row, data)
                    row.pending_notifications = json.dumps(data, ensure_ascii=False)
                    session_id = live_session_id(row, data)
                state.handoff_factory = partial(LiveHandoff, room_id, session_id)

    async def delete(self, room_id: str) -> None:
        async with get_session() as session:
            async with session.begin():
                invalidate(session, live_room=room_id)
                row = await _locked_live_state(session, room_id)
                if row:
                    await preserve_live_stops(session, row)
                    await session.delete(row)
