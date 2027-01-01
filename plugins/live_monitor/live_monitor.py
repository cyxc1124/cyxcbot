"""
B站直播监控核心模块
负责监控直播间状态变化并发送通知
参考 blrec 的 LiveMonitor 设计

监控方式：
1. WebSocket 弹幕监听（主要）：实时监听 LIVE/PREPARING 命令
2. API 轮询（备用）：定时检查直播状态，防止 WebSocket 漏消息
"""

import asyncio
from contextlib import suppress
from datetime import datetime
from time import monotonic
from typing import Dict, Optional, Set

import aiohttp
from nonebot.log import logger

from shared.config.service import get_config_service
from shared.monitor.background_task import spawn_background_task
from shared.monitor.base import PollingMonitorMixin
from shared.monitor.check_cycle import CheckCycleLogger, CheckFailure
from shared.monitor.concurrency import run_with_concurrency
from shared.monitor.poll_schedule import (
    LIVE_DANMAKU_CLIENT_START_GAP_SECONDS,
    resolve_live_poll_interval_seconds,
)
from shared.monitor.startup import cleanup_monitor, log_monitor_failure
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
from .sender import LiveNotificationSender
from .state_store import LiveMonitorStateStore

_SIGNAL_WARNING_INTERVAL = 60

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


async def _on_config_reload(snapshot) -> bool:
    await sync_from_config_reload(snapshot)
    return not snapshot.live_monitor_mapping or live_monitor_instance is not None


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

    def __init__(self, config: Config, *, dispatcher=None):
        self.config = config
        self.is_running = False
        self._poll_schedule_pending = False
        self._websocket_change_pending = False
        # 房间状态缓存: room_id -> LiveRoomState
        self.room_states: Dict[str, LiveRoomState] = {}
        # 是否已完成首次基准记录（避免启动时已开播的房间误推送）
        self.initialized_rooms: Dict[str, bool] = {}
        # WebSocket 客户端: room_id -> DanmakuClient
        self._danmaku_clients: Dict[str, DanmakuClient] = {}
        self._pending_danmaku_stops: dict[str, DanmakuClient] = {}
        # 重建或移除房间后，旧任务不得删除或恢复当前客户端。
        self._danmaku_client_epoch: Dict[str, object] = {}
        self._signal_warnings: dict[str, float] = {}
        # 热重载/启动时的房间初始化与弹幕连接：放后台，避免拖住保存配置的请求
        self._reload_tasks: Set[asyncio.Task] = set()
        # aiohttp session for WebSocket
        self._ws_session: Optional[aiohttp.ClientSession] = None
        # 通知发送器
        self._sender = LiveNotificationSender(
            include_room_info=config.include_room_info,
            templates=config.message_templates,
        )
        self.dispatcher = dispatcher
        self._sessions = None
        self._state_store = LiveMonitorStateStore()
        self._delivery = LiveNotificationDelivery(
            self._sender,
            get_group_mapping=lambda: self.config.live_monitor_mapping,
            get_user_mapping=lambda: self.config.live_monitor_user_mapping,
            get_at_all=lambda: self.config.live_at_all,
            persist_state=lambda room_id: self._persist_state(room_id),
            is_current_state=self._is_current_room_state,
        )
        self._cycle_logger = CheckCycleLogger("直播监控")
        self.last_check_at: Optional[str] = None
        self.checks_total = 0

    def _configured_room_ids(self) -> list[str]:
        return list(self.config.live_monitor_mapping.keys())

    def _target_ids(self) -> list[str]:
        return self._configured_room_ids()

    async def _check_target(self, target_id: str) -> bool:
        if self._sessions is not None:
            return await self._sessions.check(target_id, raise_errors=True)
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
        self._signal_warnings.pop(room_id, None)
        if self._sessions:
            self._sessions.forget(room_id)
        self.room_states.pop(room_id, None)
        self.initialized_rooms.pop(room_id, None)

    async def init_resources(self):
        """初始化资源"""
        # 初始化API管理器
        await api_manager.init(self.config.bilibili_cookie)

        # 会话跨账号复用，只发送当前客户端显式提供的 Cookie。
        self._ws_session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())

        await init_card_image_downloader()

        # 初始化房间状态
        for room_id in self.config.live_monitor_mapping.keys():
            if room_id not in self.room_states:
                self.room_states[room_id] = LiveRoomState(room_id=int(room_id))
            if room_id not in self.initialized_rooms:
                self.initialized_rooms[room_id] = False

        await self._load_persisted_states()
        self._connect_queue()

    def _connect_queue(self):
        from shared.push import PLUGIN_LIVE_MONITOR, get_push_dispatcher

        from .push_handler import LivePushHandler
        from .sessions import LiveSessions

        self.dispatcher = self.dispatcher or get_push_dispatcher()
        self._sessions = LiveSessions(self)
        self._handler = LivePushHandler(self)
        self.dispatcher.register_handler(PLUGIN_LIVE_MONITOR, self._handler)

        if not self.config.bilibili_cookie:
            logger.warning("直播监控: 未登录 B 站 直播间信息可能无法获取")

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
        )

    async def reload_config(self):
        old_interval = self.config.monitor_interval
        old_ws = self.config.use_websocket
        old_configured_room_ids = set(self.config.live_monitor_mapping.keys())
        old_room_ids = set(self.room_states.keys())
        old_cookie = self.config.bilibili_cookie
        self.config = Config.from_service()
        if old_ws != self.config.use_websocket:
            self._websocket_change_pending = True
        if (
            old_interval != self.config.monitor_interval
            or old_ws != self.config.use_websocket
        ):
            self._poll_schedule_pending = True
        self._delivery.retain_configured_targets(self.room_states)

        cookie_changed = old_cookie != self.config.bilibili_cookie
        disabling = self._websocket_change_pending and not self.config.use_websocket
        if cookie_changed:
            # 在首次 await 前撤销所有旧连接，避免逐房间建连期间旧账号仍在重连。
            self._detach_danmaku_clients()
            closing = asyncio.gather(
                *(
                    self._finish_danmaku_stop(key, client)
                    for key, client in self._pending_danmaku_stops.items()
                ),
                return_exceptions=True,
            )
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                # 关停流程已看不到这些客户端，须在传播取消前完成回收。
                while not closing.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(closing)
                raise
        elif self.is_running and disabling:
            # 关闭旧连接不依赖新轮询任务的注册结果。
            if not await self._stop_danmaku_clients():
                raise RuntimeError("关闭直播弹幕客户端未完成")
        elif self._pending_danmaku_stops:
            # 换号后其它房间可能已经连接，不能将新客户端一起停掉。
            await self._retry_danmaku_stops()
        if disabling and not self._pending_danmaku_stops:
            self._websocket_change_pending = False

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
                self._signal_warnings.pop(room_id, None)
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
            start_all = self._websocket_change_pending and self.config.use_websocket
            restart_room_ids: list[str] = []
            if not start_all and self.config.use_websocket:
                restart_room_ids = [
                    room_id
                    for room_id in self._configured_room_ids()
                    if room_id not in new_room_ids
                    and (cookie_changed or room_id in self._danmaku_client_epoch)
                    and room_id not in self._danmaku_clients
                ]

            if new_room_ids or restart_room_ids or start_all:
                spawn_background_task(
                    "直播监控热重载应用",
                    self._apply_reload_changes(
                        new_room_ids,
                        restart_room_ids,
                        start_all=start_all,
                    ),
                    tasks=self._reload_tasks,
                )
                self._websocket_change_pending = False

        self._sender.include_room_info = self.config.include_room_info
        self._sender.templates = self.config.message_templates

        if self._pending_danmaku_stops:
            self._websocket_change_pending = True
            raise RuntimeError("关闭旧账号弹幕客户端未完成")
        poll_interval = self._scheduled_poll_interval_seconds()
        if self.is_running and self._poll_schedule_pending:
            register_poll_job(self._check_all_targets, poll_interval)
            self._poll_schedule_pending = False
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
            and room_id not in self._pending_danmaku_stops
            and self._is_active_room(room_id)
        )

    async def _initialize_new_rooms(self, room_ids: list[str]) -> None:
        config = self.config
        states = {key: self.room_states.get(key) for key in room_ids}
        sessions = self._sessions
        if sessions is None:
            # 队列尚未接管时，旧的初始化路径自行报告错误。
            await run_with_concurrency(room_ids, self._initialize_room)
            return

        async def initialize(key: str) -> bool:
            return await sessions.check(key, raise_errors=True)

        results = await run_with_concurrency(room_ids, initialize)
        if not self.is_running or self.config is not config:
            return
        cycle = CheckCycleLogger("直播监控新增房间初查")
        for key, result in zip(room_ids, results):
            if states[key] is None or not sessions.current(key, states[key]):
                continue
            if result is True:
                cycle.record_success()
            else:
                reason = (
                    type(result).__name__
                    if isinstance(result, BaseException)
                    else "场次未确认"
                )
                if not self.initialized_rooms.get(key):
                    reason += "，待补查"
                cycle.record_error(key, CheckFailure(reason))
        cycle.emit_summary()

    async def _apply_reload_changes(
        self,
        new_room_ids: list[str],
        restart_room_ids: list[str],
        *,
        start_all: bool,
    ) -> None:
        """后台：先给新房间建基准，再按需重建/启动弹幕客户端（逐个间隔，避免同时连接过多）。"""
        if new_room_ids:
            await self._initialize_new_rooms(new_room_ids)

        for room_id in restart_room_ids:
            if (
                not self._should_connect_danmaku(room_id)
                or room_id in self._danmaku_clients
            ):
                continue
            try:
                await self._restart_single_danmaku_client(room_id)
            except Exception:
                logger.opt(exception=True).error(
                    "房间 {} 重建 WebSocket 客户端失败，继续使用 API 轮询", room_id
                )
            await asyncio.sleep(LIVE_DANMAKU_CLIENT_START_GAP_SECONDS)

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
        # 初查使用房间列表快照，期间新增的房间仍需由热重载建立基准。
        self.is_running = True
        await self.init_resources()

        # 已有房间先复核持久化场次，只有首次订阅建立静默基准。
        for room_id in self.room_states:
            self.initialized_rooms[room_id] = False
        pending = await self._init_room_states()

        poll_interval = self._scheduled_poll_interval_seconds()
        register_poll_job(self._check_all_targets, poll_interval)
        self._poll_schedule_pending = False
        if self.config.use_websocket:
            # 连接在后台逐房间执行，任务创建不表示握手成功。
            spawn_background_task(
                "直播监控弹幕客户端启动",
                self._start_danmaku_clients(),
                tasks=self._reload_tasks,
            )
        logger.info(
            "直播监控已启动，{} 个房间，轮询间隔 {} 秒，WebSocket {}{}",
            len(self.room_states),
            poll_interval,
            "后台连接中" if self.config.use_websocket else "未启用",
            f"，{pending} 个房间首次检查未完成，等待复查" if pending else "",
        )

    async def stop_monitoring(self) -> bool:
        """停止监控。共享 api_manager 只在进程退出时关闭。"""
        self.is_running = False

        def unregister():
            from shared.push import PLUGIN_LIVE_MONITOR

            if (
                self._sessions
                and self.dispatcher.get_handler(PLUGIN_LIVE_MONITOR) is self._handler
            ):
                self.dispatcher.unregister_handler(PLUGIN_LIVE_MONITOR)

        async def close_session():
            if self._ws_session and not self._ws_session.closed:
                await self._ws_session.close()
                self._ws_session = None

        steps = [("注销直播推送处理器失败", unregister)]
        if self._sessions:
            steps.append(("停止直播场次采集失败", self._sessions.stop))
        return await cleanup_monitor(
            *steps,
            ("取消直播热重载任务失败", self._cancel_reload_tasks),
            ("停止直播弹幕客户端失败", self._stop_danmaku_clients),
            ("关闭直播 WebSocket 会话失败", close_session),
            ("移除直播监控定时任务失败", remove_poll_job),
            ("关闭直播卡片下载器失败", close_card_image_downloader),
        )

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

    @staticmethod
    async def _stop_client(room_id: str, client: DanmakuClient) -> bool:
        return await cleanup_monitor(
            (f"停止房间 {room_id} 弹幕客户端时出错", client.stop)
        )

    async def _restart_single_danmaku_client(self, room_id: str) -> None:
        """同一身份重建失败时，仅允许当前轮次恢复原连接。"""
        old_client = self._danmaku_clients.pop(room_id, None)
        epoch = self._danmaku_client_epoch[room_id] = object()
        try:
            await self._start_single_danmaku_client(room_id)
        except BaseException:
            if (
                old_client is not None
                and self._danmaku_client_epoch.get(room_id) is epoch
                and self._should_connect_danmaku(room_id)
                and room_id not in self._danmaku_clients
            ):
                self._danmaku_clients[room_id] = old_client
                old_client = None
            raise
        finally:
            if old_client is not None:
                await self._stop_client(room_id, old_client)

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
            if (
                self._should_connect_danmaku(room_id)
                and self._danmaku_clients.get(room_id) is client
            ):
                await self._handle_live_signal(room_id)

        async def on_preparing(round_status: Optional[int]):
            if (
                self._should_connect_danmaku(room_id)
                and self._danmaku_clients.get(room_id) is client
            ):
                await self._handle_preparing_signal(room_id, round_status)

        client.on_live = on_live
        client.on_preparing = on_preparing

        start_epoch = self._danmaku_client_epoch.setdefault(room_id, object())
        self._danmaku_clients[room_id] = client
        try:
            await client.start()
        except BaseException:
            # 仅移除本次 epoch 仍有效的注册，避免 Cookie 热重载等场景下
            # 过期的 in-flight 启动失败误删已替换或已恢复的旧客户端。
            if (
                self._danmaku_client_epoch.get(room_id) is start_epoch
                and self._danmaku_clients.get(room_id) is client
            ):
                self._danmaku_clients.pop(room_id, None)
                await self._stop_client(room_id, client)
            raise
        if self._danmaku_clients.get(room_id) is not client:
            return
        logger.debug("房间 {} WebSocket 监控已启动", room_id)

    def _detach_danmaku_clients(self) -> None:
        self._pending_danmaku_stops.update(self._danmaku_clients)
        self._danmaku_clients.clear()
        self._danmaku_client_epoch.clear()

    async def _finish_danmaku_stop(self, room_id: str, client: DanmakuClient) -> None:
        if await self._stop_client(room_id, client):
            self._pending_danmaku_stops.pop(room_id, None)

    async def _retry_danmaku_stops(self) -> None:
        for room_id, client in list(self._pending_danmaku_stops.items()):
            await self._finish_danmaku_stop(room_id, client)

    async def _stop_danmaku_clients(self) -> bool:
        """补关上次未完成的连接。待关闭的实例不再接收信号。"""
        self._detach_danmaku_clients()
        await self._retry_danmaku_stops()
        # 在途注册若刚刚完成，也要撤销并关闭，不能丢失实例。
        if self._danmaku_clients:
            late = list(self._danmaku_clients.items())
            self._detach_danmaku_clients()
            for room_id, client in late:
                await self._finish_danmaku_stop(room_id, client)
        return not self._pending_danmaku_stops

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

    async def _recheck_signal(self, room_id: str, signal: str) -> bool:
        config, state = self.config, self.room_states.get(room_id)
        client = self._danmaku_clients.get(room_id)
        sessions = self._sessions
        reason = "场次未确认"
        try:
            if await sessions.check(room_id, raise_errors=True):
                return True
        except Exception as exc:
            reason = type(exc).__name__
        if (
            self.is_running
            and self.config is config
            and state is not None
            and sessions.current(room_id, state)
            and self._danmaku_clients.get(room_id) is client
        ):
            now = monotonic()
            last = self._signal_warnings.get(room_id)
            if last is None or now - last >= _SIGNAL_WARNING_INTERVAL:
                self._signal_warnings[room_id] = now
                logger.warning(
                    "直播间 {} {}信号复核未完成（{}），等待轮询复查",
                    room_id,
                    signal,
                    reason,
                )
        return False

    async def _handle_live_signal(self, room_id: str):
        """处理开播信号（来自 WebSocket）"""
        if self._sessions is not None:
            return await self._recheck_signal(room_id, "开播")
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
        capture = self._delivery.capture(room_id)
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
                capture=capture,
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
                capture=capture,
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
        if self._sessions is not None:
            return await self._recheck_signal(room_id, "关播")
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
        capture = self._delivery.capture(room_id)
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
                capture=capture,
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
        """记录房间当前直播状态作为基准，不触发推送"""
        if self._sessions is not None:
            return await self._sessions.check(room_id)
        if not self._is_active_room(room_id):
            return False

        state = self.room_states.get(room_id)
        if not state:
            return False

        try:
            if state.pending_start or state.pending_end:
                self.initialized_rooms[room_id] = True
                await self._delivery.retry_prepared(room_id, state)
                logger.info("房间 {} 已恢复待投递直播通知", room_id)
                return True

            room_info, user_info = await api_manager.get_room_and_user_info(
                int(room_id)
            )

            if room_info:
                if not self._is_active_room(room_id):
                    return False
                if not self._is_current_room_state(room_id, state):
                    return False

                # 启动时两次观测均在直播，接口缺失开播时间不能证明换场。
                prior_start = (
                    state.start_time if state.previous_status == LiveStatus.LIVE else 0
                )
                state.room_info = room_info
                state.user_info = user_info
                state.previous_status = room_info.live_status
                state.clear_pending_start()
                state.clear_pending_end()

                if room_info.is_living():
                    state.start_time = (
                        room_info.live_start_time
                        or prior_start
                        or int(datetime.now().timestamp())
                    )
                    streamer_name = user_info.name if user_info else f"房间{room_id}"
                    logger.info(
                        "房间 {} ({}) 首次基准：当前正在直播，不推送",
                        room_id,
                        streamer_name,
                    )
                else:
                    streamer_name = user_info.name if user_info else f"房间{room_id}"
                    logger.info(
                        "房间 {} ({}) 首次基准：当前未开播", room_id, streamer_name
                    )

                self.initialized_rooms[room_id] = True
                await self._persist_state(room_id)
                return True

            logger.warning("无法获取房间 {} 的初始状态", room_id)
        except Exception:
            logger.opt(exception=True).error("初始化房间 {} 状态失败", room_id)

        return False

    async def _init_room_states(self) -> int:
        """首次检查后仍需复查的房间数。"""
        results = await run_with_concurrency(
            list(self.room_states), self._initialize_room
        )
        return sum(result is not True for result in results)

    async def _check_room_status(self, room_id: str) -> bool:
        """检查单个房间的直播状态，拉取失败返回 False。"""
        if self._sessions is not None:
            return await self._sessions.check(room_id)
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
        capture = self._delivery.capture(room_id)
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
                    capture=capture,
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
                capture=capture,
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
                capture=capture,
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
        if self._sessions is not None and self._is_active_room(room_id):
            if not await self._sessions.check(room_id):
                return None
            state = self.room_states[room_id]
            room_info, user_info = state.room_info, state.user_info
        else:
            room_info, user_info = await api_manager.get_room_and_user_info(
                int(room_id)
            )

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
                logger.debug("直播监控已在运行中")
                return
            live_monitor_instance = None

        config = Config.from_service()

        # 检查是否有配置的房间
        if not config.live_monitor_mapping:
            logger.debug("未配置任何直播间监控，跳过启动")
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

        cancelled = None
        try:
            # 创建监控实例
            live_monitor_instance = LiveMonitor(config)

            # 启动监控
            await live_monitor_instance.start_monitoring()
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception as exc:
            log_monitor_failure("启动直播监控失败", exc)
        else:
            return

        # 退出异常处理块后再清理，防止次生异常携带原始启动错误。
        failed, live_monitor_instance = live_monitor_instance, None
        if failed is not None:
            try:
                await failed.stop_monitoring()
            except Exception as exc:
                log_monitor_failure(
                    "直播监控启动失败后清理资源出错", exc, level="WARNING"
                )
        if cancelled is not None:
            raise cancelled


async def stop_live_monitor():
    """停止直播监控"""
    global live_monitor_instance

    async with _lifecycle_lock:
        if not live_monitor_instance:
            return

        try:
            complete = await live_monitor_instance.stop_monitoring()
        except Exception as exc:
            log_monitor_failure("停止直播监控时出错", exc)
        else:
            if complete is not False:
                logger.info("直播监控已停止")
        live_monitor_instance = None
