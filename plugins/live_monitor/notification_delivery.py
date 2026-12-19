"""直播监控通知投递编排与 pending 重试逻辑。"""

import asyncio
import inspect
from collections.abc import Awaitable
from datetime import datetime
from typing import Any, Callable, Optional

from nonebot.adapters.onebot.v11.message import Message
from nonebot.log import logger

from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.config.service import get_config_service
from shared.db.defaults import utcnow
from shared.notify.delivery import (
    DeliveryResult,
    PendingDelivery,
    empty_delivery_result,
)
from shared.push import (
    ACTION_PUSH,
    CHANNEL_OFFICIAL_QQ,
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    OUTCOME_FAILED,
    OUTCOME_PARTIAL,
    OUTCOME_SUCCESS,
    PLATFORM_BILIBILI,
    PLUGIN_LIVE_MONITOR,
    REASON_CHANNEL_OFFLINE,
    REASON_LIVE_RECOVERY,
    REASON_OFFLINE_BACKLOG,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TRIGGER_MODE_AUTO,
    DeliveryRecordInput,
    PlannedTarget,
    TargetRecordSnapshot,
    channel_for_target_id,
    ensure_utc,
    from_unix_timestamp,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo

from .card_generator import PrefetchImages
from .models import LiveRoomState
from .push_handler import build_live_enqueue_request, build_live_summary
from .sender import LiveNotificationSender


def failed_target_ids(delivery: DeliveryResult) -> tuple[list[str], list[str]]:
    groups = [
        target.target_id
        for target in delivery.targets
        if target.target_type == "group"
        and not target.success
        and not is_terminal_qq_error_text(target.error)
    ]
    users = [
        target.target_id
        for target in delivery.targets
        if target.target_type == "user"
        and not target.success
        and not is_terminal_qq_error_text(target.error)
    ]
    return groups, users


class LiveNotificationDelivery:
    """封装开播/下播通知投递与 pending 重试编排。"""

    def __init__(
        self,
        sender: LiveNotificationSender,
        *,
        get_group_mapping: Callable[[], dict[str, list[str]]],
        get_user_mapping: Callable[[], dict[str, list[str]]],
        get_at_all: Callable[[], dict[str, bool]],
        persist_state: Callable[[str], Awaitable[None]] | None = None,
        is_current_state: Callable[[str, LiveRoomState], bool] | None = None,
        get_channel_service: Callable[[], Any] | None = None,
        get_queue_store: Callable[[], Any] | None = None,
        get_rate_limiter: Callable[[], Any] | None = None,
        is_queue_active: Callable[[], bool] | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self._sender = sender
        self._get_group_mapping = get_group_mapping
        self._get_user_mapping = get_user_mapping
        self._get_at_all = get_at_all
        self._persist_state = persist_state
        self._is_current_state = is_current_state
        self._get_channel_service = get_channel_service
        self._get_queue_store = get_queue_store
        self._get_rate_limiter = get_rate_limiter
        self._is_queue_active = is_queue_active
        self._clock = clock or utcnow
        # ponytail: per-room lock；短播时 end 须等 in-flight start 写完 pending
        self._room_locks: dict[str, asyncio.Lock] = {}

    def _queue_enabled(self) -> bool:
        if self._is_queue_active is not None:
            return bool(self._is_queue_active())
        return False

    def _now(self) -> datetime:
        now = ensure_utc(self._clock())
        assert now is not None
        return now

    def _get_rate_limit_settings(self) -> tuple[int, bool]:
        try:
            snap = get_config_service().get_snapshot()
            interval = int(
                getattr(
                    snap,
                    "push_target_interval_seconds",
                    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
                )
            )
            auto_enabled = bool(getattr(snap, "push_auto_rate_limit_enabled", False))
            return max(1, interval), auto_enabled
        except Exception:
            return DEFAULT_PUSH_TARGET_INTERVAL_SECONDS, False

    async def _expire_room_queue_items(
        self,
        room_id: str,
        event_types: list[str],
        *,
        reason: str,
        exclude_event_id: Optional[str] = None,
    ) -> None:
        if not self._queue_enabled() or self._get_queue_store is None:
            return
        try:
            await self._get_queue_store().expire_by_source(
                PLUGIN_LIVE_MONITOR,
                str(room_id),
                event_types,
                reason=reason,
                exclude_event_id=exclude_event_id,
            )
        except Exception:
            logger.debug("清理房间 {} 过期直播提醒失败（忽略）", room_id)

    async def _record_auto_delivery(
        self,
        *,
        room_id: str,
        status: str,
        session_id: str,
        streamer_name: str,
        room_info: Optional[RoomInfo],
        event_time: Optional[datetime],
        delivery: DeliveryResult,
        pending: Optional[PendingDelivery],
    ) -> None:
        if not self._queue_enabled() or self._get_queue_store is None:
            return
        if not delivery.targets:
            return
        snaps: list[TargetRecordSnapshot] = []
        sent = 0
        failed = 0
        for target in delivery.targets:
            ch = channel_for_target_id(target.target_id)
            starts = (
                (
                    pending.group_starts
                    if target.target_type == "group"
                    else pending.user_starts
                )
                if pending
                else {}
            )
            part_prog = starts.get(target.target_id, 1 if target.success else 0)
            if target.success:
                sent += 1
                st = TARGET_STATUS_SENT
            elif is_terminal_qq_error_text(target.error):
                failed += 1
                st = TARGET_STATUS_REJECTED
            else:
                failed += 1
                st = TARGET_STATUS_FAILED
            snaps.append(
                TargetRecordSnapshot(
                    channel=ch,
                    target_type=target.target_type,
                    target_id=target.target_id,
                    status=st,
                    part_progress=part_prog,
                    error=target.error,
                )
            )
        outcome = (
            OUTCOME_SUCCESS
            if sent > 0 and failed == 0
            else (OUTCOME_PARTIAL if sent > 0 else OUTCOME_FAILED)
        )
        try:
            await self._get_queue_store().record_delivery(
                DeliveryRecordInput(
                    trigger_mode=TRIGGER_MODE_AUTO,
                    action=ACTION_PUSH,
                    outcome=outcome,
                    platform=PLATFORM_BILIBILI,
                    source_plugin=PLUGIN_LIVE_MONITOR,
                    event_type=(
                        EVENT_TYPE_LIVE_START
                        if status == "start"
                        else EVENT_TYPE_LIVE_END
                    ),
                    source_key=str(room_id),
                    source_name=streamer_name,
                    event_id=session_id,
                    event_time=event_time,
                    summary=build_live_summary(
                        status=status,
                        streamer_name=streamer_name,
                        room_id=room_id,
                        room_info=room_info,
                    ),
                    source_url=f"https://live.bilibili.com/{room_id}",
                    actor="system",
                    targets=tuple(snaps),
                )
            )
        except Exception:
            logger.debug("记录房间 {} 自动推送审计记录失败（忽略）", room_id)

    async def _persist(self, room_id: str) -> None:
        if self._persist_state is not None:
            await self._persist_state(room_id)

    async def _finish(self, room_id: str, state: LiveRoomState, status: str) -> None:
        attributes = [
            f"pending_{status}{suffix}"
            for suffix in ("", "_groups", "_users", "_delivery")
        ]
        if status == "end":
            attributes.append("end_observed_at")
        saved = {name: getattr(state, name) for name in attributes}
        getattr(state, f"clear_pending_{status}")()
        try:
            await self._persist(room_id)
        except BaseException:
            for name, value in saved.items():
                setattr(state, name, value)
            raise

    @staticmethod
    def _restore_queued_to_pending_delivery(
        pending_delivery: Optional[PendingDelivery],
        queued_pairs: list[tuple[PlannedTarget, str]],
    ) -> None:
        if not queued_pairs or pending_delivery is None:
            return
        for pt, _ in queued_pairs:
            if (
                pt.target_type == "group"
                and pt.target_id not in pending_delivery.groups
            ):
                pending_delivery.groups.append(pt.target_id)
            elif (
                pt.target_type == "user" and pt.target_id not in pending_delivery.users
            ):
                pending_delivery.users.append(pt.target_id)

    def _lock_for(self, room_id: str) -> asyncio.Lock:
        lock = self._room_locks.get(room_id)
        if lock is None:
            lock = asyncio.Lock()
            self._room_locks[room_id] = lock
        return lock

    def supersede_pending_end(self, room_id: str, state: LiveRoomState) -> None:
        """新一轮开播时放弃已过期的待投递下播通知，避免 pending 标志永久滞留。"""
        if not state.pending_end:
            return
        logger.warning(
            "房间 {} 在新一轮开播前仍有未投递的下播通知，已放弃重试", room_id
        )
        state.clear_pending_end()

    @staticmethod
    def _mark_pending_start_retry(state: LiveRoomState) -> None:
        """投递抛异常时标记待重试；空目标列表表示下次走完整 mapping。"""
        state.pending_start = True
        pending = state.pending_start_delivery
        state.pending_start_groups = pending.groups if pending else []
        state.pending_start_users = pending.users if pending else []

    @staticmethod
    def _mark_pending_end_retry(state: LiveRoomState) -> None:
        state.pending_end = True
        pending = state.pending_end_delivery
        state.pending_end_groups = pending.groups if pending else []
        state.pending_end_users = pending.users if pending else []

    async def _await_send_despite_cancel(
        self, coro, *, on_exception, on_cancel=None
    ) -> None:
        """Caller 被取消时仍等投递跑完，以便按 DeliveryResult 保留未成功目标。"""
        task = asyncio.create_task(coro)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except asyncio.CancelledError:
                (on_cancel or on_exception)()
            except Exception:
                on_exception()
            raise

    async def deliver_pending_start_before_end(
        self,
        room_id: str,
        state: LiveRoomState,
        *,
        user_info: Optional[UserInfo],
        room_info: Optional[RoomInfo] = None,
        prefetched_images: Optional[PrefetchImages] = None,
    ) -> None:
        """关播前补发仍未投递成功的开播通知，避免短播时首播失败后标志被直接清除。"""
        if not state.pending_start:
            return
        if self._queue_enabled():
            # 统一推送队列启用时，已结束场次不再补发或重新入队开播通知；
            # 下播通知仅由 deliver_end 面向此前已确认收到本场开播通知的目标处理。
            logger.info(
                "房间 {} 已关播，清理未完成的开播重试标志且不再补发或重新入队开播通知",
                room_id,
            )
            await self._finish(room_id, state, "start")
            return

        effective_room_info = (
            room_info
            if room_info is not None
            else (state.last_live_room_info or state.room_info)
        )
        if effective_room_info is None and state.pending_start_delivery is None:
            logger.warning(
                "房间 {} 关播时仍有待投递开播通知，但缺少房间快照，已放弃", room_id
            )
            state.clear_pending_start()
            return

        logger.info("房间 {} 关播前补发待投递的开播通知", room_id)
        await self.deliver_start(
            room_id,
            state,
            room_info=effective_room_info,
            user_info=user_info or state.last_live_user_info or state.user_info,
            prefetched_images=prefetched_images,
        )
        if state.pending_start:
            logger.warning(
                "房间 {} 关播前补发开播通知仍未成功，已放弃待投递标志", room_id
            )
            state.clear_pending_start()

    async def deliver_observed_live_start(
        self,
        room_id: str,
        state: LiveRoomState,
        *,
        room_info: RoomInfo,
        user_info: Optional[UserInfo],
        prefetched,
        observed_status,
        start_time: int,
        confirm_observed_status,
        retry_pending,
        log_label: str = "确认开播",
    ) -> None:
        """确认开播：先同步观测状态，再投递开播通知。

        必须在任何 await 投递之前把 ``previous_status`` 设为 LIVE，否则
        WebSocket 与 API 轮询会在卡片生成窗口内各自再发一次开播通知。
        """
        async with self._lock_for(room_id):
            if (
                state.previous_status == LiveStatus.LIVE
                and not state.has_new_live_session(room_info)
            ):
                return

            streamer_name = (
                (user_info or state.user_info).name
                if (user_info or state.user_info)
                else f"房间{room_id}"
            )
            logger.info("{}: {} (房间 {})", log_label, streamer_name, room_id)
            authoritative_start = int(getattr(room_info, "live_start_time", 0) or 0)
            session_id = state.begin_session(authoritative_start)
            await self._expire_room_queue_items(
                room_id,
                [EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END],
                reason="直播间已进入新场次开播，旧场次提醒已失效",
                exclude_event_id=session_id,
            )
            self.supersede_pending_end(room_id, state)
            self._mark_pending_start_retry(state)
            await confirm_observed_status(
                room_id,
                state,
                room_info,
                user_info,
                observed_status,
                start_time=start_time,
            )

            def _mark_start_failure() -> None:
                logger.opt(exception=True).error(
                    "房间 {} 开播通知投递异常，已标记待重试", room_id
                )
                self._mark_pending_start_retry(state)

            try:
                await self._await_send_despite_cancel(
                    self.deliver_start(
                        room_id,
                        state,
                        room_info=room_info,
                        user_info=user_info,
                        prefetched_images=prefetched
                        if self._sender.template_uses_card("start")
                        else None,
                    ),
                    on_exception=_mark_start_failure,
                    on_cancel=_mark_start_failure,
                )
            except Exception:
                # confirm 已推进状态；无 pending 则后续轮询看不到变迁、永不重试
                _mark_start_failure()
            await self._persist(room_id)
            await retry_pending(
                room_id,
                state,
                room_info,
                user_info,
                prefetched_start=prefetched,
                skip_start=True,
            )

    async def deliver_observed_live_end(
        self,
        room_id: str,
        state: LiveRoomState,
        *,
        room_info,
        user_info: Optional[UserInfo],
        prefetched,
        observed_status,
        confirm_observed_status,
        retry_pending,
    ) -> None:
        """确认关播：先同步观测状态，再补发 pending start 并投递关播。

        必须在任何 await 投递之前把 ``previous_status`` 移出 LIVE，否则
        WebSocket 与 API 轮询会在卡片生成窗口内各自再发一次下播通知。
        与开播共用 per-room lock，避免短播时 end 抢在 in-flight start 写完
        ``pending_start`` 之前跑完补发检查。
        """
        async with self._lock_for(room_id):
            if state.previous_status != LiveStatus.LIVE:
                return

            resolved_room_info = room_info or state.room_info
            streamer_name = (
                (user_info or state.user_info).name
                if (user_info or state.user_info)
                else f"房间{room_id}"
            )
            logger.info("确认关播: {} (房间 {})", streamer_name, room_id)
            if resolved_room_info is None:
                if state.previous_status != observed_status:
                    state.observation_epoch += 1
                state.previous_status = observed_status
                logger.warning(
                    "房间 {} 关播时缺少房间快照，已更新状态并跳过投递", room_id
                )
                return

            # 离线 API 快照常把 live_start_time 清零；补发 start 须用直播中快照
            pending_start_room_info = state.room_info or state.last_live_room_info
            pending_start_user_info = state.user_info or state.last_live_user_info

            await self._expire_room_queue_items(
                room_id,
                [EVENT_TYPE_LIVE_START],
                reason="直播已结束，该场次开播/正在直播提醒已失效",
            )
            self._mark_pending_end_retry(state)
            await confirm_observed_status(
                room_id,
                state,
                resolved_room_info,
                user_info,
                observed_status,
            )

            def _abandon_pending_start() -> None:
                logger.opt(exception=True).error(
                    "房间 {} 关播前补发开播通知异常，已放弃待投递标志", room_id
                )
                state.clear_pending_start()

            def _mark_start_after_cancel() -> None:
                # 补发被取消且未留下 DeliveryResult 时，保留 start 供后续有序重试
                if not state.pending_start:
                    self._mark_pending_start_retry(state)

            def _mark_end_failure() -> None:
                logger.opt(exception=True).error(
                    "房间 {} 下播通知投递异常，已标记待重试", room_id
                )
                self._mark_pending_end_retry(state)

            try:
                await self._await_send_despite_cancel(
                    self.deliver_pending_start_before_end(
                        room_id,
                        state,
                        user_info=user_info or pending_start_user_info,
                        room_info=pending_start_room_info,
                        prefetched_images=prefetched
                        if self._sender.template_uses_card("start")
                        else None,
                    ),
                    on_exception=_abandon_pending_start,
                    on_cancel=_mark_start_after_cancel,
                )
            except asyncio.CancelledError:
                # confirm 已离线且 end 未跑；start 若已由 shield 内 DeliveryResult 写好则勿整表重映射
                self._mark_pending_end_retry(state)
                raise
            except Exception:
                _abandon_pending_start()
            try:
                await self._await_send_despite_cancel(
                    self.deliver_end(
                        room_id,
                        state,
                        room_info=resolved_room_info,
                        user_info=user_info,
                        prefetched_images=prefetched
                        if self._sender.template_uses_card("end")
                        else None,
                    ),
                    on_exception=_mark_end_failure,
                    on_cancel=_mark_end_failure,
                )
            except Exception:
                _mark_end_failure()
            await self._persist(room_id)
            await retry_pending(
                room_id,
                state,
                resolved_room_info,
                user_info,
                prefetched_end=prefetched,
                skip_end=True,
            )

    async def deliver_start(
        self,
        room_id: str,
        state: LiveRoomState,
        *,
        room_info: Optional[RoomInfo],
        user_info: Optional[UserInfo],
        prefetched_images: Optional[PrefetchImages] = None,
    ) -> bool:
        if state.pending_start and (
            state.pending_start_groups or state.pending_start_users
        ):
            target_groups = list(state.pending_start_groups)
            target_users = list(state.pending_start_users)
        else:
            target_groups = None
            target_users = None

        queue_active = self._queue_enabled() and self._get_channel_service is not None
        queued_pairs: list[tuple[PlannedTarget, str]] = []
        effective_room = room_info if room_info is not None else state.room_info
        effective_user = user_info if user_info is not None else state.user_info
        room_live_start = int(
            (getattr(effective_room, "live_start_time", 0) if effective_room else 0)
            or 0
        )
        is_synthetic_zero_session = state.session_id.startswith(f"{room_id}:0:")
        start_ts = (
            room_live_start
            if room_live_start > 0
            else (0 if is_synthetic_zero_session else int(state.start_time or 0))
        )
        session_id = state.session_id or state.make_session_id(start_ts)
        event_time = from_unix_timestamp(start_ts)
        event_time_reliable = event_time is not None
        at_all_cfg = bool(self._get_at_all().get(room_id, True))

        if queue_active:
            group_mapping = self._get_group_mapping()
            user_mapping = self._get_user_mapping()
            planned_groups = (
                [g for g in target_groups if g in group_mapping.get(room_id, [])]
                if target_groups is not None
                else list(group_mapping.get(room_id, []))
            )
            planned_users = (
                [u for u in target_users if u in user_mapping.get(room_id, [])]
                if target_users is not None
                else list(user_mapping.get(room_id, []))
            )
            # 跳过本场次已确认收到开播通知的目标
            planned_groups = [
                g for g in planned_groups if g not in state.start_delivered_groups
            ]
            planned_users = [
                u for u in planned_users if u not in state.start_delivered_users
            ]
            if not planned_groups and not planned_users:
                await self._finish(room_id, state, "start")
                return True

            channel_svc = self._get_channel_service()
            auto_groups, auto_users, raw_queued = channel_svc.partition_targets(
                planned_groups,
                planned_users,
                event_time,
                event_time_reliable=event_time_reliable,
            )
            pending_deliv = state.pending_start_delivery
            for pt, reason in raw_queued:
                starts = (
                    (
                        pending_deliv.group_starts
                        if pt.target_type == "group"
                        else pending_deliv.user_starts
                    )
                    if pending_deliv
                    else {}
                )
                prog = starts.get(pt.target_id, 0)
                queued_pairs.append(
                    (
                        PlannedTarget(
                            target_type=pt.target_type,
                            target_id=pt.target_id,
                            channel=pt.channel,
                            status=TARGET_STATUS_PENDING,
                            part_progress=prog,
                            had_at_all_prefix=bool(
                                prog > 0
                                and at_all_cfg
                                and pt.target_type == "group"
                                and pt.channel == CHANNEL_OFFICIAL_QQ
                            ),
                        ),
                        reason,
                    )
                )

            if not auto_groups and not auto_users:
                await self._enqueue_live_targets(
                    room_id=room_id,
                    status="start",
                    state=state,
                    session_id=session_id,
                    start_time=start_ts,
                    room_info=effective_room,
                    user_info=effective_user,
                    event_time=event_time,
                    event_time_reliable=event_time_reliable,
                    queued_pairs=queued_pairs,
                    confirmed_groups=list(state.start_delivered_groups),
                    confirmed_users=list(state.start_delivered_users),
                    rendered_message=pending_deliv.message if pending_deliv else None,
                    recovery_live=True,
                )
                await self._finish(room_id, state, "start")
                return True

            target_groups = auto_groups
            target_users = auto_users

        queued_handled = False
        try:
            delivery = await self._send_notification(
                room_id,
                "start",
                state,
                event_time=event_time,
                queued_pairs=queued_pairs,
                prefetched_images=prefetched_images,
                room_info=room_info,
                user_info=user_info,
                target_groups=target_groups,
                target_users=target_users,
            )
            for target in delivery.targets:
                if target.success:
                    state.record_start_delivered(target.target_type, target.target_id)

            streamer_name = effective_user.name if effective_user else f"房间{room_id}"
            await self._record_auto_delivery(
                room_id=room_id,
                status="start",
                session_id=session_id,
                streamer_name=streamer_name,
                room_info=effective_room,
                event_time=event_time,
                delivery=delivery,
                pending=state.pending_start_delivery,
            )

            failed_groups, failed_users = failed_target_ids(delivery)
            if queue_active and (failed_groups or failed_users):
                channel_svc = self._get_channel_service()
                pending_deliv = state.pending_start_delivery
                online_failed_groups: list[str] = []
                online_failed_users: list[str] = []
                for gid in failed_groups:
                    ch = channel_for_target_id(gid)
                    dec = channel_svc.decide_for_channel(
                        ch, event_time, event_time_reliable=event_time_reliable
                    )
                    if dec.action == "queue":
                        prog = (
                            pending_deliv.group_starts.get(gid, 0)
                            if pending_deliv
                            else 0
                        )
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="group",
                                    target_id=gid,
                                    channel=ch,
                                    status=TARGET_STATUS_FAILED,
                                    part_progress=prog,
                                    had_at_all_prefix=bool(
                                        prog > 0
                                        and at_all_cfg
                                        and ch == CHANNEL_OFFICIAL_QQ
                                    ),
                                ),
                                dec.reason,
                            )
                        )
                    else:
                        online_failed_groups.append(gid)
                for uid in failed_users:
                    ch = channel_for_target_id(uid)
                    dec = channel_svc.decide_for_channel(
                        ch, event_time, event_time_reliable=event_time_reliable
                    )
                    if dec.action == "queue":
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="user",
                                    target_id=uid,
                                    channel=ch,
                                    status=TARGET_STATUS_FAILED,
                                    part_progress=(
                                        pending_deliv.user_starts.get(uid, 0)
                                        if pending_deliv
                                        else 0
                                    ),
                                    had_at_all_prefix=False,
                                ),
                                dec.reason,
                            )
                        )
                    else:
                        online_failed_users.append(uid)
                failed_groups, failed_users = online_failed_groups, online_failed_users

            if queue_active and queued_pairs:
                pending_deliv = state.pending_start_delivery
                try:
                    await self._enqueue_live_targets(
                        room_id=room_id,
                        status="start",
                        state=state,
                        session_id=session_id,
                        start_time=start_ts,
                        room_info=effective_room,
                        user_info=effective_user,
                        event_time=event_time,
                        event_time_reliable=event_time_reliable,
                        queued_pairs=queued_pairs,
                        confirmed_groups=list(state.start_delivered_groups),
                        confirmed_users=list(state.start_delivered_users),
                        rendered_message=(
                            pending_deliv.message if pending_deliv else None
                        ),
                        recovery_live=True,
                    )
                except Exception:
                    logger.opt(exception=True).warning(
                        "房间 {} 开播通知离线目标入队失败，保留待重试", room_id
                    )
                    for pt, _ in queued_pairs:
                        if (
                            pt.target_type == "group"
                            and pt.target_id not in failed_groups
                        ):
                            failed_groups.append(pt.target_id)
                        elif (
                            pt.target_type == "user"
                            and pt.target_id not in failed_users
                        ):
                            failed_users.append(pt.target_id)
            queued_handled = True
        except BaseException:
            if not queued_handled:
                self._restore_queued_to_pending_delivery(
                    state.pending_start_delivery, queued_pairs
                )
            raise

        if (not delivery.attempted and not failed_groups and not failed_users) or (
            not failed_groups and not failed_users
        ):
            await self._finish(room_id, state, "start")
            return True

        state.pending_start = True
        state.pending_start_groups = failed_groups
        state.pending_start_users = failed_users
        if state.pending_start_delivery is not None:
            state.pending_start_delivery.groups = failed_groups
            state.pending_start_delivery.users = failed_users
        await self._persist(room_id)
        return False

    async def deliver_end(
        self,
        room_id: str,
        state: LiveRoomState,
        *,
        room_info: Optional[RoomInfo],
        user_info: Optional[UserInfo],
        prefetched_images: Optional[PrefetchImages] = None,
    ) -> bool:
        if state.pending_end and (state.pending_end_groups or state.pending_end_users):
            target_groups = list(state.pending_end_groups)
            target_users = list(state.pending_end_users)
        else:
            target_groups = None
            target_users = None

        queue_active = self._queue_enabled() and self._get_channel_service is not None
        queued_pairs: list[tuple[PlannedTarget, str]] = []
        effective_room = room_info if room_info is not None else state.room_info
        effective_user = user_info if user_info is not None else state.user_info
        start_ts = int(state.start_time or 0)
        session_id = state.session_id or state.make_session_id(start_ts)
        now = self._now()

        if queue_active:
            if not state.start_delivery_recorded:
                logger.info("房间 {} 缺少本场次开播送达记录，不发送下播通知", room_id)
                await self._finish(room_id, state, "end")
                return True

            group_mapping = self._get_group_mapping()
            user_mapping = self._get_user_mapping()
            base_groups = (
                target_groups
                if target_groups is not None
                else list(group_mapping.get(room_id, []))
            )
            base_users = (
                target_users
                if target_users is not None
                else list(user_mapping.get(room_id, []))
            )
            # 下播通知仅面向“已收到本场开播通知且仍订阅且尚未收到下播”的有效目标！
            eligible_groups = [
                g
                for g in base_groups
                if g in group_mapping.get(room_id, [])
                and g in state.start_delivered_groups
                and g not in state.end_delivered_groups
            ]
            eligible_users = [
                u
                for u in base_users
                if u in user_mapping.get(room_id, [])
                and u in state.start_delivered_users
                and u not in state.end_delivered_users
            ]
            if not eligible_groups and not eligible_users:
                await self._finish(room_id, state, "end")
                return True

            if not state.end_observed_at:
                state.end_observed_at = int(now.timestamp())
            end_event_time = from_unix_timestamp(state.end_observed_at) or now

            channel_svc = self._get_channel_service()
            auto_groups: list[str] = []
            auto_users: list[str] = []
            pending_deliv = state.pending_end_delivery
            for gid in eligible_groups:
                ch = channel_for_target_id(gid)
                dec = channel_svc.decide_for_channel(
                    ch, end_event_time, event_time_reliable=True
                )
                if dec.action == "auto":
                    auto_groups.append(gid)
                else:
                    queued_pairs.append(
                        (
                            PlannedTarget(
                                target_type="group",
                                target_id=gid,
                                channel=ch,
                                status=TARGET_STATUS_PENDING,
                                part_progress=(
                                    pending_deliv.group_starts.get(gid, 0)
                                    if pending_deliv
                                    else 0
                                ),
                                had_at_all_prefix=False,
                            ),
                            dec.reason,
                        )
                    )
            for uid in eligible_users:
                ch = channel_for_target_id(uid)
                dec = channel_svc.decide_for_channel(
                    ch, end_event_time, event_time_reliable=True
                )
                if dec.action == "auto":
                    auto_users.append(uid)
                else:
                    queued_pairs.append(
                        (
                            PlannedTarget(
                                target_type="user",
                                target_id=uid,
                                channel=ch,
                                status=TARGET_STATUS_PENDING,
                                part_progress=(
                                    pending_deliv.user_starts.get(uid, 0)
                                    if pending_deliv
                                    else 0
                                ),
                                had_at_all_prefix=False,
                            ),
                            dec.reason,
                        )
                    )

            if not auto_groups and not auto_users:
                await self._enqueue_live_targets(
                    room_id=room_id,
                    status="end",
                    state=state,
                    session_id=session_id,
                    start_time=start_ts,
                    room_info=effective_room,
                    user_info=effective_user,
                    event_time=end_event_time,
                    event_time_reliable=True,
                    queued_pairs=queued_pairs,
                    confirmed_groups=list(state.end_delivered_groups),
                    confirmed_users=list(state.end_delivered_users),
                    rendered_message=pending_deliv.message if pending_deliv else None,
                    recovery_live=False,
                )
                await self._finish(room_id, state, "end")
                return True

            target_groups = auto_groups
            target_users = auto_users
        else:
            end_event_time = from_unix_timestamp(state.end_observed_at) or now

        queued_handled = False
        try:
            delivery = await self._send_notification(
                room_id,
                "end",
                state,
                event_time=end_event_time,
                queued_pairs=queued_pairs,
                prefetched_images=prefetched_images,
                room_info=room_info,
                user_info=user_info,
                target_groups=target_groups,
                target_users=target_users,
            )
            for target in delivery.targets:
                if target.success:
                    state.record_end_delivered(target.target_type, target.target_id)

            streamer_name = effective_user.name if effective_user else f"房间{room_id}"
            await self._record_auto_delivery(
                room_id=room_id,
                status="end",
                session_id=session_id,
                streamer_name=streamer_name,
                room_info=effective_room,
                event_time=end_event_time,
                delivery=delivery,
                pending=state.pending_end_delivery,
            )

            failed_groups, failed_users = failed_target_ids(delivery)
            if queue_active and (failed_groups or failed_users):
                channel_svc = self._get_channel_service()
                pending_deliv = state.pending_end_delivery
                online_failed_groups = []
                online_failed_users = []
                for gid in failed_groups:
                    ch = channel_for_target_id(gid)
                    dec = channel_svc.decide_for_channel(
                        ch, end_event_time, event_time_reliable=True
                    )
                    if dec.action == "queue":
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="group",
                                    target_id=gid,
                                    channel=ch,
                                    status=TARGET_STATUS_FAILED,
                                    part_progress=(
                                        pending_deliv.group_starts.get(gid, 0)
                                        if pending_deliv
                                        else 0
                                    ),
                                    had_at_all_prefix=False,
                                ),
                                dec.reason,
                            )
                        )
                    else:
                        online_failed_groups.append(gid)
                for uid in failed_users:
                    ch = channel_for_target_id(uid)
                    dec = channel_svc.decide_for_channel(
                        ch, end_event_time, event_time_reliable=True
                    )
                    if dec.action == "queue":
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="user",
                                    target_id=uid,
                                    channel=ch,
                                    status=TARGET_STATUS_FAILED,
                                    part_progress=(
                                        pending_deliv.user_starts.get(uid, 0)
                                        if pending_deliv
                                        else 0
                                    ),
                                    had_at_all_prefix=False,
                                ),
                                dec.reason,
                            )
                        )
                    else:
                        online_failed_users.append(uid)
                failed_groups, failed_users = online_failed_groups, online_failed_users

            if queue_active and queued_pairs:
                pending_deliv = state.pending_end_delivery
                try:
                    await self._enqueue_live_targets(
                        room_id=room_id,
                        status="end",
                        state=state,
                        session_id=session_id,
                        start_time=start_ts,
                        room_info=effective_room,
                        user_info=effective_user,
                        event_time=end_event_time,
                        event_time_reliable=True,
                        queued_pairs=queued_pairs,
                        confirmed_groups=list(state.end_delivered_groups),
                        confirmed_users=list(state.end_delivered_users),
                        rendered_message=(
                            pending_deliv.message if pending_deliv else None
                        ),
                        recovery_live=False,
                    )
                except Exception:
                    logger.opt(exception=True).warning(
                        "房间 {} 下播通知离线目标入队失败，保留待重试", room_id
                    )
                    for pt, _ in queued_pairs:
                        if (
                            pt.target_type == "group"
                            and pt.target_id not in failed_groups
                        ):
                            failed_groups.append(pt.target_id)
                        elif (
                            pt.target_type == "user"
                            and pt.target_id not in failed_users
                        ):
                            failed_users.append(pt.target_id)
            queued_handled = True
        except BaseException:
            if not queued_handled:
                self._restore_queued_to_pending_delivery(
                    state.pending_end_delivery, queued_pairs
                )
            raise

        if (not delivery.attempted and not failed_groups and not failed_users) or (
            not failed_groups and not failed_users
        ):
            await self._finish(room_id, state, "end")
            return True

        state.pending_end = True
        state.pending_end_groups = failed_groups
        state.pending_end_users = failed_users
        if state.pending_end_delivery is not None:
            state.pending_end_delivery.groups = failed_groups
            state.pending_end_delivery.users = failed_users
        await self._persist(room_id)
        return False

    async def _enqueue_live_targets(
        self,
        *,
        room_id: str,
        status: str,
        state: LiveRoomState,
        session_id: str,
        start_time: int,
        room_info: Optional[RoomInfo],
        user_info: Optional[UserInfo],
        event_time: Optional[datetime],
        event_time_reliable: bool,
        queued_pairs: list[tuple[PlannedTarget, str]],
        confirmed_groups: list[str],
        confirmed_users: list[str],
        rendered_message: Optional[Message] = None,
        recovery_live: bool = False,
        session: Any = None,
    ) -> None:
        if self._get_queue_store is None or not queued_pairs:
            return
        streamer_name = (user_info.name if user_info else None) or f"房间{room_id}"
        at_all_cfg = bool(self._get_at_all().get(room_id, True))
        reasons = [r for _, r in queued_pairs]
        reason = (
            REASON_LIVE_RECOVERY
            if REASON_LIVE_RECOVERY in reasons
            else (
                REASON_OFFLINE_BACKLOG
                if REASON_OFFLINE_BACKLOG in reasons
                else (
                    REASON_CHANNEL_OFFLINE
                    if REASON_CHANNEL_OFFLINE in reasons
                    else reasons[0]
                )
            )
        )
        targets: list[PlannedTarget] = []
        seen: set[tuple[str, str]] = set()
        for gid in confirmed_groups:
            seen.add(("group", gid))
            ch = channel_for_target_id(gid)
            targets.append(
                PlannedTarget(
                    target_type="group",
                    target_id=gid,
                    channel=ch,
                    status=TARGET_STATUS_SENT,
                    had_at_all_prefix=bool(
                        at_all_cfg and status == "start" and ch == CHANNEL_OFFICIAL_QQ
                    ),
                )
            )
        for uid in confirmed_users:
            seen.add(("user", uid))
            targets.append(
                PlannedTarget(
                    target_type="user",
                    target_id=uid,
                    channel=channel_for_target_id(uid),
                    status=TARGET_STATUS_SENT,
                    had_at_all_prefix=False,
                )
            )
        for pt, _ in queued_pairs:
            if (pt.target_type, pt.target_id) in seen:
                continue
            seen.add((pt.target_type, pt.target_id))
            targets.append(pt)

        req = build_live_enqueue_request(
            room_id=room_id,
            status=status,
            session_id=session_id,
            start_time=start_time,
            streamer_name=streamer_name,
            enqueue_reason=reason,
            targets=targets,
            event_time=event_time,
            event_time_reliable=event_time_reliable,
            observed_at=self._now(),
            at_all_configured=at_all_cfg and status == "start",
            room_info=room_info,
            user_info=user_info,
            duration_seconds=state.get_duration_seconds() if status == "end" else 0,
            start_delivery_recorded=state.start_delivery_recorded,
            recovery_live=recovery_live,
            rendered_message=rendered_message,
            card_enabled=self._sender.template_uses_card(status),
        )
        await self._get_queue_store().enqueue(req, session=session)

    async def retry_pending(
        self,
        room_id: str,
        state: LiveRoomState,
        room_info: Optional[RoomInfo],
        user_info: Optional[UserInfo],
        *,
        prefetched_start: Optional[PrefetchImages] = None,
        prefetched_end: Optional[PrefetchImages] = None,
        skip_start: bool = False,
        skip_end: bool = False,
    ) -> None:
        """重试 pending；与开播/关播投递共用 per-room lock，避免与 transition 交错重发。"""
        async with self._lock_for(room_id):
            await self.retry_pending_unlocked(
                room_id,
                state,
                room_info,
                user_info,
                prefetched_start=prefetched_start,
                prefetched_end=prefetched_end,
                skip_start=skip_start,
                skip_end=skip_end,
            )

    async def retry_prepared(self, room_id: str, state: LiveRoomState) -> None:
        """采集不可用时只续传完整消息快照，不重新生成通知。"""
        async with self._lock_for(room_id):
            await self.retry_pending_unlocked(
                room_id,
                state,
                state.room_info or state.last_live_room_info,
                state.user_info or state.last_live_user_info,
                skip_start=state.pending_start_delivery is None,
                skip_end=state.pending_end_delivery is None,
            )

    async def retry_pending_unlocked(
        self,
        room_id: str,
        state: LiveRoomState,
        room_info: Optional[RoomInfo],
        user_info: Optional[UserInfo],
        *,
        prefetched_start: Optional[PrefetchImages] = None,
        prefetched_end: Optional[PrefetchImages] = None,
        skip_start: bool = False,
        skip_end: bool = False,
    ) -> None:
        """已持有房间锁时调用（如 deliver_observed_* 内部）。"""
        if not skip_start and state.pending_start:
            if state.previous_status == LiveStatus.LIVE:
                # 过期轮询可能传入离线快照；pending start 须用开播快照
                start_room = state.last_live_room_info or room_info
                start_user = state.last_live_user_info or user_info
                logger.info("重试房间 {} 待投递的开播通知", room_id)
                await self.deliver_start(
                    room_id,
                    state,
                    room_info=start_room,
                    user_info=start_user,
                    prefetched_images=prefetched_start,
                )
            else:
                # 离线后仍可能有未完成的 start（短播取消等），先于 end 补发
                await self.deliver_pending_start_before_end(
                    room_id,
                    state,
                    user_info=state.last_live_user_info or user_info,
                    room_info=state.last_live_room_info,
                    prefetched_images=prefetched_start,
                )

        effective_room_info = room_info or state.room_info
        if (
            not skip_end
            and state.pending_end
            and state.previous_status != LiveStatus.LIVE
            and (
                effective_room_info is not None
                or state.pending_end_delivery is not None
            )
        ):
            logger.info("重试房间 {} 待投递的下播通知", room_id)
            await self.deliver_end(
                room_id,
                state,
                room_info=effective_room_info,
                user_info=user_info,
                prefetched_images=prefetched_end,
            )

    async def _send_notification(
        self,
        room_id: str,
        status: str,
        state: LiveRoomState,
        prefetched_images: Optional[PrefetchImages] = None,
        *,
        room_info: Optional[RoomInfo] = None,
        user_info: Optional[UserInfo] = None,
        target_groups: Optional[list[str]] = None,
        target_users: Optional[list[str]] = None,
        event_time: datetime | None,
        queued_pairs: list[tuple[PlannedTarget, str]],
    ) -> DeliveryResult:
        """发送直播通知，全部目标投递成功时返回 all_succeeded。"""
        group_mapping = self._get_group_mapping()
        user_mapping = self._get_user_mapping()
        groups = (
            target_groups
            if target_groups is not None
            else group_mapping.get(room_id, [])
        )
        users = (
            target_users if target_users is not None else user_mapping.get(room_id, [])
        )
        groups = [gid for gid in groups if gid in group_mapping.get(room_id, [])]
        users = [uid for uid in users if uid in user_mapping.get(room_id, [])]
        if not groups and not users:
            logger.debug("房间 {} 没有推送目标，跳过投递", room_id)
            return empty_delivery_result()

        effective_room_info = room_info if room_info is not None else state.room_info
        effective_user_info = user_info if user_info is not None else state.user_info

        streamer_name = (
            effective_user_info.name if effective_user_info else f"房间{room_id}"
        )

        duration_seconds = state.get_duration_seconds() if status == "end" else 0

        setattr(state, f"pending_{status}", True)
        await self._persist(room_id)

        def is_target_active(target_type: str, target_id: str) -> bool:
            if self._is_current_state is not None and not self._is_current_state(
                room_id, state
            ):
                return False
            mapping = (
                self._get_group_mapping()
                if target_type == "group"
                else self._get_user_mapping()
            )
            return target_id in mapping.get(room_id, [])

        channel_svc = (
            self._get_channel_service()
            if self._queue_enabled() and self._get_channel_service
            else None
        )
        deferred: dict[tuple[str, str], str] = {}

        def can_auto_send(kind: str, target: str) -> bool:
            if not is_target_active(kind, target):
                return False
            if channel_svc is not None:
                decision = channel_svc.decide_for_channel(
                    channel_for_target_id(target), event_time
                )
                if decision.action == "queue":
                    deferred[kind, target] = decision.reason
                    return False
            return True

        async def prepared(pending: PendingDelivery) -> None:
            pending.groups = [
                gid for gid in pending.groups if is_target_active("group", gid)
            ]
            pending.users = [
                uid for uid in pending.users if is_target_active("user", uid)
            ]
            setattr(state, f"pending_{status}_delivery", pending)
            await self._persist(room_id)

        async def checkpoint(_kind: str, _target: str, _next_part: int) -> None:
            await self._persist(room_id)

        send_kwargs: dict[str, Any] = {
            "status": status,
            "streamer_name": streamer_name,
            "room_info": effective_room_info,
            "target_groups": groups,
            "target_users": users,
            "user_info": effective_user_info,
            "duration_seconds": duration_seconds,
            "at_all_enabled": self._get_at_all().get(room_id, True),
            "prefetched_images": prefetched_images,
            "pending": getattr(state, f"pending_{status}_delivery"),
            "on_prepared": prepared,
            "on_part_sent": checkpoint,
            "is_target_active": can_auto_send,
        }
        if self._get_rate_limiter is not None and self._queue_enabled():
            try:
                if (
                    "rate_limiter"
                    in inspect.signature(self._sender.send_notification).parameters
                ):
                    interval_seconds, auto_rate_limit_enabled = (
                        self._get_rate_limit_settings()
                    )
                    send_kwargs["rate_limiter"] = self._get_rate_limiter()
                    send_kwargs["interval_seconds"] = interval_seconds
                    send_kwargs["auto_rate_limit_enabled"] = auto_rate_limit_enabled
            except TypeError, ValueError:
                pass

        delivery = await self._sender.send_notification(**send_kwargs)
        # 取消发送的目标不会出现在 DeliveryResult，仍须保留分段进度并等待人工放行。
        pending = getattr(state, f"pending_{status}_delivery")
        for (kind, target), reason in deferred.items():
            channel = channel_for_target_id(target)
            offset = 0
            if pending:
                starts = (
                    pending.group_starts if kind == "group" else pending.user_starts
                )
                offset = starts.get(target, 0)
            queued_pairs.append(
                (
                    PlannedTarget(
                        target_type=kind,
                        target_id=target,
                        channel=channel,
                        part_progress=offset,
                        had_at_all_prefix=bool(
                            offset
                            and pending
                            and pending.at_all
                            and kind == "group"
                            and channel == CHANNEL_OFFICIAL_QQ
                        ),
                    ),
                    reason,
                )
            )
        if delivery.all_succeeded:
            return delivery

        failed_targets = [
            f"{target.target_type}:{target.target_id}"
            for target in delivery.targets
            if not target.success
        ]
        logger.warning(
            "直播{}通知投递未全部成功: room_id={} failed={}",
            status,
            room_id,
            failed_targets,
        )
        return delivery
