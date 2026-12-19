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
    CHANNEL_OFFICIAL_QQ,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    PLUGIN_LIVE_MONITOR,
    REASON_LIVE_RECOVERY,
    TARGET_STATUS_PENDING,
    ChannelAvailabilityService,
    PlannedTarget,
    PushDispatcher,
    PushQueueStore,
    TargetRateLimiter,
    channel_for_target_id,
    ensure_utc,
    from_unix_timestamp,
    get_channel_availability_service,
    get_push_dispatcher,
    get_push_queue_store,
    get_target_rate_limiter,
)
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo, api_manager

from .card_generator import (
    close_card_image_downloader,
    init_card_image_downloader,
    prefetch_card_images,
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
    has_targets = bool(snapshot.live_monitor_mapping)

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
        use_push_queue: Optional[bool] = None,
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
        self._channel_service = channel_service
        self._queue_store = queue_store
        self._rate_limiter = rate_limiter
        self._dispatcher = dispatcher
        self._clock: Callable[[], datetime] = clock or utcnow
        self._use_push_queue_override = use_push_queue
        self._push_handler: Optional[LivePushHandler] = None
        self._delivery = LiveNotificationDelivery(
            self._sender,
            get_group_mapping=lambda: self.config.live_monitor_mapping,
            get_user_mapping=lambda: self.config.live_monitor_user_mapping,
            get_at_all=lambda: self.config.live_at_all,
            persist_state=lambda room_id: self._persist_state(room_id),
            is_current_state=self._is_current_room_state,
            get_channel_service=self._get_channel_service,
            get_queue_store=self._get_queue_store,
            get_rate_limiter=self._get_rate_limiter,
            is_queue_active=self._is_queue_active,
            clock=self._now,
        )
        self._cycle_logger = CheckCycleLogger("直播监控")
        self.last_check_at: Optional[str] = None
        self.checks_total = 0

    def _get_channel_service(self) -> ChannelAvailabilityService:
        return self._channel_service or get_channel_availability_service()

    def _get_queue_store(self) -> PushQueueStore:
        return self._queue_store or get_push_queue_store()

    def _get_rate_limiter(self) -> TargetRateLimiter:
        return self._rate_limiter or get_target_rate_limiter()

    def _get_dispatcher(self) -> PushDispatcher:
        return self._dispatcher or get_push_dispatcher()

    def _now(self) -> datetime:
        now = ensure_utc(self._clock())
        assert now is not None
        return now

    def _is_queue_active(self) -> bool:
        override = getattr(self, "_use_push_queue_override", None)
        if override is not None:
            return bool(override)
        if (
            getattr(self, "_channel_service", None) is not None
            or getattr(self, "_queue_store", None) is not None
            or getattr(self, "_push_handler", None) is not None
        ):
            return True
        return get_channel_availability_service().has_recorded_lifecycle()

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
        return list(self.config.live_monitor_mapping.keys())

    def _target_ids(self) -> list[str]:
        return self._configured_room_ids()

    async def _check_target(self, target_id: str) -> bool:
        return await self._check_room_status(target_id)

    def _is_active_room(self, room_id: str) -> bool:
        return room_id in self.config.live_monitor_mapping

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
        for room_id in self.config.live_monitor_mapping.keys():
            if room_id not in self.room_states:
                self.room_states[room_id] = LiveRoomState(room_id=int(room_id))
            if room_id not in self.initialized_rooms:
                self.initialized_rooms[room_id] = False

        await self._load_persisted_states()

        if not self.config.bilibili_cookie:
            logger.warning("直播监控: 未登录 B 站 直播间信息可能无法获取")

        logger.info("直播监控已初始化，监控房间数: {}", len(self.room_states))

    async def _load_persisted_states(self):
        room_ids = list(self.config.live_monitor_mapping.keys())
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
            include_session_ledger=self._is_queue_active(),
        )

    async def reload_config(self):
        old_interval = self.config.monitor_interval
        old_ws = self.config.use_websocket
        old_configured_room_ids = set(self.config.live_monitor_mapping.keys())
        old_room_ids = set(self.room_states.keys())
        old_cookie = self.config.bilibili_cookie
        self.config = Config.from_service()

        await api_manager.init(self.config.bilibili_cookie)

        new_room_ids_set = set(self.config.live_monitor_mapping.keys())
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
        for room_id in self.config.live_monitor_mapping.keys():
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
            len(self.config.live_monitor_mapping),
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

    async def _fetch_room_info_with_prefetch(
        self, room_id: str, status: str, state: LiveRoomState
    ):
        """并行拉取最新房间信息，并在需要卡片时预下载素材。"""
        prefetch_task = None
        if self._sender.template_uses_card(status):
            prefetch_task = asyncio.create_task(
                prefetch_card_images(state.user_info, state.room_info)
            )

        room_info, user_info = await api_manager.get_room_and_user_info(int(room_id))

        prefetched = None
        if prefetch_task:
            try:
                prefetched = await prefetch_task
            except Exception:
                logger.opt(exception=True).warning(
                    "房间 {} 卡片素材预下载失败", room_id
                )

        return room_info, user_info, prefetched

    async def _handle_live_signal(self, room_id: str):
        """处理开播信号（来自 WebSocket）"""
        logger.debug("房间 {} 收到开播信号", room_id)

        if not self._is_active_room(room_id):
            return

        if not self.initialized_rooms.get(room_id, False):
            await self._initialize_room(room_id)
            return

        state = self.room_states.get(room_id)
        if not state:
            return

        observation_epoch = state.observation_epoch
        # 获取最新房间信息（卡片素材与 API 并行预取）
        room_info, user_info, prefetched = await self._fetch_room_info_with_prefetch(
            room_id, "start", state
        )

        if not self._is_active_room(room_id):
            return
        if not self._is_current_room_state(room_id, state):
            return

        if not room_info:
            logger.debug("房间 {} 获取信息失败", room_id)
            await self._delivery.retry_prepared(room_id, state)
            return

        # 相对当前 previous_status 重检；epoch 变化时仅放行「开播」类更新观测
        is_live_began, is_live_ended, new_status, start_time = (
            state.detect_status_change(room_info)
        )
        stale = state.observation_epoch != observation_epoch
        if stale and not is_live_began:
            logger.debug("房间 {} 观测已过期，忽略本次开播信号", room_id)
            return
        if stale and is_live_began and not state.is_newer_live_stream(room_info):
            logger.debug("房间 {} 观测已过期，忽略同一场次的滞后开播快照", room_id)
            return
        if stale:
            logger.debug("房间 {} 观测代数已变，快照仍为开播，继续投递", room_id)

        if is_live_began:
            await self._delivery.deliver_observed_live_start(
                room_id,
                state,
                room_info=room_info,
                user_info=user_info,
                prefetched=prefetched,
                observed_status=new_status,
                start_time=start_time,
                confirm_observed_status=self._confirm_observed_status,
                retry_pending=self._delivery.retry_pending_unlocked,
                log_label="确认开播",
            )
        elif is_live_ended and not stale:
            await self._delivery.deliver_observed_live_end(
                room_id,
                state,
                room_info=room_info,
                user_info=user_info,
                prefetched=prefetched,
                observed_status=new_status,
                confirm_observed_status=self._confirm_observed_status,
                retry_pending=self._delivery.retry_pending_unlocked,
            )
        elif not stale:
            state.sync_observed_status(
                room_info,
                room_info.live_status,
                new_user_info=user_info,
            )

    async def _handle_preparing_signal(self, room_id: str, round_status: Optional[int]):
        """处理关播信号（来自 WebSocket）"""
        logger.debug("房间 {} 收到关播信号 (round={})", room_id, round_status)

        if not self._is_active_room(room_id):
            return

        if not self.initialized_rooms.get(room_id, False):
            await self._initialize_room(room_id)
            return

        state = self.room_states.get(room_id)
        if not state:
            return

        observation_epoch = state.observation_epoch
        # 获取最新房间信息（卡片素材与 API 并行预取）
        room_info, user_info, prefetched = await self._fetch_room_info_with_prefetch(
            room_id, "end", state
        )

        if not self._is_active_room(room_id):
            return
        if not self._is_current_room_state(room_id, state):
            return
        if state.observation_epoch != observation_epoch:
            logger.debug("房间 {} 观测已过期，忽略本次关播信号", room_id)
            return

        if room_info:
            _, is_live_ended, observed_status, _ = state.detect_status_change(room_info)
        else:
            is_live_ended = state.previous_status == LiveStatus.LIVE
            observed_status = (
                LiveStatus.ROUND if round_status == 1 else LiveStatus.PREPARING
            )

        if is_live_ended:
            await self._delivery.deliver_observed_live_end(
                room_id,
                state,
                room_info=room_info,
                user_info=user_info,
                prefetched=prefetched,
                observed_status=observed_status,
                confirm_observed_status=self._confirm_observed_status,
                retry_pending=self._delivery.retry_pending_unlocked,
            )
        elif not room_info:
            await self._delivery.retry_prepared(room_id, state)

    async def _initialize_room(self, room_id: str) -> bool:
        """首次订阅建立基准；已有持久化状态的房间重启/恢复时先核实当前场次再按规则入队。"""
        if not self._is_active_room(room_id):
            return False

        state = self.room_states.get(room_id)
        if not state:
            return False

        queue_active = self._is_queue_active()

        try:
            if not queue_active and (state.pending_start or state.pending_end):
                self.initialized_rooms[room_id] = True
                await self._delivery.retry_prepared(room_id, state)
                logger.info("房间 {} 已恢复待投递直播通知", room_id)
                return True

            room_info, user_info = await api_manager.get_room_and_user_info(
                int(room_id)
            )

            if not room_info:
                if queue_active and state.has_persisted_state:
                    state.recovery_status = (
                        "恢复核实直播间状态失败，暂不发送并等待下次核实"
                    )
                    try:
                        await self._persist_state(room_id)
                    except Exception:
                        logger.debug("持久化房间 {} 核实失败状态出错（忽略）", room_id)
                logger.warning("无法获取房间 {} 的初始状态", room_id)
                return False

            if not self._is_active_room(room_id):
                return False
            if not self._is_current_room_state(room_id, state):
                return False

            async with self._delivery._lock_for(room_id):
                if self.initialized_rooms.get(room_id, False):
                    return True
                if not self._is_active_room(room_id) or not self._is_current_room_state(
                    room_id, state
                ):
                    return False

                if queue_active and state.has_persisted_state:
                    await self._reconcile_room_recovery_unlocked(
                        room_id, state, room_info, user_info
                    )
                    return True

                # 首次订阅：只记录当前直播状态为基准，不触发自动推送也不入队。
                state.room_info = room_info
                state.user_info = user_info
                state.previous_status = room_info.live_status
                state.clear_pending_start()
                state.clear_pending_end()
                state.recovery_status = None

                if room_info.is_living():
                    state.start_time = room_info.live_start_time or int(
                        self._now().timestamp()
                    )
                    state.begin_session(state.start_time)
                    streamer_name = user_info.name if user_info else f"房间{room_id}"
                    logger.info(
                        "房间 {} ({}) 首次基准：当前正在直播，不推送",
                        room_id,
                        streamer_name,
                    )
                else:
                    state.start_delivery_recorded = True
                    streamer_name = user_info.name if user_info else f"房间{room_id}"
                    logger.info(
                        "房间 {} ({}) 首次基准：当前未开播", room_id, streamer_name
                    )

                await self._persist_state(room_id)
                self.initialized_rooms[room_id] = True
                return True
        except Exception:
            if queue_active and state.has_persisted_state:
                state.recovery_status = "恢复核实直播间状态异常，暂不发送并等待下次核实"
                try:
                    await self._persist_state(room_id)
                except Exception:
                    pass
            logger.opt(exception=True).error("初始化房间 {} 状态失败", room_id)

        return False

    async def _reconcile_room_recovery(
        self,
        room_id: str,
        state: LiveRoomState,
        room_info: RoomInfo,
        user_info: Optional[UserInfo],
    ) -> None:
        """按场次与已送达台账核实恢复后的直播状态，避免盲发或重放历史通知（#464）。"""
        async with self._delivery._lock_for(room_id):
            await self._reconcile_room_recovery_unlocked(
                room_id, state, room_info, user_info
            )

    async def _reconcile_room_recovery_unlocked(
        self,
        room_id: str,
        state: LiveRoomState,
        room_info: RoomInfo,
        user_info: Optional[UserInfo],
    ) -> None:
        """已持有房间锁时执行恢复对账，并在事务失败时完整回滚内存状态。"""
        if self.initialized_rooms.get(room_id, False):
            return
        if not self._is_active_room(room_id) or not self._is_current_room_state(
            room_id, state
        ):
            return

        store = self._get_queue_store()
        channel_svc = self._get_channel_service()
        now = self._now()
        configured_groups = list(self.config.live_monitor_mapping.get(room_id, []))
        configured_users = list(self.config.live_monitor_user_mapping.get(room_id, []))

        auto_start_after: Optional[tuple[int, str]] = None

        async with self._state_store._persist_locks[room_id]:
            prev_status = state.previous_status
            prev_session_id = state.session_id or (
                state.make_session_id(state.start_time) if state.start_time else ""
            )
            curr_is_live = room_info.is_living()
            curr_start_time = int(room_info.live_start_time or 0) if curr_is_live else 0
            curr_session_id = (
                state.make_session_id(curr_start_time)
                if curr_is_live and curr_start_time > 0
                else ""
            )
            # B 站直播中偶尔返回 live_start_time=0：若上次已为 LIVE，仍按同场次处理，不清空已送达台账。
            same_live_session = bool(
                curr_is_live
                and prev_status == LiveStatus.LIVE
                and (
                    curr_start_time == 0
                    or (curr_session_id and curr_session_id == prev_session_id)
                )
            )

            # 快照内存状态，若事务回滚则完整恢复，绝不留下半更新内存状态。
            state_snapshot = {
                "previous_status": state.previous_status,
                "start_time": state.start_time,
                "session_id": state.session_id,
                "room_info": state.room_info,
                "user_info": state.user_info,
                "last_live_room_info": state.last_live_room_info,
                "last_live_user_info": state.last_live_user_info,
                "pending_start": state.pending_start,
                "pending_start_groups": list(state.pending_start_groups),
                "pending_start_users": list(state.pending_start_users),
                "pending_start_delivery": state.pending_start_delivery,
                "pending_end": state.pending_end,
                "pending_end_groups": list(state.pending_end_groups),
                "pending_end_users": list(state.pending_end_users),
                "pending_end_delivery": state.pending_end_delivery,
                "start_delivery_recorded": state.start_delivery_recorded,
                "start_delivered_groups": list(state.start_delivered_groups),
                "start_delivered_users": list(state.start_delivered_users),
                "end_delivered_groups": list(state.end_delivered_groups),
                "end_delivered_users": list(state.end_delivered_users),
                "recovery_status": state.recovery_status,
                "end_observed_at": state.end_observed_at,
                "observation_epoch": state.observation_epoch,
                "has_persisted_state": state.has_persisted_state,
            }

            try:
                async with get_session() as session:
                    async with session.begin():
                        if curr_is_live:
                            effective_session_id = curr_session_id or (
                                prev_session_id if same_live_session else None
                            )
                            # 清理旧场次（含离线期间已结束的多次开播/下播）提醒，只关注最新场次。
                            await store.expire_by_source(
                                PLUGIN_LIVE_MONITOR,
                                str(room_id),
                                [EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END],
                                reason="直播间当前处于新场次直播，旧场次提醒已失效",
                                exclude_event_id=effective_session_id,
                                session=session,
                            )
                            if not same_live_session:
                                state.begin_session(curr_start_time)
                                planned_groups = configured_groups
                                planned_users = configured_users
                            elif state.pending_start:
                                if (
                                    state.pending_start_groups
                                    or state.pending_start_users
                                ):
                                    planned_groups = [
                                        g
                                        for g in state.pending_start_groups
                                        if g in configured_groups
                                        and g not in state.start_delivered_groups
                                    ]
                                    planned_users = [
                                        u
                                        for u in state.pending_start_users
                                        if u in configured_users
                                        and u not in state.start_delivered_users
                                    ]
                                elif state.start_delivery_recorded:
                                    planned_groups = [
                                        g
                                        for g in configured_groups
                                        if g not in state.start_delivered_groups
                                    ]
                                    planned_users = [
                                        u
                                        for u in configured_users
                                        if u not in state.start_delivered_users
                                    ]
                                else:
                                    planned_groups = []
                                    planned_users = []
                            else:
                                # 同场次且无 pending_start（首次基准、已送达、已拒收或已在待发送队列中），
                                # 不为新增目标或首次基准误补发「正在直播」。
                                planned_groups = []
                                planned_users = []

                            effective_start_time = curr_start_time or (
                                int(state.start_time or 0) if same_live_session else 0
                            )
                            event_time = from_unix_timestamp(effective_start_time)
                            event_time_reliable = event_time is not None
                            auto_groups, auto_users, raw_queued = (
                                channel_svc.partition_targets(
                                    planned_groups,
                                    planned_users,
                                    event_time,
                                    event_time_reliable=event_time_reliable,
                                )
                            )
                            pending_deliv = (
                                state.pending_start_delivery
                                if same_live_session
                                else None
                            )
                            queued_pairs: list[tuple[PlannedTarget, str]] = []
                            for pt, _reason in raw_queued:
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
                                                and pending_deliv is not None
                                                and pending_deliv.at_all
                                                and pt.target_type == "group"
                                                and pt.channel == CHANNEL_OFFICIAL_QQ
                                            ),
                                        ),
                                        REASON_LIVE_RECOVERY,
                                    )
                                )

                            if queued_pairs:
                                await self._delivery._enqueue_live_targets(
                                    room_id=room_id,
                                    status="start",
                                    state=state,
                                    session_id=state.session_id
                                    or state.make_session_id(effective_start_time),
                                    start_time=effective_start_time,
                                    room_info=room_info,
                                    user_info=user_info,
                                    event_time=event_time,
                                    event_time_reliable=event_time_reliable,
                                    queued_pairs=queued_pairs,
                                    confirmed_groups=list(state.start_delivered_groups),
                                    confirmed_users=list(state.start_delivered_users),
                                    rendered_message=(
                                        pending_deliv.message if pending_deliv else None
                                    ),
                                    recovery_live=True,
                                    session=session,
                                )

                            state.sync_observed_status(
                                room_info,
                                room_info.live_status,
                                new_user_info=user_info,
                                start_time=effective_start_time,
                            )
                            state.clear_pending_start()
                            state.clear_pending_end()
                            state.recovery_status = None
                            if auto_groups or auto_users:
                                state.pending_start = True
                                state.pending_start_groups = auto_groups
                                state.pending_start_users = auto_users
                                auto_start_after = (
                                    effective_start_time,
                                    state.session_id,
                                )
                            await self._state_store.persist(
                                room_id, state, session=session
                            )
                        else:
                            # 房间当前已下播：所有未发出的开播/正在直播提醒立即失效。
                            await store.expire_by_source(
                                PLUGIN_LIVE_MONITOR,
                                str(room_id),
                                [EVENT_TYPE_LIVE_START],
                                reason="直播间当前已下播，旧场次开播提醒已失效",
                                session=session,
                            )
                            if (
                                prev_status == LiveStatus.LIVE or state.pending_end
                            ) and state.start_delivery_recorded:
                                # 仅对“已确认收到本场开播通知且仍订阅且尚未收到下播”的目标生成下播待发送。
                                if state.pending_end and (
                                    state.pending_end_groups or state.pending_end_users
                                ):
                                    base_end_groups = [
                                        g
                                        for g in state.pending_end_groups
                                        if g in state.start_delivered_groups
                                    ]
                                    base_end_users = [
                                        u
                                        for u in state.pending_end_users
                                        if u in state.start_delivered_users
                                    ]
                                else:
                                    base_end_groups = list(state.start_delivered_groups)
                                    base_end_users = list(state.start_delivered_users)

                                eligible_groups = [
                                    g
                                    for g in base_end_groups
                                    if g in configured_groups
                                    and g not in state.end_delivered_groups
                                ]
                                eligible_users = [
                                    u
                                    for u in base_end_users
                                    if u in configured_users
                                    and u not in state.end_delivered_users
                                ]
                                pending_end_deliv = state.pending_end_delivery
                                end_queued: list[tuple[PlannedTarget, str]] = [
                                    (
                                        PlannedTarget(
                                            target_type="group",
                                            target_id=gid,
                                            channel=channel_for_target_id(gid),
                                            status=TARGET_STATUS_PENDING,
                                            part_progress=(
                                                pending_end_deliv.group_starts.get(
                                                    gid, 0
                                                )
                                                if pending_end_deliv
                                                else 0
                                            ),
                                            had_at_all_prefix=False,
                                        ),
                                        REASON_LIVE_RECOVERY,
                                    )
                                    for gid in eligible_groups
                                ] + [
                                    (
                                        PlannedTarget(
                                            target_type="user",
                                            target_id=uid,
                                            channel=channel_for_target_id(uid),
                                            status=TARGET_STATUS_PENDING,
                                            part_progress=(
                                                pending_end_deliv.user_starts.get(
                                                    uid, 0
                                                )
                                                if pending_end_deliv
                                                else 0
                                            ),
                                            had_at_all_prefix=False,
                                        ),
                                        REASON_LIVE_RECOVERY,
                                    )
                                    for uid in eligible_users
                                ]
                                if end_queued:
                                    await self._delivery._enqueue_live_targets(
                                        room_id=room_id,
                                        status="end",
                                        state=state,
                                        session_id=prev_session_id
                                        or state.make_session_id(state.start_time),
                                        start_time=state.start_time,
                                        room_info=room_info,
                                        user_info=user_info or state.user_info,
                                        event_time=now,
                                        event_time_reliable=True,
                                        queued_pairs=end_queued,
                                        confirmed_groups=list(
                                            state.end_delivered_groups
                                        ),
                                        confirmed_users=list(state.end_delivered_users),
                                        rendered_message=(
                                            pending_end_deliv.message
                                            if pending_end_deliv
                                            else None
                                        ),
                                        recovery_live=False,
                                        session=session,
                                    )
                            else:
                                # 保留最近已送达开播的合法待发送下播项，避免再次重启/重连误将其失效。
                                preserve_end_session = (
                                    prev_session_id
                                    if (
                                        state.start_delivery_recorded
                                        and prev_session_id
                                        and (
                                            state.start_delivered_groups
                                            or state.start_delivered_users
                                        )
                                    )
                                    else None
                                )
                                await store.expire_by_source(
                                    PLUGIN_LIVE_MONITOR,
                                    str(room_id),
                                    [EVENT_TYPE_LIVE_END],
                                    reason="离线期间无已通知场次或缺少送达证据，不补发下播提醒",
                                    exclude_event_id=preserve_end_session,
                                    session=session,
                                )

                            state.sync_observed_status(
                                room_info,
                                room_info.live_status,
                                new_user_info=user_info,
                            )
                            state.clear_pending_start()
                            state.clear_pending_end()
                            state.recovery_status = None
                            await self._state_store.persist(
                                room_id, state, session=session
                            )
            except BaseException:
                for attr, value in state_snapshot.items():
                    setattr(state, attr, value)
                raise

            self.initialized_rooms[room_id] = True

        if auto_start_after is not None:
            # 恢复后新开播（如 18:01 > 18:00）的目标按正常自动推送发出。
            await self._delivery.deliver_start(
                room_id,
                state,
                room_info=room_info,
                user_info=user_info,
            )

    async def record_manual_delivery(
        self,
        room_id: str,
        *,
        event_type: str,
        event_id: str,
        target_type: str,
        target_id: str,
    ) -> None:
        """通过叶级持久化锁原子更新场次送达台账并写库，避免与恢复事务竞争且不获取房间锁。"""
        async with self._state_store._persist_locks[room_id]:
            room_state = self.room_states.get(room_id)
            if room_state is None:
                return
            if event_type == EVENT_TYPE_LIVE_START:
                if room_state.session_id in ("", event_id):
                    room_state.session_id = event_id
                    room_state.record_start_delivered(target_type, target_id)
                else:
                    return
            elif event_type == EVENT_TYPE_LIVE_END:
                if room_state.session_id in ("", event_id):
                    room_state.record_end_delivered(target_type, target_id)
                else:
                    return
            else:
                return
            if not self._is_active_room(room_id):
                return
            async with get_session() as db:
                async with db.begin():
                    await self._state_store.persist(
                        room_id,
                        room_state,
                        session=db,
                        check_still_valid=lambda: self._is_active_room(room_id),
                    )

    async def _init_room_states(self):
        """初始化所有房间的状态（首次启动时）"""
        await run_with_concurrency(list(self.room_states), self._initialize_room)

    async def _check_room_status(self, room_id: str) -> bool:
        """检查单个房间的直播状态，拉取失败返回 False。"""
        if not self._is_active_room(room_id):
            return True

        self.checks_total += 1

        if not self.initialized_rooms.get(room_id, False):
            await self._initialize_room(room_id)
            return True

        state = self.room_states.get(room_id)
        if not state:
            return True

        observation_epoch = state.observation_epoch
        need_start_card = self._sender.template_uses_card("start")
        need_end_card = self._sender.template_uses_card("end")
        prefetch_task = None
        if need_start_card or need_end_card:
            prefetch_task = asyncio.create_task(
                prefetch_card_images(state.user_info, state.room_info)
            )

        room_info, user_info = await api_manager.get_room_and_user_info(int(room_id))

        prefetched = None
        if prefetch_task:
            try:
                prefetched = await prefetch_task
            except Exception:
                logger.opt(exception=True).warning(
                    "房间 {} 卡片素材预下载失败", room_id
                )

        if not self._is_active_room(room_id):
            return True
        if not self._is_current_room_state(room_id, state):
            return True

        if not room_info:
            logger.debug("无法获取房间 {} 的最新状态", room_id)
            await self._delivery.retry_prepared(room_id, state)
            return False

        # 检测状态变化；观测状态与待投递通知分开跟踪
        is_live_began, is_live_ended, new_status, start_time = (
            state.detect_status_change(room_info)
        )
        stale = state.observation_epoch != observation_epoch
        if stale:
            # 丢弃过期关播类快照；仅当 live_start_time 新于已结束场次时放行开播
            if is_live_began and state.is_newer_live_stream(room_info):
                logger.debug(
                    "房间 {} 观测代数已变，轮询快照为更新场次开播，继续投递", room_id
                )
                await self._delivery.deliver_observed_live_start(
                    room_id,
                    state,
                    room_info=room_info,
                    user_info=user_info,
                    prefetched=prefetched,
                    observed_status=new_status,
                    start_time=start_time,
                    confirm_observed_status=self._confirm_observed_status,
                    retry_pending=self._delivery.retry_pending_unlocked,
                    log_label="检测到开播",
                )
            else:
                if is_live_began:
                    logger.debug(
                        "房间 {} 观测已过期，忽略同一场次的滞后开播快照", room_id
                    )
                else:
                    logger.debug("房间 {} 观测已过期，忽略本次轮询变迁", room_id)
                retry_room = state.last_live_room_info or state.room_info or room_info
                retry_user = state.last_live_user_info or state.user_info or user_info
                await self._delivery.retry_pending(
                    room_id,
                    state,
                    retry_room,
                    retry_user,
                    prefetched_start=None,
                    prefetched_end=None,
                )
            return True

        # 处理开播事件
        if is_live_began:
            await self._delivery.deliver_observed_live_start(
                room_id,
                state,
                room_info=room_info,
                user_info=user_info,
                prefetched=prefetched,
                observed_status=new_status,
                start_time=start_time,
                confirm_observed_status=self._confirm_observed_status,
                retry_pending=self._delivery.retry_pending_unlocked,
                log_label="检测到开播",
            )

        # 处理关播事件
        elif is_live_ended:
            streamer_name = user_info.name if user_info else f"房间{room_id}"
            logger.info("检测到关播: {} (房间 {})", streamer_name, room_id)
            await self._delivery.deliver_observed_live_end(
                room_id,
                state,
                room_info=room_info,
                user_info=user_info,
                prefetched=prefetched,
                observed_status=new_status,
                confirm_observed_status=self._confirm_observed_status,
                retry_pending=self._delivery.retry_pending_unlocked,
            )
        else:
            await self._confirm_observed_status(
                room_id,
                state,
                room_info,
                user_info,
                new_status,
            )
            await self._delivery.retry_pending(
                room_id,
                state,
                room_info,
                user_info,
                prefetched_start=prefetched if need_start_card else None,
                prefetched_end=prefetched if need_end_card else None,
            )

        return True

    async def _confirm_observed_status(
        self,
        room_id: str,
        state: LiveRoomState,
        room_info: RoomInfo,
        user_info: Optional[UserInfo],
        new_status: LiveStatus,
        *,
        start_time: Optional[int] = None,
    ) -> None:
        """同步观测状态并持久化。"""
        state.sync_observed_status(
            room_info,
            new_status,
            new_user_info=user_info,
            start_time=start_time,
        )
        spawn_background_task(
            "直播状态持久化 {}",
            self._persist_state(room_id),
            name_args=(room_id,),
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
        if not config.live_monitor_mapping:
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
            len(config.live_monitor_mapping),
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
