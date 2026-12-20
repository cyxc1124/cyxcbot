"""
X (Twitter) 监控核心模块
负责轮询博主新推文并推送到 QQ 群/好友
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set

import aiohttp
from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import select, update

from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.config.service import get_config_service
from shared.config.shared_media import chmod_shared_media_file, ensure_shared_media_dir
from shared.db.defaults import utcnow
from shared.db.models import PushQueueItem, XTarget
from shared.monitor.background_task import spawn_background_task
from shared.monitor.base import DeliveryGuardMixin, StaggeredPollingMixin
from shared.monitor.check_cycle import CheckCycleLogger
from shared.monitor.concurrency import run_with_concurrency
from shared.monitor.poll_schedule import compute_dynamic_poll_schedule
from shared.notify.delivery import (
    PENDING_DELIVERY_MAX_AGE_SECONDS,
    empty_delivery_result,
)
from shared.push import (
    ACTIVE_QUEUE_STATUSES,
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_NONE,
    PLUGIN_X_MONITOR,
    REASON_CHANNEL_OFFLINE,
    REASON_LEGACY_PENDING,
    REASON_OFFLINE_BACKLOG,
    REASON_ONLINE_TIMEOUT,
    REASON_UNRELIABLE_EVENT_TIME,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_FAILED,
    TARGET_STATUS_SENT,
    PlannedTarget,
    PushDispatcher,
    StagedEvent,
    build_request_from_legacy_x_pending,
    ensure_utc,
    get_push_dispatcher,
)
from utils.x_api import TweetItem, XApiClient, XUser, create_session
from utils.x_api.client import TimelineCatchup
from utils.x_api.download import cleanup_media_files, materialize_tweet_media
from utils.x_api.models import TweetMediaItem, tweet_id_as_int

from .check_logic import (
    collect_new_tweets,
    compute_first_baseline_last_id,
    should_fill_display_name,
    should_initialize_after_first_poll,
)
from .config import Config
from .delivery_retry import (
    COMPLETED_TARGET,
    QUEUED_TARGET,
    ROSTER_PREFIX,
    failed_targets_with_resume,
)
from .poll_scheduler import register_poll_job, remove_poll_job
from .push_handler import (
    XPushHandler,
    build_x_enqueue_request,
    persist_tweet_media_to_push_store,
)
from .sender import XSender
from .state_store import XMonitorStateStore

_REASON_PRIORITY = (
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
    return reasons[0] if reasons else "auto"


x_monitor_instance: Optional["XMonitor"] = None
_config_reload_registered = False
_lifecycle_lock = asyncio.Lock()


async def sync_from_config_reload(snapshot) -> None:
    """Start, stop, or hot-reload X monitor to match config snapshot."""
    has_targets = bool(snapshot.x_monitor_mapping)

    if x_monitor_instance is None:
        if has_targets:
            await start_x_monitor()
        return

    if not has_targets:
        await x_monitor_instance.reload_config()
        await stop_x_monitor()
        return

    await x_monitor_instance.reload_config()


async def _on_config_reload(snapshot):
    await sync_from_config_reload(snapshot)


def _ensure_config_reload_registered() -> None:
    global _config_reload_registered
    if not _config_reload_registered:
        get_config_service().register_reload_callback(_on_config_reload)
        _config_reload_registered = True


class XMonitor(StaggeredPollingMixin, DeliveryGuardMixin):
    """X 博主推文监控核心类。"""

    _monitor_label = "X 监控"
    _delivery_task_name = "X 投递"

    def __init__(
        self,
        config: Config,
        *,
        dispatcher: Optional[PushDispatcher] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        super().__init__()
        self.config = config
        self.last_tweet_ids: Dict[str, str] = {}
        self.initialized_usernames: Dict[str, bool] = {}
        self._user_ids: Dict[str, str] = {}
        self._check_generation: Dict[str, int] = {}
        self.is_running = False
        self.session: Optional[aiohttp.ClientSession] = None
        self.client: Optional[XApiClient] = None
        self.sender: Optional[XSender] = None
        self._stagger_index = 0
        self._cycle_logger = CheckCycleLogger("X 监控")
        self.last_check_at: Optional[str] = None
        self.checks_total = 0
        self.new_tweets_total = 0
        self._delivery_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._delivery_tasks: Set[asyncio.Task] = set()
        # 热重载新增目标的首次基准检查：放后台，避免拖住保存配置的请求
        self._reload_tasks: Set[asyncio.Task] = set()
        # username -> (tweet_id, failed_groups, failed_users)；部分失败时只重试失败目标
        self._pending_tweet_delivery: Dict[
            str, tuple[str, str, List[tuple[str, int]], List[tuple[str, int]]]
        ] = {}
        # username -> (tweet_id, 首次投递失败时间)。仅内存：重启会重新计时。
        self._failing_since: Dict[str, tuple[str, float]] = {}
        self._timeline_catchup: dict[str, TimelineCatchup] = {}
        self._state_store = XMonitorStateStore()
        self._dispatcher = dispatcher
        self._clock: Callable[[], datetime] = clock or utcnow
        self._push_handler: Optional[XPushHandler] = None
        self._auto_tasks: set[asyncio.Task] = set()
        self._media_tasks: dict[int, asyncio.Task] = {}
        self._media_slots = asyncio.Semaphore(4)

    def _get_dispatcher(self) -> PushDispatcher:
        return self._dispatcher or get_push_dispatcher()

    def _now(self) -> datetime:
        clock = getattr(self, "_clock", None) or utcnow
        now = ensure_utc(clock())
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

    def _register_push_handler(self) -> None:
        self._dispatcher = self._get_dispatcher()
        if self._push_handler is None:
            self._push_handler = XPushHandler(self)
        self._get_dispatcher().register_handler(PLUGIN_X_MONITOR, self._push_handler)

    def _unregister_push_handler(self) -> None:
        if self._push_handler is None:
            return
        dispatcher = self._get_dispatcher()
        if dispatcher.get_handler(PLUGIN_X_MONITOR) is self._push_handler:
            dispatcher.register_handler(PLUGIN_X_MONITOR, XPushHandler(None))

    def _username_list(self) -> List[str]:
        return list(self.config.x_monitor_mapping.keys())

    def _is_active_username(self, username: str) -> bool:
        return username in self.config.x_monitor_mapping

    def _is_active_target(self, target_id: str) -> bool:
        return self._is_active_username(target_id)

    def _target_ids(self) -> List[str]:
        return self._username_list()

    async def _check_target(self, target_id: str) -> bool:
        return await self._check_user_tweets(target_id)

    def _remove_username(self, username: str) -> None:
        self._bump_check_generation(username)
        self.last_tweet_ids.pop(username, None)
        self.initialized_usernames.pop(username, None)
        self._user_ids.pop(username, None)
        self._delivery_locks.pop(username, None)
        self._pending_tweet_delivery.pop(username, None)
        self._failing_since.pop(username, None)
        self._timeline_catchup.pop(username, None)

    def _failure_expired(self, username: str, tweet_id: str) -> bool:
        """同一条推文持续失败超过上限；首次调用开始计时。"""
        seen = self._failing_since.get(username)
        if seen is None or seen[0] != tweet_id:
            seen = (tweet_id, time.time())
            self._failing_since[username] = seen
        return time.time() - seen[1] > PENDING_DELIVERY_MAX_AGE_SECONDS

    async def _give_up_tweet(
        self,
        username: str,
        tweet: TweetItem,
        reason: str,
        check_generation: Optional[int],
    ) -> bool:
        """放弃持续失败的推文并推进游标，避免阻塞该博主后续推文。"""
        logger.warning(
            "X 推文持续投递失败，放弃重试以推进游标: username={} tweet_id={} reason={}",
            username,
            tweet.id,
            reason,
        )
        self._pending_tweet_delivery.pop(username, None)
        self._failing_since.pop(username, None)
        if tweet_id_as_int(tweet.id) > tweet_id_as_int(
            self.last_tweet_ids.get(username, "0")
        ):
            self.last_tweet_ids[username] = tweet.id
        await self._persist_state(username, check_generation=check_generation)
        return True

    async def _init_new_usernames(self, usernames: List[str]) -> None:
        results = await run_with_concurrency(usernames, self._check_user_tweets)
        for username, result in zip(usernames, results):
            if isinstance(result, BaseException):
                logger.opt(exception=result).error(
                    "初始化 X 博主 {} 监控失败", username
                )

    async def drain_reload_tasks(self) -> None:
        """等待热重载触发的后台初始化完成。"""
        while self._reload_tasks:
            await asyncio.gather(*list(self._reload_tasks), return_exceptions=True)

    async def _cancel_reload_tasks(self) -> None:
        tasks = list(self._reload_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _delete_persisted_state(self, username: str) -> None:
        await self._state_store.delete(username)

    def _schedule_poll_job(self) -> None:
        usernames = self._username_list()
        if not usernames:
            return

        schedule = compute_dynamic_poll_schedule(
            len(usernames),
            self.config.monitor_interval,
            use_stagger=self.config.use_stagger_poll,
        )
        register_poll_job(
            use_stagger_poll=self.config.use_stagger_poll,
            username_count=len(usernames),
            monitor_interval=self.config.monitor_interval,
            stagger_callback=self._check_next_target,
            batch_callback=self._check_all_targets,
            schedule=schedule,
        )

    async def _rebuild_session(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = create_session(self.config.x_proxy)
        self.client = XApiClient(self.session, self.config.x_api_bearer)

    async def init_resources(self):
        await self._rebuild_session()
        self.sender = XSender(templates=self.config.message_templates)
        self._user_ids.update(
            {
                username: uid
                for username, uid in self.config.x_user_ids.items()
                if username and uid
            }
        )

        if not self.config.x_api_bearer:
            logger.warning("X 监控: 未配置 Bearer Token，无法拉取推文")

        proxy = self.config.x_proxy
        if proxy.enabled and not proxy.is_configured:
            logger.warning("X 监控: 代理已启用但未正确配置 host/port")
        elif proxy.is_configured:
            logger.info(
                "X 监控: 已启用 {} 代理 {}:{}",
                proxy.scheme,
                proxy.host,
                proxy.port,
            )

        await self._load_persisted_states()
        await self._migrate_legacy_pending_deliveries()
        self._register_push_handler()

    async def _load_persisted_states(self):
        usernames = list(self.config.x_monitor_mapping.keys())
        await self._state_store.load(
            usernames=usernames,
            last_tweet_ids=self.last_tweet_ids,
            initialized_usernames=self.initialized_usernames,
            pending_tweet_delivery=self._pending_tweet_delivery,
        )

    async def _migrate_legacy_pending_deliveries(
        self, only_username: str | None = None
    ) -> None:
        """将旧版 XMonitorState.pending_* 原子迁入统一待发送队列，保留目标与分段进度。"""
        if not self._pending_tweet_delivery:
            return
        store = self._get_dispatcher().store
        for username, pending in list(self._pending_tweet_delivery.items()):
            if only_username is not None and username != only_username:
                continue
            if not self._is_active_username(username):
                continue
            tweet_id, fp_raw, group_pairs, user_pairs = pending
            if not tweet_id:
                continue
            old_last = self.last_tweet_ids.get(username, "0")
            req = build_request_from_legacy_x_pending(
                username,
                tweet_id=tweet_id,
                fingerprint=fp_raw,
                group_entries=group_pairs,
                user_entries=user_pairs,
                # Without a saved plan even a first checkpoint may have been body text.
                at_all_configured=bool(
                    self.config.x_at_all.get(username, False)
                    and fp_raw.removeprefix(ROSTER_PREFIX)
                ),
                display_name=self.config.x_display_names.get(username, username),
            )
            try:
                async with get_session() as session:
                    async with session.begin():
                        if any(
                            t.status in SENDABLE_TARGET_STATUSES for t in req.targets
                        ):
                            await store.enqueue(req, session=session)
                        next_id = max(old_last, tweet_id, key=tweet_id_as_int)
                        await self._state_store.persist(
                            username,
                            last_tweet_ids={username: next_id},
                            initialized_usernames=self.initialized_usernames,
                            pending_tweet_delivery={},
                            session=session,
                        )
                self.last_tweet_ids[username] = next_id
                self._pending_tweet_delivery.pop(username, None)
                logger.info(
                    "X 博主 {} 旧版待重试推文 {} 已迁移至统一待发送队列",
                    username,
                    tweet_id,
                )
            except Exception:
                logger.opt(exception=True).warning(
                    "迁移 X 博主 {} 旧版待重试推文 {} 失败，已回滚保留原状态",
                    username,
                    tweet_id,
                )

    async def _persist_state(
        self, username: str, *, check_generation: Optional[int] = None
    ):
        if not self._is_active_username(username):
            return
        if check_generation is not None and not self._check_still_valid(
            username, check_generation
        ):
            return
        await self._state_store.persist(
            username,
            last_tweet_ids=self.last_tweet_ids,
            initialized_usernames=self.initialized_usernames,
            pending_tweet_delivery=self._pending_tweet_delivery,
            check_still_valid=lambda: (
                self._is_active_username(username)
                and (
                    check_generation is None
                    or self._check_still_valid(username, check_generation)
                )
            ),
        )

    async def reload_config(self):
        old_interval = self.config.monitor_interval
        old_use_stagger = self.config.use_stagger_poll
        old_bearer = self.config.x_api_bearer
        old_proxy = self.config.x_proxy
        old_usernames = set(self.config.x_monitor_mapping.keys())
        self.config = Config.from_service()
        new_usernames_set = set(self.config.x_monitor_mapping.keys())

        removed = old_usernames - new_usernames_set
        for username in removed:
            self._remove_username(username)
            await self._delete_persisted_state(username)
        if removed:
            logger.info(
                "X 监控已移除 {} 个不再配置的博主: {}",
                len(removed),
                ", ".join(sorted(removed)),
            )

        readded = new_usernames_set - old_usernames
        for username in readded:
            self._bump_check_generation(username)
            self.last_tweet_ids[username] = "0"
            self.initialized_usernames[username] = False
            self._user_ids.pop(username, None)
            await self._delete_persisted_state(username)
        if readded:
            logger.info(
                "X 监控已重新启用 {} 个博主，已重置监控状态: {}",
                len(readded),
                ", ".join(sorted(readded)),
            )

        session_changed = (
            old_bearer != self.config.x_api_bearer or old_proxy != self.config.x_proxy
        )
        if session_changed:
            self._timeline_catchup.clear()
            await self._rebuild_session()
            self._user_ids.clear()

        # 同步 DB 缓存的 user_id（热重载后优先用库内资料，避免重复 User: Read）
        for username, uid in self.config.x_user_ids.items():
            if username and uid:
                self._user_ids[username] = uid
        for username in list(self._user_ids):
            if username not in self.config.x_monitor_mapping:
                self._user_ids.pop(username, None)

        new_usernames: list[str] = list(readded)
        for username in self.config.x_monitor_mapping.keys():
            if username not in self.last_tweet_ids:
                self.last_tweet_ids[username] = "0"
                self.initialized_usernames[username] = False
                if username not in new_usernames:
                    new_usernames.append(username)

        if self.is_running and new_usernames:
            spawn_background_task(
                "X 监控初始化新目标",
                self._init_new_usernames(new_usernames),
                tasks=self._reload_tasks,
            )

        if self.is_running and (
            old_interval != self.config.monitor_interval
            or old_use_stagger != self.config.use_stagger_poll
            or old_usernames != new_usernames_set
        ):
            if (
                old_usernames != new_usernames_set
                or old_use_stagger != self.config.use_stagger_poll
            ):
                self._stagger_index = 0
                self._cycle_logger.reset()
            self._schedule_poll_job()

        if self.sender:
            self.sender.templates = self.config.message_templates

        logger.info(
            "X 监控配置已热重载: {} 个博主, 间隔 {}秒, 模式={}",
            len(self.config.x_monitor_mapping),
            self.config.monitor_interval,
            "分散检查" if self.config.use_stagger_poll else "批量检查",
        )

    async def start_monitoring(self):
        self.is_running = True
        await self.init_resources()
        logger.info(
            "X 监控已启动，{}模式，目标周期: {}秒",
            "分散检查" if self.config.use_stagger_poll else "批量检查",
            self.config.monitor_interval,
        )
        self._schedule_poll_job()
        logger.info("X 监控定时任务已添加到调度器")

    async def _cleanup_resources(self):
        try:
            if self.session and not self.session.closed:
                await self.session.close()
        except Exception:
            logger.opt(exception=True).warning("清理 X 监控资源时出错")
        self.session = None
        self.client = None

    async def _drain_pending_deliveries(self) -> None:
        await super()._drain_pending_deliveries()
        if self._auto_tasks:
            await asyncio.gather(*self._auto_tasks, return_exceptions=True)

    async def stop_monitoring(self):
        logger.info("正在停止 X 监控...")
        self.is_running = False
        remove_poll_job()
        await self._cancel_reload_tasks()
        # Waiting for a rate-limited dispatcher job here could block bot reconnection.
        self._unregister_push_handler()
        await super()._drain_pending_deliveries()
        await self._cleanup_resources()
        logger.info("X 监控已完全停止")

    async def _persist_user_profile(self, username: str, user: XUser) -> None:
        """Write resolved X user id / display name back to XTarget."""
        key = (username or "").strip().lstrip("@").strip().lower()
        if not key or not user.id:
            return
        display = (user.name or user.username or key).strip() or key
        self._user_ids[key] = user.id
        self.config.x_user_ids[key] = user.id
        kept_name = display
        try:
            async with get_session() as session:
                async with session.begin():
                    row = await session.scalar(
                        select(XTarget).where(XTarget.username == key)
                    )
                    if row is None:
                        return
                    row.user_id = user.id
                    current_name = (row.name or "").strip()
                    if should_fill_display_name(current_name) and display:
                        row.name = display
                        current_name = display
                    kept_name = current_name or display
        except Exception:
            logger.opt(exception=True).warning(
                "持久化 X 用户资料失败: username={}", key
            )
            return
        self.config.x_display_names[key] = kept_name

    async def _resolve_user(
        self, username: str, *, force_refresh: bool = False
    ) -> Optional[XUser]:
        if not self.client:
            return None
        key = (username or "").strip().lstrip("@").strip().lower()
        if not key:
            return None

        if not force_refresh:
            cached_id = self._user_ids.get(key) or self.config.x_user_ids.get(key)
            if cached_id:
                name = self.config.x_display_names.get(key) or key
                return XUser(id=cached_id, username=key, name=name)

        user = await self.client.get_user_by_username(key)
        if user:
            await self._persist_user_profile(key, user)
            return user

        cached_id = self._user_ids.get(key) or self.config.x_user_ids.get(key)
        if cached_id:
            name = self.config.x_display_names.get(key) or key
            return XUser(id=cached_id, username=key, name=name)
        return None

    async def _check_user_tweets(self, username: str) -> bool:
        return await self._coalesce_delivery_check(
            username, self._check_user_tweets_once
        )

    async def _check_user_tweets_once(self, username: str) -> bool:
        if not self._is_active_username(username):
            return True

        if self._dispatcher and username in self._pending_tweet_delivery:
            # A failed startup migration must not let newer tweets clear the legacy roster.
            await self._migrate_legacy_pending_deliveries(username)
            if username in self._pending_tweet_delivery:
                return False
        self.checks_total += 1
        check_generation = self._check_generation.get(username, 0)
        logger.debug("检查 X 博主 {} 的推文", username)

        if not self.client:
            return False

        user = await self._resolve_user(username)
        if not user:
            logger.debug("获取 X 博主 {} 用户信息失败", username)
            return False

        if not self._check_still_valid(username, check_generation):
            return True

        last_tweet_id = self.last_tweet_ids.get(username, "0")
        initialized = self.initialized_usernames.get(username, False)
        # 已建基准后用 since_id 只拉增量；零游标也翻页，避免只拿最新 5 条漏帖
        since_id = None
        if initialized and tweet_id_as_int(last_tweet_id):
            since_id = last_tweet_id

        catchup = None
        if initialized:
            catchup = self._timeline_catchup.get(username)
            if catchup is None or (catchup.user_id, catchup.since_id) != (
                user.id,
                since_id,
            ):
                catchup = TimelineCatchup(user.id, since_id)
                self._timeline_catchup[username] = catchup
            if catchup.fetching:
                return True
            catchup.fetching = True
        try:
            tweets = await self.client.fetch_user_tweets(
                user.id,
                username=username,
                name=user.name or username,
                since_id=since_id,
                paginate=initialized,
                catchup=catchup,
            )
        finally:
            if catchup is not None:
                catchup.fetching = False
        if tweets is None:
            logger.debug("获取 X 博主 {} 推文失败", username)
            return False

        if not self._check_still_valid(username, check_generation):
            return True

        new_tweets = collect_new_tweets(tweets, last_tweet_id)

        if not self.initialized_usernames.get(username, False):
            if not self._check_still_valid(username, check_generation):
                return True
            baseline = compute_first_baseline_last_id(tweets)
            if not should_initialize_after_first_poll(baseline):
                # 无推文时不标记已初始化，避免下一轮零游标翻页把历史帖当新帖群发
                logger.info(
                    "X 博主 {} 首次监控，当前无推文，等待首条后再建基准", username
                )
                return True
            if not self._check_still_valid(username, check_generation):
                return True
            logger.info("X 博主 {} 首次监控，已记录最新推文 ID: {}", username, baseline)
            self.last_tweet_ids[username] = baseline
            self.initialized_usernames[username] = True
            await self._persist_state(username, check_generation=check_generation)
            return True

        if new_tweets:
            if not self._check_still_valid(username, check_generation):
                return True
            ordered = sorted(new_tweets, key=lambda t: tweet_id_as_int(t.id))
            if self._dispatcher is not None:
                return await self._deliver_new_tweets(
                    username, ordered, check_generation
                )
            self._spawn_delivery_task(
                self._deliver_new_tweets(username, ordered, check_generation),
                target=(username, check_generation),
            )

        return True

    async def _deliver_new_tweets(
        self,
        username: str,
        tweets: List[TweetItem],
        check_generation: int,
    ) -> bool:
        async with self._delivery_locks[username]:
            for tweet in tweets:
                if tweet_id_as_int(tweet.id) <= tweet_id_as_int(
                    self.last_tweet_ids.get(username, "0")
                ):
                    continue
                if not self._check_still_valid(username, check_generation):
                    break
                if not await self._send_tweet_notification(
                    username, tweet, check_generation=check_generation
                ):
                    return False
                if self._dispatcher is None:
                    self._failing_since.pop(username, None)
                    self.new_tweets_total += 1
        return True

    async def _process_tweet_notification(
        self,
        username: str,
        tweet: TweetItem,
        *,
        check_generation: int | None = None,
        wait_for_completion: bool = True,
    ) -> Literal["scheduled", "sent", "queued", "retry"]:
        """Commit an observation first. Polling never waits for media or QQ receipts."""
        dispatcher = self._get_dispatcher()
        generation = (
            self._check_generation.get(username, 0)
            if check_generation is None
            else check_generation
        )
        if not self._check_still_valid(username, generation):
            return "retry"
        groups = self.config.x_monitor_mapping.get(username, [])
        users = self.config.x_monitor_user_mapping.get(username, [])
        event_time = tweet.parse_created_at_utc()
        channels = dispatcher.channel_service
        epochs = {
            name: state.epoch
            for name, state in channels.snapshot_all().items()
            if state.available
        }
        auto_groups, auto_users, queued = channels.partition_targets(
            groups, users, event_time, event_time_reliable=event_time is not None
        )
        auto_targets = {("group", gid) for gid in auto_groups} | {
            ("user", uid) for uid in auto_users
        }
        targets = [PlannedTarget("group", gid) for gid in groups] + [
            PlannedTarget("user", uid) for uid in users
        ]
        reason = _select_enqueue_reason([r for _, r in queued])
        pending = self._pending_tweet_delivery.get(username)
        if pending:
            if pending[0] != tweet.id:
                return "retry"
            legacy = build_request_from_legacy_x_pending(
                username,
                tweet_id=tweet.id,
                fingerprint=pending[1],
                group_entries=pending[2],
                user_entries=pending[3],
                at_all_configured=bool(
                    self.config.x_at_all.get(username, False)
                    and pending[1].removeprefix(ROSTER_PREFIX)
                ),
            )
            targets = [
                t
                for t in legacy.targets
                if t.target_id in (groups if t.target_type == "group" else users)
            ]
            auto_targets.clear()
            reason = REASON_LEGACY_PENDING
        elif not targets:
            return "retry"

        if not tweet.media_items and tweet.media_urls:
            tweet.media_items = [
                TweetMediaItem(kind="image", url=url) for url in tweet.media_urls
            ]
        entries = [
            {"kind": media.kind, "url": media.url, "media_ref": None}
            for media in tweet.media_items
        ]
        request = build_x_enqueue_request(
            username=username,
            tweet=tweet,
            targets=targets,
            enqueue_reason=reason,
            event_time=event_time,
            event_time_reliable=event_time is not None,
            observed_at=self._now(),
            at_all_configured=bool(self.config.x_at_all.get(username, False)),
            media_entries=entries,
            media_status=MEDIA_STATUS_DEFERRED if entries else MEDIA_STATUS_NONE,
        )
        interval, auto_limit = self._get_rate_limit_settings()
        staged: StagedEvent | None = None
        try:
            async with self._state_store._persist_locks[username]:
                if not self._check_still_valid(username, generation):
                    return "retry"
                if tweet_id_as_int(tweet.id) <= tweet_id_as_int(
                    self.last_tweet_ids.get(username)
                ):
                    return "queued"
                async with dispatcher.session() as db, db.begin():
                    # Unlike a split legacy handoff, a captured tweet already has its whole roster.
                    existing = await db.scalar(
                        select(PushQueueItem.id).where(
                            PushQueueItem.dedupe_key == request.resolved_dedupe_key()
                        )
                    )
                    if existing is None and any(
                        t.status in SENDABLE_TARGET_STATUSES for t in targets
                    ):
                        staged = await dispatcher.stage_event(
                            request,
                            session=db,
                            auto_targets=auto_targets,
                            epochs=epochs,
                            interval_seconds=interval,
                            auto_rate_limit_enabled=auto_limit,
                        )
                    await self._state_store.persist(
                        username,
                        last_tweet_ids={username: tweet.id},
                        initialized_usernames=self.initialized_usernames,
                        pending_tweet_delivery={},
                        session=db,
                    )
                    if not self._check_still_valid(username, generation):
                        await db.rollback()
                        return "retry"
                if self._check_still_valid(username, generation):
                    self.last_tweet_ids[username] = tweet.id
                    self._pending_tweet_delivery.pop(username, None)
        except Exception:
            logger.opt(exception=True).error("X 推文 {} 入队失败，保留原游标", tweet.id)
            return "retry"

        if staged is None:
            return "queued"
        if entries and staged.action == "created":
            self.prepare_media(staged.item_id, tweet)
        task = dispatcher.start_auto(staged)
        if task is None:
            return "queued"
        self.new_tweets_total += 1
        self._auto_tasks.add(task)
        task.add_done_callback(self._auto_tasks.discard)
        if not wait_for_completion:
            return "scheduled"
        await asyncio.shield(task)
        result = await dispatcher.store.get_item(staged.item_id)
        if result is not None:
            if any(t.status == TARGET_STATUS_FAILED for t in result.targets):
                return "retry"
            if any(t.status == TARGET_STATUS_SENT for t in result.targets):
                return "sent"
        return "queued"

    def prepare_media(self, item_id: int, tweet: TweetItem) -> asyncio.Task:
        """Share the first download across capture, automatic and manual delivery."""
        if item_id not in self._media_tasks:
            task = spawn_background_task(
                "X 推文媒体",
                self._save_media(item_id, tweet),
                tasks=self._delivery_tasks,
            )
            self._media_tasks[item_id] = task
            task.add_done_callback(lambda _: self._media_tasks.pop(item_id, None))
        return self._media_tasks[item_id]

    async def _save_media(self, item_id: int, tweet: TweetItem) -> None:
        dispatcher = self._get_dispatcher()
        async with self._media_slots:
            item = await dispatcher.store.get_item(item_id)
            if (
                item is None
                or item.media_status != MEDIA_STATUS_DEFERRED
                or item.status not in ACTIVE_QUEUE_STATUSES
                or item.event_id != tweet.id
            ):
                return
            downloaded = []
            try:
                if self.session is not None:
                    try:
                        directory = ensure_shared_media_dir(
                            get_config_service()
                            .get_snapshot()
                            .link_parser_shared_media_dir
                        )
                        downloaded = await materialize_tweet_media(
                            self.session, tweet, directory
                        )
                    except Exception:
                        logger.opt(exception=True).warning(
                            "X 推文 {} 媒体下载失败，保留可用内容", tweet.id
                        )
                entries, status, note = await asyncio.to_thread(
                    persist_tweet_media_to_push_store, tweet
                )
            finally:
                cleanup_media_files(downloaded)
            payload = json.loads(item.payload_json)
            payload["media"] = entries
            # The roster can change ownership while downloading. Only fill this exact manifest once.
            async with dispatcher.session() as db, db.begin():
                await db.execute(
                    update(PushQueueItem)
                    .where(
                        PushQueueItem.id == item.id,
                        PushQueueItem.dedupe_key == item.dedupe_key,
                        PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                        PushQueueItem.media_status == MEDIA_STATUS_DEFERRED,
                        PushQueueItem.payload_json == item.payload_json,
                    )
                    .values(
                        payload_json=json.dumps(payload, ensure_ascii=False),
                        media_status=status,
                        media_note=note,
                        updated_at=utcnow(),
                        version=PushQueueItem.version + 1,
                    )
                )

    async def _send_tweet_notification(
        self, username: str, tweet: TweetItem, *, check_generation: int | None = None
    ) -> bool:
        if getattr(self, "_dispatcher", None) is not None:
            outcome = await self._process_tweet_notification(
                username,
                tweet,
                check_generation=check_generation,
                wait_for_completion=False,
            )
        else:
            outcome = await self._send_legacy_notification(
                username, tweet, check_generation
            )
        return outcome != "retry"

    async def _send_legacy_notification(
        self,
        username: str,
        tweet: TweetItem,
        check_generation: int | None,
    ) -> Literal["sent", "queued", "retry"]:
        """Compatibility for standalone callers without an initialized push dispatcher."""
        if not self.sender or (
            check_generation is not None
            and not self._check_still_valid(username, check_generation)
        ):
            return "retry"
        at_all_enabled = bool(self.config.x_at_all.get(username, False))
        configured_groups = list(self.config.x_monitor_mapping.get(username, []))
        configured_users = list(self.config.x_monitor_user_mapping.get(username, []))
        group_starts: dict[str, int] = {}
        user_starts: dict[str, int] = {}
        expected_fp = ""
        roster_prefix = ROSTER_PREFIX
        pending = self._pending_tweet_delivery.get(username)
        completed_groups: set[str] = set()
        completed_users: set[str] = set()
        queued_groups: set[str] = set()
        queued_users: set[str] = set()

        if pending and pending[0] == tweet.id:
            if not pending[1].startswith(ROSTER_PREFIX):
                roster_prefix = ""
            expected_fp = pending[1].removeprefix(ROSTER_PREFIX)
            group_starts = dict(pending[2])
            user_starts = dict(pending[3])
            completed_groups = {
                gid
                for gid, start in pending[2]
                if start == COMPLETED_TARGET and gid in configured_groups
            }
            completed_users = {
                uid
                for uid, start in pending[3]
                if start == COMPLETED_TARGET and uid in configured_users
            }
            queued_groups = {
                gid
                for gid, start in pending[2]
                if start == QUEUED_TARGET and gid in configured_groups
            }
            queued_users = {
                uid
                for uid, start in pending[3]
                if start == QUEUED_TARGET and uid in configured_users
            }
            # 旧快照可能只保存失败目标。名单再小也不能将后来新增的订阅带入旧帖。
            group_ids = [gid for gid in configured_groups if gid in group_starts]
            user_ids = [uid for uid in configured_users if uid in user_starts]
        else:
            if pending:
                self._pending_tweet_delivery.pop(username, None)
            group_ids = list(configured_groups)
            user_ids = list(configured_users)

        if not group_ids and not user_ids and not (pending and pending[0] == tweet.id):
            logger.warning("X 博主 {} 没有配置推送目标", username)
            return "retry"
        if not group_ids and not user_ids:
            self._pending_tweet_delivery.pop(username, None)
            if tweet_id_as_int(tweet.id) > tweet_id_as_int(
                self.last_tweet_ids.get(username, "0")
            ):
                self.last_tweet_ids[username] = tweet.id
            await self._persist_state(username, check_generation=check_generation)
            return "sent"

        group_ids = [
            gid
            for gid in group_ids
            if gid not in completed_groups and gid not in queued_groups
        ]
        user_ids = [
            uid
            for uid in user_ids
            if uid not in completed_users and uid not in queued_users
        ]
        if not group_ids and not user_ids:
            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return "retry"
            self._pending_tweet_delivery.pop(username, None)
            if tweet_id_as_int(tweet.id) > tweet_id_as_int(
                self.last_tweet_ids.get(username, "0")
            ):
                self.last_tweet_ids[username] = tweet.id
            await self._persist_state(username, check_generation=check_generation)
            return "sent" if (completed_groups or completed_users) else "queued"

        downloaded: list[Path] = []
        try:
            if not tweet.media_items and tweet.media_urls:
                tweet.media_items = [
                    TweetMediaItem(kind="image", url=url) for url in tweet.media_urls
                ]
            if self.session and tweet.media_items:
                media_dir = ensure_shared_media_dir(
                    get_config_service().get_snapshot().link_parser_shared_media_dir
                )
                downloaded = await materialize_tweet_media(
                    self.session, tweet, media_dir
                )
                for path in downloaded:
                    chmod_shared_media_file(path)

            missing = [
                item
                for item in tweet.media_items
                if item.url and item.file_path is None
            ]
            if missing and self.session:
                if self._failure_expired(username, tweet.id):
                    await self._give_up_tweet(
                        username, tweet, "媒体下载持续失败", check_generation
                    )
                    return "sent"
                logger.warning(
                    "X 推文媒体未全部下载 username={} tweet_id={} missing={}/{}，保留待重试",
                    username,
                    tweet.id,
                    len(missing),
                    len([i for i in tweet.media_items if i.url]),
                )
                if pending and pending[0] == tweet.id:
                    await self._persist_state(
                        username, check_generation=check_generation
                    )
                elif configured_groups or configured_users:
                    self._pending_tweet_delivery[username] = (
                        tweet.id,
                        ROSTER_PREFIX,
                        [(gid, 0) for gid in configured_groups],
                        [(uid, 0) for uid in configured_users],
                    )
                    await self._persist_state(
                        username, check_generation=check_generation
                    )
                return "retry"

            message = self.sender.build_tweet_message(tweet)
            plan_fp = self.sender.plan_fingerprint(
                message, at_all_enabled=at_all_enabled
            )
            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return "retry"

            if expected_fp != plan_fp:
                group_starts = {}
                user_starts = {}
                expected_fp = ""
            progress_fp = roster_prefix + (expected_fp or plan_fp)

            self._pending_tweet_delivery[username] = (
                tweet.id,
                progress_fp,
                [(gid, COMPLETED_TARGET) for gid in sorted(completed_groups)]
                + [(gid, QUEUED_TARGET) for gid in sorted(queued_groups)]
                + [(gid, group_starts.get(gid, 0)) for gid in group_ids],
                [(uid, COMPLETED_TARGET) for uid in sorted(completed_users)]
                + [(uid, QUEUED_TARGET) for uid in sorted(queued_users)]
                + [(uid, user_starts.get(uid, 0)) for uid in user_ids],
            )
            await self._persist_state(username, check_generation=check_generation)

            async def checkpoint(kind: str, target: str, next_part: int) -> None:
                if check_generation is not None and not self._check_still_valid(
                    username, check_generation
                ):
                    return
                current = self._pending_tweet_delivery.get(username)
                if not current or current[0] != tweet.id:
                    return
                groups, users = list(current[2]), list(current[3])
                targets = groups if kind == "group" else users
                targets[:] = [
                    (target_id, next_part if target_id == target else offset)
                    for target_id, offset in targets
                ]
                self._pending_tweet_delivery[username] = (
                    tweet.id,
                    progress_fp,
                    groups,
                    users,
                )
                await self._persist_state(username, check_generation=check_generation)

            def is_target_active(kind: str, target: str) -> bool:
                if check_generation is not None and not self._check_still_valid(
                    username, check_generation
                ):
                    return False
                mapping = (
                    self.config.x_monitor_mapping
                    if kind == "group"
                    else self.config.x_monitor_user_mapping
                )
                return target in mapping.get(username, [])

            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return "retry"
            group_ids = [
                target
                for target in group_ids
                if target in self.config.x_monitor_mapping.get(username, [])
            ]
            user_ids = [
                target
                for target in user_ids
                if target in self.config.x_monitor_user_mapping.get(username, [])
            ]
            group_starts = {
                target: offset
                for target, offset in group_starts.items()
                if target in group_ids
            }
            user_starts = {
                target: offset
                for target, offset in user_starts.items()
                if target in user_ids
            }
            self._pending_tweet_delivery[username] = (
                tweet.id,
                progress_fp,
                [(gid, COMPLETED_TARGET) for gid in sorted(completed_groups)]
                + [(gid, QUEUED_TARGET) for gid in sorted(queued_groups)]
                + [(target, group_starts.get(target, 0)) for target in group_ids],
                [(uid, COMPLETED_TARGET) for uid in sorted(completed_users)]
                + [(uid, QUEUED_TARGET) for uid in sorted(queued_users)]
                + [(target, user_starts.get(target, 0)) for target in user_ids],
            )
            if group_ids or user_ids:
                delivery = await self.sender.send_message(
                    message,
                    group_ids,
                    user_ids,
                    at_all_enabled=at_all_enabled,
                    group_starts=group_starts,
                    user_starts=user_starts,
                    expected_fingerprint=expected_fp,
                    on_progress=checkpoint,
                    is_target_active=is_target_active,
                )
            else:
                delivery = empty_delivery_result()
            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return "retry"

            failed_groups, failed_users = failed_targets_with_resume(delivery)
            failed_groups = [
                pair for pair in failed_groups if is_target_active("group", pair[0])
            ]
            failed_users = [
                pair for pair in failed_users if is_target_active("user", pair[0])
            ]
            # 发送中暂时移除又恢复的原目标沿用上次已确认偏移。
            attempted = {(t.target_type, t.target_id) for t in delivery.targets}
            failed_groups.extend(
                (gid, group_starts.get(gid, 0))
                for gid in group_ids
                if ("group", gid) not in attempted and is_target_active("group", gid)
            )
            failed_users.extend(
                (uid, user_starts.get(uid, 0))
                for uid in user_ids
                if ("user", uid) not in attempted and is_target_active("user", uid)
            )

            if (failed_groups or failed_users) and self._failure_expired(
                username, tweet.id
            ):
                await self._give_up_tweet(
                    username, tweet, "目标投递持续失败", check_generation
                )
                return "sent"
            rejected_groups, rejected_users = set(), set()
            for target in delivery.targets:
                error = str(target.error or "")
                if error.startswith("resume_from:"):
                    error = error.split(":", 2)[-1]
                if not target.success and is_terminal_qq_error_text(error):
                    rejected = (
                        rejected_groups
                        if target.target_type == "group"
                        else rejected_users
                    )
                    rejected.add(target.target_id)
            if not failed_groups and not failed_users:
                self._pending_tweet_delivery.pop(username, None)
                if tweet_id_as_int(tweet.id) > tweet_id_as_int(
                    self.last_tweet_ids.get(username, "0")
                ):
                    self.last_tweet_ids[username] = tweet.id
                await self._persist_state(username, check_generation=check_generation)
                logger.info(
                    "X 推文通知处理完成: username={} tweet_id={} groups={} users={}",
                    username,
                    tweet.id,
                    len(group_ids),
                    len(user_ids),
                )
                return "sent"

            retrying = {("group", tid) for tid, _ in failed_groups} | {
                ("user", tid) for tid, _ in failed_users
            }
            skipped_groups = queued_groups | rejected_groups
            skipped_users = queued_users | rejected_users
            done_groups = completed_groups | {
                target.target_id
                for target in delivery.targets
                if target.target_type == "group"
                and ("group", target.target_id) not in retrying
                and target.target_id not in skipped_groups
            }
            done_users = completed_users | {
                target.target_id
                for target in delivery.targets
                if target.target_type == "user"
                and ("user", target.target_id) not in retrying
                and target.target_id not in skipped_users
            }
            self._pending_tweet_delivery[username] = (
                tweet.id,
                progress_fp,
                [(gid, COMPLETED_TARGET) for gid in sorted(done_groups)]
                + [(gid, QUEUED_TARGET) for gid in sorted(skipped_groups - done_groups)]
                + failed_groups,
                [(uid, COMPLETED_TARGET) for uid in sorted(done_users)]
                + [(uid, QUEUED_TARGET) for uid in sorted(skipped_users - done_users)]
                + failed_users,
            )
            await self._persist_state(username, check_generation=check_generation)
            failed_targets = [
                f"{target.target_type}:{target.target_id}"
                for target in delivery.targets
                if not target.success
            ]
            logger.warning(
                "X 推文通知投递未全部成功: username={} tweet_id={} failed={}",
                username,
                tweet.id,
                failed_targets,
            )
            return "retry"
        finally:
            cleanup_media_files(downloaded)


async def start_x_monitor():
    """启动 X 监控。"""
    global x_monitor_instance

    async with _lifecycle_lock:
        _ensure_config_reload_registered()

        if x_monitor_instance is not None:
            if x_monitor_instance.is_running:
                logger.warning("X 监控已在运行中")
                return
            x_monitor_instance = None

        config = Config.from_service()
        if not config.x_monitor_mapping:
            get_push_dispatcher().register_handler(PLUGIN_X_MONITOR, XPushHandler(None))
            logger.warning("未配置任何 X 监控目标，跳过启动")
            return

        group_count = sum(len(groups) for groups in config.x_monitor_mapping.values())
        user_count = sum(len(users) for users in config.x_monitor_user_mapping.values())
        logger.info(
            "准备启动 X 监控: {} 个博主, {} 个群推送目标, {} 个好友推送目标, 间隔 {}秒",
            len(config.x_monitor_mapping),
            group_count,
            user_count,
            config.monitor_interval,
        )

        try:
            x_monitor_instance = XMonitor(config, dispatcher=get_push_dispatcher())
            await x_monitor_instance.start_monitoring()
            logger.info("X 监控已启动")
        except Exception:
            logger.opt(exception=True).error("启动 X 监控失败")
            if x_monitor_instance is not None:
                x_monitor_instance._unregister_push_handler()
                await x_monitor_instance._cleanup_resources()
            x_monitor_instance = None
            get_push_dispatcher().register_handler(PLUGIN_X_MONITOR, XPushHandler(None))


async def stop_x_monitor():
    """停止 X 监控。"""
    global x_monitor_instance

    async with _lifecycle_lock:
        if not x_monitor_instance:
            return

        logger.info("正在停止 X 监控...")
        try:
            await x_monitor_instance.stop_monitoring()
            x_monitor_instance = None
            logger.info("X 监控已完全停止")
        except Exception:
            logger.opt(exception=True).error("停止 X 监控时出错")
            x_monitor_instance = None
            get_push_dispatcher().register_handler(PLUGIN_X_MONITOR, XPushHandler(None))
