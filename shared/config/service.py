"""ConfigService singleton: load config from DB, hot reload, notify monitors."""

from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable, List, Optional, TypeAlias

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import delete, event, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import joinedload, selectinload

from shared.adapter.ids import live_room_number, normalize_target_ids
from shared.bilibili.accounts import (
    BilibiliAccount,
    bilibili_account_pool,
    encrypt_accounts,
    load_accounts,
)
from shared.config.ai_image import (
    CACHE_MAX_ENTRIES_DEFAULT,
    CACHE_MAX_ENTRIES_LIMIT,
    VISION_PROVIDERS_KEY,
    apply_vision_provider,
    drop_vision_provider,
    load_vision_providers,
    vision_providers_for_api,
)
from shared.config.command_aliases import (
    DEFAULT_EXTRA_PREFIXES,
    command_prefixes,
    merge_partial_command_aliases,
    normalize_command_aliases,
    normalize_extra_prefixes,
    serialize_command_aliases,
    validation_error,
)
from shared.config.command_conflicts import (
    new_rcon_command_conflict,
    new_rcon_prefix_conflict,
)
from shared.config.douyin_link_parser_policy import (
    DouyinLinkParserGroupPolicyRecord,
    DouyinLinkParserUserPolicyRecord,
)
from shared.config.link_parser_policy import (
    LinkParserGroupPolicyRecord,
    LinkParserUserPolicyRecord,
)
from shared.config.message_templates import (
    MESSAGE_TEMPLATE_KEYS,
    douyin_link_templates_from_settings,
    dynamic_templates_from_settings,
    link_templates_from_settings,
    live_templates_from_settings,
    x_link_templates_from_settings,
    x_templates_from_settings,
)
from shared.config.nonebot_superusers import apply_nonebot_superusers
from shared.config.proxies import (
    AI_IMAGE_OPENAI_PROXY_KEY,
    FEATURE_PROXY_KEYS,
    PROXIES_KEY,
    X_PROXY_KEY,
    ProxyInUseError,
    apply_proxy,
    drop_proxy,
    load_proxies,
    proxies_for_api,
    proxy_ids,
    resolve_proxy,
)
from shared.config.rust_player import MAX_RUST_PLAYER_POINTS
from shared.config.rust_rcon import (
    RustRconBindingRecord,
    warn_rust_rcon_command_alias_conflicts,
)
from shared.config.rust_rcon_custom import RustRconCustomCommandRecord
from shared.config.rust_rcon_policy import (
    RustRconGroupPolicyRecord,
    RustRconUserPolicyRecord,
)
from shared.config.shared_media import (
    default_shared_media_dir,
    resolve_shared_media_dir,
)
from shared.config.types import AppConfigSnapshot
from shared.config.x_link_parser_policy import (
    XLinkParserGroupPolicyRecord,
    XLinkParserUserPolicyRecord,
)
from shared.db.models import (
    DouyinLinkParserGroupPolicy,
    DouyinLinkParserUserPolicy,
    DynamicMonitorState,
    DynamicTarget,
    DynamicTimelineCapture,
    LinkParserGroupPolicy,
    LinkParserUserPolicy,
    LiveMonitorState,
    LiveTarget,
    RustRconBinding,
    RustRconCustomCommand,
    RustRconGroupPolicy,
    RustRconUserPolicy,
    SystemSetting,
    XLinkParserGroupPolicy,
    XLinkParserUserPolicy,
    XMonitorState,
    XTarget,
    XTimelineCapture,
)
from shared.db.setting_lock import lock_setting
from shared.logging.levels import default_log_levels, normalize_log_level
from shared.push import policy
from shared.push.settings import (
    DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED,
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
)
from shared.security.crypto import decrypt_value, encrypt_value

ReloadCallback = Callable[[AppConfigSnapshot], Awaitable[None]]
UnregisterReloadCallback: TypeAlias = Callable[[], None]

SETTING_KEYS = {
    "log_level": ("", str),
    "log_file_level": ("", str),
    "dynamic_monitor_interval": ("30", int),
    "dynamic_monitor_use_stagger": ("true", bool),
    "dynamic_enable_screenshot": ("true", bool),
    "dynamic_image_mode": ("screenshot", str),
    "dynamic_card_color_source": ("avatar", str),
    "live_monitor_interval": ("60", int),
    "live_monitor_include_info": ("true", bool),
    "live_monitor_use_websocket": ("true", bool),
    "bilibili_cookie_encrypted": ("", str),
    "bilibili_accounts_encrypted": ("", str),
    "douyin_cookie_encrypted": ("", str),
    "message_group_restrict": ("true", bool),
    "message_enabled_group_ids": ("[]", "json_list"),
    "message_private_restrict": ("true", bool),
    "message_enabled_user_ids": ("[]", "json_list"),
    "status_check_group_restrict": ("true", bool),
    "status_check_enabled_group_ids": ("[]", "json_list"),
    "status_check_private_restrict": ("true", bool),
    "status_check_enabled_user_ids": ("[]", "json_list"),
    "status_check_show_detailed": ("true", bool),
    "status_check_show_uptime": ("true", bool),
    "status_check_show_memory": ("true", bool),
    "status_check_allowed_qq": ("[]", "json_list"),
    "group_special_title_restrict": ("true", bool),
    "group_special_title_enabled_group_ids": ("[]", "json_list"),
    "group_special_title_daily_limit": ("10", int),
    "nonebot_superusers": ("[]", "json_list"),
    "command_aliases": ("{}", "json_object"),
    "command_extra_prefixes": (
        json.dumps(list(DEFAULT_EXTRA_PREFIXES), ensure_ascii=False),
        "json_prefix_list",
    ),
    "rust_checkin_points_min": ("1", int),
    "rust_checkin_points_max": ("10", int),
    "rust_checkin_online_bonus_points": ("50", int),
    "rust_steam_bind_bonus_points": ("200", int),
    "rust_checkin_rcon_binding_id": ("0", int),
    # 空字符串 = 运行时默认 data/tmp；与 LLBot 共用时在 Web Admin 设 QQ 路径
    "link_parser_shared_media_dir": ("", str),
    "x_monitor_interval": ("120", int),
    "x_monitor_use_stagger": ("true", bool),
    "x_api_bearer_encrypted": ("", str),
    "ai_image_openai_api_key_encrypted": ("", str),
    "ai_image_local_c2pa_enabled": ("true", bool),
    "ai_image_openai_c2pa_enabled": ("true", bool),
    "ai_image_openai_synthid_enabled": ("true", bool),
    "ai_image_cache_enabled": ("true", bool),
    "ai_image_cache_max_entries": (str(CACHE_MAX_ENTRIES_DEFAULT), int),
    "ai_image_vision_enabled": ("true", bool),
    VISION_PROVIDERS_KEY: ("[]", str),
    # 旧版 x_proxy_* 由迁移 c9d0e1f2g3h4 转为下列代理列表与选择，运行时不再读取。
    PROXIES_KEY: ("[]", str),
    X_PROXY_KEY: ("", str),
    AI_IMAGE_OPENAI_PROXY_KEY: ("", str),
    "official_qq_app_id": ("", str),
    "official_qq_app_secret_encrypted": ("", str),
    "official_qq_is_sandbox": ("false", bool),
    "official_qq_use_websocket": ("false", bool),
}

for key, default in MESSAGE_TEMPLATE_KEYS.items():
    SETTING_KEYS[key] = (default, str)


COMMAND_KEYS = {"command_aliases", "command_extra_prefixes"}


def _check_command_expectations(
    current: AppConfigSnapshot, values: dict[str, str], expected: dict
) -> None:
    """Compare only edited fields under the same lock used to persist them."""
    mismatch = "请仅提供本次修改的全部命令字段的原值"
    if expected.keys() != (values.keys() & COMMAND_KEYS):
        raise ValueError(mismatch)

    def check(saved, original, desired):
        # A lost response can leave the requested value already committed.
        if saved != original and saved != desired:
            raise policy.PolicyConflict("所修改的命令设置已变化，请重新读取后确认")

    if "command_extra_prefixes" in expected:
        check(
            current.command_extra_prefixes,
            expected["command_extra_prefixes"],
            json.loads(values["command_extra_prefixes"]),
        )
    if "command_aliases" in expected:
        changes = json.loads(values["command_aliases"])
        before = expected["command_aliases"]
        if before.keys() != changes.keys():
            raise ValueError(mismatch)
        stored = serialize_command_aliases(current.command_aliases)
        for key, fields in changes.items():
            if key not in stored or not fields or fields.keys() != before[key].keys():
                raise ValueError(mismatch)
            for field, value in fields.items():
                check(stored[key][field], before[key][field], value)


async def lock_command_settings(session) -> None:
    """Lock before reading aliases, prefixes or RCON rows until the edit commits."""
    await lock_setting(session, "command_aliases", SETTING_KEYS["command_aliases"][0])


def _parse_bool(value: str) -> bool:
    return value.lower() in ("1", "true", "yes", "on")


class ConfigService:
    """Singleton service for DB-backed configuration."""

    _instance: Optional["ConfigService"] = None

    def __init__(self) -> None:
        self._snapshot = AppConfigSnapshot()
        self.push_effective_version: int | None = None
        self.push_effective = policy.parse_policy({}).values()
        self._push_loaded_version: int | None = None
        self.push_active_timeout = DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES
        self._push_write_version = 0
        self.pending_release_interval = 0
        self._reload_callbacks: List[ReloadCallback] = []
        self._reload_lock = asyncio.Lock()
        self._reload_task: asyncio.Task[AppConfigSnapshot] | None = None
        self._reload_pending = False
        self._reload_closed = False
        self._bilibili_accounts_lock = asyncio.Lock()
        # 代理、视觉模型与各功能代理选择的写入共用一把锁，删除代理时的引用检查才可靠。
        self._proxy_lock = asyncio.Lock()

    @classmethod
    def get_instance(cls) -> "ConfigService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @property
    def snapshot(self) -> AppConfigSnapshot:
        return self._snapshot

    def get_snapshot(self) -> AppConfigSnapshot:
        return self._snapshot

    def register_reload_callback(
        self, callback: ReloadCallback
    ) -> UnregisterReloadCallback:
        """Register a reload callback. Returns a function to unregister it."""
        if not self._reload_closed and callback not in self._reload_callbacks:
            self._reload_callbacks.append(callback)
        return lambda: self.unregister_reload_callback(callback)

    def unregister_reload_callback(self, callback: ReloadCallback) -> None:
        """Remove a previously registered reload callback."""
        try:
            self._reload_callbacks.remove(callback)
        except ValueError:
            pass

    def stop_reloads(self) -> asyncio.Task[AppConfigSnapshot] | None:
        """Close admission synchronously and hand the shared worker to shutdown."""
        task = self._reload_task
        if not self._reload_closed:
            self._reload_closed = True
            self._reload_pending = False
            self._reload_callbacks.clear()
            if task is not None and not task.done():
                task.cancel()
        return task

    def _check_open(self) -> None:
        if self._reload_closed:
            raise RuntimeError("配置服务已关闭")

    async def load(self) -> AppConfigSnapshot:
        """Load full config snapshot from database."""
        self._check_open()
        async with get_session() as session:
            async with session.begin():
                # Read one consistent version without writing the command
                # guard or holding a writer lock during startup and reload.
                dialect = session.get_bind(mapper=SystemSetting).dialect.name
                if dialect == "sqlite":
                    connection = await session.connection()
                    raw = await connection.get_raw_connection()
                    # In legacy SQLite mode SELECT does not open a transaction.
                    if not raw.driver_connection.in_transaction:
                        await connection.exec_driver_sql("BEGIN")
                else:
                    await session.connection(
                        execution_options={"isolation_level": "REPEATABLE READ"},
                        bind_arguments={"mapper": SystemSetting},
                    )
                settings = await self._load_settings(session)
                commands = await self.read_command_settings(session, settings)
            async with session.begin():
                if settings[policy.VERSION_KEY] != (self.push_effective_version or 0):
                    # Never publish a later relaxation before recovering missed
                    # notifications for ready and running jobs.
                    from shared.push.dispatcher import get_push_dispatcher

                    await get_push_dispatcher().restore_deadlines(session)
                (
                    dynamic_mapping,
                    dynamic_user_mapping,
                    dynamic_subscription_mapping,
                    dynamic_subscription_user_mapping,
                    dynamic_at_all,
                ) = await self._load_dynamic_target_data(session)
                (
                    live_mapping,
                    live_user_mapping,
                    live_at_all,
                ) = await self._load_live_target_data(session)
                (
                    x_mapping,
                    x_user_mapping,
                    x_at_all,
                    x_user_ids,
                    x_display_names,
                ) = await self._load_x_target_data(session)
                link_parser_group_policies = (
                    await self._load_link_parser_group_policies(session)
                )
                link_parser_user_policies = await self._load_link_parser_user_policies(
                    session
                )
                douyin_link_parser_group_policies = (
                    await self._load_douyin_link_parser_group_policies(session)
                )
                douyin_link_parser_user_policies = (
                    await self._load_douyin_link_parser_user_policies(session)
                )
                x_link_parser_group_policies = (
                    await self._load_x_link_parser_group_policies(session)
                )
                x_link_parser_user_policies = (
                    await self._load_x_link_parser_user_policies(session)
                )
                rust_rcon_group_policies = await self._load_rust_rcon_group_policies(
                    session
                )
                rust_rcon_user_policies = await self._load_rust_rcon_user_policies(
                    session
                )
                await self._prune_dynamic_monitor_states(session, set(dynamic_mapping))
                await self._prune_live_monitor_states(session, set(live_mapping))
                await self._prune_x_monitor_states(session, set(x_mapping))
                self._check_open()

        cookie_encrypted = settings.get("bilibili_cookie_encrypted", "")
        accounts_encrypted = settings.get("bilibili_accounts_encrypted", "")
        try:
            bilibili_accounts = load_accounts(accounts_encrypted, cookie_encrypted)
        except ValueError:
            logger.error("B 站账号配置读取失败，请检查加密密钥或重新登录")
            bilibili_accounts = ()
        cookie = bilibili_accounts[0].cookie if bilibili_accounts else ""

        douyin_cookie_encrypted = settings.get("douyin_cookie_encrypted", "")
        douyin_cookie = ""
        if douyin_cookie_encrypted:
            try:
                douyin_cookie = decrypt_value(douyin_cookie_encrypted)
            except ValueError as exc:
                logger.error("抖音 Cookie 解密失败: {}", exc)

        x_api_bearer_encrypted = settings.get("x_api_bearer_encrypted", "")
        x_api_bearer = ""
        if x_api_bearer_encrypted:
            try:
                x_api_bearer = decrypt_value(x_api_bearer_encrypted)
            except ValueError as exc:
                logger.error("X API Bearer Token 解密失败: {}", exc)

        ai_image_key_encrypted = settings.get("ai_image_openai_api_key_encrypted", "")
        ai_image_key = ""
        if ai_image_key_encrypted:
            try:
                ai_image_key = decrypt_value(ai_image_key_encrypted)
            except ValueError:
                logger.error("AI 图片检测 OpenAI API Key 解密失败")

        official_qq_secret_encrypted = settings.get(
            "official_qq_app_secret_encrypted", ""
        )
        official_qq_app_secret = ""
        if official_qq_secret_encrypted:
            try:
                official_qq_app_secret = decrypt_value(official_qq_secret_encrypted)
            except ValueError as exc:
                logger.error("官方 Bot AppSecret 解密失败: {}", exc)

        proxies = load_proxies(settings.get(PROXIES_KEY, "[]"))
        vision_providers = load_vision_providers(
            settings.get(VISION_PROVIDERS_KEY, "[]")
        )
        known_proxies = {proxy.id for proxy in proxies}
        dangling = [
            label
            for key, label in FEATURE_PROXY_KEYS.items()
            if settings.get(key) and settings.get(key) not in known_proxies
        ] + [
            f"视觉模型「{provider.name}」"
            for provider in vision_providers
            if provider.proxy_id and provider.proxy_id not in known_proxies
        ]
        if dangling:
            logger.warning(
                "{} 选择的代理已不存在，暂时直接连接，请在 Web Admin 重新选择",
                "、".join(dangling),
            )

        default_log_level, default_file_level = default_log_levels()
        self._check_open()
        self._snapshot = AppConfigSnapshot(
            log_level=normalize_log_level(
                settings.get("log_level", ""), default_log_level
            ),
            log_file_level=normalize_log_level(
                settings.get("log_file_level", ""), default_file_level
            ),
            dynamic_monitor_mapping=dynamic_mapping,
            dynamic_monitor_user_mapping=dynamic_user_mapping,
            dynamic_subscription_mapping=dynamic_subscription_mapping,
            dynamic_subscription_user_mapping=dynamic_subscription_user_mapping,
            dynamic_at_all=dynamic_at_all,
            dynamic_monitor_interval=settings.get("dynamic_monitor_interval", 30),
            dynamic_monitor_use_stagger=settings.get(
                "dynamic_monitor_use_stagger", True
            ),
            dynamic_enable_screenshot=settings.get("dynamic_enable_screenshot", True),
            dynamic_image_mode=settings.get("dynamic_image_mode", "screenshot"),
            dynamic_card_color_source=settings.get(
                "dynamic_card_color_source", "avatar"
            ),
            dynamic_message_templates=dynamic_templates_from_settings(settings),
            live_monitor_mapping=live_mapping,
            live_monitor_user_mapping=live_user_mapping,
            live_at_all=live_at_all,
            live_monitor_interval=settings.get("live_monitor_interval", 60),
            live_monitor_include_info=settings.get("live_monitor_include_info", True),
            live_monitor_use_websocket=settings.get("live_monitor_use_websocket", True),
            live_message_templates=live_templates_from_settings(settings),
            link_message_templates=link_templates_from_settings(settings),
            douyin_link_message_templates=douyin_link_templates_from_settings(settings),
            x_link_message_templates=x_link_templates_from_settings(settings),
            bilibili_cookie=cookie,
            bilibili_cookie_set=bool(bilibili_accounts),
            bilibili_accounts=bilibili_accounts,
            douyin_cookie=douyin_cookie,
            douyin_cookie_set=bool(douyin_cookie_encrypted),
            message_group_restrict=settings.get("message_group_restrict", True),
            message_enabled_group_ids=settings.get("message_enabled_group_ids", []),
            message_private_restrict=settings.get("message_private_restrict", True),
            message_enabled_user_ids=settings.get("message_enabled_user_ids", []),
            status_check_group_restrict=settings.get(
                "status_check_group_restrict", True
            ),
            status_check_enabled_group_ids=settings.get(
                "status_check_enabled_group_ids", []
            ),
            status_check_private_restrict=settings.get(
                "status_check_private_restrict", True
            ),
            status_check_enabled_user_ids=settings.get(
                "status_check_enabled_user_ids", []
            ),
            status_check_show_detailed=settings.get("status_check_show_detailed", True),
            status_check_show_uptime=settings.get("status_check_show_uptime", True),
            status_check_show_memory=settings.get("status_check_show_memory", True),
            status_check_allowed_qq=settings.get("status_check_allowed_qq", []),
            group_special_title_restrict=settings.get(
                "group_special_title_restrict", True
            ),
            group_special_title_enabled_group_ids=settings.get(
                "group_special_title_enabled_group_ids", []
            ),
            group_special_title_daily_limit=settings.get(
                "group_special_title_daily_limit", 10
            ),
            nonebot_superusers=settings.get("nonebot_superusers", []),
            link_parser_group_policies=link_parser_group_policies,
            link_parser_user_policies=link_parser_user_policies,
            douyin_link_parser_group_policies=douyin_link_parser_group_policies,
            douyin_link_parser_user_policies=douyin_link_parser_user_policies,
            x_link_parser_group_policies=x_link_parser_group_policies,
            x_link_parser_user_policies=x_link_parser_user_policies,
            command_aliases=settings.get("command_aliases", {}),
            command_extra_prefixes=settings.get(
                "command_extra_prefixes", list(DEFAULT_EXTRA_PREFIXES)
            ),
            rust_rcon_bindings=commands.rust_rcon_bindings,
            rust_rcon_custom_commands=commands.rust_rcon_custom_commands,
            rust_rcon_group_policies=rust_rcon_group_policies,
            rust_rcon_user_policies=rust_rcon_user_policies,
            rust_checkin_points_min=settings.get("rust_checkin_points_min", 1),
            rust_checkin_points_max=settings.get("rust_checkin_points_max", 10),
            rust_checkin_online_bonus_points=settings.get(
                "rust_checkin_online_bonus_points", 50
            ),
            rust_steam_bind_bonus_points=settings.get(
                "rust_steam_bind_bonus_points", 200
            ),
            rust_checkin_rcon_binding_id=settings.get(
                "rust_checkin_rcon_binding_id", 0
            ),
            link_parser_shared_media_dir=settings.get(
                "link_parser_shared_media_dir", ""
            )
            or "",
            x_monitor_mapping=x_mapping,
            x_monitor_user_mapping=x_user_mapping,
            x_at_all=x_at_all,
            x_user_ids=x_user_ids,
            x_display_names=x_display_names,
            x_monitor_interval=settings.get("x_monitor_interval", 120),
            x_monitor_use_stagger=settings.get("x_monitor_use_stagger", True),
            x_message_templates=x_templates_from_settings(settings),
            x_api_bearer=x_api_bearer,
            x_api_bearer_set=bool(x_api_bearer_encrypted),
            ai_image_openai_api_key=ai_image_key,
            ai_image_openai_api_key_set=bool(ai_image_key_encrypted),
            ai_image_local_c2pa_enabled=settings.get(
                "ai_image_local_c2pa_enabled", True
            ),
            ai_image_openai_c2pa_enabled=settings.get(
                "ai_image_openai_c2pa_enabled", True
            ),
            ai_image_openai_synthid_enabled=settings.get(
                "ai_image_openai_synthid_enabled", True
            ),
            ai_image_cache_enabled=settings.get("ai_image_cache_enabled", True),
            ai_image_cache_max_entries=settings.get(
                "ai_image_cache_max_entries", CACHE_MAX_ENTRIES_DEFAULT
            ),
            ai_image_vision_enabled=settings.get("ai_image_vision_enabled", True),
            ai_image_vision_providers=vision_providers,
            proxies=proxies,
            x_proxy_id=settings.get(X_PROXY_KEY, ""),
            x_proxy=resolve_proxy(proxies, settings.get(X_PROXY_KEY, "")),
            ai_image_openai_proxy_id=settings.get(AI_IMAGE_OPENAI_PROXY_KEY, ""),
            ai_image_openai_proxy=resolve_proxy(
                proxies, settings.get(AI_IMAGE_OPENAI_PROXY_KEY, "")
            ),
            official_qq_app_id=str(settings.get("official_qq_app_id", "") or ""),
            official_qq_app_secret=official_qq_app_secret,
            official_qq_app_secret_set=bool(official_qq_secret_encrypted),
            official_qq_is_sandbox=settings.get("official_qq_is_sandbox", False),
            official_qq_use_websocket=settings.get("official_qq_use_websocket", False),
            push_target_interval_seconds=settings.get(
                "push_target_interval_seconds",
                DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
            ),
            push_auto_rate_limit_enabled=settings.get(
                "push_auto_rate_limit_enabled",
                DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED,
            ),
            dynamic_online_push_timeout_minutes=settings.get(
                "dynamic_online_push_timeout_minutes",
                DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
            ),
        )
        self._push_loaded_version = settings[policy.VERSION_KEY]
        bilibili_account_pool.configure(bilibili_accounts)
        apply_nonebot_superusers(self._snapshot.nonebot_superusers)
        warn_rust_rcon_command_alias_conflicts(
            self._snapshot.command_aliases, self._snapshot.rust_rcon_bindings
        )
        logger.info(
            "配置已从数据库加载: {} 个动态目标, {} 个直播目标, {} 个 X 目标",
            len(dynamic_mapping),
            len(live_mapping),
            len(x_mapping),
        )
        if asyncio.current_task() is not self._reload_task:
            self._push_reload_succeeded()
        return self._snapshot

    def _push_reload_succeeded(self) -> None:
        if (
            self._push_loaded_version is None
            or self._push_loaded_version < self._push_write_version
        ):
            return
        self.push_effective_version = self._push_loaded_version
        self.push_effective = {k: getattr(self._snapshot, k) for k in policy.FIELDS}
        self.push_active_timeout = self._snapshot.dynamic_online_push_timeout_minutes
        self.pending_release_interval = 0

    def observe_push_policy(self, version: int, minutes: int, interval: int) -> None:
        """Also called on DB reads: a successful COMMIT can lose its reply."""
        if version <= (self.push_effective_version or 0):
            return
        self._push_write_version = max(self._push_write_version, version)
        self.pending_release_interval = max(self.pending_release_interval, interval)
        self.push_active_timeout = policy.stricter_timeout(
            self.push_active_timeout, minutes
        )

    @property
    def push_policy_pending(self) -> bool:
        return self._push_write_version > (self.push_effective_version or 0)

    async def reload(self) -> AppConfigSnapshot:
        """Reload config and notify registered monitors (single-flight)."""
        async with self._reload_lock:
            self._check_open()
            if self._reload_task is None or self._reload_task.done():
                self._reload_task = asyncio.create_task(self._run_reload_loop())
            else:
                self._reload_pending = True
            task = self._reload_task
        return await asyncio.shield(task)

    async def _run_reload_loop(self) -> AppConfigSnapshot:
        while True:
            snapshot = await self._do_reload()
            async with self._reload_lock:
                if self._reload_closed or not self._reload_pending:
                    return snapshot
                self._reload_pending = False

    async def _do_reload(self) -> AppConfigSnapshot:
        logger.info("正在从数据库热重载配置…")
        snapshot = await self.load()
        succeeded = True
        for callback in list(self._reload_callbacks):
            # A callback may handle cancellation internally. Never invoke the
            # remainder of the captured callback list after shutdown.
            if self._reload_closed:
                break
            try:
                await callback(snapshot)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                succeeded = False
                logger.warning("配置热重载回调已取消")
            except Exception:
                succeeded = False
                logger.opt(exception=True).error("配置热重载回调执行失败")
        if succeeded and not self._reload_closed:
            self._push_reload_succeeded()
        logger.info("配置热重载完成")
        return snapshot

    async def get_setting(self, key: str) -> Optional[str]:
        async with get_session() as session:
            async with session.begin():
                row = await session.get(SystemSetting, key)
                return row.value if row else None

    async def read_push_policy(self) -> policy.Policy:
        async with get_session() as session:
            return await policy.read_policy(session)

    async def cancel_push_command(
        self, command: policy.PolicyUpdate
    ) -> tuple[int | None, bool]:
        """Return the original write version (None if cancelled) and replay flag."""
        async with get_session() as session, session.begin():
            # Take the same locks in the same order as both PATCH endpoints.
            # A late write must see a decision even if it never reached the DB.
            await policy.read_policy(session, lock=True)
            entry = await command.reserve(session)
            if entry.result is None:
                entry.result = {"cancelled": True}
                return None, False
            if entry.result.get("cancelled") or entry.result.get("rejected"):
                return None, True
            return entry.result["version"], True

    async def set_settings(
        self,
        values: dict[str, str],
        *,
        push_command: policy.PolicyUpdate | None = None,
        patch: bool = False,
        command_expected: dict | None = None,
    ) -> policy.PolicyReceipt | None:
        if policy.VERSION_KEY in values:
            raise ValueError("推送设置版本由系统维护")
        if not values:
            return None
        receipt = None
        async with get_session() as session:
            async with session.begin():
                if values.keys() & COMMAND_KEYS:
                    await lock_command_settings(session)
                entry = None
                current = None
                if values.keys() & set(policy.FIELDS):
                    current = await policy.read_policy(session, lock=True)
                    # A prior writer may have lost its COMMIT acknowledgement.
                    # Observe its restrictions before replacing them under this lock.
                    self.observe_push_policy(
                        current.version,
                        current.dynamic_online_push_timeout_minutes,
                        current.push_target_interval_seconds,
                    )
                    entry = await policy.check_policy_update(
                        session, values, push_command, current=current
                    )
                    if isinstance(entry, policy.PolicyReceipt):
                        return entry
                if patch:
                    try:
                        values = await self._resolve_settings_patch(
                            session, values, command_expected
                        )
                    except ValueError as exc:
                        if entry is None:
                            raise
                        # A validated command ID owns this decision even if a
                        # future configuration would make the same patch valid.
                        status = 409 if isinstance(exc, policy.PolicyConflict) else 400
                        entry.result = {"rejected": str(exc), "status": status}
                        return policy.PolicyReceipt(
                            current.version, rejection=str(exc), rejection_status=status
                        )
                if current is not None:
                    receipt = await policy.apply_policy_update(
                        session, values, entry, current=current
                    )
                    interval = (
                        policy.parse_policy(values).push_target_interval_seconds
                        if "push_target_interval_seconds" in values
                        else current.push_target_interval_seconds
                    )
                    values = {**values, policy.VERSION_KEY: str(receipt.version)}

                    # Retain even a short-lived restriction across coalesced or
                    # failed reloads. Only a fresh successful load can relax it.
                    def committed(_):
                        self.observe_push_policy(
                            receipt.version, receipt.timeout_minutes, interval
                        )

                    event.listen(
                        session.sync_session, "after_commit", committed, once=True
                    )
                # 并发首次保存由数据库按主键裁决，多键写入按固定顺序取锁。
                rows = [{"key": k, "value": v} for k, v in sorted(values.items())]
                dialect = session.get_bind(mapper=SystemSetting).dialect.name
                if dialect in {"mysql", "mariadb"}:
                    stmt = mysql_insert(SystemSetting).values(rows)
                    stmt = stmt.on_duplicate_key_update(
                        value=stmt.inserted.value, updated_at=stmt.inserted.updated_at
                    )
                else:
                    insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
                    stmt = insert(SystemSetting).values(rows)
                    stmt = stmt.on_conflict_do_update(
                        index_elements=[SystemSetting.key],
                        set_={
                            "value": stmt.excluded.value,
                            "updated_at": stmt.excluded.updated_at,
                        },
                        where=SystemSetting.value != stmt.excluded.value,
                    )
                await session.execute(stmt)
        return receipt

    async def _read_bilibili_accounts(self) -> tuple[BilibiliAccount, ...]:
        return load_accounts(
            await self.get_setting("bilibili_accounts_encrypted") or "",
            await self.get_setting("bilibili_cookie_encrypted") or "",
        )

    async def _save_bilibili_accounts(
        self, accounts: tuple[BilibiliAccount, ...]
    ) -> None:
        await self.set_settings(
            {
                "bilibili_accounts_encrypted": encrypt_accounts(accounts),
                # 保留首账号供旧版本、截图与弹幕长连接使用。
                "bilibili_cookie_encrypted": encrypt_value(accounts[0].cookie)
                if accounts
                else "",
            }
        )

    async def upsert_bilibili_account(self, account: BilibiliAccount) -> None:
        async with self._bilibili_accounts_lock:
            accounts = await self._read_bilibili_accounts()
            updated = tuple(
                account if row.uid == account.uid else row for row in accounts
            )
            if not any(row.uid == account.uid for row in accounts):
                updated += (account,)
            await self._save_bilibili_accounts(updated)
        await self.reload()

    async def remove_bilibili_account(self, uid: str | None = None) -> None:
        async with self._bilibili_accounts_lock:
            accounts = await self._read_bilibili_accounts() if uid is not None else ()
            if uid is not None and not any(row.uid == uid for row in accounts):
                raise KeyError(uid)
            await self._save_bilibili_accounts(
                tuple(row for row in accounts if row.uid != uid)
            )
        await self.reload()

    async def upsert_vision_provider(
        self, provider_id: str | None, changes: dict
    ) -> str:
        """Save one AI image vision provider without touching the others."""
        async with self._proxy_lock:
            stored, saved_id = apply_vision_provider(
                await self.get_setting(VISION_PROVIDERS_KEY),
                provider_id,
                changes,
                proxy_ids(await self.get_setting(PROXIES_KEY)),
            )
            await self.set_settings({VISION_PROVIDERS_KEY: stored})
        await self.reload()
        return saved_id

    async def remove_vision_provider(self, provider_id: str) -> None:
        async with self._proxy_lock:
            stored = drop_vision_provider(
                await self.get_setting(VISION_PROVIDERS_KEY), provider_id
            )
            await self.set_settings({VISION_PROVIDERS_KEY: stored})
        await self.reload()

    async def upsert_proxy(self, proxy_id: str | None, changes: dict) -> str:
        """Save one outbound proxy without touching the others."""
        async with self._proxy_lock:
            stored, saved_id = apply_proxy(
                await self.get_setting(PROXIES_KEY), proxy_id, changes
            )
            await self.set_settings({PROXIES_KEY: stored})
        await self.reload()
        return saved_id

    async def remove_proxy(self, proxy_id: str) -> None:
        """Delete an unused proxy; in-use proxies raise ProxyInUseError."""
        async with self._proxy_lock:
            stored = drop_proxy(await self.get_setting(PROXIES_KEY), proxy_id)
            usages = [
                label
                for key, label in FEATURE_PROXY_KEYS.items()
                if (await self.get_setting(key) or "") == proxy_id
            ] + [
                f"视觉模型「{provider.name}」"
                for provider in load_vision_providers(
                    await self.get_setting(VISION_PROVIDERS_KEY)
                )
                if provider.proxy_id == proxy_id
            ]
            if usages:
                raise ProxyInUseError(
                    f"该代理正在被{'、'.join(usages)}使用，"
                    "请先在这些功能中改选其他代理或直接连接"
                )
            await self.set_settings({PROXIES_KEY: stored})
        await self.reload()

    async def set_settings_with_proxy_check(
        self,
        values: dict[str, str],
        *,
        push_command: policy.PolicyUpdate | None = None,
        command_expected: dict | None = None,
    ) -> policy.PolicyReceipt | None:
        """Serialize partial settings updates with other edits and proxy deletion."""
        async with self._proxy_lock:
            return await self.set_settings(
                values,
                push_command=push_command,
                patch=True,
                command_expected=command_expected,
            )

    async def _resolve_settings_patch(
        self, session, values: dict[str, str], command_expected: dict | None = None
    ) -> dict[str, str]:
        selected = {values[key] for key in FEATURE_PROXY_KEYS if values.get(key)}
        commands = values.keys() & COMMAND_KEYS
        if not selected and not commands:
            return values

        # 上一笔写入可能尚未完成热重载，不能使用进程快照合并。
        settings = await self._load_settings(session)
        if selected - proxy_ids(settings[PROXIES_KEY]):
            raise ValueError("所选代理不存在，请刷新页面后重新选择")
        if not commands:
            return values

        current = await self.read_command_settings(session, settings)
        if command_expected is not None:
            _check_command_expectations(current, values, command_expected)
        aliases = current.command_aliases
        prefixes = current.command_extra_prefixes
        resolved = values.copy()
        if "command_aliases" in values:
            aliases = normalize_command_aliases(
                merge_partial_command_aliases(
                    serialize_command_aliases(aliases),
                    json.loads(values["command_aliases"]),
                )
            )
            resolved["command_aliases"] = json.dumps(
                serialize_command_aliases(aliases), ensure_ascii=False
            )
        if "command_extra_prefixes" in values:
            prefixes = normalize_extra_prefixes(
                json.loads(values["command_extra_prefixes"])
            )
            resolved["command_extra_prefixes"] = json.dumps(
                prefixes, ensure_ascii=False
            )
        error = validation_error(aliases, prefixes) or new_rcon_command_conflict(
            aliases, current, prefixes
        )
        if not error and "command_extra_prefixes" in values:
            error = new_rcon_prefix_conflict(current, prefixes)
        if error:
            raise ValueError(error)
        return resolved

    async def read_saved_admin_settings(self) -> tuple[policy.Policy, dict]:
        async with get_session() as session:
            settings = await self._load_settings(session)
        saved = policy.Policy(
            version=settings[policy.VERSION_KEY],
            **{key: settings[key] for key in policy.FIELDS},
        )
        return saved, {
            "command_aliases": serialize_command_aliases(settings["command_aliases"]),
            "command_extra_prefixes": settings["command_extra_prefixes"],
        }

    async def read_command_settings(self, session, settings=None) -> AppConfigSnapshot:
        """Read the command namespace inside the caller's transaction."""
        if settings is None:
            settings = await self._load_settings(session)
        return AppConfigSnapshot(
            command_aliases=settings["command_aliases"],
            command_extra_prefixes=settings["command_extra_prefixes"],
            rust_rcon_bindings=await self._load_rust_rcon_bindings(session),
            rust_rcon_custom_commands=await self._load_rust_rcon_custom_commands(
                session
            ),
        )

    async def _load_settings(self, session) -> dict:
        rows = (await session.scalars(select(SystemSetting))).all()
        raw = {row.key: row.value for row in rows}
        push = policy.parse_policy(raw)
        result: dict = {**push.values(), policy.VERSION_KEY: push.version}

        for key, (default, typ) in SETTING_KEYS.items():
            value = raw.get(key, default)
            if typ is int:
                try:
                    parsed = int(value)
                except ValueError:
                    parsed = int(default)
                if "retention" in key:
                    result[key] = max(0, min(3650, parsed))
                elif key.startswith("dynamic") or key.startswith("x_"):
                    result[key] = max(10, min(3600, parsed))
                elif key == "group_special_title_daily_limit":
                    result[key] = max(0, min(100, parsed))
                elif (
                    key.startswith("rust_checkin_points")
                    or key.startswith("rust_checkin_online_bonus")
                    or key == "rust_steam_bind_bonus_points"
                ):
                    result[key] = max(0, min(MAX_RUST_PLAYER_POINTS, parsed))
                elif key == "rust_checkin_rcon_binding_id":
                    result[key] = max(0, parsed)
                elif key == "ai_image_cache_max_entries":
                    result[key] = max(1, min(CACHE_MAX_ENTRIES_LIMIT, parsed))
                else:
                    result[key] = max(30, min(3600, parsed))
            elif typ is bool:
                result[key] = _parse_bool(value)
            elif typ == "json_list":
                try:
                    parsed = json.loads(value or "[]")
                    if isinstance(parsed, list):
                        result[key] = [str(item) for item in parsed if str(item)]
                    else:
                        result[key] = []
                except json.JSONDecodeError:
                    result[key] = []
            elif typ == "json_object":
                try:
                    parsed = json.loads(value or "{}")
                except json.JSONDecodeError:
                    parsed = {}
                result[key] = normalize_command_aliases(parsed)
            elif typ == "json_prefix_list":
                try:
                    parsed = json.loads(value or "[]")
                except json.JSONDecodeError:
                    parsed = []
                result[key] = normalize_extra_prefixes(parsed)
            elif typ is str and key in MESSAGE_TEMPLATE_KEYS:
                text = (value or default).strip()
                result[key] = text[:500] if text else default
            else:
                result[key] = value

        return result

    async def _prune_dynamic_monitor_states(
        self, session, active_uids: set[str]
    ) -> None:
        """Drop persisted dynamic monitor state for disabled or removed targets."""
        for model in (DynamicTimelineCapture, DynamicMonitorState):
            stmt = delete(model)
            if active_uids:
                stmt = stmt.where(model.uid.not_in(active_uids))
            result = await session.execute(stmt)
            if result.rowcount:
                logger.info(
                    "已清除 {} 条动态监控{}（当前启用目标: {} 个）",
                    result.rowcount,
                    "分页暂存" if model is DynamicTimelineCapture else "持久化状态",
                    len(active_uids),
                )

    async def _prune_live_monitor_states(self, session, polling: set[str]) -> None:
        """Drop persisted live monitor state for disabled or removed targets."""
        # 运行快照会合并同号房间，不能据此清掉其余原始编号的历史状态。
        active = select(LiveTarget.room_id).where(LiveTarget.enabled.is_(True))
        stmt = delete(LiveMonitorState).where(
            LiveMonitorState.room_id.not_in(active),
            LiveMonitorState.room_id.not_in(polling),
        )
        result = await session.execute(stmt)
        deleted = result.rowcount or 0
        if deleted:
            logger.info("已清除 {} 条直播监控持久化状态", deleted)

    async def _prune_x_monitor_states(
        self, session, active_usernames: set[str]
    ) -> None:
        """Drop persisted X monitor state for disabled or removed targets."""
        for model in (XTimelineCapture, XMonitorState):
            stmt = delete(model)
            if active_usernames:
                stmt = stmt.where(model.username.not_in(active_usernames))
            result = await session.execute(stmt)
            if result.rowcount:
                logger.info(
                    "已清除 {} 条 X 监控{}（当前启用目标: {} 个）",
                    result.rowcount,
                    "分页暂存" if model is XTimelineCapture else "持久化状态",
                    len(active_usernames),
                )

    async def _load_dynamic_target_data(
        self, session
    ) -> tuple[
        dict[str, list[str]],
        dict[str, list[str]],
        dict[str, list[str]],
        dict[str, list[str]],
        dict[str, bool],
    ]:
        """One query for all dynamic targets; derive monitor/subscription mappings."""
        stmt = select(DynamicTarget).options(
            selectinload(DynamicTarget.groups),
            selectinload(DynamicTarget.users),
        )
        targets = (await session.scalars(stmt)).all()
        mapping: dict[str, list[str]] = {}
        user_mapping: dict[str, list[str]] = {}
        subscription_mapping: dict[str, list[str]] = {}
        subscription_user_mapping: dict[str, list[str]] = {}
        at_all: dict[str, bool] = {}
        for target in targets:
            if target.groups:
                subscription_mapping[target.uid] = normalize_target_ids(
                    [g.group_id for g in target.groups]
                )
            if target.users:
                subscription_user_mapping[target.uid] = normalize_target_ids(
                    [u.user_id for u in target.users]
                )
            if not target.enabled:
                continue
            mapping[target.uid] = normalize_target_ids(
                [g.group_id for g in target.groups]
            )
            user_mapping[target.uid] = normalize_target_ids(
                [u.user_id for u in target.users]
            )
            at_all[target.uid] = target.at_all
        return (
            mapping,
            user_mapping,
            subscription_mapping,
            subscription_user_mapping,
            at_all,
        )

    async def _load_live_target_data(
        self, session
    ) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, bool]]:
        """One polling key per room, including receipts from a running session."""
        from shared.push.live_sources import live_sources

        stmt = (
            select(LiveTarget)
            .where(LiveTarget.enabled.is_(True))
            .order_by(LiveTarget.id)
            .options(
                selectinload(LiveTarget.groups),
                joinedload(LiveTarget.users),
            )
        )
        targets = (await session.scalars(stmt)).unique().all()
        mapping: dict[str, list[str]] = {}
        user_mapping: dict[str, list[str]] = {}
        at_all: dict[str, bool] = {}
        sources = await live_sources(session, (target.room_id for target in targets))
        invalid = 0
        for target in targets:
            number = live_room_number(target.room_id)
            if number is None:
                invalid += 1
                continue
            source = sources[number]
            groups = mapping.setdefault(source, [])
            users = user_mapping.setdefault(source, [])
            # 仅当有群的映射都开启时才 @全体，避免扩大提醒范围。
            if target.groups:
                at_all[source] = target.at_all and (not groups or at_all[source])
            else:
                at_all.setdefault(source, target.at_all)
            groups.extend(g.group_id for g in target.groups)
            users.extend(u.user_id for u in target.users)
        for source in mapping:
            mapping[source] = normalize_target_ids(mapping[source])
            user_mapping[source] = normalize_target_ids(user_mapping[source])
        if invalid:
            logger.warning("已跳过 {} 条无效的直播房间号配置，请在管理端修正", invalid)
        return mapping, user_mapping, at_all

    async def _load_x_target_data(
        self, session
    ) -> tuple[
        dict[str, list[str]],
        dict[str, list[str]],
        dict[str, bool],
        dict[str, str],
        dict[str, str],
    ]:
        """One query for enabled X targets; derive monitor mappings and profile cache."""
        stmt = (
            select(XTarget)
            .where(XTarget.enabled.is_(True))
            .options(
                selectinload(XTarget.groups),
                selectinload(XTarget.users),
            )
        )
        targets = (await session.scalars(stmt)).all()
        mapping: dict[str, list[str]] = {}
        user_mapping: dict[str, list[str]] = {}
        at_all: dict[str, bool] = {}
        x_user_ids: dict[str, str] = {}
        x_display_names: dict[str, str] = {}
        for target in targets:
            username = (target.username or "").strip().lstrip("@").strip().lower()
            if not username:
                continue
            mapping[username] = normalize_target_ids(
                [g.group_id for g in target.groups]
            )
            user_mapping[username] = normalize_target_ids(
                [u.user_id for u in target.users]
            )
            at_all[username] = target.at_all
            if target.user_id:
                x_user_ids[username] = str(target.user_id).strip()
            if target.name and target.name.strip():
                x_display_names[username] = target.name.strip()
        return mapping, user_mapping, at_all, x_user_ids, x_display_names

    async def _load_link_parser_group_policies(
        self, session
    ) -> dict[str, LinkParserGroupPolicyRecord]:
        rows = (await session.scalars(select(LinkParserGroupPolicy))).all()
        return {
            row.group_id: LinkParserGroupPolicyRecord(
                group_id=row.group_id,
                video_enabled=row.video_enabled,
                live_enabled=row.live_enabled,
                dynamic_enabled=row.dynamic_enabled,
                send_video_enabled=row.send_video_enabled,
            )
            for row in rows
        }

    async def _load_link_parser_user_policies(
        self, session
    ) -> dict[str, LinkParserUserPolicyRecord]:
        rows = (await session.scalars(select(LinkParserUserPolicy))).all()
        return {
            row.user_id: LinkParserUserPolicyRecord(
                user_id=row.user_id,
                video_enabled=row.video_enabled,
                live_enabled=row.live_enabled,
                dynamic_enabled=row.dynamic_enabled,
                send_video_enabled=row.send_video_enabled,
                name=row.name,
            )
            for row in rows
        }

    async def _load_douyin_link_parser_group_policies(
        self, session
    ) -> dict[str, DouyinLinkParserGroupPolicyRecord]:
        rows = (await session.scalars(select(DouyinLinkParserGroupPolicy))).all()
        return {
            row.group_id: DouyinLinkParserGroupPolicyRecord(
                group_id=row.group_id,
                enabled=row.enabled,
            )
            for row in rows
        }

    async def _load_douyin_link_parser_user_policies(
        self, session
    ) -> dict[str, DouyinLinkParserUserPolicyRecord]:
        rows = (await session.scalars(select(DouyinLinkParserUserPolicy))).all()
        return {
            row.user_id: DouyinLinkParserUserPolicyRecord(
                user_id=row.user_id,
                enabled=row.enabled,
                name=row.name,
            )
            for row in rows
        }

    async def _load_x_link_parser_group_policies(
        self, session
    ) -> dict[str, XLinkParserGroupPolicyRecord]:
        rows = (await session.scalars(select(XLinkParserGroupPolicy))).all()
        return {
            row.group_id: XLinkParserGroupPolicyRecord(
                group_id=row.group_id,
                enabled=row.enabled,
            )
            for row in rows
        }

    async def _load_x_link_parser_user_policies(
        self, session
    ) -> dict[str, XLinkParserUserPolicyRecord]:
        rows = (await session.scalars(select(XLinkParserUserPolicy))).all()
        return {
            row.user_id: XLinkParserUserPolicyRecord(
                user_id=row.user_id,
                enabled=row.enabled,
                name=row.name,
            )
            for row in rows
        }

    async def _load_rust_rcon_bindings(self, session) -> list[RustRconBindingRecord]:
        stmt = (
            select(RustRconBinding)
            .options(selectinload(RustRconBinding.allowed_users))
            .order_by(RustRconBinding.id)
        )
        rows = (await session.scalars(stmt)).all()
        bindings: list[RustRconBindingRecord] = []
        for row in rows:
            password = ""
            if row.password_encrypted:
                try:
                    password = decrypt_value(row.password_encrypted)
                except ValueError as exc:
                    logger.error("Rust RCON 绑定 {} 密码解密失败: {}", row.alias, exc)
            allowed_qq_ids = tuple(
                sorted(
                    {str(item.user_id) for item in row.allowed_users},
                    key=lambda value: (not value.isdigit(), value),
                )
            )
            bindings.append(
                RustRconBindingRecord(
                    id=row.id,
                    alias=row.alias,
                    host=row.host,
                    port=row.port,
                    password=password,
                    enabled=row.enabled,
                    name=row.name,
                    allowed_qq_ids=allowed_qq_ids,
                )
            )
        return bindings

    async def _load_rust_rcon_custom_commands(
        self, session
    ) -> list[RustRconCustomCommandRecord]:
        stmt = (
            select(RustRconCustomCommand)
            .options(selectinload(RustRconCustomCommand.allowed_users))
            .order_by(RustRconCustomCommand.id)
        )
        rows = (await session.scalars(stmt)).all()
        return [
            RustRconCustomCommandRecord(
                id=row.id,
                name=row.name,
                template=row.template,
                binding_id=row.binding_id,
                enabled=row.enabled,
                allowed_qq_ids=tuple(
                    sorted(
                        {str(item.user_id) for item in row.allowed_users},
                        key=lambda value: (not value.isdigit(), value),
                    )
                ),
            )
            for row in rows
        ]

    async def _load_rust_rcon_group_policies(
        self, session
    ) -> dict[str, RustRconGroupPolicyRecord]:
        rows = (await session.scalars(select(RustRconGroupPolicy))).all()
        return {
            row.group_id: RustRconGroupPolicyRecord(
                group_id=row.group_id,
                enabled=row.enabled,
            )
            for row in rows
        }

    async def _load_rust_rcon_user_policies(
        self, session
    ) -> dict[str, RustRconUserPolicyRecord]:
        rows = (await session.scalars(select(RustRconUserPolicy))).all()
        return {
            row.user_id: RustRconUserPolicyRecord(
                user_id=row.user_id,
                enabled=row.enabled,
                name=row.name,
            )
            for row in rows
        }

    async def upsert_rust_rcon_group_policy(
        self, group_id: str, *, enabled: bool
    ) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(RustRconGroupPolicy, gid)
                if row:
                    row.enabled = enabled
                else:
                    session.add(RustRconGroupPolicy(group_id=gid, enabled=enabled))

    async def delete_rust_rcon_group_policy(self, group_id: str) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(RustRconGroupPolicy, gid)
                if row:
                    await session.delete(row)

    async def upsert_rust_rcon_user_policy(
        self,
        user_id: str,
        *,
        enabled: bool,
        name: str | None = None,
    ) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(RustRconUserPolicy, uid)
                if row:
                    row.enabled = enabled
                    row.name = name
                else:
                    session.add(
                        RustRconUserPolicy(user_id=uid, enabled=enabled, name=name)
                    )

    async def delete_rust_rcon_user_policy(self, user_id: str) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(RustRconUserPolicy, uid)
                if row:
                    await session.delete(row)

    async def upsert_link_parser_group_policy(
        self,
        group_id: str,
        *,
        video_enabled: bool,
        live_enabled: bool,
        dynamic_enabled: bool,
        send_video_enabled: bool,
    ) -> None:
        from shared.config.link_parser_policy import normalize_link_parser_flags

        video, live, dynamic, send = normalize_link_parser_flags(
            video_enabled=video_enabled,
            live_enabled=live_enabled,
            dynamic_enabled=dynamic_enabled,
            send_video_enabled=send_video_enabled,
        )
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(LinkParserGroupPolicy, gid)
                if row:
                    row.video_enabled = video
                    row.live_enabled = live
                    row.dynamic_enabled = dynamic
                    row.send_video_enabled = send
                else:
                    session.add(
                        LinkParserGroupPolicy(
                            group_id=gid,
                            video_enabled=video,
                            live_enabled=live,
                            dynamic_enabled=dynamic,
                            send_video_enabled=send,
                        )
                    )

    async def delete_link_parser_group_policy(self, group_id: str) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(LinkParserGroupPolicy, gid)
                if row:
                    await session.delete(row)

    async def upsert_link_parser_user_policy(
        self,
        user_id: str,
        *,
        video_enabled: bool,
        live_enabled: bool,
        dynamic_enabled: bool,
        send_video_enabled: bool,
        name: str | None = None,
    ) -> None:
        from shared.config.link_parser_policy import normalize_link_parser_flags

        video, live, dynamic, send = normalize_link_parser_flags(
            video_enabled=video_enabled,
            live_enabled=live_enabled,
            dynamic_enabled=dynamic_enabled,
            send_video_enabled=send_video_enabled,
        )
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(LinkParserUserPolicy, uid)
                if row:
                    row.video_enabled = video
                    row.live_enabled = live
                    row.dynamic_enabled = dynamic
                    row.send_video_enabled = send
                    row.name = name
                else:
                    session.add(
                        LinkParserUserPolicy(
                            user_id=uid,
                            name=name,
                            video_enabled=video,
                            live_enabled=live,
                            dynamic_enabled=dynamic,
                            send_video_enabled=send,
                        )
                    )

    async def delete_link_parser_user_policy(self, user_id: str) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(LinkParserUserPolicy, uid)
                if row:
                    await session.delete(row)

    async def upsert_douyin_link_parser_group_policy(
        self,
        group_id: str,
        *,
        enabled: bool,
    ) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(DouyinLinkParserGroupPolicy, gid)
                if row:
                    row.enabled = enabled
                else:
                    session.add(
                        DouyinLinkParserGroupPolicy(group_id=gid, enabled=enabled)
                    )

    async def delete_douyin_link_parser_group_policy(self, group_id: str) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(DouyinLinkParserGroupPolicy, gid)
                if row:
                    await session.delete(row)

    async def upsert_douyin_link_parser_user_policy(
        self,
        user_id: str,
        *,
        enabled: bool,
        name: str | None = None,
    ) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(DouyinLinkParserUserPolicy, uid)
                if row:
                    row.enabled = enabled
                    row.name = name
                else:
                    session.add(
                        DouyinLinkParserUserPolicy(
                            user_id=uid,
                            name=name,
                            enabled=enabled,
                        )
                    )

    async def delete_douyin_link_parser_user_policy(self, user_id: str) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(DouyinLinkParserUserPolicy, uid)
                if row:
                    await session.delete(row)

    async def upsert_x_link_parser_group_policy(
        self,
        group_id: str,
        *,
        enabled: bool,
    ) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(XLinkParserGroupPolicy, gid)
                if row:
                    row.enabled = enabled
                else:
                    session.add(XLinkParserGroupPolicy(group_id=gid, enabled=enabled))

    async def delete_x_link_parser_group_policy(self, group_id: str) -> None:
        gid = str(group_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(XLinkParserGroupPolicy, gid)
                if row:
                    await session.delete(row)

    async def upsert_x_link_parser_user_policy(
        self,
        user_id: str,
        *,
        enabled: bool,
        name: str | None = None,
    ) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(XLinkParserUserPolicy, uid)
                if row:
                    row.enabled = enabled
                    row.name = name
                else:
                    session.add(
                        XLinkParserUserPolicy(
                            user_id=uid,
                            name=name,
                            enabled=enabled,
                        )
                    )

    async def delete_x_link_parser_user_policy(self, user_id: str) -> None:
        uid = str(user_id).strip()
        async with get_session() as session:
            async with session.begin():
                row = await session.get(XLinkParserUserPolicy, uid)
                if row:
                    await session.delete(row)

    def settings_for_api(self) -> dict:
        """Settings dict for API (cookie masked, never plaintext)."""
        from shared.security.crypto import mask_secret

        snap = self._snapshot
        masked = mask_secret(snap.bilibili_cookie) if snap.bilibili_cookie else ""
        douyin_masked = mask_secret(snap.douyin_cookie) if snap.douyin_cookie else ""
        x_bearer_masked = mask_secret(snap.x_api_bearer) if snap.x_api_bearer else ""
        dt = snap.dynamic_message_templates
        lt = snap.live_message_templates
        link = snap.link_message_templates
        douyin_link = snap.douyin_link_message_templates
        x_link = snap.x_link_message_templates
        xt = snap.x_message_templates
        return {
            "log_level": snap.log_level,
            "log_file_level": snap.log_file_level,
            "dynamic_monitor_interval": snap.dynamic_monitor_interval,
            "dynamic_monitor_use_stagger": snap.dynamic_monitor_use_stagger,
            "dynamic_enable_screenshot": snap.dynamic_enable_screenshot,
            "dynamic_image_mode": snap.dynamic_image_mode,
            "dynamic_card_color_source": snap.dynamic_card_color_source,
            "dynamic_template_push": dt.push,
            "dynamic_template_pinned": dt.pinned,
            "dynamic_template_query_latest": dt.query_latest,
            "dynamic_template_query_pinned": dt.query_pinned,
            "dynamic_template_extract": dt.extract,
            "dynamic_template_extract_empty": dt.extract_empty,
            "dynamic_template_extract_failed": dt.extract_failed,
            "dynamic_template_extract_image_label": dt.extract_image_label,
            "live_monitor_interval": snap.live_monitor_interval,
            "live_monitor_include_info": snap.live_monitor_include_info,
            "live_monitor_use_websocket": snap.live_monitor_use_websocket,
            "live_template_start": lt.start,
            "live_template_end": lt.end,
            "link_template_video": link.video,
            "link_template_live": link.live,
            "link_template_douyin": douyin_link.video,
            "link_template_x": x_link.tweet,
            "bilibili_cookie": {
                "configured": snap.bilibili_cookie_set,
                "preview": masked or None,
            },
            "douyin_cookie": {
                "configured": snap.douyin_cookie_set,
                "preview": douyin_masked or None,
            },
            "status_check_allowed_qq": snap.status_check_allowed_qq,
            "nonebot_superusers": snap.nonebot_superusers,
            "command_aliases": serialize_command_aliases(snap.command_aliases)
            if snap.command_aliases
            else serialize_command_aliases(normalize_command_aliases({})),
            "command_extra_prefixes": list(snap.command_extra_prefixes),
            "command_prefixes": sorted(command_prefixes()),
            "link_parser_shared_media_dir": snap.link_parser_shared_media_dir,
            "link_parser_shared_media_dir_default": str(default_shared_media_dir()),
            "link_parser_shared_media_dir_resolved": str(
                resolve_shared_media_dir(snap.link_parser_shared_media_dir)
            ),
            "x_monitor_interval": snap.x_monitor_interval,
            "x_monitor_use_stagger": snap.x_monitor_use_stagger,
            "x_template_push": xt.push,
            "x_api_bearer": {
                "configured": snap.x_api_bearer_set,
                "preview": x_bearer_masked or None,
            },
            "ai_image_openai_api_key": {
                "configured": snap.ai_image_openai_api_key_set,
                "preview": None,
            },
            "ai_image_local_c2pa_enabled": snap.ai_image_local_c2pa_enabled,
            "ai_image_openai_c2pa_enabled": snap.ai_image_openai_c2pa_enabled,
            "ai_image_openai_synthid_enabled": snap.ai_image_openai_synthid_enabled,
            "ai_image_cache_enabled": snap.ai_image_cache_enabled,
            "ai_image_cache_max_entries": snap.ai_image_cache_max_entries,
            "ai_image_vision_enabled": snap.ai_image_vision_enabled,
            "ai_image_vision_providers": vision_providers_for_api(
                snap.ai_image_vision_providers
            ),
            "proxies": proxies_for_api(snap.proxies),
            "x_proxy_id": snap.x_proxy_id,
            "ai_image_openai_proxy_id": snap.ai_image_openai_proxy_id,
            "official_qq": {
                "app_id": snap.official_qq_app_id,
                "secret": {
                    "configured": snap.official_qq_app_secret_set,
                    "preview": None,
                },
                "is_sandbox": False,
                "use_websocket": snap.official_qq_use_websocket,
            },
            "push_target_interval_seconds": snap.push_target_interval_seconds,
            "push_auto_rate_limit_enabled": snap.push_auto_rate_limit_enabled,
            "dynamic_online_push_timeout_minutes": (
                snap.dynamic_online_push_timeout_minutes
            ),
        }


def get_config_service() -> ConfigService:
    return ConfigService.get_instance()
