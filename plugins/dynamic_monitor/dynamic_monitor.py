"""
UP主动态监控核心模块
负责协调各个组件进行动态监控
"""

import asyncio
import inspect
import json
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional, Set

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
    ACTION_PUSH,
    ACTIVE_QUEUE_STATUSES,
    CHANNEL_OFFICIAL_QQ,
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    EVENT_TYPE_PINNED,
    KNOWN_CHANNELS,
    OUTCOME_FAILED,
    OUTCOME_PARTIAL,
    OUTCOME_SUCCESS,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    REASON_CHANNEL_OFFLINE,
    REASON_LEGACY_PENDING,
    REASON_OFFLINE_BACKLOG,
    REASON_ONLINE_TIMEOUT,
    REASON_PINNED_CHANGE_BACKLOG,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TRIGGER_MODE_AUTO,
    ChannelAvailabilityService,
    DeliveryDecision,
    DeliveryRecordInput,
    PlannedTarget,
    PushDispatcher,
    PushEnqueueRequest,
    PushQueueStore,
    TargetRateLimiter,
    TargetRecordSnapshot,
    build_request_from_legacy_dynamic_entry,
    channel_for_target_id,
    ensure_utc,
    from_unix_timestamp,
    get_channel_availability_service,
    get_push_dispatcher,
    get_push_queue_store,
    get_target_rate_limiter,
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
    build_dynamic_summary,
    dynamic_event_type,
)
from .sender import DynamicSender
from .state_store import DynamicMonitorStateStore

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
    return reasons[0] if reasons else REASON_OFFLINE_BACKLOG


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
        self._channel_service = channel_service
        self._queue_store = queue_store
        self._rate_limiter = rate_limiter
        self._dispatcher = dispatcher
        self._clock: Callable[[], datetime] = clock or utcnow
        self._push_handler: Optional[DynamicPushHandler] = None
        self._last_notify_outcomes: Dict[tuple[str, int | str, bool], str] = {}
        self._pending_event_times: Dict[
            tuple[str, int | str, bool], tuple[Optional[datetime], bool]
        ] = {}
        # (uid, channel) -> 最近一次在该通道在线状态下完成置顶核实的 UTC 时间。
        # 重启或通道重连后未再次核实前，观察到的置顶变化按离线积压入队，不自动补发。
        self._pinned_verified_at: Dict[tuple[str, str], datetime] = {}
        self._pending_pin_observed_at: Dict[tuple[str, int | str, bool], datetime] = {}
        # 追踪同一次置顶重试周期中是否已入队/已对部分目标在线送达，防止重复 reopen_terminal 擦除 sent 记录
        # 或在部分送达后误判为“从未发过”而静默吞掉复原通知。
        self._pinned_enqueued_in_cycle: Set[tuple[str, int | str]] = set()
        self._pinned_partially_sent: Set[tuple[str, int | str]] = set()

    def _get_channel_service(self) -> ChannelAvailabilityService:
        return (
            getattr(self, "_channel_service", None)
            or get_channel_availability_service()
        )

    def _get_queue_store(self) -> PushQueueStore:
        return getattr(self, "_queue_store", None) or get_push_queue_store()

    def _get_rate_limiter(self) -> TargetRateLimiter:
        return getattr(self, "_rate_limiter", None) or get_target_rate_limiter()

    def _get_dispatcher(self) -> PushDispatcher:
        return getattr(self, "_dispatcher", None) or get_push_dispatcher()

    def _now(self) -> datetime:
        clock = getattr(self, "_clock", None) or utcnow
        now = ensure_utc(clock())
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
        for key in [key for key in self._pending_targets if key[0] == uid]:
            self._pending_targets.pop(key, None)
        for key in [key for key in self._pending_event_times if key[0] == uid]:
            self._pending_event_times.pop(key, None)
        for key in [key for key in self._pending_pin_observed_at if key[0] == uid]:
            self._pending_pin_observed_at.pop(key, None)
        for key in [key for key in self._pinned_verified_at if key[0] == uid]:
            self._pinned_verified_at.pop(key, None)
        for pkey in [k for k in self._pinned_enqueued_in_cycle if k[0] == uid]:
            self._pinned_enqueued_in_cycle.discard(pkey)
        for pkey in [k for k in self._pinned_partially_sent if k[0] == uid]:
            self._pinned_partially_sent.discard(pkey)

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
            pinned_enqueued_in_cycle=self._pinned_enqueued_in_cycle,
        )

    async def _migrate_legacy_pending_deliveries(self) -> None:
        """将旧版 DynamicMonitorState.pending_deliveries 原子迁入统一待发送队列。"""
        by_uid: Dict[str, list[tuple[tuple[str, int | str, bool], PendingDelivery]]] = (
            defaultdict(list)
        )
        for key, pending in list(self._pending_targets.items()):
            by_uid[key[0]].append((key, pending))

        if not by_uid:
            return

        store = self._get_queue_store()
        for uid, entries in by_uid.items():
            if not self._is_active_uid(uid):
                continue
            old_last_id = self.last_dynamic_ids.get(uid, 0)
            old_pinned = self.pinned_dynamic_ids.get(uid)
            old_enqueued_in_cycle = {
                k for k in self._pinned_enqueued_in_cycle if k[0] == uid
            }
            migrated_keys: list[tuple[str, int | str, bool]] = []
            try:
                async with get_session() as session:
                    async with session.begin():
                        for key, pending in entries:
                            _, dyn_id, is_pinned = key
                            enqueued_in_cycle = bool(
                                is_pinned
                                and (uid, dyn_id) in self._pinned_enqueued_in_cycle
                            )
                            data = {
                                "dynamic_id": dyn_id,
                                "is_pinned": is_pinned,
                                **pending.to_data(),
                            }
                            req = build_request_from_legacy_dynamic_entry(uid, data)
                            outcome = None
                            if req.targets:
                                if is_pinned and not enqueued_in_cycle:
                                    await store.expire_by_source(
                                        PLUGIN_DYNAMIC_MONITOR,
                                        str(uid),
                                        [EVENT_TYPE_PINNED],
                                        reason=f"UP主置顶已更换为新动态 {dyn_id}，旧置顶提醒已失效",
                                        exclude_event_id=str(dyn_id),
                                        session=session,
                                    )
                                outcome = await store.enqueue(
                                    req,
                                    session=session,
                                    reopen_terminal=bool(
                                        is_pinned and not enqueued_in_cycle
                                    ),
                                )
                            if not is_pinned:
                                try:
                                    dyn_int = int(dyn_id)
                                    self.last_dynamic_ids[uid] = max(
                                        self.last_dynamic_ids.get(uid, 0), dyn_int
                                    )
                                except TypeError, ValueError:
                                    pass
                            elif outcome is None or outcome.action != "already_expired":
                                try:
                                    self.pinned_dynamic_ids[uid] = int(dyn_id)
                                except TypeError, ValueError:
                                    pass
                            self._pending_targets.pop(key, None)
                            self._pinned_enqueued_in_cycle.discard((uid, dyn_id))
                            migrated_keys.append(key)

                        await self._state_store.persist(
                            uid,
                            last_dynamic_ids=self.last_dynamic_ids,
                            initialized_uids=self.initialized_uids,
                            pinned_dynamic_ids=self.pinned_dynamic_ids,
                            pending_targets=self._pending_targets,
                            pinned_enqueued_in_cycle=self._pinned_enqueued_in_cycle,
                            session=session,
                        )
                logger.info(
                    "UP主 {} 已将 {} 条旧版失败投递快照迁移至统一待发送队列",
                    uid,
                    len(migrated_keys),
                )
            except Exception:
                self.last_dynamic_ids[uid] = old_last_id
                self.pinned_dynamic_ids[uid] = old_pinned
                self._pinned_enqueued_in_cycle.update(old_enqueued_in_cycle)
                for key, pending in entries:
                    self._pending_targets[key] = pending
                logger.opt(exception=True).warning(
                    "迁移 UP主 {} 旧版待重试快照到统一队列失败，已回滚保留原状态", uid
                )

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
            pinned_enqueued_in_cycle=getattr(self, "_pinned_enqueued_in_cycle", None),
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
            self.last_dynamic_ids[uid] = 0
            self.initialized_uids[uid] = False
            self.pinned_dynamic_ids[uid] = None
            for key in [key for key in self._pending_targets if key[0] == uid]:
                self._pending_targets.pop(key, None)
            for key in [key for key in self._pending_event_times if key[0] == uid]:
                self._pending_event_times.pop(key, None)
            for key in [key for key in self._pending_pin_observed_at if key[0] == uid]:
                self._pending_pin_observed_at.pop(key, None)
            for key in [key for key in self._pinned_verified_at if key[0] == uid]:
                self._pinned_verified_at.pop(key, None)
            for pkey in [k for k in self._pinned_enqueued_in_cycle if k[0] == uid]:
                self._pinned_enqueued_in_cycle.discard(pkey)
            for pkey in [k for k in self._pinned_partially_sent if k[0] == uid]:
                self._pinned_partially_sent.discard(pkey)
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

        # 等待后台投递完成后再关闭 session/截图服务，避免慢投递被中断后游标不前进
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

        # 获取用户的动态列表
        current_pinned_id = self.pinned_dynamic_ids.get(uid)
        # 获取Cookie（如果配置了）
        cookie = self.config.bilibili_cookie if self.config.bilibili_cookie else None
        after_id = (
            self.last_dynamic_ids.get(uid, 0)
            if self.initialized_uids.get(uid)
            else None
        )
        poll_started_at = self._now()
        result = await self.fetcher.fetch_user_dynamics(
            uid, cookie=cookie, after_id=after_id
        )

        if not result:
            logger.debug("获取UP主 {} 动态失败", uid)
            return False

        if not self._check_still_valid(uid, check_generation):
            return True

        dynamics, new_pinned_id = result
        stale_pinned = [
            key
            for key in self._pending_targets
            if key[0] == uid and key[2] and key[1] != new_pinned_id
        ]
        for key in stale_pinned:
            self._pending_targets.pop(key, None)
        for key in [
            key
            for key in self._pending_pin_observed_at
            if key[0] == uid and key[2] and key[1] != new_pinned_id
        ]:
            self._pending_pin_observed_at.pop(key, None)
        for key in [
            key
            for key in self._pending_event_times
            if key[0] == uid and key[2] and key[1] != new_pinned_id
        ]:
            self._pending_event_times.pop(key, None)
        for pkey in [
            k
            for k in self._pinned_enqueued_in_cycle
            if k[0] == uid and k[1] != new_pinned_id
        ]:
            self._pinned_enqueued_in_cycle.discard(pkey)
        for pkey in [
            k
            for k in self._pinned_partially_sent
            if k[0] == uid and k[1] != new_pinned_id
        ]:
            self._pinned_partially_sent.discard(pkey)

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
            self._mark_pinned_verified(uid, poll_started_at)
            await self._persist_state(uid, check_generation=check_generation)
            return True

        # 先快照本轮开始前各通道是否已完成恢复后置顶核实，再在轮询结束时推进核实时间。
        pinned_verified_snapshot = {
            ch: self._pinned_verified_at.get((uid, ch)) for ch in KNOWN_CHANNELS
        }

        # 处理置顶动态变化（只有在非首次启动时才推送置顶动态变化）
        pinned_updated = False
        pinned_delivery_spawned = False
        (
            reverted_to_original,
            carried_prev_pinned,
        ) = await self._reconcile_pinned_queue_on_poll(
            uid,
            new_pinned_id=new_pinned_id,
            current_pinned_id=current_pinned_id,
            expire_superseded=(new_pinned_id == current_pinned_id),
        )
        effective_previous_pinned_id = (
            carried_prev_pinned
            if carried_prev_pinned is not None
            else current_pinned_id
        )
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
            # 若恢复为原置顶且中间提醒从未发送过，旧提醒已标记失效，不再生成重复提醒。
            if not reverted_to_original and should_notify_pinned_change(
                new_pinned_id, current_pinned_id
            ):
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
                            effective_previous_pinned_id,
                            check_generation,
                            pinned_verified_snapshot=pinned_verified_snapshot,
                            verified_at=poll_started_at,
                        ),
                        target=(uid, check_generation),
                    )
                    should_update_pinned_id = False
                    pinned_delivery_spawned = True

            if should_update_pinned_id:
                if not self._check_still_valid(uid, check_generation):
                    return True
                if new_pinned_id is not None and not reverted_to_original:
                    try:
                        await self._get_queue_store().expire_by_source(
                            PLUGIN_DYNAMIC_MONITOR,
                            str(uid),
                            [EVENT_TYPE_PINNED],
                            reason=f"UP主置顶已更换为新动态 {new_pinned_id}，旧置顶提醒已失效",
                            exclude_event_id=str(new_pinned_id),
                        )
                    except Exception:
                        logger.debug("清理 UP主 {} 过期置顶提醒失败（忽略）", uid)
                self.pinned_dynamic_ids[uid] = new_pinned_id
                pinned_updated = True

        # 仅当本轮未派生异步置顶投递任务时才在此推进核实时间；异步投递失败不得提前推进。
        if not pinned_delivery_spawned:
            self._mark_pinned_verified(uid, poll_started_at)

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

    async def _deliver_new_dynamics(
        self,
        uid: str,
        dynamics: List,
        check_generation: int,
        *,
        persist_pinned: bool = False,
    ) -> None:
        """后台按 ID 顺序投递动态；离线积压/超时项原子入队并推进游标，在线瞬时失败保留游标待重试。"""
        async with self._delivery_locks[uid]:
            auto_pushed_ids: List[int] = []
            resolved_ids: List[int] = []
            needs_cursor_persist = False
            for dynamic in sorted(dynamics, key=lambda x: x.id):
                if (
                    dynamic.id <= self.last_dynamic_ids.get(uid, 0)
                    and (uid, dynamic.id, False) not in self._pending_targets
                ):
                    continue
                if not self._check_still_valid(uid, check_generation):
                    break
                outcome_key = (uid, dynamic.id, False)
                self._last_notify_outcomes.pop(outcome_key, None)
                delivered = await self._send_dynamic_notification(
                    uid, dynamic, check_generation=check_generation
                )
                outcome = self._last_notify_outcomes.pop(
                    outcome_key, "sent" if delivered else "retry"
                )
                if not delivered or outcome == "retry":
                    logger.warning(
                        "UP主 {} 动态 {} 通知投递失败，保留游标待重试",
                        uid,
                        dynamic.id,
                    )
                    break
                resolved_ids.append(dynamic.id)
                if outcome == "sent":
                    auto_pushed_ids.append(dynamic.id)
                    needs_cursor_persist = True

            if auto_pushed_ids:
                self.new_dynamics_total += len(auto_pushed_ids)

            if (needs_cursor_persist or persist_pinned) and self._check_still_valid(
                uid, check_generation
            ):
                if resolved_ids:
                    self.last_dynamic_ids[uid] = max(
                        self.last_dynamic_ids.get(uid, 0), max(resolved_ids)
                    )
                    for dynamic_id in resolved_ids:
                        self._pending_targets.pop((uid, dynamic_id, False), None)
                        self._pending_event_times.pop((uid, dynamic_id, False), None)
                await self._persist_state(uid, check_generation=check_generation)

    def _mark_pinned_verified(self, uid: str, at: datetime) -> None:
        channel_service = self._get_channel_service()
        for ch in KNOWN_CHANNELS:
            if channel_service.is_available(ch):
                self._pinned_verified_at[(uid, ch)] = at

    def _decide_for_channel_event(
        self,
        uid: str,
        channel: str,
        *,
        is_pinned: bool,
        event_time: Optional[datetime],
        event_time_reliable: bool,
        pinned_verified_snapshot: Optional[dict[str, Optional[datetime]]] = None,
    ) -> DeliveryDecision:
        channel_service = self._get_channel_service()
        if not is_pinned:
            return channel_service.decide_for_channel(
                channel, event_time, event_time_reliable=event_time_reliable
            )
        state = channel_service.get_state(channel)
        if not state.available:
            return DeliveryDecision(action="queue", reason=REASON_CHANNEL_OFFLINE)
        verified_at = (
            pinned_verified_snapshot.get(channel)
            if pinned_verified_snapshot is not None
            else self._pinned_verified_at.get((uid, channel))
        )
        if verified_at is None:
            return DeliveryDecision(action="queue", reason=REASON_PINNED_CHANGE_BACKLOG)
        if state.recovered_at is not None and verified_at < state.recovered_at:
            return DeliveryDecision(action="queue", reason=REASON_PINNED_CHANGE_BACKLOG)
        return DeliveryDecision(action="auto", reason="")

    def _partition_targets_for_event(
        self,
        uid: str,
        group_ids: list[str],
        user_ids: list[str],
        *,
        is_pinned: bool,
        event_time: Optional[datetime],
        event_time_reliable: bool,
        pinned_verified_snapshot: Optional[dict[str, Optional[datetime]]] = None,
    ) -> tuple[list[str], list[str], list[tuple[PlannedTarget, str]]]:
        auto_groups: list[str] = []
        auto_users: list[str] = []
        queued: list[tuple[PlannedTarget, str]] = []
        for gid in group_ids:
            ch = channel_for_target_id(gid)
            decision = self._decide_for_channel_event(
                uid,
                ch,
                is_pinned=is_pinned,
                event_time=event_time,
                event_time_reliable=event_time_reliable,
                pinned_verified_snapshot=pinned_verified_snapshot,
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
        for user_id in user_ids:
            ch = channel_for_target_id(user_id)
            decision = self._decide_for_channel_event(
                uid,
                ch,
                is_pinned=is_pinned,
                event_time=event_time,
                event_time_reliable=event_time_reliable,
                pinned_verified_snapshot=pinned_verified_snapshot,
            )
            if decision.action == "auto":
                auto_users.append(user_id)
            else:
                queued.append(
                    (
                        PlannedTarget(
                            target_type="user", target_id=user_id, channel=ch
                        ),
                        decision.reason,
                    )
                )
        return auto_groups, auto_users, queued

    async def _reconcile_pinned_queue_on_poll(
        self,
        uid: str,
        *,
        new_pinned_id: Optional[int],
        current_pinned_id: Optional[int],
        expire_superseded: bool = True,
    ) -> tuple[bool, Optional[int]]:
        """按当前置顶状态清理失效的旧置顶提醒。

        返回 ``(reverted_to_original, carried_previous_pinned_id)``：
        - 若恢复为原置顶且中间提醒从未发给任何目标，标记旧提醒失效并返回 ``(True, None)``；
        - 若连续多次变更且中间提醒从未发给任何目标，沿用最早未发送前的原置顶 ID 供后续复原判断。
        """
        if not self._is_queue_active():
            return False, None
        store = self._get_queue_store()
        try:
            active_items, _ = await store.list_items(
                statuses=list(ACTIVE_QUEUE_STATUSES),
                event_types=[EVENT_TYPE_PINNED],
                source_key=str(uid),
                page=1,
                page_size=50,
            )
        except Exception:
            return False, None

        if not active_items:
            return False, None

        if new_pinned_id is None:
            try:
                await store.expire_by_source(
                    PLUGIN_DYNAMIC_MONITOR,
                    str(uid),
                    [EVENT_TYPE_PINNED],
                    reason="UP主已取消置顶，旧置顶提醒已失效",
                )
            except Exception:
                logger.debug("清理 UP主 {} 已取消置顶提醒失败（忽略）", uid)
            return False, None

        carried_prev_id: Optional[int] = None
        if new_pinned_id != current_pinned_id:
            for item in active_items:
                if any(
                    t.status == TARGET_STATUS_SENT or (t.part_progress or 0) > 0
                    for t in item.targets
                ):
                    continue
                try:
                    payload = json.loads(item.payload_json or "{}")
                except json.JSONDecodeError:
                    payload = {}
                prev_id = payload.get("previous_pinned_id")
                if prev_id is not None and str(prev_id) == str(new_pinned_id):
                    try:
                        await store.expire_by_source(
                            PLUGIN_DYNAMIC_MONITOR,
                            str(uid),
                            [EVENT_TYPE_PINNED],
                            reason="UP主置顶已恢复为原状态，旧置顶提醒已失效",
                        )
                    except Exception:
                        logger.debug("清理 UP主 {} 恢复原置顶提醒失败（忽略）", uid)
                    return True, None
                if (
                    prev_id is not None
                    and carried_prev_id is None
                    and str(item.event_id) != str(new_pinned_id)
                ):
                    try:
                        carried_prev_id = int(prev_id)
                    except TypeError, ValueError:
                        pass

        if expire_superseded:
            stale_reason = (
                f"UP主置顶已更换为新动态 {new_pinned_id}，旧置顶提醒已失效"
                if new_pinned_id != current_pinned_id
                else "置顶动态已变更，旧置顶提醒已失效"
            )
            try:
                await store.expire_by_source(
                    PLUGIN_DYNAMIC_MONITOR,
                    str(uid),
                    [EVENT_TYPE_PINNED],
                    reason=stale_reason,
                    exclude_event_id=str(new_pinned_id),
                )
            except Exception:
                logger.debug("清理 UP主 {} 过期置顶提醒失败（忽略）", uid)
        return False, carried_prev_id

    async def _deliver_pinned_change(
        self,
        uid: str,
        pinned_dynamic,
        new_pinned_id: int,
        current_pinned_id: Optional[int],
        check_generation: int,
        *,
        pinned_verified_snapshot: Optional[dict[str, Optional[datetime]]] = None,
        verified_at: Optional[datetime] = None,
    ) -> None:
        """后台投递置顶动态变更通知。"""
        async with self._delivery_locks[uid]:
            if self.pinned_dynamic_ids.get(uid) == new_pinned_id:
                return
            if not self._check_still_valid(uid, check_generation):
                return

            outcome_key = (uid, pinned_dynamic.id, True)
            self._last_notify_outcomes.pop(outcome_key, None)
            extra_kwargs: dict[str, Any] = {}
            try:
                params = inspect.signature(self._send_dynamic_notification).parameters
                if "previous_pinned_id" in params:
                    extra_kwargs["previous_pinned_id"] = current_pinned_id
                if "pinned_verified_snapshot" in params:
                    extra_kwargs["pinned_verified_snapshot"] = pinned_verified_snapshot
            except TypeError, ValueError:
                pass
            should_update_pinned_id = await self._send_dynamic_notification(
                uid,
                pinned_dynamic,
                is_pinned=True,
                check_generation=check_generation,
                **extra_kwargs,
            )
            outcome = self._last_notify_outcomes.pop(
                outcome_key, "sent" if should_update_pinned_id else "retry"
            )
            if not should_update_pinned_id or outcome == "retry":
                logger.warning("UP主 {} 置顶动态通知投递失败，保留旧置顶游标", uid)
                return

            if outcome == "queued":
                # 游标已在原子入队事务中推进并持久化，确认入队后再推进核实时间。
                self._mark_pinned_verified(uid, verified_at or self._now())
                return

            if not self._check_still_valid(uid, check_generation):
                return
            self.pinned_dynamic_ids[uid] = new_pinned_id
            self._pending_targets.pop((uid, pinned_dynamic.id, True), None)
            self._pending_event_times.pop((uid, pinned_dynamic.id, True), None)
            self._pending_pin_observed_at.pop((uid, pinned_dynamic.id, True), None)
            self._pinned_enqueued_in_cycle.discard((uid, pinned_dynamic.id))
            self._pinned_partially_sent.discard((uid, pinned_dynamic.id))
            await self._persist_state(uid, check_generation=check_generation)
            self._mark_pinned_verified(uid, verified_at or self._now())
            if self._is_queue_active():
                try:
                    await self._get_queue_store().expire_by_source(
                        PLUGIN_DYNAMIC_MONITOR,
                        str(uid),
                        [EVENT_TYPE_PINNED],
                        reason=f"UP主置顶已更换为新动态 {new_pinned_id}，旧置顶提醒已失效",
                        exclude_event_id=str(new_pinned_id),
                    )
                except Exception:
                    logger.debug("清理 UP主 {} 旧置顶提醒失败（忽略）", uid)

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

    async def _enqueue_and_advance(
        self,
        *,
        uid: str,
        dynamic: Any,
        is_pinned: bool,
        request: PushEnqueueRequest,
        check_generation: Optional[int],
        advance_cursor: bool = True,
    ) -> bool:
        """Atomically enqueue a message into PushQueueStore and advance monitor cursor."""
        if not self._is_active_uid(uid):
            return False
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return False

        store = self._get_queue_store()
        pending_key = (uid, dynamic.id, is_pinned)
        old_last_id = self.last_dynamic_ids.get(uid, 0)
        old_pinned = self.pinned_dynamic_ids.get(uid)
        old_pending = self._pending_targets.get(pending_key)

        def check_fn() -> bool:
            return self._is_active_uid(uid) and (
                check_generation is None
                or self._check_still_valid(uid, check_generation)
            )

        class _StaleEnqueueError(Exception):
            pass

        try:
            async with get_session() as session:
                async with session.begin():
                    if not check_fn():
                        return False
                    if is_pinned:
                        await store.expire_by_source(
                            PLUGIN_DYNAMIC_MONITOR,
                            str(uid),
                            [EVENT_TYPE_PINNED],
                            reason=f"UP主置顶已更换为新动态 {dynamic.id}，旧置顶提醒已失效",
                            exclude_event_id=str(dynamic.id),
                            session=session,
                        )
                    reopen_for_pin = bool(
                        is_pinned
                        and (uid, dynamic.id) not in self._pinned_enqueued_in_cycle
                    )
                    await store.enqueue(
                        request, session=session, reopen_terminal=reopen_for_pin
                    )
                    if not check_fn():
                        raise _StaleEnqueueError()
                    if advance_cursor:
                        if is_pinned:
                            self.pinned_dynamic_ids[uid] = int(dynamic.id)
                        else:
                            self.last_dynamic_ids[uid] = max(
                                old_last_id, int(dynamic.id)
                            )
                        self._pending_targets.pop(pending_key, None)
                        await self._state_store.persist(
                            uid,
                            last_dynamic_ids=self.last_dynamic_ids,
                            initialized_uids=self.initialized_uids,
                            pinned_dynamic_ids=self.pinned_dynamic_ids,
                            pending_targets=self._pending_targets,
                            pinned_enqueued_in_cycle=self._pinned_enqueued_in_cycle,
                            check_still_valid=check_fn,
                            session=session,
                        )
                        if not check_fn():
                            raise _StaleEnqueueError()
            if advance_cursor:
                self._pending_event_times.pop(pending_key, None)
                self._pending_pin_observed_at.pop(pending_key, None)
                if is_pinned:
                    self._pinned_enqueued_in_cycle.discard((uid, dynamic.id))
                    self._pinned_partially_sent.discard((uid, dynamic.id))
            logger.info(
                "动态已转入统一待发送队列: uid={} dynamic_id={} type={} reason={} targets={}",
                uid,
                dynamic.id,
                request.event_type,
                request.enqueue_reason,
                len(request.targets),
            )
            return True
        except _StaleEnqueueError:
            return False
        except Exception:
            if check_fn():
                self.last_dynamic_ids[uid] = old_last_id
                self.pinned_dynamic_ids[uid] = old_pinned
                if old_pending is not None:
                    self._pending_targets[pending_key] = old_pending
            logger.opt(exception=True).error(
                "动态 {} 写入统一待发送队列失败，已回滚游标待下次重试", dynamic.id
            )
            return False

    async def _record_auto_delivery(
        self,
        *,
        uid: str,
        dynamic: Any,
        is_pinned: bool,
        event_time: Optional[datetime],
        targets: list[TargetRecordSnapshot],
        reason: Optional[str] = None,
    ) -> None:
        if not targets:
            return
        sent = sum(1 for t in targets if t.status == TARGET_STATUS_SENT)
        failed = sum(
            1
            for t in targets
            if t.status in (TARGET_STATUS_FAILED, TARGET_STATUS_REJECTED)
        )
        if sent > 0 and failed == 0:
            outcome = OUTCOME_SUCCESS
        elif sent > 0:
            outcome = OUTCOME_PARTIAL
        else:
            outcome = OUTCOME_FAILED
        try:
            await self._get_queue_store().record_delivery(
                DeliveryRecordInput(
                    trigger_mode=TRIGGER_MODE_AUTO,
                    action=ACTION_PUSH,
                    outcome=outcome,
                    platform=PLATFORM_BILIBILI,
                    source_plugin=PLUGIN_DYNAMIC_MONITOR,
                    event_type=dynamic_event_type(dynamic, is_pinned=is_pinned),
                    source_key=str(uid),
                    source_name=str(getattr(dynamic, "name", "") or f"UP主_{uid}"),
                    event_id=str(dynamic.id),
                    event_time=event_time,
                    summary=build_dynamic_summary(dynamic, is_pinned=is_pinned),
                    source_url=str(
                        getattr(dynamic, "url", "")
                        or f"https://t.bilibili.com/{dynamic.id}"
                    ),
                    actor="system",
                    targets=tuple(targets),
                    reason=reason,
                )
            )
        except Exception:
            logger.debug("记录动态 {} 自动推送审计记录失败（忽略）", dynamic.id)

    async def _call_sender_send_message(
        self,
        message: Message,
        group_ids: List[str],
        user_ids: List[str],
        *,
        at_all_enabled: bool,
        group_starts: dict[str, int],
        user_starts: dict[str, int],
        on_part_sent: Any,
        is_target_active: Any,
    ):
        assert self.sender is not None
        send_fn = self.sender.send_message
        kwargs: dict[str, Any] = {
            "at_all_enabled": at_all_enabled,
            "group_starts": group_starts,
            "user_starts": user_starts,
            "on_part_sent": on_part_sent,
            "is_target_active": is_target_active,
        }
        if self._is_queue_active():
            try:
                params = inspect.signature(send_fn).parameters
                if "rate_limiter" in params:
                    interval_seconds, auto_rate_limit_enabled = (
                        self._get_rate_limit_settings()
                    )
                    kwargs["rate_limiter"] = self._get_rate_limiter()
                    kwargs["interval_seconds"] = interval_seconds
                    kwargs["auto_rate_limit_enabled"] = auto_rate_limit_enabled
            except TypeError, ValueError:
                pass
        return await send_fn(message, group_ids, user_ids, **kwargs)

    async def _send_dynamic_notification(
        self,
        uid: str,
        dynamic,
        is_pinned: bool = False,
        *,
        check_generation: Optional[int] = None,
        previous_pinned_id: Optional[int] = None,
        pinned_verified_snapshot: Optional[dict[str, Optional[datetime]]] = None,
    ) -> bool:
        """发送或入队动态通知；返回 True 表示本条已解决（已送达或已原子入队）。"""
        outcome = await self._process_dynamic_notification(
            uid,
            dynamic,
            is_pinned=is_pinned,
            check_generation=check_generation,
            previous_pinned_id=previous_pinned_id,
            pinned_verified_snapshot=pinned_verified_snapshot,
        )
        outcomes = getattr(self, "_last_notify_outcomes", None)
        if isinstance(outcomes, dict):
            outcomes[(uid, dynamic.id, is_pinned)] = outcome
        return outcome != "retry"

    async def _process_dynamic_notification(
        self,
        uid: str,
        dynamic,
        is_pinned: bool = False,
        *,
        check_generation: Optional[int] = None,
        previous_pinned_id: Optional[int] = None,
        pinned_verified_snapshot: Optional[dict[str, Optional[datetime]]] = None,
    ) -> Literal["sent", "queued", "retry"]:
        """判定并执行动态自动推送或转入统一待发送队列。"""
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return "retry"

        queue_active = self._is_queue_active()
        pending_key = (uid, dynamic.id, is_pinned)
        pending_event_times = getattr(self, "_pending_event_times", None)
        raw_ts = getattr(dynamic, "timestamp", None)
        if raw_ts is not None:
            parsed_ts = from_unix_timestamp(raw_ts)
            event_time_reliable = bool(
                getattr(dynamic, "timestamp_reliable", True) and parsed_ts is not None
            )
            event_time = parsed_ts if event_time_reliable else None
            if isinstance(pending_event_times, dict):
                pending_event_times[pending_key] = (event_time, event_time_reliable)
        elif (
            isinstance(pending_event_times, dict) and pending_key in pending_event_times
        ):
            event_time, event_time_reliable = pending_event_times[pending_key]
        else:
            event_time = None
            event_time_reliable = False
        now = self._now()
        # 置顶变更的在线超时以首次观察到置顶操作的时间为准，跨重试保持同一锚点。
        pending_pin_times = getattr(self, "_pending_pin_observed_at", None)
        if is_pinned:
            if isinstance(pending_pin_times, dict):
                timeout_anchor = pending_pin_times.setdefault(pending_key, now)
            else:
                timeout_anchor = now
            timeout_anchor_reliable = True
        else:
            timeout_anchor = event_time
            timeout_anchor_reliable = event_time_reliable

        if not hasattr(self, "_pinned_enqueued_in_cycle"):
            self._pinned_enqueued_in_cycle = set()
        if not hasattr(self, "_pinned_partially_sent"):
            self._pinned_partially_sent = set()

        pending_targets = self._pending_targets
        pending = pending_targets.get(pending_key)
        queued_pairs: list[tuple[PlannedTarget, str]] = []

        if pending is not None:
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
            if not pending.groups and not pending.users:
                await self._persist_state(uid, check_generation=check_generation)
                return "sent"

            if not queue_active:
                if pending.expired():
                    logger.warning(
                        "动态通知重发超时，放弃未送达目标: uid={} dynamic_id={}",
                        uid,
                        dynamic.id,
                    )
                    pending.groups, pending.users = [], []
                    await self._persist_state(uid, check_generation=check_generation)
                    return "sent"
                auto_groups, auto_users = list(pending.groups), list(pending.users)
            else:
                auto_groups, auto_users, raw_queued = self._partition_targets_for_event(
                    uid,
                    pending.groups,
                    pending.users,
                    is_pinned=is_pinned,
                    event_time=event_time,
                    event_time_reliable=event_time_reliable,
                    pinned_verified_snapshot=pinned_verified_snapshot,
                )
                for pt, reason in raw_queued:
                    starts = (
                        pending.group_starts
                        if pt.target_type == "group"
                        else pending.user_starts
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
                                    and pending.at_all
                                    and pt.target_type == "group"
                                    and pt.channel == CHANNEL_OFFICIAL_QQ
                                ),
                            ),
                            reason,
                        )
                    )

                if (
                    self._is_online_timed_out(
                        timeout_anchor, timeout_anchor_reliable, now
                    )
                    or pending.expired()
                ):
                    for gid in auto_groups:
                        ch = channel_for_target_id(gid)
                        prog = pending.group_starts.get(gid, 0)
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="group",
                                    target_id=gid,
                                    channel=ch,
                                    status=TARGET_STATUS_PENDING,
                                    part_progress=prog,
                                    had_at_all_prefix=bool(
                                        prog > 0
                                        and pending.at_all
                                        and ch == CHANNEL_OFFICIAL_QQ
                                    ),
                                ),
                                REASON_ONLINE_TIMEOUT,
                            )
                        )
                    for user_id in auto_users:
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="user",
                                    target_id=user_id,
                                    channel=channel_for_target_id(user_id),
                                    status=TARGET_STATUS_PENDING,
                                    part_progress=pending.user_starts.get(user_id, 0),
                                    had_at_all_prefix=False,
                                ),
                                REASON_ONLINE_TIMEOUT,
                            )
                        )
                    auto_groups, auto_users = [], []

                if not auto_groups and not auto_users:
                    effective_prev_pin = (
                        None
                        if (
                            is_pinned
                            and (uid, dynamic.id) in self._pinned_partially_sent
                        )
                        else previous_pinned_id
                    )
                    req = build_dynamic_enqueue_request(
                        uid=uid,
                        dynamic=dynamic,
                        is_pinned=is_pinned,
                        enqueue_reason=_select_enqueue_reason(
                            [r for _, r in queued_pairs]
                        ),
                        targets=[t for t, _ in queued_pairs],
                        event_time=event_time,
                        event_time_reliable=event_time_reliable,
                        observed_at=now,
                        at_all_configured=pending.at_all,
                        rendered_message=pending.message,
                        screenshot_enabled=self.config.enable_screenshot,
                        previous_pinned_id=effective_prev_pin,
                    )
                    persisted = await self._enqueue_and_advance(
                        uid=uid,
                        dynamic=dynamic,
                        is_pinned=is_pinned,
                        request=req,
                        check_generation=check_generation,
                        advance_cursor=True,
                    )
                    if persisted:
                        pending.groups, pending.users = [], []
                        return "queued"
                    return "retry"
        else:
            planned_groups = list(self.config.dynamic_monitor_mapping.get(uid, []))
            planned_users = list(self.config.dynamic_monitor_user_mapping.get(uid, []))
            if not planned_groups and not planned_users:
                logger.warning("UP主 {} 没有配置推送目标", uid)
                return "retry"

            at_all_cfg = bool(self.config.dynamic_at_all.get(uid, False))

            if queue_active:
                # 截图前先做离线/恢复边界与在线推送时限判定，积压消息延迟到人工放行时再截图。
                auto_groups, auto_users, queued_pairs = (
                    self._partition_targets_for_event(
                        uid,
                        planned_groups,
                        planned_users,
                        is_pinned=is_pinned,
                        event_time=event_time,
                        event_time_reliable=event_time_reliable,
                        pinned_verified_snapshot=pinned_verified_snapshot,
                    )
                )
                if self._is_online_timed_out(
                    timeout_anchor, timeout_anchor_reliable, now
                ):
                    for gid in auto_groups:
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="group",
                                    target_id=gid,
                                    channel=channel_for_target_id(gid),
                                ),
                                REASON_ONLINE_TIMEOUT,
                            )
                        )
                    for user_id in auto_users:
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="user",
                                    target_id=user_id,
                                    channel=channel_for_target_id(user_id),
                                ),
                                REASON_ONLINE_TIMEOUT,
                            )
                        )
                    auto_groups, auto_users = [], []
            else:
                auto_groups, auto_users = planned_groups, planned_users

            dynamic.name = await self._resolve_author_name(dynamic)
            if check_generation is not None and not self._check_still_valid(
                uid, check_generation
            ):
                return "retry"

            if queue_active and not auto_groups and not auto_users:
                req = build_dynamic_enqueue_request(
                    uid=uid,
                    dynamic=dynamic,
                    is_pinned=is_pinned,
                    enqueue_reason=_select_enqueue_reason([r for _, r in queued_pairs]),
                    targets=[t for t, _ in queued_pairs],
                    event_time=event_time,
                    event_time_reliable=event_time_reliable,
                    observed_at=now,
                    at_all_configured=at_all_cfg,
                    rendered_message=None,
                    screenshot_enabled=self.config.enable_screenshot,
                    previous_pinned_id=previous_pinned_id,
                )
                persisted = await self._enqueue_and_advance(
                    uid=uid,
                    dynamic=dynamic,
                    is_pinned=is_pinned,
                    request=req,
                    check_generation=check_generation,
                    advance_cursor=True,
                )
                return "queued" if persisted else "retry"

            logger.info(
                "发现新动态: {} - {}", dynamic.name, dynamic.get_type_description()
            )
            screenshot_image = await self._fetch_dynamic_screenshot(
                dynamic, uid=uid, check_generation=check_generation
            )
            if check_generation is not None and not self._check_still_valid(
                uid, check_generation
            ):
                return "retry"

            message = self.sender.build_dynamic_message(
                dynamic,
                screenshot_image,
                is_pinned,
                include_dynamic_media=(
                    not self.config.enable_screenshot or screenshot_image is None
                ),
            )

            if queue_active:
                # 截图排队完成后在实际发送前再次复核通道可用性与在线推送时限。
                post_now = self._now()
                auto_groups, auto_users, post_queued = (
                    self._partition_targets_for_event(
                        uid,
                        auto_groups,
                        auto_users,
                        is_pinned=is_pinned,
                        event_time=event_time,
                        event_time_reliable=event_time_reliable,
                        pinned_verified_snapshot=pinned_verified_snapshot,
                    )
                )
                queued_pairs.extend(post_queued)
                if self._is_online_timed_out(
                    timeout_anchor, timeout_anchor_reliable, post_now
                ):
                    for gid in auto_groups:
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="group",
                                    target_id=gid,
                                    channel=channel_for_target_id(gid),
                                ),
                                REASON_ONLINE_TIMEOUT,
                            )
                        )
                    for user_id in auto_users:
                        queued_pairs.append(
                            (
                                PlannedTarget(
                                    target_type="user",
                                    target_id=user_id,
                                    channel=channel_for_target_id(user_id),
                                ),
                                REASON_ONLINE_TIMEOUT,
                            )
                        )
                    auto_groups, auto_users = [], []

                if not auto_groups and not auto_users:
                    req = build_dynamic_enqueue_request(
                        uid=uid,
                        dynamic=dynamic,
                        is_pinned=is_pinned,
                        enqueue_reason=_select_enqueue_reason(
                            [r for _, r in queued_pairs]
                        ),
                        targets=[t for t, _ in queued_pairs],
                        event_time=event_time,
                        event_time_reliable=event_time_reliable,
                        observed_at=post_now,
                        at_all_configured=at_all_cfg,
                        rendered_message=Message(message),
                        screenshot_enabled=self.config.enable_screenshot,
                        previous_pinned_id=previous_pinned_id,
                    )
                    persisted = await self._enqueue_and_advance(
                        uid=uid,
                        dynamic=dynamic,
                        is_pinned=is_pinned,
                        request=req,
                        check_generation=check_generation,
                        advance_cursor=True,
                    )
                    return "queued" if persisted else "retry"

            # 持久化 pending 时同时包含尚未入队的离线通道目标，防止在线投递中途崩溃导致重启后丢失离线目标。
            persisted_groups = list(
                dict.fromkeys(
                    [
                        *auto_groups,
                        *(
                            pt.target_id
                            for pt, _ in queued_pairs
                            if pt.target_type == "group"
                        ),
                    ]
                )
            )
            persisted_users = list(
                dict.fromkeys(
                    [
                        *auto_users,
                        *(
                            pt.target_id
                            for pt, _ in queued_pairs
                            if pt.target_type == "user"
                        ),
                    ]
                )
            )
            pending = PendingDelivery(
                Message(message),
                persisted_groups,
                persisted_users,
                at_all_cfg,
            )
            pending_targets[pending_key] = pending

        await self._persist_state(uid, check_generation=check_generation)

        checkpoint_lock = asyncio.Lock()

        async def checkpoint(target_type: str, target_id: str, next_part: int) -> None:
            async with checkpoint_lock:
                starts = (
                    pending.group_starts
                    if target_type == "group"
                    else pending.user_starts
                )
                starts[target_id] = next_part
                await self._persist_state(uid, check_generation=check_generation)

        # 发送器跳过被取消的目标，不会把它们列为失败。单独保留需要转入待发送的目标。
        deferred: dict[tuple[str, str], str] = {}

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
            if target_id not in mapping.get(uid, []):
                return False
            if queue_active:
                decision = self._decide_for_channel_event(
                    uid,
                    channel_for_target_id(target_id),
                    is_pinned=is_pinned,
                    event_time=event_time,
                    event_time_reliable=event_time_reliable,
                    pinned_verified_snapshot=pinned_verified_snapshot,
                )
                if decision.action == "queue":
                    deferred[target_type, target_id] = decision.reason
                    return False
                if (
                    self._is_online_timed_out(timeout_anchor, timeout_anchor_reliable)
                    or pending.expired()
                ):
                    deferred[target_type, target_id] = REASON_ONLINE_TIMEOUT
                    return False
            return True

        delivery = await self._call_sender_send_message(
            pending.message,
            list(auto_groups),
            list(auto_users),
            at_all_enabled=pending.at_all,
            group_starts=pending.group_starts,
            user_starts=pending.user_starts,
            on_part_sent=checkpoint,
            is_target_active=is_target_active,
        )
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return "retry"

        for (kind, target_id), reason in deferred.items():
            channel = channel_for_target_id(target_id)
            starts = pending.group_starts if kind == "group" else pending.user_starts
            offset = starts.get(target_id, 0)
            queued_pairs.append(
                (
                    PlannedTarget(
                        target_type=kind,
                        target_id=target_id,
                        channel=channel,
                        part_progress=offset,
                        had_at_all_prefix=bool(
                            offset
                            and kind == "group"
                            and pending.at_all
                            and channel == CHANNEL_OFFICIAL_QQ
                        ),
                    ),
                    reason,
                )
            )

        succeeded_groups: List[str] = []
        succeeded_users: List[str] = []
        failed_groups: List[str] = []
        failed_users: List[str] = []
        rejected: List[str] = []
        rejected_targets: list[tuple[str, str, Optional[str]]] = []
        target_errors: dict[tuple[str, str], Optional[str]] = {}
        audit_snapshots: list[TargetRecordSnapshot] = []

        for target in delivery.targets:
            ch = channel_for_target_id(target.target_id)
            starts = (
                pending.group_starts
                if target.target_type == "group"
                else pending.user_starts
            )
            part_prog = starts.get(target.target_id, 1 if target.success else 0)
            if target.success:
                if target.target_type == "group":
                    succeeded_groups.append(target.target_id)
                elif target.target_type == "user":
                    succeeded_users.append(target.target_id)
                audit_snapshots.append(
                    TargetRecordSnapshot(
                        channel=ch,
                        target_type=target.target_type,
                        target_id=target.target_id,
                        status=TARGET_STATUS_SENT,
                        part_progress=part_prog,
                    )
                )
                continue
            label = f"{target.target_type}:{target.target_id}"
            target_errors[(target.target_type, target.target_id)] = target.error
            if is_terminal_qq_error_text(target.error):
                rejected.append(label)
                rejected_targets.append(
                    (target.target_type, target.target_id, target.error)
                )
                audit_snapshots.append(
                    TargetRecordSnapshot(
                        channel=ch,
                        target_type=target.target_type,
                        target_id=target.target_id,
                        status=TARGET_STATUS_REJECTED,
                        part_progress=part_prog,
                        error=target.error,
                    )
                )
                continue
            if target.target_type == "group":
                failed_groups.append(target.target_id)
            elif target.target_type == "user":
                failed_users.append(target.target_id)
            audit_snapshots.append(
                TargetRecordSnapshot(
                    channel=ch,
                    target_type=target.target_type,
                    target_id=target.target_id,
                    status=TARGET_STATUS_FAILED,
                    part_progress=part_prog,
                    error=target.error,
                )
            )

        if queue_active and audit_snapshots:
            await self._record_auto_delivery(
                uid=uid,
                dynamic=dynamic,
                is_pinned=is_pinned,
                event_time=event_time,
                targets=audit_snapshots,
            )

        if rejected:
            logger.info(
                "动态通知不再重试被平台拒绝的目标: uid={} dynamic_id={} targets={}",
                uid,
                dynamic.id,
                rejected,
            )

        # 检查瞬时失败的目标：若对应通道已离线或超过在线推送时限，转入统一待发送队列。
        after_now = self._now()
        online_retry_groups: List[str] = []
        online_retry_users: List[str] = []

        if not queue_active:
            online_retry_groups = list(failed_groups)
            online_retry_users = list(failed_users)
        else:
            timed_out_after = (
                self._is_online_timed_out(
                    timeout_anchor, timeout_anchor_reliable, after_now
                )
                or pending.expired()
            )
            for gid in failed_groups:
                ch = channel_for_target_id(gid)
                decision = self._decide_for_channel_event(
                    uid,
                    ch,
                    is_pinned=is_pinned,
                    event_time=event_time,
                    event_time_reliable=event_time_reliable,
                    pinned_verified_snapshot=pinned_verified_snapshot,
                )
                if decision.action == "queue" or timed_out_after:
                    reason = (
                        decision.reason
                        if decision.action == "queue"
                        else REASON_ONLINE_TIMEOUT
                    )
                    prog = pending.group_starts.get(gid, 0)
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
                                    and pending.at_all
                                    and ch == CHANNEL_OFFICIAL_QQ
                                ),
                                last_error=target_errors.get(("group", gid)),
                            ),
                            reason,
                        )
                    )
                else:
                    online_retry_groups.append(gid)

            for user_id in failed_users:
                ch = channel_for_target_id(user_id)
                decision = self._decide_for_channel_event(
                    uid,
                    ch,
                    is_pinned=is_pinned,
                    event_time=event_time,
                    event_time_reliable=event_time_reliable,
                    pinned_verified_snapshot=pinned_verified_snapshot,
                )
                if decision.action == "queue" or timed_out_after:
                    reason = (
                        decision.reason
                        if decision.action == "queue"
                        else REASON_ONLINE_TIMEOUT
                    )
                    queued_pairs.append(
                        (
                            PlannedTarget(
                                target_type="user",
                                target_id=user_id,
                                channel=ch,
                                status=TARGET_STATUS_FAILED,
                                part_progress=pending.user_starts.get(user_id, 0),
                                had_at_all_prefix=False,
                                last_error=target_errors.get(("user", user_id)),
                            ),
                            reason,
                        )
                    )
                else:
                    online_retry_users.append(user_id)

        any_delivered = bool(
            succeeded_groups
            or succeeded_users
            or any(v > 0 for v in pending.group_starts.values())
            or any(v > 0 for v in pending.user_starts.values())
        )

        if queued_pairs:
            combined_targets: list[PlannedTarget] = []
            seen_targets: set[tuple[str, str]] = set()
            for gid in succeeded_groups:
                seen_targets.add(("group", gid))
                ch = channel_for_target_id(gid)
                combined_targets.append(
                    PlannedTarget(
                        target_type="group",
                        target_id=gid,
                        channel=ch,
                        status=TARGET_STATUS_SENT,
                        part_progress=pending.group_starts.get(gid, 1),
                        had_at_all_prefix=bool(
                            pending.at_all and ch == CHANNEL_OFFICIAL_QQ
                        ),
                    )
                )
            for user_id in succeeded_users:
                seen_targets.add(("user", user_id))
                combined_targets.append(
                    PlannedTarget(
                        target_type="user",
                        target_id=user_id,
                        channel=channel_for_target_id(user_id),
                        status=TARGET_STATUS_SENT,
                        part_progress=pending.user_starts.get(user_id, 1),
                        had_at_all_prefix=False,
                    )
                )
            for ttype, tid, err in rejected_targets:
                if (ttype, tid) in seen_targets:
                    continue
                seen_targets.add((ttype, tid))
                combined_targets.append(
                    PlannedTarget(
                        target_type="group" if ttype == "group" else "user",
                        target_id=tid,
                        channel=channel_for_target_id(tid),
                        status=TARGET_STATUS_REJECTED,
                        last_error=err,
                    )
                )
            for pt, _ in queued_pairs:
                if (pt.target_type, pt.target_id) in seen_targets:
                    continue
                seen_targets.add((pt.target_type, pt.target_id))
                combined_targets.append(pt)

            effective_prev_pin = (
                None
                if (
                    is_pinned
                    and (
                        any_delivered
                        or (uid, dynamic.id) in self._pinned_partially_sent
                    )
                )
                else previous_pinned_id
            )
            req = build_dynamic_enqueue_request(
                uid=uid,
                dynamic=dynamic,
                is_pinned=is_pinned,
                enqueue_reason=_select_enqueue_reason([r for _, r in queued_pairs]),
                targets=combined_targets,
                event_time=event_time,
                event_time_reliable=event_time_reliable,
                observed_at=after_now,
                at_all_configured=pending.at_all,
                rendered_message=pending.message,
                screenshot_enabled=self.config.enable_screenshot,
                previous_pinned_id=effective_prev_pin,
            )
            if not online_retry_groups and not online_retry_users:
                persisted = await self._enqueue_and_advance(
                    uid=uid,
                    dynamic=dynamic,
                    is_pinned=is_pinned,
                    request=req,
                    check_generation=check_generation,
                    advance_cursor=True,
                )
                if not persisted:
                    if check_generation is not None and not self._check_still_valid(
                        uid, check_generation
                    ):
                        return "retry"
                    if is_pinned and any_delivered:
                        self._pinned_partially_sent.add((uid, dynamic.id))
                    # 保留未入队成功的离线/待续目标，剔除已送达目标避免下次重试漏发或重发。
                    pending.groups = list(
                        dict.fromkeys(
                            pt.target_id
                            for pt, _ in queued_pairs
                            if pt.target_type == "group"
                        )
                    )
                    pending.users = list(
                        dict.fromkeys(
                            pt.target_id
                            for pt, _ in queued_pairs
                            if pt.target_type == "user"
                        )
                    )
                    self._pending_targets[pending_key] = pending
                    await self._persist_state(uid, check_generation=check_generation)
                    return "retry"
                pending.groups, pending.users = [], []
                return "sent" if (succeeded_groups or succeeded_users) else "queued"

            # 置顶变更若尚未对任何在线目标送达成功（含官方多段进度），则不提前失效旧置顶或写入全未送达新项，
            # 保留旧置顶与游标一致，待下轮重试统一原子处理。
            if is_pinned and not any_delivered:
                for pt, _ in queued_pairs:
                    if (
                        pt.target_type == "group"
                        and pt.target_id not in online_retry_groups
                    ):
                        online_retry_groups.append(pt.target_id)
                    elif (
                        pt.target_type == "user"
                        and pt.target_id not in online_retry_users
                    ):
                        online_retry_users.append(pt.target_id)
            else:
                # 既有需要待发送队列接管的离线通道目标，又有仍在线待重试的目标：
                # 先入队离线部分；若本次入队失败，把离线目标一并留在 pending 中等待下次重试。
                class _MixedStaleError(Exception):
                    pass

                try:
                    async with get_session() as session:
                        async with session.begin():
                            if (
                                check_generation is not None
                                and not self._check_still_valid(uid, check_generation)
                            ):
                                raise _MixedStaleError()
                            if is_pinned:
                                await self._get_queue_store().expire_by_source(
                                    PLUGIN_DYNAMIC_MONITOR,
                                    str(uid),
                                    [EVENT_TYPE_PINNED],
                                    reason=f"UP主置顶已更换为新动态 {dynamic.id}，旧置顶提醒已失效",
                                    exclude_event_id=str(dynamic.id),
                                    session=session,
                                )
                            reopen_for_pin = bool(
                                is_pinned
                                and (uid, dynamic.id)
                                not in self._pinned_enqueued_in_cycle
                            )
                            await self._get_queue_store().enqueue(
                                req, session=session, reopen_terminal=reopen_for_pin
                            )
                            if (
                                check_generation is not None
                                and not self._check_still_valid(uid, check_generation)
                            ):
                                raise _MixedStaleError()
                    if is_pinned:
                        if check_generation is not None and not self._check_still_valid(
                            uid, check_generation
                        ):
                            return "retry"
                        self._pinned_enqueued_in_cycle.add((uid, dynamic.id))
                except _MixedStaleError:
                    return "retry"
                except Exception:
                    logger.opt(exception=True).warning(
                        "写入动态 {} 部分离线待发送目标失败，将随 pending 一并重试",
                        dynamic.id,
                    )
                    for pt, _ in queued_pairs:
                        if (
                            pt.target_type == "group"
                            and pt.target_id not in online_retry_groups
                        ):
                            online_retry_groups.append(pt.target_id)
                        elif (
                            pt.target_type == "user"
                            and pt.target_id not in online_retry_users
                        ):
                            online_retry_users.append(pt.target_id)

        if not online_retry_groups and not online_retry_users:
            group_count, user_count = len(auto_groups), len(auto_users)
            # 先留下完成标记，调用方推进游标时再原子清理。
            pending.groups, pending.users = [], []
            await self._persist_state(uid, check_generation=check_generation)
            if delivery.all_succeeded:
                logger.info(
                    "动态通知已推送: uid={} dynamic_id={} groups={} users={} pinned={}",
                    uid,
                    dynamic.id,
                    group_count,
                    user_count,
                    is_pinned,
                )
            return "sent"

        if is_pinned and any_delivered:
            if check_generation is not None and not self._check_still_valid(
                uid, check_generation
            ):
                return "retry"
            self._pinned_partially_sent.add((uid, dynamic.id))
        pending.groups = online_retry_groups
        pending.users = online_retry_users
        await self._persist_state(uid, check_generation=check_generation)
        logger.warning(
            "动态通知投递未全部成功: uid={} dynamic_id={} failed={}",
            uid,
            dynamic.id,
            [f"group:{gid}" for gid in online_retry_groups]
            + [f"user:{user_id}" for user_id in online_retry_users],
        )
        return "retry"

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
