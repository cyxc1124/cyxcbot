"""Dataclass snapshots for hot-reloadable configuration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

from shared.bilibili.accounts import BilibiliAccount
from shared.config.ai_image import CACHE_MAX_ENTRIES_DEFAULT, VisionProviderRecord
from shared.config.command_aliases import DEFAULT_EXTRA_PREFIXES, CommandAliasEntry
from shared.config.douyin_link_parser_policy import (
    DouyinLinkParserGroupPolicyRecord,
    DouyinLinkParserUserPolicyRecord,
)
from shared.config.link_parser_policy import (
    LinkParserGroupPolicyRecord,
    LinkParserUserPolicyRecord,
)
from shared.config.message_templates import (
    DouyinLinkMessageTemplates,
    DynamicMessageTemplates,
    LinkMessageTemplates,
    LiveMessageTemplates,
    XLinkMessageTemplates,
    XMessageTemplates,
)
from shared.config.proxies import ProxyRecord, resolve_proxy
from shared.config.proxy import ProxyConfig
from shared.config.rust_rcon import RustRconBindingRecord
from shared.config.rust_rcon_custom import RustRconCustomCommandRecord
from shared.config.rust_rcon_policy import (
    RustRconGroupPolicyRecord,
    RustRconUserPolicyRecord,
)
from shared.config.x_link_parser_policy import (
    XLinkParserGroupPolicyRecord,
    XLinkParserUserPolicyRecord,
)
from shared.logging.levels import LogLevel


class MessagePolicyConflict(Exception):
    """The message allowlist changed after the caller loaded it."""


@dataclass
class AppConfigSnapshot:
    """Full application configuration snapshot loaded from DB."""

    log_level: LogLevel = "INFO"
    log_file_level: LogLevel = "INFO"
    dynamic_monitor_mapping: Dict[str, List[str]] = field(default_factory=dict)
    dynamic_monitor_user_mapping: Dict[str, List[str]] = field(default_factory=dict)
    dynamic_subscription_mapping: Dict[str, List[str]] = field(default_factory=dict)
    dynamic_subscription_user_mapping: Dict[str, List[str]] = field(
        default_factory=dict
    )
    dynamic_at_all: Dict[str, bool] = field(default_factory=dict)
    dynamic_monitor_interval: int = 30
    dynamic_monitor_use_stagger: bool = True
    dynamic_enable_screenshot: bool = True
    dynamic_image_mode: str = "screenshot"
    dynamic_card_color_source: str = "avatar"
    dynamic_message_templates: DynamicMessageTemplates = field(
        default_factory=DynamicMessageTemplates
    )
    live_monitor_mapping: Dict[str, List[str]] = field(default_factory=dict)
    live_monitor_user_mapping: Dict[str, List[str]] = field(default_factory=dict)
    live_at_all: Dict[str, bool] = field(default_factory=dict)
    live_monitor_interval: int = 60
    live_monitor_include_info: bool = True
    live_monitor_use_websocket: bool = True
    live_message_templates: LiveMessageTemplates = field(
        default_factory=LiveMessageTemplates
    )
    link_message_templates: LinkMessageTemplates = field(
        default_factory=LinkMessageTemplates
    )
    douyin_link_message_templates: DouyinLinkMessageTemplates = field(
        default_factory=DouyinLinkMessageTemplates
    )
    x_link_message_templates: XLinkMessageTemplates = field(
        default_factory=XLinkMessageTemplates
    )
    bilibili_cookie: str = ""
    bilibili_cookie_set: bool = False
    bilibili_accounts_unreadable: bool = False
    bilibili_accounts: tuple[BilibiliAccount, ...] = ()
    douyin_cookie: str = ""
    douyin_cookie_set: bool = False
    message_group_restrict: bool = True
    message_group_revision: int = 0
    message_enabled_group_ids: List[str] = field(default_factory=list)
    message_private_restrict: bool = True
    message_private_revision: int = 0
    message_enabled_user_ids: List[str] = field(default_factory=list)
    status_check_group_restrict: bool = True
    status_check_group_revision: int = 0
    status_check_enabled_group_ids: List[str] = field(default_factory=list)
    status_check_private_restrict: bool = True
    status_check_private_revision: int = 0
    status_check_enabled_user_ids: List[str] = field(default_factory=list)
    status_check_show_detailed: bool = True
    status_check_show_uptime: bool = True
    status_check_show_memory: bool = True
    status_check_allowed_qq: List[str] = field(default_factory=list)
    group_special_title_restrict: bool = True
    group_special_title_enabled_group_ids: List[str] = field(default_factory=list)
    group_special_title_daily_limit: int = 10
    nonebot_superusers: List[str] = field(default_factory=list)
    link_parser_group_policies: Dict[str, LinkParserGroupPolicyRecord] = field(
        default_factory=dict
    )
    link_parser_user_policies: Dict[str, LinkParserUserPolicyRecord] = field(
        default_factory=dict
    )
    douyin_link_parser_group_policies: Dict[str, DouyinLinkParserGroupPolicyRecord] = (
        field(default_factory=dict)
    )
    douyin_link_parser_user_policies: Dict[str, DouyinLinkParserUserPolicyRecord] = (
        field(default_factory=dict)
    )
    x_link_parser_group_policies: Dict[str, XLinkParserGroupPolicyRecord] = field(
        default_factory=dict
    )
    x_link_parser_user_policies: Dict[str, XLinkParserUserPolicyRecord] = field(
        default_factory=dict
    )
    command_aliases: Dict[str, CommandAliasEntry] = field(default_factory=dict)
    command_extra_prefixes: List[str] = field(
        default_factory=lambda: list(DEFAULT_EXTRA_PREFIXES)
    )
    rust_rcon_bindings: List[RustRconBindingRecord] = field(default_factory=list)
    rust_rcon_custom_commands: List[RustRconCustomCommandRecord] = field(
        default_factory=list
    )
    rust_rcon_group_policies: Dict[str, RustRconGroupPolicyRecord] = field(
        default_factory=dict
    )
    rust_rcon_user_policies: Dict[str, RustRconUserPolicyRecord] = field(
        default_factory=dict
    )
    rust_checkin_points_min: int = 1
    rust_checkin_points_max: int = 10
    rust_checkin_online_bonus_points: int = 50
    rust_steam_bind_bonus_points: int = 200
    rust_checkin_rcon_binding_id: int = 0
    # B 站链接解析发视频：与协议端共享的目录（空=平台默认）
    link_parser_shared_media_dir: str = ""
    x_monitor_mapping: Dict[str, List[str]] = field(default_factory=dict)
    x_monitor_user_mapping: Dict[str, List[str]] = field(default_factory=dict)
    x_at_all: Dict[str, bool] = field(default_factory=dict)
    # username -> X numeric user id / display name（来自 XTarget，避免轮询重复查用户）
    x_user_ids: Dict[str, str] = field(default_factory=dict)
    x_display_names: Dict[str, str] = field(default_factory=dict)
    x_monitor_interval: int = 120
    x_monitor_use_stagger: bool = True
    x_message_templates: XMessageTemplates = field(default_factory=XMessageTemplates)
    x_api_bearer: str = ""
    x_api_bearer_set: bool = False
    ai_image_openai_api_key: str = field(default="", repr=False)
    ai_image_openai_api_key_set: bool = False
    ai_image_local_c2pa_enabled: bool = True
    ai_image_openai_c2pa_enabled: bool = True
    ai_image_openai_synthid_enabled: bool = True
    ai_image_cache_enabled: bool = True
    ai_image_cache_max_entries: int = CACHE_MAX_ENTRIES_DEFAULT
    # 视觉模型总开关；关闭时不调用任何模型，各模型自己的 enabled 保留。
    ai_image_vision_enabled: bool = True
    ai_image_vision_providers: tuple[VisionProviderRecord, ...] = ()
    proxies: tuple[ProxyRecord, ...] = ()
    # 各功能选用的代理 id（空=直接连接），x_proxy 等为按 id 解析后的结果。
    x_proxy_id: str = ""
    x_proxy: ProxyConfig = field(default_factory=ProxyConfig)
    ai_image_openai_proxy_id: str = ""
    ai_image_openai_proxy: ProxyConfig = field(default_factory=ProxyConfig)
    official_qq_app_id: str = ""
    official_qq_app_secret: str = ""
    official_qq_app_secret_set: bool = False
    official_qq_is_sandbox: bool = False
    official_qq_use_websocket: bool = False
    push_target_interval_seconds: int = 15
    push_auto_rate_limit_enabled: bool = False
    dynamic_online_push_timeout_minutes: int = 0

    @property
    def unreadable_credentials(self) -> tuple[str, ...]:
        """只按类别汇总当前快照的读取失败，不携带凭据、别名或代理地址。"""
        checks = (
            ("B 站账号", self.bilibili_accounts_unreadable),
            ("抖音 Cookie", self.douyin_cookie_set and not self.douyin_cookie),
            ("X Bearer Token", self.x_api_bearer_set and not self.x_api_bearer),
            (
                "官方 QQ AppSecret",
                self.official_qq_app_secret_set and not self.official_qq_app_secret,
            ),
            (
                "OpenAI API Key",
                self.ai_image_openai_api_key_set and not self.ai_image_openai_api_key,
            ),
            ("代理密码", any(row.password_unreadable for row in self.proxies)),
            (
                "视觉模型 API Key",
                any(row.api_key_unreadable for row in self.ai_image_vision_providers),
            ),
            (
                "Rust RCON 密码",
                any(row.password_unreadable for row in self.rust_rcon_bindings),
            ),
        )
        return tuple(name for name, failed in checks if failed)

    def proxy(self, proxy_id: str) -> ProxyConfig:
        """Resolve a proxy id chosen by a feature; empty or unknown ids connect directly."""
        return resolve_proxy(self.proxies, proxy_id)
