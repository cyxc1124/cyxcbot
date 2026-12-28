"""直播监控通知投递编排与 pending 重试逻辑。"""

import asyncio
from collections.abc import Awaitable
from typing import Callable, Optional
from weakref import WeakSet

from nonebot.log import logger

from shared.notify.delivery import (
    DeliveryCapture,
    DeliveryResult,
    PendingDelivery,
    empty_delivery_result,
    retain_recipients,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo

from .card_generator import PrefetchImages
from .models import LiveRoomState
from .sender import LiveNotificationSender


def failed_target_ids(delivery: DeliveryResult) -> tuple[list[str], list[str]]:
    groups = [
        target.target_id
        for target in delivery.targets
        if target.target_type == "group"
        and not target.success
        and target.outcome is None
    ]
    users = [
        target.target_id
        for target in delivery.targets
        if target.target_type == "user"
        and not target.success
        and target.outcome is None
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
    ):
        self._sender = sender
        self._get_group_mapping = get_group_mapping
        self._get_user_mapping = get_user_mapping
        self._get_at_all = get_at_all
        self._persist_state = persist_state
        self._is_current_state = is_current_state
        # ponytail: per-room lock；短播时 end 须等 in-flight start 写完 pending
        self._room_locks: dict[str, asyncio.Lock] = {}
        self._captures: WeakSet[DeliveryCapture] = WeakSet()

    def capture(self, room_id: str) -> DeliveryCapture:
        capture = DeliveryCapture(
            room_id,
            list(self._get_group_mapping().get(room_id, [])),
            list(self._get_user_mapping().get(room_id, [])),
        )
        self._captures.add(capture)
        return capture

    def retain_configured_targets(self, room_states: dict[str, LiveRoomState]) -> None:
        groups, users = self._get_group_mapping(), self._get_user_mapping()
        for capture in self._captures:
            retain_recipients(
                capture, groups.get(capture.source, []), users.get(capture.source, [])
            )
        for room_id, state in room_states.items():
            active_groups, active_users = (
                groups.get(room_id, []),
                users.get(room_id, []),
            )
            for status in ("start", "end"):
                prefix = f"pending_{status}"
                if not getattr(state, prefix):
                    continue
                pending = getattr(state, f"{prefix}_delivery")
                if pending is not None:
                    retain_recipients(pending, active_groups, active_users)
                old_groups = getattr(state, f"{prefix}_groups")
                old_users = getattr(state, f"{prefix}_users")
                kept_groups = [g for g in old_groups if g in active_groups]
                kept_users = [u for u in old_users if u in active_users]
                if (
                    pending is None
                    and (old_groups or old_users)
                    and not (kept_groups or kept_users)
                ):
                    # 老格式的空名单表示按当前配置重试，不能将已清空的名单写成该格式。
                    getattr(state, f"clear_{prefix}")()
                    continue
                setattr(state, f"{prefix}_groups", kept_groups)
                setattr(state, f"{prefix}_users", kept_users)

    async def _persist(self, room_id: str) -> None:
        if self._persist_state is not None:
            await self._persist_state(room_id)

    async def _finish(self, room_id: str, state: LiveRoomState, status: str) -> None:
        attributes = [
            f"pending_{status}{suffix}"
            for suffix in ("", "_groups", "_users", "_delivery", "_observed_at")
        ]
        saved = {name: getattr(state, name) for name in attributes}
        getattr(state, f"clear_pending_{status}")()
        try:
            await self._persist(room_id)
        except BaseException:
            for name, value in saved.items():
                setattr(state, name, value)
            raise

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
    def _mark_pending_start_retry(
        state: LiveRoomState, capture: DeliveryCapture | None = None
    ) -> None:
        if not state.pending_start and capture is not None:
            state.pending_start_observed_at = capture.observed_at
        state.pending_start = True
        pending = state.pending_start_delivery or capture
        if pending:
            if not pending.groups and not pending.users:
                state.clear_pending_start()
                return
            state.pending_start_groups = pending.groups
            state.pending_start_users = pending.users

    @staticmethod
    def _mark_pending_end_retry(
        state: LiveRoomState, capture: DeliveryCapture | None = None
    ) -> None:
        if not state.pending_end and capture is not None:
            state.pending_end_observed_at = capture.observed_at
        state.pending_end = True
        pending = state.pending_end_delivery or capture
        if pending:
            if not pending.groups and not pending.users:
                state.clear_pending_end()
                return
            state.pending_end_groups = pending.groups
            state.pending_end_users = pending.users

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
        capture: DeliveryCapture | None = None,
    ) -> None:
        """确认开播：先同步观测状态，再投递开播通知。

        必须在任何 await 投递之前把 ``previous_status`` 设为 LIVE，否则
        WebSocket 与 API 轮询会在卡片生成窗口内各自再发一次开播通知。
        """
        capture = capture or self.capture(room_id)
        async with self._lock_for(room_id):
            if state.previous_status == LiveStatus.LIVE:
                return

            streamer_name = (
                (user_info or state.user_info).name
                if (user_info or state.user_info)
                else f"房间{room_id}"
            )
            logger.info("{}: {} (房间 {})", log_label, streamer_name, room_id)
            self.supersede_pending_end(room_id, state)
            self._mark_pending_start_retry(state, capture)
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
                self._mark_pending_start_retry(state, capture)

            try:
                await self._await_send_despite_cancel(
                    self.deliver_start(
                        room_id,
                        state,
                        capture=capture,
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
        capture: DeliveryCapture | None = None,
    ) -> None:
        """确认关播：先同步观测状态，再补发 pending start 并投递关播。

        必须在任何 await 投递之前把 ``previous_status`` 移出 LIVE，否则
        WebSocket 与 API 轮询会在卡片生成窗口内各自再发一次下播通知。
        与开播共用 per-room lock，避免短播时 end 抢在 in-flight start 写完
        ``pending_start`` 之前跑完补发检查。
        """
        capture = capture or self.capture(room_id)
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

            self._mark_pending_end_retry(state, capture)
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
                self._mark_pending_end_retry(state, capture)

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
                self._mark_pending_end_retry(state, capture)
                raise
            except Exception:
                _abandon_pending_start()
            try:
                await self._await_send_despite_cancel(
                    self.deliver_end(
                        room_id,
                        state,
                        capture=capture,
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
        capture: DeliveryCapture | None = None,
    ) -> bool:
        if state.pending_start and (
            state.pending_start_groups or state.pending_start_users
        ):
            target_groups = state.pending_start_groups
            target_users = state.pending_start_users
        else:
            target_groups = None
            target_users = None

        delivery = await self._send_notification(
            room_id,
            "start",
            state,
            capture=capture,
            prefetched_images=prefetched_images,
            room_info=room_info,
            user_info=user_info,
            target_groups=target_groups,
            target_users=target_users,
        )
        failed_groups, failed_users = failed_target_ids(delivery)
        if not delivery.attempted or not failed_groups and not failed_users:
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
        capture: DeliveryCapture | None = None,
    ) -> bool:
        if state.pending_end and (state.pending_end_groups or state.pending_end_users):
            target_groups = state.pending_end_groups
            target_users = state.pending_end_users
        else:
            target_groups = None
            target_users = None

        delivery = await self._send_notification(
            room_id,
            "end",
            state,
            capture=capture,
            prefetched_images=prefetched_images,
            room_info=room_info,
            user_info=user_info,
            target_groups=target_groups,
            target_users=target_users,
        )
        failed_groups, failed_users = failed_target_ids(delivery)
        if not delivery.attempted or not failed_groups and not failed_users:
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
        capture: DeliveryCapture | None,
        room_info: Optional[RoomInfo] = None,
        user_info: Optional[UserInfo] = None,
        target_groups: Optional[list[str]] = None,
        target_users: Optional[list[str]] = None,
    ) -> DeliveryResult:
        """发送直播通知，全部目标投递成功时返回 all_succeeded。"""
        saved = getattr(state, f"pending_{status}_delivery")
        restoring = capture is None and getattr(state, f"pending_{status}")
        capture = capture or self.capture(room_id)
        retain_recipients(
            capture,
            self._get_group_mapping().get(room_id, []),
            self._get_user_mapping().get(room_id, []),
        )
        if target_groups is not None and target_users is not None:
            retain_recipients(capture, target_groups, target_users)
        if saved is not None:
            retain_recipients(capture, saved.groups, saved.users)
        groups, users = capture.groups, capture.users
        if not groups and not users:
            logger.debug("房间 {} 没有推送目标，跳过投递", room_id)
            return empty_delivery_result()

        effective_room_info = room_info if room_info is not None else state.room_info
        effective_user_info = user_info if user_info is not None else state.user_info

        streamer_name = (
            effective_user_info.name if effective_user_info else f"房间{room_id}"
        )

        duration_seconds = state.get_duration_seconds() if status == "end" else 0

        if not restoring and getattr(state, f"pending_{status}_observed_at") is None:
            setattr(state, f"pending_{status}_observed_at", capture.observed_at)
        setattr(state, f"pending_{status}", True)
        setattr(state, f"pending_{status}_groups", groups)
        setattr(state, f"pending_{status}_users", users)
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
            original = capture.groups if target_type == "group" else capture.users
            return target_id in original and target_id in mapping.get(room_id, [])

        async def prepared(pending: PendingDelivery) -> None:
            if saved is None:
                # 重建正文的时间不能证明原订阅，沿用首次落盘的采集时间。
                pending.observed_at = getattr(state, f"pending_{status}_observed_at")
                pending.created_at_verified = pending.observed_at is not None
            pending.groups = [
                gid for gid in pending.groups if is_target_active("group", gid)
            ]
            pending.users = [
                uid for uid in pending.users if is_target_active("user", uid)
            ]
            setattr(state, f"pending_{status}_delivery", pending)
            setattr(state, f"pending_{status}_groups", pending.groups)
            setattr(state, f"pending_{status}_users", pending.users)
            await self._persist(room_id)

        async def persist() -> None:
            pending = getattr(state, f"pending_{status}_delivery")
            setattr(state, f"pending_{status}_groups", pending.groups)
            setattr(state, f"pending_{status}_users", pending.users)
            await self._persist(room_id)

        delivery = await self._sender.send_notification(
            status=status,
            streamer_name=streamer_name,
            room_info=effective_room_info,
            target_groups=capture.groups,
            target_users=capture.users,
            user_info=effective_user_info,
            duration_seconds=duration_seconds,
            at_all_enabled=self._get_at_all().get(room_id, True),
            prefetched_images=prefetched_images,
            pending=saved,
            on_prepared=prepared,
            persist=persist,
            is_target_active=is_target_active,
            handoff_factory=state.handoff_factory,
        )
        if delivery.all_succeeded:
            return delivery

        delivery = DeliveryResult(
            [
                target
                for target in delivery.targets
                if target.success
                or is_target_active(target.target_type, target.target_id)
            ]
        )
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
