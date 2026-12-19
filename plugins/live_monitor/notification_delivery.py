"""直播场次与收件人决策。执行、重试和限速交给共享调度器。"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING

from shared.config.service import get_config_service
from shared.push import (
    CHANNEL_OFFICIAL_QQ,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    PLATFORM_BILIBILI,
    PLUGIN_LIVE_MONITOR,
    REASON_LIVE_RECOVERY,
    TARGET_STATUS_SENT,
    PlannedTarget,
    channel_for_target_id,
    from_unix_timestamp,
)
from shared.push.settings import DEFAULT_PUSH_TARGET_INTERVAL_SECONDS
from shared.push.types import dedupe_key_for
from utils.bilibili_api import LiveStatus

from .models import LiveRoomState
from .push_handler import build_live_enqueue_request

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from shared.push.dispatcher import StagedEvent

    from .live_monitor import LiveMonitor


class LiveNotificationDelivery:
    def __init__(self, monitor: LiveMonitor):
        self.monitor = monitor
        self._room_locks = defaultdict(asyncio.Lock)

    def _lock_for(self, room_id: str) -> asyncio.Lock:
        return self._room_locks[room_id]

    async def _recover_receipts(
        self, state: LiveRoomState, session: AsyncSession
    ) -> None:
        """兼容旧台账，并从已提交回执补齐台账写入中断的窗口。"""
        if not state.session_id:
            return
        store = self.monitor._get_dispatcher().store
        for event, record in (
            (EVENT_TYPE_LIVE_START, state.record_start_delivered),
            (EVENT_TYPE_LIVE_END, state.record_end_delivered),
        ):
            item = await store.get_by_dedupe_key(
                dedupe_key_for(
                    PLATFORM_BILIBILI, event, str(state.room_id), state.session_id
                ),
                session=session,
            )
            if item is None:
                continue
            for target in item.targets:
                if target.status == TARGET_STATUS_SENT:
                    record(target.target_type, target.target_id)

    async def reconcile(
        self,
        state: LiveRoomState,
        *,
        session: AsyncSession,
        new_session: bool,
        was_live: bool,
        recovering: bool,
        now: datetime,
        epochs: dict[str, int],
    ) -> StagedEvent | None:
        """在场次事务中撤销失效事件，旧版挂起快照只迁移一次。"""
        room_id = str(state.room_id)
        store = self.monitor._get_dispatcher().store
        live = state.previous_status == LiveStatus.LIVE
        if not new_session:
            await self._recover_receipts(state, session)
        if live:
            await store.expire_by_source(
                PLUGIN_LIVE_MONITOR,
                room_id,
                [EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END],
                reason="直播间已进入新场次，旧场次提醒已失效",
                exclude_event_id=state.session_id,
                session=session,
            )
            if not new_session and not state.pending_start:
                return None
        else:
            await store.expire_by_source(
                PLUGIN_LIVE_MONITOR,
                room_id,
                [EVENT_TYPE_LIVE_START],
                reason="本场已下播，开播提醒已失效",
                session=session,
            )
            confirmed = state.start_delivery_recorded and (
                state.start_delivered_groups or state.start_delivered_users
            )
            await store.expire_by_source(
                PLUGIN_LIVE_MONITOR,
                room_id,
                [EVENT_TYPE_LIVE_END],
                reason="旧场次已失效或缺少开播送达证据",
                exclude_event_id=state.session_id if confirmed else None,
                session=session,
            )
            if not (confirmed and state.session_id and (was_live or state.pending_end)):
                return None
        return await self.stage(
            state,
            session=session,
            recovering=recovering,
            now=now,
            epochs=epochs,
        )

    async def stage(
        self,
        state: LiveRoomState,
        *,
        session: AsyncSession,
        recovering: bool,
        now: datetime,
        epochs: dict[str, int],
    ) -> StagedEvent | None:
        room_id = str(state.room_id)
        live = state.previous_status == LiveStatus.LIVE
        status = "start" if live else "end"
        cfg = self.monitor.config
        dispatcher = self.monitor._get_dispatcher()
        legacy = state.pending_start_delivery if live else state.pending_end_delivery
        event_time = from_unix_timestamp(
            state.start_time if live else state.end_observed_at
        )
        if not live and not recovering and not event_time:
            event_time = now
        # 重启时首次获知的下播时间和历史挂起任务都不作为在线发送依据。
        hold = (recovering and not live) or bool(getattr(state, f"pending_{status}"))
        at_all = live and (
            legacy.at_all if legacy else cfg.live_at_all.get(room_id, True)
        )
        groups = getattr(state, f"pending_{status}_groups")
        users = getattr(state, f"pending_{status}_users")
        if not (groups or users) and legacy:
            groups, users = legacy.groups, legacy.users
        if getattr(state, f"pending_{status}") and not (groups or users):
            # 无法证明旧任务的原始收件范围，不把当前订阅者补进旧场次。
            return None
        targets = []
        automatic = set()
        reason = REASON_LIVE_RECOVERY if recovering else ""
        for kind, mapping, pending in (
            ("group", cfg.live_monitor_mapping, groups),
            ("user", cfg.live_monitor_user_mapping, users),
        ):
            sent = getattr(state, f"{status}_delivered_{kind}s")
            starts = getattr(legacy, f"{kind}_starts") if legacy else {}
            for target_id in dict.fromkeys(mapping.get(room_id, [])):
                if target_id in sent or (
                    (groups or users) and target_id not in pending
                ):
                    continue
                if not live and target_id not in getattr(
                    state, f"start_delivered_{kind}s"
                ):
                    continue
                channel = channel_for_target_id(target_id)
                offset = starts.get(target_id, 0)
                targets.append(
                    PlannedTarget(
                        kind,
                        target_id,
                        channel,
                        part_progress=offset,
                        had_at_all_prefix=bool(
                            offset
                            and at_all
                            and kind == "group"
                            and channel == CHANNEL_OFFICIAL_QQ
                        ),
                    )
                )
                decision = dispatcher.channel_service.decide_for_channel(
                    channel,
                    event_time,
                    event_time_reliable=event_time is not None,
                )
                if not hold and decision.action == "auto" and channel in epochs:
                    automatic.add((kind, target_id))
                elif not reason:
                    reason = decision.reason or REASON_LIVE_RECOVERY
        if not targets:
            return None
        user = state.user_info or state.last_live_user_info
        duration = (
            max(0, int((event_time or now).timestamp()) - state.start_time)
            if not live and state.start_time
            else 0
        )
        request = build_live_enqueue_request(
            room_id=room_id,
            status=status,
            session_id=state.session_id,
            start_time=state.start_time,
            streamer_name=user.name if user else f"房间{room_id}",
            enqueue_reason=reason,
            targets=targets,
            event_time=event_time,
            event_time_reliable=event_time is not None,
            observed_at=now,
            at_all_configured=at_all,
            room_info=state.room_info,
            user_info=user,
            duration_seconds=duration,
            start_delivery_recorded=state.start_delivery_recorded,
            recovery_live=recovering and live,
            rendered_message=legacy.message if legacy else None,
            card_enabled=self.monitor._sender.template_uses_card(status),
        )
        snap = get_config_service().get_snapshot()
        return await dispatcher.stage_event(
            request,
            session=session,
            auto_targets=automatic,
            epochs=epochs,
            interval_seconds=getattr(
                snap,
                "push_target_interval_seconds",
                DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
            ),
            auto_rate_limit_enabled=getattr(
                snap, "push_auto_rate_limit_enabled", False
            ),
        )
