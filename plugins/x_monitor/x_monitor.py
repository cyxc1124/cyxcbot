"""
X (Twitter) 监控核心模块
负责轮询博主新推文并推送到 QQ 群/好友
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set

import aiohttp
from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import select, update

from shared.config.service import get_config_service
from shared.config.shared_media import chmod_shared_media_file, ensure_shared_media_dir
from shared.db.models import XTarget
from shared.monitor.background_task import spawn_background_task
from shared.monitor.base import DeliveryGuardMixin, StaggeredPollingMixin
from shared.monitor.check_cycle import CheckCycleLogger, CheckFailure, StaleCheck
from shared.monitor.concurrency import run_with_concurrency
from shared.monitor.poll_schedule import compute_dynamic_poll_schedule
from shared.monitor.startup import cleanup_monitor, log_monitor_failure
from shared.notify.delivery import (
    PENDING_DELIVERY_MAX_AGE_SECONDS,
    empty_delivery_result,
    save_checkpoint,
)
from shared.notify.x_delivery import (
    COMPLETED_TARGET,
    retry_offsets,
    saved_plan,
)
from shared.push import PLUGIN_X_MONITOR, get_push_dispatcher
from utils.x_api import TweetItem, XApiClient, XUser, create_session
from utils.x_api.client import TimelineCatchup, x_poll_failures
from utils.x_api.download import cleanup_media_files, materialize_tweet_media
from utils.x_api.models import TweetMediaItem, tweet_id_as_int

from .check_logic import (
    collect_new_tweets,
    compute_first_baseline_last_id,
    should_fill_display_name,
    should_initialize_after_first_poll,
)
from .config import Config
from .delivery_retry import ROSTER_PREFIX, failed_targets_with_resume, stopped_target
from .poll_scheduler import register_poll_job, remove_poll_job
from .push_handler import XPushHandler
from .sender import XSender
from .state_store import XMonitorStateStore
from .timeline import TweetTimeline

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


async def _on_config_reload(snapshot) -> bool:
    await sync_from_config_reload(snapshot)
    if not snapshot.x_monitor_mapping:
        return True
    monitor = x_monitor_instance
    # 主动清除 Token 会按配置暂停轮询，不能把这种状态当作会话重建失败。
    return (
        monitor is not None
        and monitor.is_running
        and monitor.session_ready
        and monitor.config.x_proxy == snapshot.x_proxy
        and monitor.client.bearer == snapshot.x_api_bearer.strip()
    )


def _ensure_config_reload_registered() -> None:
    global _config_reload_registered
    if not _config_reload_registered:
        get_config_service().register_reload_callback(_on_config_reload)
        _config_reload_registered = True


class XMonitor(StaggeredPollingMixin, DeliveryGuardMixin):
    """X 博主推文监控核心类。"""

    _monitor_label = "X 监控"
    _delivery_task_name = "X 投递"
    _recheck_failures = x_poll_failures

    def __init__(self, config: Config, *, dispatcher=None):
        super().__init__()
        self.dispatcher = dispatcher
        self._timeline = None
        self._handler = None
        self._stopped = False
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
        self._poll_schedule_pending = False
        self._cycle_logger = CheckCycleLogger("X 监控")
        self.last_check_at: Optional[str] = None
        self.checks_total = 0
        self.new_tweets_total = 0
        self._delivery_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._delivery_tasks: Set[asyncio.Task] = set()
        # 热重载新增目标的首次基准检查：放后台，避免拖住保存配置的请求
        self._reload_tasks: Set[asyncio.Task] = set()
        # 同一推文的止发名单与可重试进度分开判断，群和好友分别保存。
        self._pending_tweet_delivery: Dict[
            str, tuple[str, str, List[tuple[str, int]], List[tuple[str, int]]]
        ] = {}
        # username -> (tweet_id, 首次投递失败时间)。仅内存：重启会重新计时。
        self._failing_since: Dict[str, tuple[str, float]] = {}
        self._timeline_catchup: dict[str, TimelineCatchup] = {}
        self._state_store = XMonitorStateStore()

    def _username_list(self) -> List[str]:
        return list(self.config.x_monitor_mapping.keys())

    def _is_active_username(self, username: str) -> bool:
        return username in self.config.x_monitor_mapping

    def _can_check_tweets(self) -> bool:
        return (
            not self._stopped
            and not (self.dispatcher and not self._timeline)
            and self.session_ready
            and bool(self.client.bearer)
        )

    def _poll_guard(self, target_id: str):
        # 只增删其他博主时，本目标仍可能有有效结果。
        generation = self._check_generation.get(target_id, 0)
        client, session = self.client, self.session
        config = self.config
        user_id = config.x_user_ids.get(target_id)
        stagger = config.use_stagger_poll

        def same_user() -> bool:
            current = self.config.x_user_ids.get(target_id)
            if user_id:
                return current == user_id
            # 首次查询会将数据库确认的 ID 同时写入当前配置和本地缓存。
            return self.config is config and (current or None) == self._user_ids.get(
                target_id
            )

        return lambda: (
            self._check_still_valid(target_id, generation)
            and self._can_check_tweets()
            and self.client is client
            and self.session is session
            and same_user()
            and self.config.use_stagger_poll == stagger
        )

    def _recheck_guard(self, key: tuple[str, int]):
        # 更换凭据或代理会保留订阅代次。补查可能在会话重建失败后才开始。
        active = super()._recheck_guard(key)
        config, client, session = self.config, self.client, self.session
        return lambda: (
            active()
            and self._can_check_tweets()
            and self.config is config
            and self.client is client
            and self.session is session
        )

    def _is_active_target(self, target_id: str) -> bool:
        return self._is_active_username(target_id)

    @property
    def session_ready(self) -> bool:
        return (
            self.client is not None
            and self.session is not None
            and not self.session.closed
        )

    def _target_ids(self) -> List[str]:
        # 缺少凭据时跳过整轮，避免逐个博主计为失败。
        if not self.session_ready or not self.client.bearer:
            return []
        return self._username_list()

    async def _check_target(self, target_id: str) -> bool | None:
        with x_poll_failures.collect() as poll:
            result = await self._check_user_tweets(target_id)
        if poll.stale:
            raise StaleCheck
        if result is False and poll.reason:
            if poll.traceback is not None:
                raise CheckFailure.internal(poll.reason, poll.traceback)
            raise CheckFailure(poll.reason)
        return result

    def _remove_username(self, username: str) -> None:
        self._bump_check_generation(username)
        self.last_tweet_ids.pop(username, None)
        self.initialized_usernames.pop(username, None)
        self._user_ids.pop(username, None)
        self._delivery_locks.pop(username, None)
        self._pending_tweet_delivery.pop(username, None)
        self._failing_since.pop(username, None)
        self._timeline_catchup.pop(username, None)
        if self._timeline:
            self._timeline.forget(username)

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
        if not self.session_ready or not self.client.bearer:
            return
        cycle = CheckCycleLogger("X 监控初始化")
        deferred = 0
        results = await run_with_concurrency(usernames, self._check_target)
        if not self.is_running:
            return
        for username, result in zip(usernames, results):
            if isinstance(result, StaleCheck):
                continue
            if isinstance(result, BaseException):
                cycle.record_error(username, result)
            elif result is False:
                cycle.record_failure(username)
            elif result is None:
                deferred += 1
            else:
                cycle.record_success()
        if deferred:
            logger.debug("X 监控初始化：{} 个目标已合并，待补查", deferred)
        if not deferred or cycle.failure_ids:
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

    @staticmethod
    async def _close_session(session: aiohttp.ClientSession | None) -> bool:
        if session is not None and not session.closed:
            try:
                await session.close()
            except Exception as exc:
                log_monitor_failure("关闭 X 监控会话失败", exc, level="WARNING")
                return False
        return True

    async def _rebuild_session(self) -> None:
        previous, old_session = self.client, self.session
        session = None
        try:
            session = create_session(self.config.x_proxy)
            client = XApiClient(session, self.config.x_api_bearer)
        except Exception:
            # 旧代理或凭据可能已被撤销，失败时暂停请求，等待同配置重试。
            await self._cleanup_resources()
            await self._close_session(session)
            raise RuntimeError("X 监控会话创建失败，请核对代理配置后重试") from None
        self.session, self.client = session, client
        await self._close_session(old_session)
        if not self.client.bearer and (previous is None or previous.bearer):
            if self.config.x_api_bearer_unreadable:
                logger.warning("X 监控：已保存的 Bearer Token 无法解密，暂停轮询")
            else:
                logger.warning(
                    "X 监控: 未配置 Bearer Token，暂停轮询，请在「X → 账号与代理」中配置"
                )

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
        await self._connect_queue()

    async def _connect_queue(self):
        self.dispatcher = self.dispatcher or get_push_dispatcher()
        self._timeline = TweetTimeline(self)
        self._handler = XPushHandler(self)
        for username in list(self._pending_tweet_delivery):
            try:
                await self._timeline.migrate(
                    username, self._check_generation.get(username, 0)
                )
            except Exception:
                logger.opt(exception=True).warning(
                    "X {} 旧投递导入未完成，下轮重试", username
                )
        self.dispatcher.register_handler(PLUGIN_X_MONITOR, self._handler)

    async def _load_persisted_states(self):
        usernames = list(self.config.x_monitor_mapping.keys())
        await self._state_store.load(
            usernames=usernames,
            last_tweet_ids=self.last_tweet_ids,
            initialized_usernames=self.initialized_usernames,
            pending_tweet_delivery=self._pending_tweet_delivery,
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
        )

    async def reload_config(self):
        was_polling = (
            self.is_running and self.session_ready and bool(self.client.bearer)
        )
        old_interval = self.config.monitor_interval
        old_use_stagger = self.config.use_stagger_poll
        old_bearer = self.config.x_api_bearer
        old_proxy = self.config.x_proxy
        old_usernames = set(self.config.x_monitor_mapping.keys())
        self.config = Config.from_service()
        new_usernames_set = set(self.config.x_monitor_mapping.keys())
        cycle_changed = (
            old_use_stagger != self.config.use_stagger_poll
            or old_usernames != new_usernames_set
        )
        # 配置快照先于调度器更新。注册失败后同一份配置仍须重试替换旧任务。
        if cycle_changed or old_interval != self.config.monitor_interval:
            self._poll_schedule_pending = True

        if (
            not self.session_ready
            or old_bearer != self.config.x_api_bearer
            or old_proxy != self.config.x_proxy
        ):
            self._timeline_catchup.clear()
            try:
                await self._rebuild_session()
            except RuntimeError:
                logger.warning("X 监控会话重建失败，暂停轮询，请检查代理后重新应用配置")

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

        # 同步 DB 缓存的 user_id（热重载后优先用库内资料，避免重复 User: Read）
        self._user_ids = {
            name: uid
            for name, uid in self.config.x_user_ids.items()
            if name in self.config.x_monitor_mapping and uid
        }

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

        if self.is_running and self._poll_schedule_pending:
            if cycle_changed:
                self._stagger_index = 0
                self._cycle_logger.reset()
            self._schedule_poll_job()
            self._poll_schedule_pending = False

        if self.sender:
            self.sender.templates = self.config.message_templates

        if not self.is_running or not self._target_ids():
            return
        if not was_polling:
            logger.info("X 监控会话已恢复，下次调度将继续轮询")
            return
        logger.info(
            "X 监控配置已热重载: {} 个博主, 间隔 {}秒, 模式={}",
            len(self.config.x_monitor_mapping),
            self.config.monitor_interval,
            "分散检查" if self.config.use_stagger_poll else "批量检查",
        )

    async def start_monitoring(self):
        self._stopped = False
        await self.init_resources()
        self._schedule_poll_job()
        self.is_running = True
        logger.info(
            "X 监控已启动，{}模式，目标周期: {}秒{}",
            "分散检查" if self.config.use_stagger_poll else "批量检查",
            self.config.monitor_interval,
            "" if self.config.x_api_bearer.strip() else "，轮询暂停",
        )

    async def _cleanup_resources(self) -> bool:
        session = self.session
        self.session = None
        self.client = None
        return await self._close_session(session)

    async def stop_monitoring(self) -> bool:
        self.is_running = False
        self._stopped = True

        def unregister():
            if (
                self._handler
                and self.dispatcher.get_handler(PLUGIN_X_MONITOR) is self._handler
            ):
                self.dispatcher.unregister_handler(PLUGIN_X_MONITOR)

        async def stop_timeline():
            if self._timeline:
                await self._timeline.stop()

        return await cleanup_monitor(
            ("注销 X 监控投递处理器失败", unregister),
            ("停止 X 监控时间线失败", stop_timeline),
            ("移除 X 监控定时任务失败", remove_poll_job),
            ("取消 X 监控初始化任务失败", self._cancel_reload_tasks),
            ("等待 X 监控投递完成失败", self._drain_pending_deliveries),
            ("清理 X 监控资源失败", self._cleanup_resources),
        )

    async def _lookup_profile(self, key: str) -> Optional[XUser]:
        # A profile response is allowed to fill a cache, never to supersede
        # a newer admin decision or a replacement subscription.
        config, client = self.config, self.client
        sessions = self.dispatcher.session if self.dispatcher else get_session
        async with sessions() as db:
            row = (
                await db.execute(
                    select(
                        XTarget.id,
                        XTarget.name,
                        XTarget.user_id,
                        XTarget.created_at,
                        XTarget.updated_at,
                    ).where(XTarget.username == key, XTarget.enabled.is_(True))
                )
            ).one_or_none()
        if not row or self.config is not config or self.client is not client:
            return None
        if row.user_id:
            # A concurrent refresh already populated the binding. Do not
            # resolve the handle again while its reload is still pending.
            self._user_ids[key] = config.x_user_ids[key] = row.user_id
            return XUser(row.user_id, key, row.name or key)
        user = await client.get_user_by_username(key)
        if not user or not user.id or user.username.lower() != key:
            return None
        if self.config is not config or self.client is not client:
            return None
        display = (user.name or user.username or key).strip() or key
        kept_name = display if should_fill_display_name(row.name) else row.name
        async with sessions() as db, db.begin():
            saved = await db.scalar(
                update(XTarget)
                .where(
                    XTarget.id == row.id,
                    XTarget.created_at == row.created_at,
                    XTarget.updated_at == row.updated_at,
                    XTarget.username == key,
                    XTarget.enabled.is_(True),
                    XTarget.user_id == row.user_id,
                )
                .values(user_id=user.id, name=kept_name)
                .returning(XTarget.id)
            )
        if saved is None or self.config is not config or self.client is not client:
            return None
        self._user_ids[key] = user.id
        config.x_user_ids[key] = user.id
        config.x_display_names[key] = kept_name
        return user

    async def _resolve_user(
        self, username: str, *, force_refresh: bool = False
    ) -> Optional[XUser]:
        if not self.client:
            return None
        key = (username or "").strip().lstrip("@").strip().lower()
        if not key:
            return None

        if not force_refresh:
            cached_id = self.config.x_user_ids.get(key) or self._user_ids.get(key)
            if cached_id:
                name = self.config.x_display_names.get(key) or key
                return XUser(id=cached_id, username=key, name=name)

        return await self._lookup_profile(key)

    async def _check_user_tweets(self, username: str) -> bool | None:
        if not self._can_check_tweets():
            return False
        return await self._coalesce_delivery_check(
            username,
            self._timeline.check if self._timeline else self._check_user_tweets_once,
        )

    async def _check_user_tweets_once(self, username: str) -> bool:
        if not self._is_active_username(username):
            return True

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
    ) -> None:
        async with self._delivery_locks[username]:
            delivered_ids: List[str] = []
            for tweet in tweets:
                if tweet_id_as_int(tweet.id) <= tweet_id_as_int(
                    self.last_tweet_ids.get(username, "0")
                ):
                    continue
                if not self._check_still_valid(username, check_generation):
                    break
                delivered = await self._send_tweet_notification(
                    username, tweet, check_generation=check_generation
                )
                if not delivered:
                    logger.warning(
                        "X 博主 {} 推文 {} 通知投递失败，保留游标待重试",
                        username,
                        tweet.id,
                    )
                    break
                delivered_ids.append(tweet.id)
                self._failing_since.pop(username, None)

            if delivered_ids:
                self.new_tweets_total += len(delivered_ids)

            if delivered_ids and self._check_still_valid(username, check_generation):
                self.last_tweet_ids[username] = str(
                    max(delivered_ids, key=tweet_id_as_int)
                )
                await self._persist_state(username, check_generation=check_generation)

    async def _send_tweet_notification(
        self,
        username: str,
        tweet: TweetItem,
        *,
        check_generation: Optional[int] = None,
    ) -> bool:
        if check_generation is not None and not self._check_still_valid(
            username, check_generation
        ):
            return False

        logger.info("发现新推文: {} (@{})", tweet.name or username, username)
        if not self.sender:
            return False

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
                if missing:
                    if self._failure_expired(username, tweet.id):
                        return await self._give_up_tweet(
                            username, tweet, "媒体下载不完整", check_generation
                        )
                    logger.warning(
                        "X 推文媒体未全部下载 username={} tweet_id={} missing={}/{}，保留待重试",
                        username,
                        tweet.id,
                        len(missing),
                        len([i for i in tweet.media_items if i.url]),
                    )
                    configured_groups = self.config.x_monitor_mapping.get(username, [])
                    configured_users = self.config.x_monitor_user_mapping.get(
                        username, []
                    )
                    pending = self._pending_tweet_delivery.get(username)
                    if pending and pending[0] == tweet.id:
                        # 保留已有续传进度与指纹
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
                    return False

            message = self.sender.build_tweet_message(tweet)
            at_all_enabled = self.config.x_at_all.get(username, False)
            try:
                plan_fp = await asyncio.to_thread(
                    self.sender.plan_fingerprint, message, at_all_enabled=at_all_enabled
                )
            except OSError:
                if self._failure_expired(username, tweet.id):
                    return await self._give_up_tweet(
                        username, tweet, "无法读取媒体内容", check_generation
                    )
                logger.opt(exception=True).warning(
                    "无法核对 X 推文媒体，保留待重试 username={} tweet_id={}",
                    username,
                    tweet.id,
                )
                return False
            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return False
            plan = saved_plan(plan_fp)
            configured_groups = self.config.x_monitor_mapping.get(username, [])
            configured_users = self.config.x_monitor_user_mapping.get(username, [])
            group_starts: dict[str, int] = {}
            user_starts: dict[str, int] = {}
            full_roster = True
            pending = self._pending_tweet_delivery.get(username)
            stopped_groups: dict[str, int] = {}
            stopped_users: dict[str, int] = {}
            if pending and pending[0] == tweet.id:
                full_roster = pending[1].startswith(ROSTER_PREFIX)
                previous = saved_plan(pending[1].removeprefix(ROSTER_PREFIX))

                group_starts = retry_offsets(
                    pending[2], previous, plan, group=True, configured=configured_groups
                )
                user_starts = retry_offsets(
                    pending[3], previous, plan, group=False, configured=configured_users
                )
                stopped_groups = {
                    gid: start for gid, start in group_starts.items() if start < 0
                }
                stopped_users = {
                    uid: start for uid, start in user_starts.items() if start < 0
                }
                retained_groups = [
                    gid for gid in configured_groups if gid in group_starts
                ]
                retained_users = [uid for uid in configured_users if uid in user_starts]
                if (
                    not full_roster
                    and not any(group_starts[gid] >= 0 for gid in retained_groups)
                    and not any(user_starts[uid] >= 0 for uid in retained_users)
                ):
                    # shortcut: old states omit successful recipients; replacement prefers a possible duplicate to a missed tweet.
                    full_roster = True
                group_ids = list(configured_groups) if full_roster else retained_groups
                user_ids = list(configured_users) if full_roster else retained_users
            else:
                if pending:
                    self._pending_tweet_delivery.pop(username, None)
                group_ids = list(configured_groups)
                user_ids = list(configured_users)

            if (
                not group_ids
                and not user_ids
                and not (pending and pending[0] == tweet.id)
            ):
                logger.warning("X 博主 {} 没有配置推送目标", username)
                return False
            if not group_ids and not user_ids:
                self._pending_tweet_delivery.pop(username, None)
                if tweet_id_as_int(tweet.id) > tweet_id_as_int(
                    self.last_tweet_ids.get(username, "0")
                ):
                    self.last_tweet_ids[username] = tweet.id
                await self._persist_state(username, check_generation=check_generation)
                return True
            group_ids = [gid for gid in group_ids if gid not in stopped_groups]
            user_ids = [uid for uid in user_ids if uid not in stopped_users]

            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return False

            progress_fp = (ROSTER_PREFIX if full_roster else "") + plan_fp
            self._pending_tweet_delivery[username] = (
                tweet.id,
                progress_fp,
                sorted(stopped_groups.items())
                + [(gid, group_starts.get(gid, 0)) for gid in group_ids],
                sorted(stopped_users.items())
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
                if next_part < 0:
                    stopped = stopped_groups if kind == "group" else stopped_users
                    stopped[target] = next_part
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
                await save_checkpoint(
                    self._persist_state(username, check_generation=check_generation)
                )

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
                return False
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
                sorted(stopped_groups.items())
                + [(target, group_starts.get(target, 0)) for target in group_ids],
                sorted(stopped_users.items())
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
                    # 正文已在本轮核对过，发送器只需复核布局，避免反复读视频。
                    expected_fingerprint=plan.layout,
                    on_progress=checkpoint,
                    is_target_active=is_target_active,
                )
            else:
                delivery = empty_delivery_result()
            if check_generation is not None and not self._check_still_valid(
                username, check_generation
            ):
                return False
            failed_groups, failed_users = failed_targets_with_resume(delivery)
            failed_groups = [
                pair
                for pair in failed_groups
                if pair[0] not in stopped_groups and is_target_active("group", pair[0])
            ]
            failed_users = [
                pair
                for pair in failed_users
                if pair[0] not in stopped_users and is_target_active("user", pair[0])
            ]
            if full_roster:
                known_groups = stopped_groups.keys() | {
                    target.target_id
                    for target in delivery.targets
                    if target.target_type == "group"
                }
                known_users = stopped_users.keys() | {
                    target.target_id
                    for target in delivery.targets
                    if target.target_type == "user"
                }
                failed_groups.extend(
                    (gid, 0)
                    for gid in self.config.x_monitor_mapping.get(username, [])
                    if gid not in known_groups
                )
                failed_users.extend(
                    (uid, 0)
                    for uid in self.config.x_monitor_user_mapping.get(username, [])
                    if uid not in known_users
                )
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
                return True

            if self._failure_expired(username, tweet.id):
                return await self._give_up_tweet(
                    username,
                    tweet,
                    "目标持续发送失败: "
                    + ",".join(
                        f"{target.target_type}:{target.target_id}"
                        for target in delivery.targets
                        if not target.success
                    ),
                    check_generation,
                )

            for target in delivery.targets:
                # 旧发送器只汇总成功时保留禁发，整条成功须有最后一段的真实回执。
                evidence = (
                    COMPLETED_TARGET if target.success else stopped_target(target.error)
                )
                if evidence is not None:
                    stopped = (
                        stopped_groups
                        if target.target_type == "group"
                        else stopped_users
                    )
                    stopped.setdefault(target.target_id, evidence)
            self._pending_tweet_delivery[username] = (
                tweet.id,
                progress_fp,
                sorted(stopped_groups.items()) + failed_groups,
                sorted(stopped_users.items()) + failed_users,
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
            return False
        finally:
            cleanup_media_files(downloaded)


async def start_x_monitor():
    """启动 X 监控。"""
    global x_monitor_instance

    async with _lifecycle_lock:
        _ensure_config_reload_registered()

        if x_monitor_instance is not None:
            if x_monitor_instance.is_running:
                logger.debug("X 监控已在运行中")
                return
            x_monitor_instance = None

        config = Config.from_service()
        if not config.x_monitor_mapping:
            logger.debug("未配置任何 X 监控目标，跳过启动")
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

        cancelled = None
        try:
            x_monitor_instance = XMonitor(config)
            await x_monitor_instance.start_monitoring()
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception as exc:
            log_monitor_failure("启动 X 监控失败", exc)
        else:
            return

        # 在原异常处理结束后再清理，避免次生故障携带启动异常链。
        failed, x_monitor_instance = x_monitor_instance, None
        if failed is not None:
            try:
                await failed.stop_monitoring()
            except Exception as exc:
                log_monitor_failure(
                    "X 监控启动失败后清理资源出错", exc, level="WARNING"
                )
        if cancelled is not None:
            raise cancelled


async def stop_x_monitor():
    """停止 X 监控。"""
    global x_monitor_instance

    async with _lifecycle_lock:
        if not x_monitor_instance:
            return

        logger.info("正在停止 X 监控...")
        try:
            complete = await x_monitor_instance.stop_monitoring()
        except Exception as exc:
            log_monitor_failure("停止 X 监控时出错", exc)
        else:
            if complete is not False:
                logger.info("X 监控已完全停止")
        x_monitor_instance = None
