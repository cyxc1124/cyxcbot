"""
UP主动态监控核心模块
负责协调各个组件进行动态监控
"""

import asyncio
import json
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set

import aiohttp
from nonebot.adapters.onebot.v11.message import Message
from nonebot.log import logger
from nonebot_plugin_orm import get_session

from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.config.service import get_config_service
from shared.db.defaults import utcnow
from shared.monitor.background_task import spawn_background_task
from shared.monitor.base import DeliveryGuardMixin, StaggeredPollingMixin
from shared.monitor.check_cycle import CheckCycleLogger
from shared.monitor.concurrency import run_with_concurrency
from shared.monitor.poll_schedule import compute_dynamic_poll_schedule
from shared.notify.delivery import PendingDelivery
from shared.push import (
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    PLUGIN_DYNAMIC_MONITOR,
    REASON_CHANNEL_OFFLINE,
    REASON_LEGACY_PENDING,
    REASON_OFFLINE_BACKLOG,
    REASON_ONLINE_TIMEOUT,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_SENT,
    ChannelAvailabilityService,
    PlannedTarget,
    PushDispatcher,
    PushQueueStore,
    TargetRateLimiter,
    build_request_from_legacy_dynamic_entry,
    channel_for_target_id,
    ensure_utc,
    from_unix_timestamp,
    get_push_dispatcher,
)
from shared.push.types import (
    EVENT_TYPE_PINNED,
    EVENT_TYPE_VIDEO,
    PLATFORM_BILIBILI,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_PENDING,
    REASON_PINNED_CHANGE_BACKLOG,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_UNCERTAIN,
    dedupe_key_for,
)
from utils.bilibili_api import DynamicFetcher
from utils.screenshot import (
    close_screenshot_service,
    get_dynamic_screenshot,
    init_screenshot_service,
)

from .check_logic import (
    collect_new_dynamics,
    compute_first_baseline_last_id,
    find_pinned_dynamic,
    should_notify_pinned_change,
)
from .config import Config
from .poll_scheduler import register_poll_job, remove_poll_job
from .push_handler import (
    DynamicPushHandler,
    build_dynamic_enqueue_request,
)
from .sender import DynamicSender
from .state_store import DynamicMonitorStateStore


class _StalePoll(Exception):
    pass


_REASON_PRIORITY = (
    REASON_PINNED_CHANGE_BACKLOG,
    REASON_OFFLINE_BACKLOG,
    REASON_CHANNEL_OFFLINE,
    REASON_UNRELIABLE_EVENT_TIME,
    REASON_ONLINE_TIMEOUT,
    REASON_LEGACY_PENDING,
)


def _select_enqueue_reason(reasons: list[str]) -> str:
    for preferred in _REASON_PRIORITY:
        if preferred in reasons:
            return preferred
    return reasons[0] if reasons else ""


# 全局截图并发与排队上限；超出并发时排队等待，不降级跳过
_SCREENSHOT_CONCURRENCY = 2
_SCREENSHOT_QUEUE_MAX = 8

# 全局监控实例
dynamic_monitor_instance: Optional["DynamicMonitor"] = None
_config_reload_registered = False
_lifecycle_lock = asyncio.Lock()


async def sync_from_config_reload(snapshot) -> None:
    """Start, stop, or hot-reload dynamic monitor to match config snapshot."""
    has_targets = bool(snapshot.dynamic_monitor_mapping)

    if dynamic_monitor_instance is None:
        if has_targets:
            await start_dynamic_monitor()
        return

    if not has_targets:
        # 先同步配置并 bump generation，避免 in-flight 检查仍持有旧 mapping 误推送。
        await dynamic_monitor_instance.reload_config()
        await stop_dynamic_monitor()
        return

    await dynamic_monitor_instance.reload_config()


async def _on_config_reload(snapshot):
    await sync_from_config_reload(snapshot)


def _ensure_config_reload_registered() -> None:
    global _config_reload_registered
    if not _config_reload_registered:
        get_config_service().register_reload_callback(_on_config_reload)
        _config_reload_registered = True


class DynamicMonitor(StaggeredPollingMixin, DeliveryGuardMixin):
    """UP主动态监控核心类"""

    _monitor_label = "动态监控"
    _delivery_task_name = "动态投递"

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
        super().__init__()
        self.config = config
        self.last_dynamic_ids: Dict[str, int] = {}  # UID -> 最后动态ID
        self.initialized_uids: Dict[str, bool] = {}  # UID -> 是否已完成首次基准记录
        self.pinned_dynamic_ids: Dict[str, Optional[int]] = {}  # UID -> 当前置顶动态ID
        # 每次移除/重新启用 UID 时递增，用于忽略过期的 in-flight 检查
        self._check_generation: Dict[str, int] = {}
        # 仅本进程、当前连续在线期间的成功轮询可证明置顶在此期间发生变化。
        self._pin_baselines: dict[tuple[str, str], tuple[int, datetime]] = {}
        self.is_running = False
        self.session: Optional[aiohttp.ClientSession] = None
        self.fetcher: Optional[DynamicFetcher] = None
        self.sender: Optional[DynamicSender] = None
        self._stagger_index = 0
        self._cycle_logger = CheckCycleLogger("动态监控")
        self.last_check_at: Optional[str] = None
        self.checks_total = 0
        self.new_dynamics_total = 0
        # 后台投递：避免截图等慢操作阻塞 APScheduler 轮询任务
        self._delivery_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._delivery_tasks: Set[asyncio.Task] = set()
        # 热重载新增目标的首次基准检查：放后台，避免拖住保存配置的请求
        self._reload_tasks: Set[asyncio.Task] = set()
        self._screenshot_semaphore = asyncio.Semaphore(_SCREENSHOT_CONCURRENCY)
        self._screenshot_queue_semaphore = asyncio.Semaphore(_SCREENSHOT_QUEUE_MAX)
        self._state_store = DynamicMonitorStateStore()
        # uid, dynamic_id, is_pinned -> 尚未成功的群/好友。重试不再发给已成功目标。
        self._pending_targets: Dict[tuple[str, int | str, bool], PendingDelivery] = {}
        self._legacy_entries: dict[tuple[str, int | str, bool], dict[str, Any]] = {}
        if dispatcher is None and any((channel_service, queue_store, rate_limiter)):
            dispatcher = PushDispatcher(
                store=queue_store,
                channel_service=channel_service,
                rate_limiter=rate_limiter,
            )
        self._dispatcher = dispatcher
        self._clock: Callable[[], datetime] = clock or utcnow
        self._push_handler: Optional[DynamicPushHandler] = None

    def _get_channel_service(self) -> ChannelAvailabilityService:
        return self._get_dispatcher().channel_service

    def _get_queue_store(self) -> PushQueueStore:
        return self._get_dispatcher().store

    def _get_dispatcher(self) -> PushDispatcher:
        return getattr(self, "_dispatcher", None) or get_push_dispatcher()

    def _now(self) -> datetime:
        clock = getattr(self, "_clock", None) or utcnow
        now = ensure_utc(clock())
        assert now is not None
        return now

    def _is_queue_active(self) -> bool:
        # init_resources 注册处理器。未初始化队列的独立调用方兼容原有快照投递。
        return (
            getattr(self, "_push_handler", None) is not None
            or getattr(self, "_dispatcher", None) is not None
        )

    def _is_online_timed_out(
        self,
        event_time: Optional[datetime],
        event_time_reliable: bool,
        now: Optional[datetime] = None,
    ) -> bool:
        timeout_minutes = int(
            getattr(self.config, "online_push_timeout_minutes", 0) or 0
        )
        if timeout_minutes <= 0 or not event_time_reliable or event_time is None:
            return False
        current = ensure_utc(now) or self._now()
        normalized = ensure_utc(event_time)
        assert normalized is not None
        return (current - normalized) >= timedelta(minutes=timeout_minutes)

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

    def _register_push_handler(self) -> None:
        if self._push_handler is None:
            self._push_handler = DynamicPushHandler(self)
        self._get_dispatcher().register_handler(
            PLUGIN_DYNAMIC_MONITOR, self._push_handler
        )

    def _unregister_push_handler(self) -> None:
        if self._push_handler is None:
            return
        dispatcher = self._get_dispatcher()
        if dispatcher.get_handler(PLUGIN_DYNAMIC_MONITOR) is self._push_handler:
            # 保留无监控实例的兜底处理器，确保停用全部监控目标后仍可清理历史待发送项。
            dispatcher.register_handler(
                PLUGIN_DYNAMIC_MONITOR, DynamicPushHandler(None)
            )

    def _uid_list(self) -> List[str]:
        return list(self.config.dynamic_monitor_mapping.keys())

    def _is_active_uid(self, uid: str) -> bool:
        return uid in self.config.dynamic_monitor_mapping

    def _is_active_target(self, target_id: str) -> bool:
        return self._is_active_uid(target_id)

    def _target_ids(self) -> List[str]:
        return self._uid_list()

    async def _check_target(self, target_id: str) -> bool:
        return await self._check_user_dynamic(target_id)

    def _remove_uid(self, uid: str) -> None:
        """从运行时状态中移除不再配置的 UP 主。"""
        self._bump_check_generation(uid)
        self.last_dynamic_ids.pop(uid, None)
        self.initialized_uids.pop(uid, None)
        self.pinned_dynamic_ids.pop(uid, None)
        self._delivery_locks.pop(uid, None)
        self._clear_pin_baselines(uid)
        for key in [key for key in self._pending_targets if key[0] == uid]:
            self._pending_targets.pop(key, None)
            self._legacy_entries.pop(key, None)

    async def _init_new_uids(self, uids: List[str]) -> None:
        results = await run_with_concurrency(uids, self._check_user_dynamic)
        for uid, result in zip(uids, results):
            if isinstance(result, BaseException):
                logger.opt(exception=result).error("初始化UP主 {} 动态监控失败", uid)

    async def drain_reload_tasks(self) -> None:
        """等待热重载触发的后台初始化完成。"""
        while self._reload_tasks:
            await asyncio.gather(*list(self._reload_tasks), return_exceptions=True)

    async def _cancel_reload_tasks(self) -> None:
        tasks = list(self._reload_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _delete_persisted_state(self, uid: str) -> None:
        """清除 DB 中已停用/移除目标的持久化状态。"""
        await self._state_store.delete(uid)

    def _schedule_poll_job(self) -> None:
        uid_list = self._uid_list()
        if not uid_list:
            return

        schedule = compute_dynamic_poll_schedule(
            len(uid_list),
            self.config.monitor_interval,
            use_stagger=self.config.use_stagger_poll,
        )
        register_poll_job(
            use_stagger_poll=self.config.use_stagger_poll,
            uid_count=len(uid_list),
            monitor_interval=self.config.monitor_interval,
            stagger_callback=self._check_next_target,
            batch_callback=self._check_all_targets,
            schedule=schedule,
        )

    async def init_resources(self):
        """初始化资源"""
        self._dispatcher = self._get_dispatcher()
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        self.fetcher = DynamicFetcher(self.session, self.config.bilibili_cookie)
        self.sender = DynamicSender(templates=self.config.message_templates)

        # 初始化置顶动态ID记录
        for uid in self.config.dynamic_monitor_mapping.keys():
            if uid not in self.pinned_dynamic_ids:
                self.pinned_dynamic_ids[uid] = None

        if (
            self.config.enable_screenshot
            and getattr(self.config, "image_mode", "screenshot") == "screenshot"
        ):
            await init_screenshot_service()
            logger.info("动态截图服务已启动")
        else:
            logger.info("动态网页截图未启用，图片模式={}", self.config.image_mode)

        if not self.config.bilibili_cookie:
            logger.warning("动态监控: 未登录 B 站，动态可能无法获取")

        await self._load_persisted_states()
        await self._migrate_legacy_pending_deliveries()
        self._register_push_handler()

    async def _load_persisted_states(self):
        """从 DB 恢复监控状态"""
        uids = list(self.config.dynamic_monitor_mapping.keys())
        await self._state_store.load(
            uids=uids,
            last_dynamic_ids=self.last_dynamic_ids,
            initialized_uids=self.initialized_uids,
            pinned_dynamic_ids=self.pinned_dynamic_ids,
            pending_targets=self._pending_targets,
            legacy_entries=self._legacy_entries,
        )

    async def _migrate_legacy_pending_deliveries(
        self, *, only_uid: str | None = None
    ) -> None:
        """将旧版 DynamicMonitorState.pending_deliveries 原子迁入统一待发送队列。"""
        by_uid: Dict[str, list[tuple[tuple[str, int | str, bool], PendingDelivery]]] = (
            defaultdict(list)
        )
        for key, pending in list(self._pending_targets.items()):
            if only_uid is None or key[0] == only_uid:
                by_uid[key[0]].append((key, pending))

        if not by_uid:
            return

        store = self._get_queue_store()
        for uid, entries in by_uid.items():
            if not self._is_active_uid(uid):
                continue
            generation = self._check_generation.get(uid, 0)
            last_id = self.last_dynamic_ids.get(uid, 0)
            pin_id = self.pinned_dynamic_ids.get(uid)
            try:
                requests = []
                for key, pending in entries:
                    _, dyn_id, is_pinned = key
                    data = self._legacy_entries.get(key) or {
                        "dynamic_id": dyn_id,
                        "is_pinned": is_pinned,
                        **pending.to_data(),
                    }
                    req = build_request_from_legacy_dynamic_entry(uid, data)
                    if not is_pinned and data.get("event_type") == EVENT_TYPE_VIDEO:
                        req.event_type = EVENT_TYPE_VIDEO
                    if not req.event_time_reliable:
                        req.event_time = None
                    if req.targets:
                        requests.append((req, bool(data.get("enqueued_in_cycle"))))
                    if is_pinned:
                        pin_id = int(dyn_id)
                    else:
                        last_id = max(last_id, int(dyn_id))
                async with get_session() as session, session.begin():
                    for req, already_enqueued in requests:
                        new_cycle = (
                            req.event_type == EVENT_TYPE_PINNED and not already_enqueued
                        )
                        if new_cycle:
                            await store.expire_by_source(
                                PLUGIN_DYNAMIC_MONITOR,
                                uid,
                                [EVENT_TYPE_PINNED],
                                reason="迁移时发现更新的置顶提醒",
                                exclude_event_id=req.event_id,
                                session=session,
                            )
                        await store.enqueue(
                            req, session=session, reopen_terminal=new_cycle
                        )
                    await self._state_store.persist(
                        uid,
                        last_dynamic_ids={uid: last_id},
                        initialized_uids=self.initialized_uids,
                        pinned_dynamic_ids={uid: pin_id},
                        pending_targets={},
                        session=session,
                    )
                    if not self._check_still_valid(uid, generation):
                        raise _StalePoll()
            except _StalePoll:
                continue
            except Exception:
                logger.opt(exception=True).warning(
                    "迁移 UP主 {} 旧版待重试快照到统一队列失败，已回滚保留原状态", uid
                )
                continue
            if self._check_still_valid(uid, generation):
                self.last_dynamic_ids[uid] = last_id
                self.pinned_dynamic_ids[uid] = pin_id
                for key, _ in entries:
                    self._pending_targets.pop(key, None)
                    self._legacy_entries.pop(key, None)
                logger.info("UP主 {} 已迁移 {} 条旧版投递快照", uid, len(entries))

    async def _persist_state(self, uid: str, *, check_generation: Optional[int] = None):
        """持久化单个 UID 的监控状态"""
        if not self._is_active_uid(uid):
            return
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return
        await self._state_store.persist(
            uid,
            last_dynamic_ids=self.last_dynamic_ids,
            initialized_uids=self.initialized_uids,
            pinned_dynamic_ids=self.pinned_dynamic_ids,
            pending_targets=self._pending_targets,
            check_still_valid=lambda: (
                self._is_active_uid(uid)
                and (
                    check_generation is None
                    or self._check_still_valid(uid, check_generation)
                )
            ),
        )

    async def reload_config(self):
        """热重载配置并调整调度任务"""
        old_interval = self.config.monitor_interval
        old_use_stagger = self.config.use_stagger_poll
        old_screenshot = (
            self.config.enable_screenshot
            and getattr(self.config, "image_mode", "screenshot") == "screenshot"
        )
        old_cookie = self.config.bilibili_cookie
        old_uids = set(self.config.dynamic_monitor_mapping.keys())
        self.config = Config.from_service()
        new_uids_set = set(self.config.dynamic_monitor_mapping.keys())

        if old_cookie != self.config.bilibili_cookie:
            self._pin_baselines.clear()
            if self._push_handler is not None:
                # 执行器按处理器身份合并在途复核。切换账号后不能复用旧账号的结果。
                self._push_handler = DynamicPushHandler(self)
                self._register_push_handler()

        removed_uids = old_uids - new_uids_set
        for uid in removed_uids:
            self._remove_uid(uid)
            await self._delete_persisted_state(uid)
        if removed_uids:
            logger.info(
                "动态监控已移除 {} 个不再配置的 UP 主: {}",
                len(removed_uids),
                ", ".join(sorted(removed_uids)),
            )

        readded_uids = new_uids_set - old_uids
        for uid in readded_uids:
            self._bump_check_generation(uid)
            self._clear_pin_baselines(uid)
            self.last_dynamic_ids[uid] = 0
            self.initialized_uids[uid] = False
            self.pinned_dynamic_ids[uid] = None
            for key in [key for key in self._pending_targets if key[0] == uid]:
                self._pending_targets.pop(key, None)
            await self._delete_persisted_state(uid)
        if readded_uids:
            logger.info(
                "动态监控已重新启用 {} 个 UP 主，已重置监控状态: {}",
                len(readded_uids),
                ", ".join(sorted(readded_uids)),
            )

        if self.fetcher:
            self.fetcher.cookie = self.config.bilibili_cookie

        new_uids: list[str] = list(readded_uids)
        for uid in self.config.dynamic_monitor_mapping.keys():
            if uid not in self.last_dynamic_ids:
                self.last_dynamic_ids[uid] = 0
                self.initialized_uids[uid] = False
                self.pinned_dynamic_ids[uid] = None
                if uid not in new_uids:
                    new_uids.append(uid)

        if self.is_running and new_uids:
            spawn_background_task(
                "动态监控初始化新目标",
                self._init_new_uids(new_uids),
                tasks=self._reload_tasks,
            )

        if self.is_running and (
            old_interval != self.config.monitor_interval
            or old_use_stagger != self.config.use_stagger_poll
            or old_uids != new_uids_set
        ):
            if (
                old_uids != new_uids_set
                or old_use_stagger != self.config.use_stagger_poll
            ):
                self._stagger_index = 0
                self._cycle_logger.reset()
            self._schedule_poll_job()

        use_browser = (
            self.config.enable_screenshot and self.config.image_mode == "screenshot"
        )
        if old_screenshot != use_browser:
            if use_browser:
                await init_screenshot_service()
            else:
                await close_screenshot_service()
        elif use_browser and old_cookie != self.config.bilibili_cookie:
            await close_screenshot_service()
            await init_screenshot_service()

        if self.sender:
            self.sender.templates = self.config.message_templates

        logger.info(
            "动态监控配置已热重载: {} 个UP主, 间隔 {}秒, 模式={}, 截图={}",
            len(self.config.dynamic_monitor_mapping),
            self.config.monitor_interval,
            "分散检查" if self.config.use_stagger_poll else "批量检查",
            "开启" if self.config.enable_screenshot else "关闭",
        )

    async def start_monitoring(self):
        """启动监控 - 使用APScheduler定时任务"""
        self.is_running = True

        # 初始化资源
        await self.init_resources()

        logger.info(
            "UP主动态监控已启动，{}模式，目标周期: {}秒",
            "分散检查" if self.config.use_stagger_poll else "批量检查",
            self.config.monitor_interval,
        )

        self._schedule_poll_job()
        logger.info("动态监控定时任务已添加到调度器")

    async def _cleanup_resources(self):
        """清理资源"""
        try:
            if self.session and not self.session.closed:
                await self.session.close()
            if (
                self.config.enable_screenshot
                and getattr(self.config, "image_mode", "screenshot") == "screenshot"
            ):
                await close_screenshot_service()
        except Exception:
            logger.opt(exception=True).warning("清理资源时出错")

    async def stop_monitoring(self):
        """停止监控"""
        logger.info("正在停止UP主动态监控...")
        self.is_running = False

        remove_poll_job()
        await self._cancel_reload_tasks()

        # 等待后台投递完成后再关闭 session/截图服务。
        await self._drain_pending_deliveries()

        self._unregister_push_handler()

        # 清理资源
        await self._cleanup_resources()
        logger.info("UP主动态监控已完全停止")

    async def _check_user_dynamic(self, uid: str) -> bool:
        return await self._coalesce_delivery_check(uid, self._check_user_dynamic_once)

    async def _check_user_dynamic_once(self, uid: str) -> bool:
        """检查单个UP主的动态，成功返回 True，拉取失败返回 False。"""
        if not self._is_active_uid(uid):
            return True

        self.checks_total += 1

        check_generation = self._check_generation.get(uid, 0)

        logger.debug("检查UP主 {} 的动态", uid)

        if self._is_queue_active() and any(
            key[0] == uid for key in self._pending_targets
        ):
            # 旧版快照迁移失败时，禁止将其当作新事件自动重放。
            await self._migrate_legacy_pending_deliveries(only_uid=uid)
            if any(key[0] == uid for key in self._pending_targets):
                return False

        # 获取用户的动态列表
        current_pinned_id = self.pinned_dynamic_ids.get(uid)
        # 获取Cookie（如果配置了）
        cookie = self.config.bilibili_cookie if self.config.bilibili_cookie else None
        after_id = (
            self.last_dynamic_ids.get(uid, 0)
            if self.initialized_uids.get(uid)
            else None
        )
        poll_started = self._now()
        poll_epochs = self._online_epochs() if self._is_queue_active() else {}
        result = await self.fetcher.fetch_user_dynamics(
            uid, cookie=cookie, after_id=after_id
        )

        if not result:
            logger.debug("获取UP主 {} 动态失败", uid)
            return False

        if not self._check_still_valid(uid, check_generation):
            return True

        if cookie != (self.config.bilibili_cookie or None):
            return False
        dynamics, new_pinned_id = result
        stale_pinned = [
            key
            for key in self._pending_targets
            if key[0] == uid and key[2] and key[1] != new_pinned_id
        ]
        for key in stale_pinned:
            self._pending_targets.pop(key)

        # 检查是否有新动态
        last_dynamic_id = self.last_dynamic_ids.get(uid, 0)
        new_dynamics = collect_new_dynamics(dynamics, last_dynamic_id)
        # feed 可能已翻页或删除动态；已有快照仍应先完成投递，仍在 feed 中的保留完整元数据。
        pending_ids = sorted(
            {key[1] for key in self._pending_targets if key[0] == uid and not key[2]}
        )
        if pending_ids:
            by_id = {dynamic.id: dynamic for dynamic in new_dynamics}
            new_dynamics = [
                by_id.get(dynamic_id, SimpleNamespace(id=dynamic_id))
                for dynamic_id in pending_ids
            ] + [dynamic for dynamic in new_dynamics if dynamic.id not in pending_ids]

        # 首次检查只记录基准状态，不推送（避免启动时刷屏）
        # 注意：不能用 last_dynamic_id == 0 判断，无动态用户的基准 ID 也会一直是 0
        if not self.initialized_uids.get(uid, False):
            if not self._check_still_valid(uid, check_generation):
                return True
            new_last_dynamic_id = compute_first_baseline_last_id(dynamics)
            if dynamics:
                logger.info(
                    "UP主 {} 首次监控，已记录最新动态ID: {}", uid, new_last_dynamic_id
                )
            else:
                logger.info("UP主 {} 首次监控，当前无动态", uid)
            if new_pinned_id:
                logger.info(
                    "UP主 {} 首次监控，已记录置顶动态ID: {}", uid, new_pinned_id
                )

            if not self._check_still_valid(uid, check_generation):
                return True
            if new_last_dynamic_id is not None:
                self.last_dynamic_ids[uid] = new_last_dynamic_id
            self.pinned_dynamic_ids[uid] = new_pinned_id
            self.initialized_uids[uid] = True
            await self._persist_state(uid, check_generation=check_generation)
            if poll_epochs and self._check_still_valid(uid, check_generation):
                self._mark_pinned_verified(uid, poll_started, poll_epochs)
            return True

        if self._is_queue_active():
            return await self._stage_feed(
                uid,
                dynamics,
                new_pinned_id,
                new_dynamics,
                check_generation,
                poll_started,
                poll_epochs,
            )

        # 处理置顶动态变化（只有在非首次启动时才推送置顶动态变化）
        pinned_updated = False
        if new_pinned_id != current_pinned_id:
            if not self._check_still_valid(uid, check_generation):
                return True
            logger.info(
                "UP主 {} 置顶动态已更新: {} -> {}",
                uid,
                current_pinned_id,
                new_pinned_id,
            )

            should_update_pinned_id = True
            # 只有当前置顶动态ID存在且有变化时，才推送置顶动态通知
            if should_notify_pinned_change(new_pinned_id, current_pinned_id):
                pinned_dynamic = find_pinned_dynamic(dynamics, new_pinned_id)
                if (
                    pinned_dynamic is None
                    and (uid, new_pinned_id, True) in self._pending_targets
                ):
                    pinned_dynamic = SimpleNamespace(id=new_pinned_id)
                if pinned_dynamic:
                    if not self._check_still_valid(uid, check_generation):
                        return True
                    self._spawn_delivery_task(
                        self._deliver_pinned_change(
                            uid,
                            pinned_dynamic,
                            new_pinned_id,
                            current_pinned_id,
                            check_generation,
                        ),
                        target=(uid, check_generation),
                    )
                    should_update_pinned_id = False

            if should_update_pinned_id:
                if not self._check_still_valid(uid, check_generation):
                    return True
                self.pinned_dynamic_ids[uid] = new_pinned_id
                pinned_updated = True

        # 如果有新动态，处理推送
        to_deliver: List = []
        if new_dynamics:
            if not self._check_still_valid(uid, check_generation):
                return True

            to_deliver.extend(new_dynamics)

        if to_deliver:
            self._spawn_delivery_task(
                self._deliver_new_dynamics(
                    uid, to_deliver, check_generation, persist_pinned=pinned_updated
                ),
                target=(uid, check_generation),
            )
        elif pinned_updated or stale_pinned:
            if not self._check_still_valid(uid, check_generation):
                return True
            await self._persist_state(uid, check_generation=check_generation)

        return True

    def _online_epochs(self) -> dict[str, int]:
        states = self._get_channel_service().snapshot_all()
        return {ch: state.epoch for ch, state in states.items() if state.available}

    def _clear_pin_baselines(self, uid: str) -> None:
        for key in [key for key in self._pin_baselines if key[0] == uid]:
            del self._pin_baselines[key]

    def _mark_pinned_verified(
        self, uid: str, at: datetime, epochs: dict[str, int]
    ) -> None:
        self._clear_pin_baselines(uid)
        for channel, epoch in self._online_epochs().items():
            if epochs.get(channel) == epoch:
                self._pin_baselines[uid, channel] = (epoch, at)

    def _has_pin_baseline(self, uid: str, channel: str) -> bool:
        baseline = self._pin_baselines.get((uid, channel))
        state = self._get_channel_service().get_state(channel)
        return bool(
            state.available
            and baseline
            and baseline[0] == state.epoch
            and (state.recovered_at is None or baseline[1] >= state.recovered_at)
        )

    async def _stage_feed(
        self,
        uid: str,
        dynamics: list,
        pinned_id: int | None,
        new_dynamics: list,
        generation: int,
        poll_started: datetime,
        poll_epochs: dict[str, int],
    ) -> bool:
        """各类游标独立推进。网络投递在事务外运行，不阻塞后续事件落库。"""
        current = self.pinned_dynamic_ids.get(uid)
        pin_saved = True
        if pinned_id != current:
            pinned = find_pinned_dynamic(dynamics, pinned_id) if pinned_id else None
            if pinned_id and pinned is None:
                # 缺少正文时不能跳过整个置顶轮次，下次再取。
                pin_saved = False
            else:
                pin_saved = await self._stage_dynamic(
                    uid,
                    pinned,
                    is_pinned=True,
                    generation=generation,
                    observed_at=poll_started,
                )
        if pin_saved and self._check_still_valid(uid, generation):
            self._mark_pinned_verified(uid, poll_started, poll_epochs)
        for dynamic in sorted(new_dynamics, key=lambda d: d.id):
            if dynamic.id <= self.last_dynamic_ids.get(uid, 0):
                continue
            if not await self._stage_dynamic(
                uid, dynamic, is_pinned=False, generation=generation
            ):
                return False
        return pin_saved

    async def _pin_origin(self, uid: str, current: int | None, db) -> int | None:
        """未送达的 A → B → C 沿用 A，任一分段可能已发出则保留真实变更。"""
        if current is None:
            return None
        key = dedupe_key_for(PLATFORM_BILIBILI, EVENT_TYPE_PINNED, uid, str(current))
        previous = await self._get_queue_store().get_by_dedupe_key(key, session=db)
        if not previous or previous.status != QUEUE_STATUS_EXPIRED:
            return current
        if any(
            t.part_progress > 0
            or t.in_flight_part is not None
            or t.status in (TARGET_STATUS_SENT, TARGET_STATUS_UNCERTAIN)
            for t in previous.targets
        ):
            return current
        payload = json.loads(previous.payload_json or "{}")
        return int(payload.get("previous_pinned_id") or current)

    def _hold_reason(self, channel, event_time, reliable) -> str:
        decision = self._get_channel_service().decide_for_channel(
            channel, event_time, event_time_reliable=reliable
        )
        if decision.action == "queue":
            return decision.reason
        if self._is_online_timed_out(event_time, reliable):
            return REASON_ONLINE_TIMEOUT
        return ""

    async def _stage_dynamic(
        self,
        uid: str,
        dynamic: Any,
        *,
        is_pinned: bool,
        generation: int,
        observed_at: datetime | None = None,
    ) -> bool:
        if not self._check_still_valid(uid, generation):
            return False
        config = self.config
        dispatcher = self._get_dispatcher()
        epochs = self._online_epochs()
        observed_at = observed_at or self._now()
        event_time = from_unix_timestamp(getattr(dynamic, "timestamp", None))
        reliable = bool(event_time and getattr(dynamic, "timestamp_reliable", True))
        targets = [
            PlannedTarget(kind, target_id, channel_for_target_id(target_id))
            for kind, mapping in (
                ("group", config.dynamic_monitor_mapping),
                ("user", config.dynamic_monitor_user_mapping),
            )
            for target_id in dict.fromkeys(mapping.get(uid, []))
        ]
        if not targets and dynamic is not None:
            return False
        reasons = []
        auto_targets = set()
        for target in targets:
            if is_pinned:
                reason = self._hold_reason(target.channel, observed_at, True)
                if not reason and not self._has_pin_baseline(uid, target.channel):
                    reason = REASON_PINNED_CHANGE_BACKLOG
            else:
                reason = self._hold_reason(target.channel, event_time, reliable)
            if reason:
                reasons.append(reason)
            else:
                auto_targets.add((target.target_type, target.target_id))

        request = (
            build_dynamic_enqueue_request(
                uid=uid,
                dynamic=dynamic,
                is_pinned=is_pinned,
                enqueue_reason=_select_enqueue_reason(reasons),
                targets=targets,
                event_time=event_time,
                event_time_reliable=reliable,
                observed_at=observed_at,
                at_all_configured=config.dynamic_at_all.get(uid, False),
                screenshot_enabled=config.enable_screenshot,
            )
            if dynamic is not None
            else None
        )
        interval, enabled = self._get_rate_limit_settings()
        last_id = self.last_dynamic_ids.get(uid, 0)
        previous_pin = self.pinned_dynamic_ids.get(uid)
        pin_id = previous_pin
        if is_pinned:
            pin_id = dynamic.id if dynamic is not None else None
        else:
            last_id = max(last_id, dynamic.id)

        staged = None
        try:
            async with get_session() as db, db.begin():
                if is_pinned:
                    await dispatcher.store.expire_by_source(
                        PLUGIN_DYNAMIC_MONITOR,
                        uid,
                        [EVENT_TYPE_PINNED],
                        reason="UP 主取消置顶或置顶已变更",
                        session=db,
                    )
                    # 撤销旧计划后再取进度，避免读完进度到撤销之间又有新分段发出。
                    origin = await self._pin_origin(uid, previous_pin, db)
                    if (
                        not should_notify_pinned_change(pin_id, previous_pin)
                        or pin_id == origin
                    ):
                        request = None
                    elif request is not None:
                        request.payload["previous_pinned_id"] = origin
                if request is not None:
                    staged = await dispatcher.stage_event(
                        request,
                        session=db,
                        auto_targets=auto_targets,
                        epochs=epochs,
                        interval_seconds=interval,
                        auto_rate_limit_enabled=enabled,
                        reopen_terminal=is_pinned,
                    )
                await self._state_store.persist(
                    uid,
                    last_dynamic_ids={uid: last_id},
                    initialized_uids=self.initialized_uids,
                    pinned_dynamic_ids={uid: pin_id},
                    session=db,
                )
                if self.config is not config or not self._check_still_valid(
                    uid, generation
                ):
                    raise _StalePoll()
        except _StalePoll:
            return False
        except Exception:
            logger.opt(exception=True).error(
                "UP主 {} 动态及游标保存失败，保留原游标", uid
            )
            return False

        if self._check_still_valid(uid, generation):
            self.last_dynamic_ids[uid] = last_id
            self.pinned_dynamic_ids[uid] = pin_id
        if staged is None:
            return True
        task = dispatcher.start_auto(staged)
        if task is not None:
            self._spawn_delivery_task(
                self._observe_auto(task, staged.item_id, auto_targets)
            )
        return True

    async def _observe_auto(self, task, item_id, auto_targets) -> None:
        """只读取执行结果，不在采集端重试或重新授权。"""
        await task
        store = self._get_queue_store()
        item = await store.get_item(item_id)
        if item is None:
            return
        members = [
            t for t in item.targets if (t.target_type, t.target_id) in auto_targets
        ]
        if item.event_type != EVENT_TYPE_PINNED and any(
            t.status == TARGET_STATUS_SENT for t in members
        ):
            self.new_dynamics_total += 1

        # 混合通道的原待决目标已有原因，不用另一通道的后续变化覆盖它。
        if (
            item.enqueue_reason
            or item.status != QUEUE_STATUS_PENDING
            or len(members) != len(item.targets)
        ):
            return
        reasons = [
            self._hold_reason(t.channel, item.observed_at, True)
            if item.event_type == EVENT_TYPE_PINNED
            else self._hold_reason(t.channel, item.event_time, item.event_time_reliable)
            for t in members
            if t.status in SENDABLE_TARGET_STATUSES and t.owner_batch_id is None
        ]
        reason = _select_enqueue_reason([r for r in reasons if r])
        if reason:
            await store.update_pending_reason(
                item.id, reason, expected_version=item.version
            )

    async def _deliver_new_dynamics(
        self,
        uid: str,
        dynamics: List,
        check_generation: int,
        *,
        persist_pinned: bool = False,
    ) -> None:
        """未接入队列的独立调用兼容路径。"""
        async with self._delivery_locks[uid]:
            delivered_dynamic_ids: List[int] = []
            for dynamic in sorted(dynamics, key=lambda x: x.id):
                if (
                    dynamic.id <= self.last_dynamic_ids.get(uid, 0)
                    and (uid, dynamic.id, False) not in self._pending_targets
                ):
                    continue
                if not self._check_still_valid(uid, check_generation):
                    break
                delivered = await self._send_dynamic_notification(
                    uid, dynamic, check_generation=check_generation
                )
                if not delivered:
                    logger.warning(
                        "UP主 {} 动态 {} 通知投递失败，保留游标待重试",
                        uid,
                        dynamic.id,
                    )
                    break
                delivered_dynamic_ids.append(dynamic.id)

            if delivered_dynamic_ids:
                self.new_dynamics_total += len(delivered_dynamic_ids)

            if (delivered_dynamic_ids or persist_pinned) and self._check_still_valid(
                uid, check_generation
            ):
                if delivered_dynamic_ids:
                    self.last_dynamic_ids[uid] = max(
                        self.last_dynamic_ids.get(uid, 0), max(delivered_dynamic_ids)
                    )
                    for dynamic_id in delivered_dynamic_ids:
                        self._pending_targets.pop((uid, dynamic_id, False), None)
                await self._persist_state(uid, check_generation=check_generation)

    async def _deliver_pinned_change(
        self,
        uid: str,
        pinned_dynamic,
        new_pinned_id: int,
        current_pinned_id: Optional[int],
        check_generation: int,
    ) -> None:
        """后台投递置顶动态变更通知。"""
        async with self._delivery_locks[uid]:
            if self.pinned_dynamic_ids.get(uid) == new_pinned_id:
                return
            if not self._check_still_valid(uid, check_generation):
                return

            should_update_pinned_id = await self._send_dynamic_notification(
                uid,
                pinned_dynamic,
                is_pinned=True,
                check_generation=check_generation,
            )
            if not should_update_pinned_id:
                logger.warning("UP主 {} 置顶动态通知投递失败，保留旧置顶游标", uid)
                return

            if not self._check_still_valid(uid, check_generation):
                return
            self.pinned_dynamic_ids[uid] = new_pinned_id
            self._pending_targets.pop((uid, pinned_dynamic.id, True), None)
            await self._persist_state(uid, check_generation=check_generation)

    async def _fetch_dynamic_screenshot(
        self,
        dynamic,
        *,
        uid: Optional[str] = None,
        check_generation: Optional[int] = None,
    ) -> Optional[bytes]:
        """获取动态截图，未启用时直接返回 None；同步截图来源 URL。"""
        if not self.config.enable_screenshot:
            return None
        if (
            check_generation is not None
            and uid is not None
            and not self._check_still_valid(uid, check_generation)
        ):
            return None

        async with self._screenshot_queue_semaphore:
            async with self._screenshot_semaphore:
                if not self.config.enable_screenshot:
                    logger.debug(
                        "动态 {} 截图已关闭（排队期间配置变更），跳过截图",
                        dynamic.id,
                    )
                    return None
                if (
                    check_generation is not None
                    and uid is not None
                    and not self._check_still_valid(uid, check_generation)
                ):
                    logger.debug(
                        "动态 {} 投递已过期（排队期间配置变更），跳过截图",
                        dynamic.id,
                    )
                    return None
                try:
                    if getattr(self.config, "image_mode", "screenshot") == "card":
                        from utils.dynamic_card import render_dynamic_card

                        return await render_dynamic_card(
                            dynamic, color_source=self.config.card_color_source
                        )
                    (
                        screenshot_image,
                        screenshot_error,
                        page_url,
                    ) = await get_dynamic_screenshot(
                        dynamic.id, is_article=dynamic.is_article
                    )
                    if screenshot_error:
                        logger.warning(
                            "获取动态{}截图失败: {}", dynamic.id, screenshot_error
                        )
                    elif page_url and dynamic.url.startswith("https://t.bilibili.com/"):
                        dynamic.url = page_url
                    return screenshot_image
                except Exception:
                    logger.opt(exception=True).warning("动态图片生成异常")
                    return None

    async def _resolve_author_name(self, dynamic) -> str:
        """解析动态作者名：feed 信息 → TTL 缓存 → 用户信息 API。"""
        real_name = await self.fetcher.resolve_user_name(
            str(dynamic.uid), feed_name=getattr(dynamic, "name", None)
        )
        if real_name:
            return real_name
        return f"UP主_{dynamic.uid}"

    async def _send_dynamic_notification(
        self,
        uid: str,
        dynamic,
        is_pinned: bool = False,
        *,
        check_generation: Optional[int] = None,
    ) -> bool:
        """发送动态通知；重试复用消息快照，并跳过已确认发送的分段。"""
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return False

        if self._is_queue_active():
            return await self._stage_dynamic(
                uid,
                dynamic,
                is_pinned=is_pinned,
                generation=self._check_generation.get(uid, 0)
                if check_generation is None
                else check_generation,
            )

        pending_key = (uid, dynamic.id, is_pinned)
        pending_targets = self._pending_targets
        pending = pending_targets.get(pending_key)
        if pending is None:
            if not self.config.dynamic_monitor_mapping.get(
                uid, []
            ) and not self.config.dynamic_monitor_user_mapping.get(uid, []):
                logger.warning("UP主 {} 没有配置推送目标", uid)
                return False

            dynamic.name = await self._resolve_author_name(dynamic)
            if check_generation is not None and not self._check_still_valid(
                uid, check_generation
            ):
                return False
            logger.info(
                "发现新动态: {} - {}", dynamic.name, dynamic.get_type_description()
            )
            screenshot_image = await self._fetch_dynamic_screenshot(
                dynamic, uid=uid, check_generation=check_generation
            )
            if check_generation is not None and not self._check_still_valid(
                uid, check_generation
            ):
                return False
            message = self.sender.build_dynamic_message(
                dynamic,
                screenshot_image,
                is_pinned,
                include_dynamic_media=(
                    not self.config.enable_screenshot or screenshot_image is None
                ),
            )
            pending = PendingDelivery(
                Message(message),
                list(self.config.dynamic_monitor_mapping.get(uid, [])),
                list(self.config.dynamic_monitor_user_mapping.get(uid, [])),
                self.config.dynamic_at_all.get(uid, False),
            )
            pending_targets[pending_key] = pending

        # 已移除的目标不再投递；新增目标从下一条动态开始。
        pending.groups = [
            gid
            for gid in pending.groups
            if gid in self.config.dynamic_monitor_mapping.get(uid, [])
        ]
        pending.users = [
            user_id
            for user_id in pending.users
            if user_id in self.config.dynamic_monitor_user_mapping.get(uid, [])
        ]
        if pending.expired():
            pending.groups, pending.users = [], []
        if not pending.groups and not pending.users:
            await self._persist_state(uid, check_generation=check_generation)
            return True

        await self._persist_state(uid, check_generation=check_generation)

        async def checkpoint(target_type: str, target_id: str, next_part: int) -> None:
            starts = (
                pending.group_starts if target_type == "group" else pending.user_starts
            )
            starts[target_id] = next_part
            await self._persist_state(uid, check_generation=check_generation)

        def is_target_active(target_type: str, target_id: str) -> bool:
            if pending_targets.get(pending_key) is not pending:
                return False
            if check_generation is not None and not self._check_still_valid(
                uid, check_generation
            ):
                return False
            mapping = (
                self.config.dynamic_monitor_mapping
                if target_type == "group"
                else self.config.dynamic_monitor_user_mapping
            )
            return target_id in mapping.get(uid, [])

        delivery = await self.sender.send_message(
            pending.message,
            pending.groups,
            pending.users,
            at_all_enabled=pending.at_all,
            group_starts=pending.group_starts,
            user_starts=pending.user_starts,
            on_part_sent=checkpoint,
            is_target_active=is_target_active,
        )
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return False
        if delivery.all_succeeded:
            group_count, user_count = len(pending.groups), len(pending.users)
            # 先留下完成标记，调用方推进游标时再原子清理。
            pending.groups, pending.users = [], []
            await self._persist_state(uid, check_generation=check_generation)
            logger.info(
                "动态通知已推送: uid={} dynamic_id={} groups={} users={} pinned={}",
                uid,
                dynamic.id,
                group_count,
                user_count,
                is_pinned,
            )
            return True

        failed_groups: List[str] = []
        failed_users: List[str] = []
        rejected: List[str] = []
        for target in delivery.targets:
            if target.success:
                continue
            label = f"{target.target_type}:{target.target_id}"
            if is_terminal_qq_error_text(target.error):
                rejected.append(label)
                continue
            if target.target_type == "group":
                failed_groups.append(target.target_id)
            elif target.target_type == "user":
                failed_users.append(target.target_id)
        if rejected:
            logger.info(
                "动态通知不再重试被平台拒绝的目标: uid={} dynamic_id={} targets={}",
                uid,
                dynamic.id,
                rejected,
            )
        if not failed_groups and not failed_users:
            pending.groups, pending.users = [], []
            await self._persist_state(uid, check_generation=check_generation)
            return True
        pending.groups = failed_groups
        pending.users = failed_users
        await self._persist_state(uid, check_generation=check_generation)
        logger.warning(
            "动态通知投递未全部成功: uid={} dynamic_id={} failed={}",
            uid,
            dynamic.id,
            [f"group:{gid}" for gid in failed_groups]
            + [f"user:{user_id}" for user_id in failed_users],
        )
        return False

    async def get_latest_dynamic(self, uid: str) -> Message:
        """构建最新动态查询结果，由调用方沿原事件回复。"""
        logger.info("主动获取UP主 {} 的最新动态", uid)

        # 获取用户的动态列表
        cookie = self.config.bilibili_cookie if self.config.bilibili_cookie else None
        logger.debug("开始获取UP主 {} 的动态数据", uid)
        result = await self.fetcher.fetch_user_dynamics(uid, cookie=cookie)
        logger.debug("获取UP主 {} 的动态数据完成: {}", uid, result is not None)

        if not result:
            logger.warning("获取UP主 {} 动态失败", uid)
            raise Exception(f"无法获取UP主 {uid} 的动态数据")

        dynamics, _ = result
        logger.debug("UP主 {} 动态数量: {}", uid, len(dynamics))

        if not dynamics:
            logger.info("UP主 {} 没有动态", uid)
            return Message("该UP主暂无动态")

        # 过滤掉置顶动态和直播动态，获取最新的动态（按时间戳排序）
        # 注意：直播动态已经在fetcher中被过滤，这里主要过滤置顶动态
        filtered_dynamics = [d for d in dynamics if not d.is_pinned and d.type != 16]
        if not filtered_dynamics:
            logger.info("UP主 {} 没有非置顶非直播动态", uid)
            return Message("该UP主暂无非置顶的动态")

        latest_dynamic = max(filtered_dynamics, key=lambda x: x.timestamp)
        logger.debug(
            "UP主 {} 最新动态ID: {}, 类型: {}",
            uid,
            latest_dynamic.id,
            latest_dynamic.get_type_description(),
        )

        # 构建主动查询的消息（包含截图）
        logger.debug("开始构建UP主 {} 的主动查询消息", uid)

        # 获取用户名
        latest_dynamic.name = await self._resolve_author_name(latest_dynamic)
        screenshot_image = await self._fetch_dynamic_screenshot(latest_dynamic)

        # 使用统一的消息构建方法
        message = self.sender.build_dynamic_message(
            latest_dynamic,
            screenshot_image,
            is_pinned=False,
            is_query=True,
            query_type="latest",
            include_dynamic_media=(
                not self.config.enable_screenshot or screenshot_image is None
            ),
        )

        return message

    async def get_pinned_dynamic(self, uid: str) -> Message:
        """构建置顶动态查询结果，由调用方沿原事件回复。"""
        logger.info("主动获取UP主 {} 的置顶动态", uid)

        # 获取用户的动态列表
        cookie = self.config.bilibili_cookie if self.config.bilibili_cookie else None
        logger.debug("开始获取UP主 {} 的动态数据", uid)
        result = await self.fetcher.fetch_user_dynamics(uid, cookie=cookie)
        logger.debug("获取UP主 {} 的动态数据完成: {}", uid, result is not None)

        if not result:
            logger.warning("获取UP主 {} 动态失败", uid)
            raise Exception(f"无法获取UP主 {uid} 的动态数据")

        dynamics, pinned_id = result

        if not pinned_id:
            logger.info("UP主 {} 没有置顶动态", uid)
            return Message("该UP主暂无置顶动态")

        # 查找置顶动态
        pinned_dynamic = next((d for d in dynamics if d.id == pinned_id), None)
        if not pinned_dynamic:
            logger.warning("未找到UP主 {} 的置顶动态 {}", uid, pinned_id)
            raise Exception(f"未找到UP主 {uid} 的置顶动态")

        # 获取用户名
        pinned_dynamic.name = await self._resolve_author_name(pinned_dynamic)
        screenshot_image = await self._fetch_dynamic_screenshot(pinned_dynamic)

        # 构建主动查询的消息（包含截图）
        logger.debug("开始构建UP主 {} 的置顶动态主动查询消息", uid)

        # 使用统一的消息构建方法
        message = self.sender.build_dynamic_message(
            pinned_dynamic,
            screenshot_image,
            is_pinned=False,
            is_query=True,
            query_type="pinned",
            include_dynamic_media=(
                not self.config.enable_screenshot or screenshot_image is None
            ),
        )

        return message


# 插件启动和关闭函数
async def start_dynamic_monitor():
    """启动动态监控"""
    global dynamic_monitor_instance

    async with _lifecycle_lock:
        _ensure_config_reload_registered()

        if dynamic_monitor_instance is not None:
            if dynamic_monitor_instance.is_running:
                logger.warning("动态监控已在运行中")
                return
            dynamic_monitor_instance = None

        config = Config.from_service()

        # 检查是否有配置的用户
        if not config.dynamic_monitor_mapping:
            get_push_dispatcher().register_handler(
                PLUGIN_DYNAMIC_MONITOR, DynamicPushHandler(None)
            )
            logger.warning("未配置任何UP主动态监控，跳过启动")
            return

        group_count = sum(
            len(groups) for groups in config.dynamic_monitor_mapping.values()
        )
        user_count = sum(
            len(users) for users in config.dynamic_monitor_user_mapping.values()
        )
        logger.info(
            "准备启动动态监控: {} 个UP主, {} 个群推送目标, {} 个好友推送目标, 间隔 {}秒",
            len(config.dynamic_monitor_mapping),
            group_count,
            user_count,
            config.monitor_interval,
        )

        try:
            # 创建监控实例
            dynamic_monitor_instance = DynamicMonitor(config)

            # 启动监控（会添加APScheduler定时任务）
            await dynamic_monitor_instance.start_monitoring()

            logger.info("UP主动态监控已启动")

        except Exception:
            logger.opt(exception=True).error("启动动态监控失败")
            if dynamic_monitor_instance is not None:
                dynamic_monitor_instance._unregister_push_handler()
                await dynamic_monitor_instance._cleanup_resources()
            dynamic_monitor_instance = None
            get_push_dispatcher().register_handler(
                PLUGIN_DYNAMIC_MONITOR, DynamicPushHandler(None)
            )


async def stop_dynamic_monitor():
    """停止动态监控"""
    global dynamic_monitor_instance

    async with _lifecycle_lock:
        if not dynamic_monitor_instance:
            return

        logger.info("正在停止动态监控...")

        try:
            # 停止监控实例（会移除APScheduler定时任务并清理资源）
            await dynamic_monitor_instance.stop_monitoring()
            dynamic_monitor_instance = None
            logger.info("动态监控已完全停止")

        except Exception:
            logger.opt(exception=True).error("停止动态监控时出错")
            # 即使出错也要清理资源并切回兜底处理器
            dynamic_monitor_instance = None
            get_push_dispatcher().register_handler(
                PLUGIN_DYNAMIC_MONITOR, DynamicPushHandler(None)
            )
