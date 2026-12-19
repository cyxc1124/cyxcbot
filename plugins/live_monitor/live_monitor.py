"""
B站直播监控核心模块
负责监控直播间状态变化并发送通知
参考 blrec 的 LiveMonitor 设计

监控方式：
1. WebSocket 弹幕监听（主要）：实时监听 LIVE/PREPARING 命令
2. API 轮询（备用）：定时检查直播状态，防止 WebSocket 漏消息
"""

import asyncio
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from typing import Dict, Optional, Set

import aiohttp
from nonebot.log import logger
from nonebot_plugin_orm import get_session

from shared.config.service import get_config_service
from shared.db.defaults import utcnow
from shared.monitor.background_task import spawn_background_task
from shared.monitor.base import PollingMonitorMixin
from shared.monitor.check_cycle import CheckCycleLogger
from shared.monitor.concurrency import run_with_concurrency
from shared.monitor.poll_schedule import (
    LIVE_DANMAKU_CLIENT_START_GAP_SECONDS,
    resolve_live_poll_interval_seconds,
)
from shared.push import (
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    PLUGIN_LIVE_MONITOR,
    ChannelAvailabilityService,
    PushDispatcher,
    PushQueueStore,
    TargetRateLimiter,
    ensure_utc,
    get_push_dispatcher,
)
from utils.bilibili_api import LiveStatus, api_manager

from .card_generator import (
    close_card_image_downloader,
    init_card_image_downloader,
)
from .config import Config
from .danmaku_client import DanmakuClient
from .models import LiveRoomState
from .notification_delivery import LiveNotificationDelivery
from .poll_scheduler import register_poll_job, remove_poll_job
from .push_handler import LivePushHandler
from .sender import LiveNotificationSender
from .state_store import LiveMonitorStateStore

# 全局监控实例
live_monitor_instance: Optional["LiveMonitor"] = None
_config_reload_registered = False
_lifecycle_lock = asyncio.Lock()


async def sync_from_config_reload(snapshot) -> None:
    """Start, stop, or hot-reload live monitor to match config snapshot."""
    has_targets = bool(
        snapshot.live_monitor_mapping or snapshot.live_monitor_user_mapping
    )

    if live_monitor_instance is None:
        if has_targets:
            await start_live_monitor()
        return

    if not has_targets:
        # 先同步配置并移除房间状态，避免 in-flight 检查仍持有旧 mapping 误推送。
        await live_monitor_instance.reload_config()
        await stop_live_monitor()
        return

    await live_monitor_instance.reload_config()


async def _on_config_reload(snapshot):
    await sync_from_config_reload(snapshot)


def _ensure_config_reload_registered() -> None:
    global _config_reload_registered
    if not _config_reload_registered:
        get_config_service().register_reload_callback(_on_config_reload)
        _config_reload_registered = True


class LiveMonitor(PollingMonitorMixin):
    """B站直播监控核心类

    双重监控机制：
    1. WebSocket 弹幕客户端：实时监听开播/关播信号（秒级响应）
    2. API 轮询：定时检查状态（备用，防止 WebSocket 漏消息）
    """

    _monitor_label = "直播监控"

    def __init__(
        self,
        config: Config,
        *,
        channel_service: Optional[ChannelAvailabilityService] = None,
        queue_store: Optional[PushQueueStore] = None,
        rate_limiter: Optional[TargetRateLimiter] = None,
        dispatcher: Optional[PushDispatcher] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        self.config = config
        self.is_running = False
        # 房间状态缓存: room_id -> LiveRoomState
        self.room_states: Dict[str, LiveRoomState] = {}
        # 是否已完成首次基准记录（避免启动时已开播的房间误推送）
        self.initialized_rooms: Dict[str, bool] = {}
        # WebSocket 客户端: room_id -> DanmakuClient
        self._danmaku_clients: Dict[str, DanmakuClient] = {}
        # 每次注册客户端时递增，用于忽略过期的 in-flight start 失败
        self._danmaku_client_epoch: Dict[str, int] = {}
        # 热重载/启动时的房间初始化与弹幕连接：放后台，避免拖住保存配置的请求
        self._reload_tasks: Set[asyncio.Task] = set()
        # aiohttp session for WebSocket
        self._ws_session: Optional[aiohttp.ClientSession] = None
        # 通知发送器
        self._sender = LiveNotificationSender(
            include_room_info=config.include_room_info,
            templates=config.message_templates,
        )
        self._state_store = LiveMonitorStateStore()
        if dispatcher is None and any((channel_service, queue_store, rate_limiter)):
            dispatcher = PushDispatcher(
                store=queue_store,
                channel_service=channel_service,
                rate_limiter=rate_limiter,
            )
        self._dispatcher = dispatcher
        self._clock = clock or utcnow
        self._push_handler: Optional[LivePushHandler] = None
        self._delivery = LiveNotificationDelivery(self)
        self._cycle_logger = CheckCycleLogger("直播监控")
        self.last_check_at: Optional[str] = None
        self.checks_total = 0

    def _get_dispatcher(self) -> PushDispatcher:
        return self._dispatcher or get_push_dispatcher()

    def _now(self) -> datetime:
        now = ensure_utc(self._clock())
        assert now is not None
        return now

    def _register_push_handler(self) -> None:
        if self._push_handler is None:
            self._push_handler = LivePushHandler(self)
        self._get_dispatcher().register_handler(PLUGIN_LIVE_MONITOR, self._push_handler)

    def _unregister_push_handler(self) -> None:
        if self._push_handler is None:
            return
        dispatcher = self._get_dispatcher()
        if dispatcher.get_handler(PLUGIN_LIVE_MONITOR) is self._push_handler:
            dispatcher.register_handler(PLUGIN_LIVE_MONITOR, LivePushHandler(None))

    def _configured_room_ids(self) -> list[str]:
        return list(
            self.config.live_monitor_mapping | self.config.live_monitor_user_mapping
        )

    def _target_ids(self) -> list[str]:
        return self._configured_room_ids()

    async def _check_target(self, target_id: str) -> bool:
        return await self._check_room_status(target_id)

    def _is_active_room(self, room_id: str) -> bool:
        return (
            room_id in self.config.live_monitor_mapping
            or room_id in self.config.live_monitor_user_mapping
        )

    def _scheduled_poll_interval_seconds(self) -> int:
        return resolve_live_poll_interval_seconds(
            self.config.monitor_interval,
            use_websocket=self.config.use_websocket,
        )

    def _is_current_room_state(self, room_id: str, state: LiveRoomState) -> bool:
        """_is_active_room 校验配置映射；本方法校验 state 是否仍为 room_states 当前条目。"""
        return self.room_states.get(room_id) is state

    async def _delete_persisted_state(self, room_id: str) -> None:
        """清除 DB 中已停用/移除房间的持久化状态。"""
        async with self._state_store._persist_locks[room_id]:
            await self._state_store.delete(room_id)

    async def _remove_room(self, room_id: str) -> None:
        """停止监控并从运行时状态中移除房间。"""
        client = self._danmaku_clients.pop(room_id, None)
        if client:
            try:
                await client.stop()
                logger.debug("房间 {} WebSocket 监控已停止（配置已移除）", room_id)
            except Exception:
                logger.opt(exception=True).warning(
                    "停止房间 {} 弹幕客户端时出错", room_id
                )
        self._danmaku_client_epoch.pop(room_id, None)
        self.room_states.pop(room_id, None)
        self.initialized_rooms.pop(room_id, None)

    async def init_resources(self):
        """初始化资源"""
        # 初始化API管理器
        await api_manager.init(self.config.bilibili_cookie)

        # 初始化 WebSocket session
        self._ws_session = aiohttp.ClientSession()

        await init_card_image_downloader()

        # 初始化房间状态
        for room_id in self._configured_room_ids():
            if room_id not in self.room_states:
                self.room_states[room_id] = LiveRoomState(room_id=int(room_id))
            if room_id not in self.initialized_rooms:
                self.initialized_rooms[room_id] = False

        await self._load_persisted_states()

        if not self.config.bilibili_cookie:
            logger.warning("直播监控: 未登录 B 站 直播间信息可能无法获取")

        logger.info("直播监控已初始化，监控房间数: {}", len(self.room_states))

    async def _load_persisted_states(self):
        room_ids = self._configured_room_ids()
        await self._state_store.load(self.room_states, room_ids)

    async def _persist_state(self, room_id: str):
        if not self._is_active_room(room_id):
            return
        state = self.room_states.get(room_id)
        if not state:
            return
        await self._state_store.persist(
            room_id,
            state,
            check_still_valid=lambda: (
                self._is_active_room(room_id)
                and self._is_current_room_state(room_id, state)
            ),
        )

    async def reload_config(self):
        old_interval = self.config.monitor_interval
        old_ws = self.config.use_websocket
        old_configured_room_ids = set(self._configured_room_ids())
        old_room_ids = set(self.room_states.keys())
        old_cookie = self.config.bilibili_cookie
        self.config = Config.from_service()

        await api_manager.init(self.config.bilibili_cookie)

        new_room_ids_set = set(self._configured_room_ids())
        removed_room_ids = old_room_ids - new_room_ids_set
        for room_id in removed_room_ids:
            try:
                await self._remove_room(room_id)
                await self._delete_persisted_state(room_id)
            except Exception:
                logger.opt(exception=True).error("移除房间 {} 监控失败", room_id)
        if removed_room_ids:
            logger.info(
                "直播监控已移除 {} 个不再配置的房间: {}",
                len(removed_room_ids),
                ", ".join(sorted(removed_room_ids)),
            )

        readded_room_ids = new_room_ids_set - old_configured_room_ids
        for room_id in readded_room_ids:
            try:
                self.room_states.pop(room_id, None)
                self.initialized_rooms.pop(room_id, None)
                stale_client = self._danmaku_clients.pop(room_id, None)
                if stale_client:
                    try:
                        await stale_client.stop()
                    except Exception:
                        logger.opt(exception=True).warning(
                            "停止房间 {} 弹幕客户端时出错", room_id
                        )
                await self._delete_persisted_state(room_id)
            except Exception:
                logger.opt(exception=True).error("重置房间 {} 持久化状态失败", room_id)
        if readded_room_ids:
            logger.info(
                "直播监控已重新启用 {} 个房间，已重置监控状态: {}",
                len(readded_room_ids),
                ", ".join(sorted(readded_room_ids)),
            )

        new_room_ids: list[str] = list(readded_room_ids)
        for room_id in self._configured_room_ids():
            if room_id not in self.room_states:
                self.room_states[room_id] = LiveRoomState(room_id=int(room_id))
                self.initialized_rooms[room_id] = False
                if room_id not in new_room_ids:
                    new_room_ids.append(room_id)
            elif room_id not in self.initialized_rooms:
                self.initialized_rooms[room_id] = False

        if self.is_running:
            poll_interval = self._scheduled_poll_interval_seconds()
            if (
                old_interval != self.config.monitor_interval
                or old_ws != self.config.use_websocket
            ):
                register_poll_job(self._check_all_targets, poll_interval)
                logger.info("直播监控轮询间隔已更新为 {}秒", poll_interval)

            ws_toggled = old_ws != self.config.use_websocket
            if ws_toggled and not self.config.use_websocket:
                await self._stop_danmaku_clients()

            restart_room_ids: list[str] = []
            if (
                not ws_toggled
                and self.config.use_websocket
                and old_cookie != self.config.bilibili_cookie
            ):
                restart_room_ids = [
                    room_id
                    for room_id in self._configured_room_ids()
                    if room_id not in new_room_ids
                ]

            if (
                new_room_ids
                or restart_room_ids
                or (ws_toggled and self.config.use_websocket)
            ):
                spawn_background_task(
                    "直播监控热重载应用",
                    self._apply_reload_changes(
                        new_room_ids,
                        restart_room_ids,
                        start_all=ws_toggled,
                    ),
                    tasks=self._reload_tasks,
                )

        self._sender.include_room_info = self.config.include_room_info
        self._sender.templates = self.config.message_templates

        poll_interval = self._scheduled_poll_interval_seconds()
        logger.info(
            "直播监控配置已热重载: {} 个房间, 轮询间隔 {}秒, WebSocket={}",
            len(self._configured_room_ids()),
            poll_interval,
            "开启" if self.config.use_websocket else "关闭",
        )

    def _should_connect_danmaku(self, room_id: str) -> bool:
        """后台连接前复查：监控仍运行、WebSocket 仍开启、房间仍启用。"""
        return (
            self.is_running
            and self.config.use_websocket
            and self._is_active_room(room_id)
        )

    async def _apply_reload_changes(
        self,
        new_room_ids: list[str],
        restart_room_ids: list[str],
        *,
        start_all: bool,
    ) -> None:
        """后台：先给新房间建基准，再按需重建/启动弹幕客户端（逐个间隔，避免同时连接过多）。"""
        if new_room_ids:
            await run_with_concurrency(new_room_ids, self._initialize_room)

        for room_id in restart_room_ids:
            if not self._should_connect_danmaku(room_id):
                continue
            try:
                await self._restart_single_danmaku_client(room_id)
            except Exception:
                logger.opt(exception=True).error(
                    "房间 {} Cookie 热更新 WebSocket 客户端失败", room_id
                )
            await asyncio.sleep(LIVE_DANMAKU_CLIENT_START_GAP_SECONDS)
        if restart_room_ids:
            logger.info(
                "直播监控 Cookie 已变更，已更新 {} 个 WebSocket 客户端",
                len(restart_room_ids),
            )

        connect_ids = self._configured_room_ids() if start_all else new_room_ids
        for room_id in connect_ids:
            if not self._should_connect_danmaku(room_id):
                continue
            try:
                await self._start_single_danmaku_client(room_id)
            except Exception:
                logger.opt(exception=True).error("房间 {} 弹幕客户端启动失败", room_id)
            await asyncio.sleep(LIVE_DANMAKU_CLIENT_START_GAP_SECONDS)

    async def drain_reload_tasks(self) -> None:
        """等待热重载触发的后台任务完成。"""
        while self._reload_tasks:
            await asyncio.gather(*list(self._reload_tasks), return_exceptions=True)

    async def _cancel_reload_tasks(self) -> None:
        tasks = list(self._reload_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def start_monitoring(self):
        """启动监控"""
        self.is_running = True

        # 初始化资源
        await self.init_resources()
        self._register_push_handler()

        # 每次启动都重新建立基准，避免启动时已开播的房间误推送
        for room_id in self.room_states:
            self.initialized_rooms[room_id] = False

        # 首次检查，初始化各房间状态
        logger.info("正在初始化各直播间状态...")
        await self._init_room_states()

        # 根据配置决定监控方式
        if self.config.use_websocket:
            # 启动 WebSocket 弹幕客户端（主要监控方式）
            logger.info("正在启动 WebSocket 实时监控...")
            # 逐房间间隔连接较慢，放后台以免拖住启动（保存配置）请求
            spawn_background_task(
                "直播监控弹幕客户端启动",
                self._start_danmaku_clients(),
                tasks=self._reload_tasks,
            )

            # API 轮询作为备用，间隔较长
            poll_interval = self._scheduled_poll_interval_seconds()
            logger.info(
                "直播监控已启动：WebSocket 实时监控 + API 轮询备用（间隔 {}秒）",
                poll_interval,
            )
        else:
            # 仅使用 API 轮询
            poll_interval = self._scheduled_poll_interval_seconds()
            logger.info("直播监控已启动：仅 API 轮询模式（间隔 {}秒）", poll_interval)

        register_poll_job(self._check_all_targets, poll_interval)

    async def stop_monitoring(self):
        """停止监控"""
        logger.info("正在停止直播监控...")
        self.is_running = False

        await self._cancel_reload_tasks()

        # 停止所有 WebSocket 客户端
        await self._stop_danmaku_clients()

        # 关闭 WebSocket session
        if self._ws_session and not self._ws_session.closed:
            await self._ws_session.close()
            self._ws_session = None

        remove_poll_job()
        self._unregister_push_handler()

        # api_manager 与 B 站链接解析共用，不在此关闭；进程退出时由插件 shutdown 关闭。

        await close_card_image_downloader()

        logger.info("直播监控已完全停止")

    async def _start_danmaku_clients(self):
        """启动所有房间的弹幕客户端"""
        for room_id in self._configured_room_ids():
            if not self._should_connect_danmaku(room_id):
                continue
            try:
                await self._start_single_danmaku_client(room_id)
            except Exception:
                logger.opt(exception=True).error("房间 {} 弹幕客户端启动失败", room_id)
            # 避免同时连接过多
            await asyncio.sleep(LIVE_DANMAKU_CLIENT_START_GAP_SECONDS)

    async def _restart_single_danmaku_client(self, room_id: str) -> None:
        """停止并重建单个房间的弹幕客户端（凭据变更等场景）。"""
        old_client = self._danmaku_clients.pop(room_id, None)
        try:
            await self._start_single_danmaku_client(room_id)
        except BaseException:
            if old_client is not None:
                self._danmaku_clients[room_id] = old_client
            raise

        if old_client:
            try:
                await old_client.stop()
                logger.debug("房间 {} WebSocket 监控已停止（凭据变更）", room_id)
            except Exception:
                logger.opt(exception=True).warning(
                    "停止房间 {} 弹幕客户端时出错", room_id
                )

    async def _start_single_danmaku_client(self, room_id: str):
        """启动单个房间的弹幕客户端"""
        if room_id in self._danmaku_clients:
            return

        # 创建弹幕客户端
        client = DanmakuClient(
            session=self._ws_session,
            room_id=int(room_id),
            cookie=self.config.bilibili_cookie,
        )

        async def on_live():
            if self._danmaku_clients.get(room_id) is client:
                await self._handle_live_signal(room_id)

        async def on_preparing(round_status: Optional[int]):
            if self._danmaku_clients.get(room_id) is client:
                await self._handle_preparing_signal(room_id, round_status)

        client.on_live = on_live
        client.on_preparing = on_preparing

        start_epoch = self._danmaku_client_epoch.get(room_id, 0) + 1
        self._danmaku_client_epoch[room_id] = start_epoch
        self._danmaku_clients[room_id] = client
        try:
            await client.start()
        except Exception:
            # 仅移除本次 epoch 仍有效的注册，避免 Cookie 热重载等场景下
            # 过期的 in-flight 启动失败误删已替换或已恢复的旧客户端。
            if (
                self._danmaku_client_epoch.get(room_id) == start_epoch
                and self._danmaku_clients.get(room_id) is client
            ):
                self._danmaku_clients.pop(room_id, None)
            raise
        logger.debug("房间 {} WebSocket 监控已启动", room_id)

    async def _stop_danmaku_clients(self):
        """停止所有弹幕客户端"""
        for room_id, client in list(self._danmaku_clients.items()):
            try:
                await client.stop()
                logger.debug("房间 {} 弹幕客户端已停止", room_id)
            except Exception:
                logger.opt(exception=True).warning(
                    "停止房间 {} 弹幕客户端时出错", room_id
                )
        self._danmaku_clients.clear()
        self._danmaku_client_epoch.clear()
        logger.info("所有 WebSocket 客户端已停止")

    async def _handle_live_signal(self, room_id: str):
        await self._observe_room(room_id)

    async def _handle_preparing_signal(self, room_id: str, round_status: Optional[int]):
        # 弹幕只触发复核，HTTP 查询失败不能单凭信号判定下播。
        await self._observe_room(room_id)

    async def _initialize_room(self, room_id: str) -> bool:
        return await self._observe_room(room_id, initializing=True)

    async def _init_room_states(self):
        await run_with_concurrency(list(self.room_states), self._initialize_room)

    async def _check_room_status(self, room_id: str) -> bool:
        if not self._is_active_room(room_id):
            return True
        self.checks_total += 1
        return await self._observe_room(room_id)

    async def _observe_room(self, room_id: str, *, initializing: bool = False) -> bool:
        state = self.room_states.get(room_id)
        if state is None or not self._is_active_room(room_id):
            return not initializing
        epoch = state.observation_epoch
        dispatcher = self._get_dispatcher()
        epochs = {
            name: channel.epoch
            for name, channel in dispatcher.channel_service.snapshot_all().items()
            if channel.available
        }
        try:
            room, user = await api_manager.get_room_and_user_info(int(room_id))
        except Exception:
            logger.opt(exception=True).warning("无法核实房间 {} 直播状态", room_id)
            room, user = None, None

        now = self._now()
        staged = None
        try:
            async with (
                self._delivery._lock_for(room_id),
                self._state_store._persist_locks[room_id],
            ):
                if not self._is_active_room(room_id) or not self._is_current_room_state(
                    room_id, state
                ):
                    return not initializing
                initialized = self.initialized_rooms.get(room_id, False)
                if initializing and initialized:
                    return True
                decision = state.assess(room, epoch)
                if decision in ("unknown", "stale") or room is None:
                    if state.observation_epoch != epoch:
                        return True
                    if state.has_persisted_state and not state.recovery_status:
                        state.recovery_status = "直播间快照过期或无法核实，等待下次检查"
                        async with get_session() as db, db.begin():
                            await self._state_store.persist(room_id, state, session=db)
                    return False

                baseline = not initialized and not state.has_persisted_state
                was_live = state.previous_status == LiveStatus.LIVE
                candidate = deepcopy(state)
                if decision == "new":
                    candidate.begin_session(room.live_start_time)
                    candidate.session_observed_at = int(now.timestamp())
                candidate.sync_observed_status(
                    room,
                    room.live_status,
                    new_user_info=user,
                    start_time=room.live_start_time
                    if room.live_status == LiveStatus.LIVE
                    else None,
                )
                if room.live_status == LiveStatus.LIVE:
                    candidate.live_epochs = epochs
                    if not candidate.session_id and candidate.start_time:
                        candidate.session_id = candidate.make_session_id(
                            candidate.start_time
                        )
                elif candidate.live_epochs is not None:
                    # B 站不提供实际下播时间。跨过离线窗口的下播不能算作在线发生。
                    epochs = {
                        ch: value
                        for ch, value in epochs.items()
                        if candidate.live_epochs.get(ch) == value
                    }
                candidate.recovery_status = None
                # 只有观测、全部目标及自动计划一起提交成功后才能替换当前状态。
                async with get_session() as db, db.begin():
                    if not baseline and (
                        not initialized
                        or decision == "new"
                        or (decision == "ended" and was_live)
                        or candidate.pending_start
                        or candidate.pending_end
                    ):
                        staged = await self._delivery.reconcile(
                            candidate,
                            session=db,
                            new_session=decision == "new",
                            was_live=was_live,
                            recovering=not initialized,
                            now=now,
                            epochs=epochs,
                        )
                    candidate.clear_pending_start()
                    candidate.clear_pending_end()
                    await self._state_store.persist(room_id, candidate, session=db)
                    if not self._is_active_room(
                        room_id
                    ) or not self._is_current_room_state(room_id, state):
                        await db.rollback()
                        return not initializing
                if not self._is_current_room_state(room_id, state):
                    return not initializing
                vars(state).update(vars(candidate))
                self.initialized_rooms[room_id] = True
        except Exception:
            logger.opt(exception=True).error("保存房间 {} 场次和推送计划失败", room_id)
            return False

        if staged is not None:
            # 等待目标限速和回执期间必须允许同房间的新观测撤销本场执行权。
            task = dispatcher.start_auto(staged)
            if task is not None:
                await asyncio.shield(task)
        return True

    async def record_manual_delivery(
        self,
        room_id: str,
        *,
        event_type: str,
        event_id: str,
        target_type: str,
        target_id: str,
    ) -> None:
        """自动与人工发送共用台账，只取持久化锁，避免与目标执行槽互等。"""
        async with self._state_store._persist_locks[room_id]:
            room_state = self.room_states.get(room_id)
            if room_state is None or room_state.session_id != event_id:
                return
            if event_type == EVENT_TYPE_LIVE_START:
                room_state.record_start_delivered(target_type, target_id)
            elif event_type == EVENT_TYPE_LIVE_END:
                room_state.record_end_delivered(target_type, target_id)
            else:
                return
            if not self._is_active_room(room_id):
                return
            async with get_session() as db:
                async with db.begin():
                    if (
                        event_type == EVENT_TYPE_LIVE_START
                        and room_state.previous_status != LiveStatus.LIVE
                    ):
                        # 下播决定先于在途开播回执提交。只补入收到回执的原目标，等待人工确认。
                        late = deepcopy(room_state)
                        late.pending_end = True
                        setattr(late, f"pending_end_{target_type}s", [target_id])
                        await self._delivery.stage(
                            late,
                            session=db,
                            recovering=True,
                            now=self._now(),
                            epochs={},
                        )
                    await self._state_store.persist(
                        room_id,
                        room_state,
                        session=db,
                        check_still_valid=lambda: self._is_active_room(room_id),
                    )

    async def check_room_now(self, room_id: str) -> Optional[Dict]:
        """立即检查指定房间的状态（用于手动触发）"""
        room_info, user_info = await api_manager.get_room_and_user_info(int(room_id))

        if room_info:
            return {
                "room_id": room_info.room_id,
                "streamer_name": user_info.name if user_info else f"房间{room_id}",
                "title": room_info.title,
                "is_living": room_info.is_living(),
                "live_status": room_info.live_status.name,
                "area": f"{room_info.parent_area_name} - {room_info.area_name}",
                "online": room_info.online,
            }
        return None


# 插件启动和关闭函数
async def start_live_monitor():
    """启动直播监控"""
    global live_monitor_instance

    async with _lifecycle_lock:
        _ensure_config_reload_registered()

        if live_monitor_instance is not None:
            if live_monitor_instance.is_running:
                logger.warning("直播监控已在运行中")
                return
            live_monitor_instance = None

        config = Config.from_service()

        # 检查是否有配置的房间
        if not (config.live_monitor_mapping or config.live_monitor_user_mapping):
            get_push_dispatcher().register_handler(
                PLUGIN_LIVE_MONITOR, LivePushHandler(None)
            )
            logger.warning("未配置任何直播间监控，跳过启动")
            return

        group_count = sum(
            len(groups) for groups in config.live_monitor_mapping.values()
        )
        user_count = sum(
            len(users) for users in config.live_monitor_user_mapping.values()
        )
        mode = "WebSocket+轮询备用" if config.use_websocket else "仅轮询"
        logger.info(
            "准备启动直播监控: {} 个房间, {} 个群推送目标, {} 个好友推送目标, "
            "模式 {}, 间隔 {}秒",
            len(
                set(config.live_monitor_mapping) | set(config.live_monitor_user_mapping)
            ),
            group_count,
            user_count,
            mode,
            config.monitor_interval,
        )

        try:
            # 创建监控实例
            live_monitor_instance = LiveMonitor(config)

            # 启动监控
            await live_monitor_instance.start_monitoring()

            logger.info("B站直播监控已启动")

        except Exception:
            logger.opt(exception=True).error("启动直播监控失败")
            if live_monitor_instance is not None:
                live_monitor_instance._unregister_push_handler()
            live_monitor_instance = None
            get_push_dispatcher().register_handler(
                PLUGIN_LIVE_MONITOR, LivePushHandler(None)
            )


async def stop_live_monitor():
    """停止直播监控"""
    global live_monitor_instance

    async with _lifecycle_lock:
        if not live_monitor_instance:
            return

        logger.info("正在停止直播监控...")

        try:
            await live_monitor_instance.stop_monitoring()
            live_monitor_instance = None
            logger.info("直播监控已完全停止")

        except Exception:
            logger.opt(exception=True).error("停止直播监控时出错")
            live_monitor_instance = None
            get_push_dispatcher().register_handler(
                PLUGIN_LIVE_MONITOR, LivePushHandler(None)
            )
