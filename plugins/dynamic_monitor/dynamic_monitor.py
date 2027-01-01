"""
UP主动态监控核心模块
负责协调各个组件进行动态监控
"""

import asyncio
from collections import defaultdict
from functools import cached_property
from types import SimpleNamespace
from typing import Dict, List, Optional, Set
from weakref import WeakSet

import aiohttp
from nonebot.adapters.onebot.v11.message import Message
from nonebot.log import logger

from shared.config.service import get_config_service
from shared.monitor.background_task import spawn_background_task
from shared.monitor.base import DeliveryGuardMixin, StaggeredPollingMixin
from shared.monitor.check_cycle import CheckCycleLogger, CheckFailure, StaleCheck
from shared.monitor.concurrency import run_with_concurrency
from shared.monitor.poll_schedule import compute_dynamic_poll_schedule
from shared.monitor.startup import cleanup_monitor, log_monitor_failure
from shared.notify.delivery import (
    DeliveryCapture,
    DeliveryJournal,
    PendingDelivery,
    retain_recipients,
    valid_snapshot_time,
)
from shared.push.dispatcher import PushDispatcher, get_push_dispatcher
from shared.push.execution import can_prepare_push
from shared.push.types import PLUGIN_DYNAMIC_MONITOR
from utils.bilibili_api import DynamicFetcher
from utils.bilibili_api.dynamic_api import dynamic_poll_failures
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
from .push_handler import DynamicPushHandler
from .sender import DynamicSender
from .state_store import DynamicMonitorStateStore
from .timeline import DynamicTimeline, StalePoll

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


async def _on_config_reload(snapshot) -> bool:
    await sync_from_config_reload(snapshot)
    return not snapshot.dynamic_monitor_mapping or dynamic_monitor_instance is not None


def _ensure_config_reload_registered() -> None:
    global _config_reload_registered
    if not _config_reload_registered:
        get_config_service().register_reload_callback(_on_config_reload)
        _config_reload_registered = True


class DynamicMonitor(StaggeredPollingMixin, DeliveryGuardMixin):
    """UP主动态监控核心类"""

    _monitor_label = "动态监控"
    _delivery_task_name = "动态投递"
    _recheck_failures = dynamic_poll_failures

    def __init__(self, config: Config, *, dispatcher: PushDispatcher | None = None):
        super().__init__()
        self.config = config
        self.dispatcher = dispatcher
        self._timeline: DynamicTimeline | None = None
        self._handler: DynamicPushHandler | None = None
        self._stopped = False
        self._poll_tasks: set[asyncio.Task] = set()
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

    def _uid_list(self) -> List[str]:
        return list(self.config.dynamic_monitor_mapping.keys())

    @cached_property
    def _captures(self) -> WeakSet[DeliveryCapture]:
        return WeakSet()

    def _capture(self, uid: str) -> DeliveryCapture:
        capture = DeliveryCapture(
            uid,
            list(self.config.dynamic_monitor_mapping.get(uid, [])),
            list(self.config.dynamic_monitor_user_mapping.get(uid, [])),
        )
        self._captures.add(capture)
        return capture

    def _is_active_uid(self, uid: str) -> bool:
        return uid in self.config.dynamic_monitor_mapping

    def _is_active_target(self, target_id: str) -> bool:
        return self._is_active_uid(target_id)

    def _target_ids(self) -> List[str]:
        return self._uid_list()

    def _poll_guard(self, target_id: str):
        active = self._recheck_guard(
            (target_id, self._check_generation.get(target_id, 0))
        )
        stagger = self.config.use_stagger_poll
        return lambda: active() and self.config.use_stagger_poll == stagger

    async def _check_target(self, target_id: str) -> bool | None:
        if self._timeline is None or self._stopped:
            return False
        return await self._poll_for_summary(target_id)

    async def _poll_for_summary(self, uid: str) -> bool | None:
        with dynamic_poll_failures.collect() as poll:
            result = await self._check_user_dynamic(uid)
        if poll.stale:
            raise StaleCheck
        if result is False and poll.reason:
            raise CheckFailure(poll.reason, poll.traceback)
        return result

    def _remove_uid(self, uid: str) -> None:
        """从运行时状态中移除不再配置的 UP 主。"""
        self._bump_check_generation(uid)
        if self._timeline:
            self._timeline.pins.forget(uid)
            self._timeline.dispatcher.publications.uncommitted_pages.pop(uid, None)
        self.last_dynamic_ids.pop(uid, None)
        self.initialized_uids.pop(uid, None)
        self.pinned_dynamic_ids.pop(uid, None)
        self._delivery_locks.pop(uid, None)
        for key in [key for key in self._pending_targets if key[0] == uid]:
            self._pending_targets.pop(key, None)

    async def _init_new_uids(self, uids: List[str]) -> None:
        generation = {uid: self._check_generation.get(uid, 0) for uid in uids}
        cycle = CheckCycleLogger("动态监控初始化")

        async def initialize(uid: str):
            if self._stopped or not self._check_still_valid(uid, generation[uid]):
                return False
            return await self._poll_for_summary(uid)

        results = await run_with_concurrency(uids, initialize)
        for uid, result in zip(uids, results):
            if self._stopped or not self._check_still_valid(uid, generation[uid]):
                logger.debug("动态监控初始化已失效，忽略 UP 主 {} 的结果", uid)
            elif isinstance(result, StaleCheck):
                continue
            elif isinstance(result, CheckFailure):
                cycle.record_error(uid, result)
            elif isinstance(result, BaseException):
                cycle.record_error(
                    uid, CheckFailure(type(result).__name__, result.__traceback__)
                )
            elif result is None:
                cycle.record_deferred()
            elif result is False:
                cycle.record_error(uid, CheckFailure("采集未完成"))
            else:
                cycle.record_success()
        cycle.emit_summary()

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
            if not await init_screenshot_service():
                logger.info("动态网页截图暂不可用，生成图片时将重试")
        else:
            logger.info("动态网页截图未启用，图片模式={}", self.config.image_mode)

        if not self.config.bilibili_cookie:
            logger.warning("动态监控: 未登录 B 站，动态可能无法获取")

        await self._load_persisted_states()
        await self._connect_queue()

    async def _connect_queue(self):
        self.dispatcher = self.dispatcher or get_push_dispatcher()
        self._timeline = DynamicTimeline(self)
        for uid in self._uid_list():
            try:
                await self._timeline.migrate(uid, self._check_generation.get(uid, 0))
            except Exception:
                logger.opt(exception=True).warning(
                    "UP 主 {} 快照迁移未完成，保留原记录等待重试", uid
                )
        self._handler = DynamicPushHandler(self)
        self.dispatcher.register_handler(PLUGIN_DYNAMIC_MONITOR, self._handler)

    async def _load_persisted_states(self):
        """从 DB 恢复监控状态"""
        uids = list(self.config.dynamic_monitor_mapping.keys())
        await self._state_store.load(
            uids=uids,
            last_dynamic_ids=self.last_dynamic_ids,
            initialized_uids=self.initialized_uids,
            pinned_dynamic_ids=self.pinned_dynamic_ids,
            pending_targets=self._pending_targets,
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

        # UID 仍启用时，单个目标的退订不会改变 UID 代次。同步剔除退订者，
        # 避免同一地址在拉取、截图或发包等待期间重新加入后继承本次投递。
        for capture in self._captures:
            retain_recipients(
                capture,
                self.config.dynamic_monitor_mapping.get(capture.source, []),
                self.config.dynamic_monitor_user_mapping.get(capture.source, []),
            )
        for (uid, _, _), pending in self._pending_targets.items():
            retain_recipients(
                pending,
                self.config.dynamic_monitor_mapping.get(uid, []),
                self.config.dynamic_monitor_user_mapping.get(uid, []),
            )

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
            "动态监控配置已热重载: {} 个UP主, 间隔 {}秒, 模式={}, 动态图片配置={}",
            len(self.config.dynamic_monitor_mapping),
            self.config.monitor_interval,
            "分散检查" if self.config.use_stagger_poll else "批量检查",
            "开启" if self.config.enable_screenshot else "关闭",
        )

    async def start_monitoring(self):
        """启动监控 - 使用APScheduler定时任务"""
        self._stopped = False
        await self.init_resources()
        self._schedule_poll_job()
        self.is_running = True
        logger.info(
            "UP主动态监控已启动，{}模式，目标周期: {}秒",
            "分散检查" if self.config.use_stagger_poll else "批量检查",
            self.config.monitor_interval,
        )

    async def _cleanup_resources(self) -> bool:
        steps = []
        if self.session and not self.session.closed:
            steps.append(("关闭动态监控会话失败", self.session.close))
        if (
            self.config.enable_screenshot
            and getattr(self.config, "image_mode", "screenshot") == "screenshot"
        ):
            steps.append(("关闭动态截图服务失败", close_screenshot_service))
        return await cleanup_monitor(*steps)

    async def stop_monitoring(self) -> bool:
        """停止监控"""
        self.is_running = False
        self._stopped = True

        def unregister():
            if (
                self._handler is not None
                and self.dispatcher.get_handler(PLUGIN_DYNAMIC_MONITOR) is self._handler
            ):
                self.dispatcher.unregister_handler(PLUGIN_DYNAMIC_MONITOR)

        async def cancel_polls():
            for task in list(self._poll_tasks):
                task.cancel()
            await asyncio.gather(*list(self._poll_tasks), return_exceptions=True)

        # 后台投递须在关闭会话和截图服务前排空，避免慢投递被中断。
        return await cleanup_monitor(
            ("注销动态推送处理器失败", unregister),
            ("取消动态轮询失败", cancel_polls),
            ("移除动态监控定时任务失败", remove_poll_job),
            ("取消动态热重载任务失败", self._cancel_reload_tasks),
            ("等待动态投递完成时出错", self._drain_pending_deliveries),
            ("清理动态监控资源失败", self._cleanup_resources),
        )

    async def _check_user_dynamic(self, uid: str) -> bool | None:
        if self._stopped:
            return False
        # The plugin binds its dispatcher before initialization. Only standalone
        # legacy callers without a dispatcher can use the original snapshot API.
        if self.dispatcher is not None and self._timeline is None:
            return False
        check = self._collect if self._timeline else self._check_user_dynamic_once
        return await self._coalesce_delivery_check(uid, check)

    async def _collect(self, uid):
        if not self._is_active_uid(uid):
            return False
        self.checks_total += 1
        generation = self._check_generation.get(uid, 0)
        task = asyncio.create_task(self._timeline.collect(uid, generation))
        self._poll_tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self._stopped:
                return False
            raise
        except StalePoll:
            dynamic_poll_failures.mark_stale()
            return False
        except Exception as exc:
            if not dynamic_poll_failures.record(type(exc).__name__, exc.__traceback__):
                logger.warning(
                    "UP 主 {} 采集未完成，保留未提交的进度: {}", uid, type(exc).__name__
                )
            return False
        finally:
            self._poll_tasks.discard(task)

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
        capture = self._capture(uid)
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
            self._pending_targets.pop(key)

        # 检查是否有新动态
        last_dynamic_id = self.last_dynamic_ids.get(uid, 0)
        new_dynamics = collect_new_dynamics(dynamics, last_dynamic_id)
        # feed 可能已翻页或删除动态；已有快照仍应先完成投递。
        pending_ids = sorted(
            {key[1] for key in self._pending_targets if key[0] == uid and not key[2]}
        )
        if pending_ids:
            new_dynamics = [
                SimpleNamespace(id=dynamic_id) for dynamic_id in pending_ids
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
            return True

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
                            capture=capture,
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
                    uid,
                    to_deliver,
                    check_generation,
                    persist_pinned=pinned_updated,
                    capture=capture,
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
        capture: DeliveryCapture | None = None,
    ) -> None:
        """后台按 ID 顺序投递动态，失败时保留游标待下次重试。"""
        capture = capture or self._capture(uid)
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
                    uid, dynamic, check_generation=check_generation, capture=capture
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
        *,
        capture: DeliveryCapture | None = None,
    ) -> None:
        """后台投递置顶动态变更通知。"""
        capture = capture or self._capture(uid)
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
                capture=capture,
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
                if not can_prepare_push():
                    return None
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
                    if (
                        not screenshot_error
                        and page_url
                        and dynamic.url.startswith("https://t.bilibili.com/")
                    ):
                        dynamic.url = page_url
                    return screenshot_image
                except Exception as exc:
                    logger.warning(
                        "动态 {} 图片生成异常: {}", dynamic.id, type(exc).__name__
                    )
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
        capture: DeliveryCapture | None = None,
    ) -> bool:
        """发送动态通知；重试复用消息快照，并跳过已确认发送的分段。"""
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return False

        pending_key = (uid, dynamic.id, is_pinned)
        pending_targets = self._pending_targets
        pending = pending_targets.get(pending_key)
        if pending is None:
            capture = capture or self._capture(uid)
            if not capture.groups and not capture.users:
                logger.debug("UP主 {} 本次采集已无推送目标", uid)
                return True

            published_at = None
            if not is_pinned and getattr(dynamic, "timestamp_from_api", False) is True:
                published_at = valid_snapshot_time(dynamic.timestamp)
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
                list(capture.groups),
                list(capture.users),
                self.config.dynamic_at_all.get(uid, False),
                observed_at=capture.observed_at,
                verified_event_time=published_at,
            )
            pending_targets[pending_key] = pending

        # 已移除的目标不再投递；新增目标从下一条动态开始。
        retain_recipients(
            pending,
            self.config.dynamic_monitor_mapping.get(uid, []),
            self.config.dynamic_monitor_user_mapping.get(uid, []),
        )
        await self._persist_state(uid, check_generation=check_generation)
        if not pending.groups and not pending.users:
            return True

        async def persist() -> None:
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
            original = pending.groups if target_type == "group" else pending.users
            return target_id in original and target_id in mapping.get(uid, [])

        delivery = await self.sender.send_message(
            pending.message,
            pending.groups,
            pending.users,
            at_all_enabled=pending.at_all,
            group_starts=pending.group_starts,
            user_starts=pending.user_starts,
            journal=DeliveryJournal(pending, persist),
            is_target_active=is_target_active,
        )
        if check_generation is not None and not self._check_still_valid(
            uid, check_generation
        ):
            return False
        if delivery.all_succeeded:
            group_count = sum(
                target.target_type == "group" for target in delivery.targets
            )
            user_count = len(delivery.targets) - group_count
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
            if target.success or not is_target_active(
                target.target_type, target.target_id
            ):
                continue
            label = f"{target.target_type}:{target.target_id}"
            if target.outcome is not None:
                rejected.append(label)
                continue
            if target.target_type == "group":
                failed_groups.append(target.target_id)
            elif target.target_type == "user":
                failed_users.append(target.target_id)
        if rejected:
            logger.info(
                "动态通知不再自动重试被拒绝或待核实的目标: uid={} dynamic_id={} targets={}",
                uid,
                dynamic.id,
                rejected,
            )
        if not failed_groups and not failed_users:
            pending.groups, pending.users = [], []
            await self._persist_state(uid, check_generation=check_generation)
            return True
        if pending.expired():
            logger.warning(
                "动态通知持续投递失败，放弃重试以推进游标: uid={} dynamic_id={} "
                "failed={}",
                uid,
                dynamic.id,
                [f"group:{gid}" for gid in failed_groups]
                + [f"user:{user_id}" for user_id in failed_users],
            )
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
                logger.debug("动态监控已在运行中")
                return
            dynamic_monitor_instance = None

        config = Config.from_service()

        # 检查是否有配置的用户
        if not config.dynamic_monitor_mapping:
            logger.debug("未配置任何UP主动态监控，跳过启动")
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

        cancelled = None
        try:
            # 创建监控实例
            dynamic_monitor_instance = DynamicMonitor(
                config, dispatcher=get_push_dispatcher()
            )

            # 启动监控（会添加APScheduler定时任务）
            await dynamic_monitor_instance.start_monitoring()
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception as exc:
            log_monitor_failure("启动动态监控失败", exc)
        else:
            return

        # 退出异常处理块后再清理，防止次生异常携带原始启动错误。
        failed, dynamic_monitor_instance = dynamic_monitor_instance, None
        if failed is not None:
            try:
                await failed.stop_monitoring()
            except Exception as exc:
                log_monitor_failure(
                    "动态监控启动失败后清理资源出错", exc, level="WARNING"
                )
        if cancelled is not None:
            raise cancelled


async def stop_dynamic_monitor():
    """停止动态监控"""
    global dynamic_monitor_instance

    async with _lifecycle_lock:
        if not dynamic_monitor_instance:
            return

        try:
            complete = await dynamic_monitor_instance.stop_monitoring()
        except Exception as exc:
            log_monitor_failure("停止动态监控时出错", exc)
        else:
            if complete is not False:
                logger.info("动态监控已停止")
        dynamic_monitor_instance = None
