"""Configurable trigger words for user-invoked commands (Web Admin: 设置 → 命令).

Each command has a stable ``command_id`` and a full list of trigger words
(seeded from :data:`COMMAND_DEFAULTS`, freely editable/removable by the
admin) plus an ``enabled`` flag. Matching mirrors the conventions already
used by ``dynamic_monitor``/``video_monitor``: bare text, the deployment's
configured ``COMMAND_START`` prefix (see ``env.example``), a few extra
convenience prefixes (默认 ``!``/``。``/``.``/``#``，可在 Web Admin → 设置 →
命令 中自定义), or ``@机器人`` + text. All prefix-aware commands (including
``#提取``/``#头衔`` style ones) share the same :func:`command_prefixes`
resolution, so changing either ``COMMAND_START`` or the convenience prefixes
affects every command consistently.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Dict, List

from nonebot.params import Depends

if TYPE_CHECKING:
    from shared.config.types import AppConfigSnapshot


# 额外“习惯性”前缀的出厂默认值：与 NoneBot 的 COMMAND_START 无关，
# 可在 Web Admin → 设置 → 命令 中自定义（见 normalize_extra_prefixes）。
DEFAULT_EXTRA_PREFIXES = ("!", "。", ".", "#")

MAX_TRIGGER_LENGTH = 32
MAX_TRIGGERS_PER_COMMAND = 20
MAX_EXTRA_PREFIX_LENGTH = 4
MAX_EXTRA_PREFIXES = 10

# 这两条命令使用带前缀的自定义正则，不能裸触发。
_PREFIX_REQUIRED_COMMANDS = frozenset({"dynamic_extract", "group_special_title"})

COMMAND_DEFAULTS: Dict[str, List[str]] = {
    "status": ["status", "状态", "运行状态"],
    "live_status": ["直播状态", "查直播", "live"],
    "live_monitor_list": ["监控列表", "直播监控列表"],
    "dynamic_query_latest": ["最新动态"],
    "dynamic_query_pinned": ["置顶动态"],
    "video_query_latest": ["最新视频", "最新投稿"],
    "dynamic_extract": ["提取", "获取"],
    "group_special_title": ["头衔"],
    "rust_player_bind": ["绑定"],
    "rust_player_checkin": ["签到"],
    "rust_player_points": ["我的积分", "积分"],
    "rust_player_shop_list": ["商品列表"],
    "rust_player_shop_redeem": ["兑换商品"],
    # 该命令匹配时不区分英文大小写，默认无需列出 AI吗 等变体。
    "ai_image_detect": ["ai吗？", "ai吗?", "ai吗"],
}

COMMAND_LABELS: Dict[str, str] = {
    "status": "运行状态查询",
    "live_status": "直播状态查询",
    "live_monitor_list": "直播监控列表",
    "dynamic_query_latest": "最新动态查询",
    "dynamic_query_pinned": "置顶动态查询",
    "video_query_latest": "最新投稿查询",
    "dynamic_extract": "动态图片提取",
    "group_special_title": "群头衔设置",
    "rust_player_bind": "Rust SteamID 绑定",
    "rust_player_checkin": "Rust 群签到",
    "rust_player_points": "Rust 积分查询",
    "rust_player_shop_list": "Rust 商品列表",
    "rust_player_shop_redeem": "Rust 商品兑换",
    "ai_image_detect": "AI 图片检测",
}


@dataclass
class CommandAliasEntry:
    """Resolved trigger config for one command."""

    enabled: bool = True
    triggers: List[str] = field(default_factory=list)


def default_entry(command_id: str) -> CommandAliasEntry:
    return CommandAliasEntry(
        enabled=True, triggers=list(COMMAND_DEFAULTS.get(command_id, []))
    )


def default_config() -> Dict[str, CommandAliasEntry]:
    return {command_id: default_entry(command_id) for command_id in COMMAND_DEFAULTS}


def _clean_triggers(raw: object) -> List[str]:
    if not isinstance(raw, list):
        return []
    cleaned: List[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip()
        if not text or len(text) > MAX_TRIGGER_LENGTH or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
        if len(cleaned) >= MAX_TRIGGERS_PER_COMMAND:
            break
    return cleaned


def normalize_extra_prefixes(raw: object) -> List[str]:
    """Clean/dedup a persisted/API prefix list; malformed input yields ``[]``.

    Unlike triggers, an explicitly empty list is a valid choice (no
    convenience prefixes) and is *not* coerced back to
    :data:`DEFAULT_EXTRA_PREFIXES` — callers seed a fresh DB with the
    defaults so "never configured" and "explicitly emptied" stay distinct.
    """
    if not isinstance(raw, list):
        return []
    cleaned: List[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip()
        if not text or len(text) > MAX_EXTRA_PREFIX_LENGTH or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
        if len(cleaned) >= MAX_EXTRA_PREFIXES:
            break
    return cleaned


def normalize_command_aliases(raw: object) -> Dict[str, CommandAliasEntry]:
    """Parse persisted/API JSON into a full mapping covering every known command.

    Unknown ids are dropped; missing/malformed ids fall back to defaults.
    """
    data = raw if isinstance(raw, dict) else {}
    result: Dict[str, CommandAliasEntry] = {}
    for command_id in COMMAND_DEFAULTS:
        entry_raw = data.get(command_id)
        if isinstance(entry_raw, dict):
            enabled = bool(entry_raw.get("enabled", True))
            triggers = _clean_triggers(entry_raw.get("triggers"))
            result[command_id] = CommandAliasEntry(enabled=enabled, triggers=triggers)
        else:
            result[command_id] = default_entry(command_id)
    return result


def serialize_command_aliases(config: Dict[str, CommandAliasEntry]) -> dict:
    """Plain-dict form for JSON storage / API responses."""
    return {
        command_id: {"enabled": entry.enabled, "triggers": list(entry.triggers)}
        for command_id, entry in config.items()
    }


def merge_partial_command_aliases(current: dict, patch: Dict[str, dict]) -> dict:
    """Merge a partial PATCH onto the currently persisted raw config, per command.

    *patch* values must contain only the fields the client actually sent for
    that command (e.g. via Pydantic's ``model_dump(exclude_unset=True)``) —
    this only merges dicts, it does not filter out unset/defaulted fields.
    Without this, patching just ``enabled`` (or just ``triggers``) for one
    command would have the other field's Pydantic default (``triggers=[]``/
    ``enabled=True``) blow away the current value before normalization.
    """
    merged = dict(current)
    for command_id, partial_entry in patch.items():
        merged[command_id] = {**merged.get(command_id, {}), **partial_entry}
    return merged


class _CommandDispatch:
    """Pin only the command matching snapshot on first use."""

    def __init__(self) -> None:
        self._snapshot: AppConfigSnapshot | None = None

    def resolve(self, current: AppConfigSnapshot) -> AppConfigSnapshot:
        if self._snapshot is None:
            self._snapshot = current
        return self._snapshot


async def _new_dispatch() -> _CommandDispatch:
    return _CommandDispatch()


# NoneBot 的依赖缓存跨规则和处理器共享，生命周期恰好是一次 handle_event。
# 只固定命令归属，执行前的权限与业务检查仍读取当时的配置。
CommandDispatch = Annotated[_CommandDispatch | None, Depends(_new_dispatch)]


def handler_dispatch(
    bot: object, event: object, dispatch: CommandDispatch
) -> _CommandDispatch:
    """A direct handler call has no NoneBot dependency cache. Scope it to the event."""
    if dispatch is not None:
        return dispatch
    cached = getattr(event, "_command_dispatch", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] is bot:
        return cached[1]
    current = _CommandDispatch()
    try:
        setattr(event, "_command_dispatch", (bot, current))
    except AttributeError, TypeError, ValueError:
        pass
    return current


async def handler_aliases(
    snapshot: AppConfigSnapshot, bot: object, event: object, dispatch: CommandDispatch
) -> Dict[str, CommandAliasEntry]:
    return await command_aliases_for_event(
        snapshot, bot, event, handler_dispatch(bot, event, dispatch)
    )


_EVENT_CACHE_ATTR = "_command_aliases_cache"


class _EventAliases(dict[str, CommandAliasEntry]):
    """Keep the prefix set from the same snapshot as the event's scoped aliases."""

    def __init__(self, aliases, prefixes: frozenset[str]):
        super().__init__(aliases)
        self.prefixes = prefixes


def event_prefixes(config, prefixes: frozenset[str] | None) -> frozenset[str] | None:
    if prefixes is None and isinstance(config, _EventAliases):
        return config.prefixes
    return prefixes


async def command_aliases_for_event(
    snapshot: AppConfigSnapshot,
    bot: object,
    event: object,
    dispatch: CommandDispatch = None,
) -> Dict[str, CommandAliasEntry]:
    """Limit arbitration to commands enabled for this actor and chat scope.

    一次 NoneBot 分发由 ``CommandDispatch`` 依赖提供同一份匹配快照。
    同一 (snapshot, bot, event) 共享计算，直接调用时传入新快照仍会重算。
    返回值为共享对象，调用方不得修改。
    """
    if dispatch is not None:
        snapshot = dispatch.resolve(snapshot)
    cache_owner = dispatch if dispatch is not None else event
    cached = getattr(cache_owner, _EVENT_CACHE_ATTR, None)
    if isinstance(cached, tuple) and cached[0] is snapshot and cached[1] is bot:
        return await asyncio.shield(cached[2])
    task = asyncio.ensure_future(_scope_command_aliases(snapshot, bot, event))
    try:
        setattr(cache_owner, _EVENT_CACHE_ATTR, (snapshot, bot, task))
    except AttributeError, TypeError:
        return await task
    # shield：某个处理器被取消时不连带取消其它处理器共享的计算。
    return await asyncio.shield(task)


async def _scope_command_aliases(
    snapshot: AppConfigSnapshot, bot: object, event: object
) -> Dict[str, CommandAliasEntry]:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent

    from shared.adapter.inbound import (
        group_id_of,
        is_group_event,
        is_private_event,
        is_tome,
        plaintext_of,
        user_id_of,
    )
    from shared.config.rust_rcon_policy import is_rust_rcon_enabled
    from shared.dynamic_subscription import (
        is_group_dynamic_subscribed,
        is_user_dynamic_subscribed,
    )
    from shared.group_special_title import compose_command_text
    from shared.group_special_title_policy import (
        is_group_special_title_enabled_from_snapshot,
    )
    from shared.status_check_policy import is_status_check_allowed

    config = snapshot.command_aliases
    allowed = set()
    if await is_status_check_allowed(bot, event, snapshot):
        allowed.add("status")
    group_id = (group_id_of(event) or "").strip()
    if is_group_event(event) and group_id:
        allowed.update({"live_status", "live_monitor_list"})
        if user_id_of(event) != str(
            getattr(bot, "self_id", "")
        ) and is_group_dynamic_subscribed(group_id, snapshot):
            allowed.add("dynamic_extract")
        if any(
            group_id in group_ids
            for group_ids in snapshot.dynamic_monitor_mapping.values()
        ):
            allowed.update(
                {"dynamic_query_latest", "dynamic_query_pinned", "video_query_latest"}
            )
        if isinstance(event, GroupMessageEvent):
            if is_group_special_title_enabled_from_snapshot(group_id, snapshot):
                allowed.add("group_special_title")
            if is_tome(event) and is_rust_rcon_enabled(snapshot, group_id=group_id):
                allowed.update(cid for cid in config if cid.startswith("rust_player_"))
    elif is_private_event(event) and is_user_dynamic_subscribed(
        user_id_of(event), snapshot
    ):
        allowed.add("dynamic_extract")
    # 引用图片依赖 OneBot 的 reply 与 get_image，官方 Bot 暂不支持。
    if isinstance(event, GroupMessageEvent | PrivateMessageEvent):
        allowed.add("ai_image_detect")
    prefixes = command_prefixes(snapshot.command_extra_prefixes)
    scoped = _EventAliases(
        {
            cid: entry
            if cid in allowed
            else CommandAliasEntry(enabled=False, triggers=entry.triggers)
            for cid, entry in config.items()
        },
        prefixes,
    )
    text = plaintext_of(event)
    message = getattr(event, "message", None)
    title_text = (
        compose_command_text(message)
        if isinstance(event, GroupMessageEvent) and message is not None
        else text
    )
    argument_matches = _matching_argument_commands(text, title_text, scoped)
    matched_ids = {cid for cid, _ in argument_matches}
    for cid in _ARGUMENT_COMMAND_IDS:
        if cid in scoped and cid not in matched_ids:
            scoped[cid] = CommandAliasEntry(
                enabled=False, triggers=scoped[cid].triggers
            )
    exact_owner = next(
        (
            cid
            for cid, entry in scoped.items()
            if entry.enabled
            and _exact_trigger(text, cid, entry)
            and cid not in _PREFIX_REQUIRED_COMMANDS
            and (cid not in _ARGUMENT_COMMAND_IDS or cid in matched_ids)
        ),
        None,
    )
    candidates = list(argument_matches)
    if argument_matches and is_group_event(event) and is_tome(event):
        for cid, entry in scoped.items():
            if not entry.enabled or cid in _ARGUMENT_COMMAND_IDS:
                continue
            length = max(
                (
                    len(trigger)
                    for trigger in entry.triggers
                    if text.startswith(trigger)
                ),
                default=0,
            )
            if length and match_plain(text, cid, scoped, is_tome=True):
                candidates.append((cid, length))
    ranked = sorted(
        candidates,
        key=lambda item: (
            -item[1],
            4
            if item[0] == "dynamic_extract"
            else 5
            if item[0] in {"group_special_title", "status"}
            else 10,
            item[0],
        ),
    )
    owner = exact_owner or (ranked[0][0] if ranked else None)
    if owner is not None:
        scoped = _EventAliases(
            {
                cid: entry
                if cid == owner
                else CommandAliasEntry(enabled=False, triggers=entry.triggers)
                for cid, entry in scoped.items()
            },
            prefixes,
        )
    return scoped


_ARGUMENT_COMMAND_IDS = (
    "group_special_title",
    "dynamic_extract",
    "live_status",
    "rust_player_bind",
    "rust_player_shop_list",
    "rust_player_shop_redeem",
)


def _matching_argument_commands(
    text: str, title_text: str, config: Dict[str, CommandAliasEntry]
) -> list[tuple[str, int]]:
    from shared.config.rust_player import (
        _match_shop_list_command,
        parse_shop_redeem_args,
    )
    from shared.group_special_title import _match_title_command

    matched = []
    for cid in _ARGUMENT_COMMAND_IDS:
        entry = config.get(cid)
        if not entry or not entry.enabled:
            continue
        if cid == "group_special_title":
            command = _match_title_command(title_text, config)
        elif cid == "dynamic_extract":
            command = _match_extract_command(text, config)
        elif cid == "rust_player_shop_list":
            command = _match_shop_list_command(text, config)
        elif cid == "rust_player_shop_redeem":
            command = (
                _match_command_arg(text, cid, config)
                if parse_shop_redeem_args(text, config) is not None
                else None
            )
        else:
            command = _match_command_arg(text, cid, config)
        if command is not None:
            matched.append((cid, len(command[0])))
    # 用实际命中的触发词比较具体程度，平局沿用提取4、头衔5、其它10的 matcher 优先级。
    return sorted(
        matched,
        key=lambda item: (
            -item[1],
            4
            if item[0] == "dynamic_extract"
            else 5
            if item[0] == "group_special_title"
            else 10,
            item[0],
        ),
    )


def _match_extract_command(
    message_text: str,
    config: Dict[str, CommandAliasEntry],
    *,
    prefixes: frozenset[str] | None = None,
) -> tuple[str, str] | None:
    alternation = trigger_alternation("dynamic_extract", config)
    if alternation is None:
        return None
    match = re.match(
        rf"^(?:{prefix_alternation(event_prefixes(config, prefixes))})(?P<trigger>{alternation})(?:"
        r"https?://(?:www\.)?bilibili\.com/opus/(\d+)|"
        r"https?://t\.bilibili\.com/(\d+)|"
        r"(\d{10,})"
        r")?\s*$",
        message_text.strip(),
        re.IGNORECASE,
    )
    if match is None:
        return None
    return match.group("trigger"), next(
        (group for group in match.groups()[1:] if group), ""
    )


def parse_extract_dynamic_id(
    message_text: str,
    config: Dict[str, CommandAliasEntry],
    *,
    prefixes: frozenset[str] | None = None,
) -> str | None:
    """Return the dynamic ID, an empty string for a quoted target, or None if unmatched."""
    command = _match_extract_command(message_text, config, prefixes=prefixes)
    return command[1] if command else None


def find_trigger_conflicts(
    config: Dict[str, CommandAliasEntry],
    extra_prefixes: list[str] | None = None,
) -> Dict[str, List[str]]:
    """Return ``{text: [command_id, ...]}`` for inputs shared by 2+ *enabled* commands.

    禁用命令的触发词不参与冲突判定：所有匹配函数都先检查 ``enabled``，一条
    已关闭的命令即使保留了触发词也不会真正响应，因此不应阻止别的命令启用
    同一触发词（否则"关闭后触发词会保留"这一设计就无法用来腾出触发词供别的
    命令复用）。
    """
    seen: Dict[str, List[str]] = {}
    for command_id, entry in config.items():
        if not entry.enabled:
            continue
        for trigger in entry.triggers:
            seen.setdefault(trigger, []).append(command_id)
    prefixes = command_prefixes(extra_prefixes)
    conflicts: Dict[str, List[str]] = {}
    ai = config.get("ai_image_detect")
    for trigger, ids in seen.items():
        stripped = _strip_command_prefix(trigger, prefixes)
        matched_ids = list(ids)
        if stripped and any(cid not in _PREFIX_REQUIRED_COMMANDS for cid in ids):
            matched_ids.extend(
                cid
                for cid in seen.get(stripped.strip(), [])
                if cid not in _PREFIX_REQUIRED_COMMANDS
            )
        # AI triggers alone ignore case. Prefixes still use their exact spelling.
        if ai and ai.enabled:
            for candidate in (trigger, stripped.strip() if stripped else ""):
                if candidate and _exact_trigger(candidate, "ai_image_detect", ai):
                    matched_ids.append("ai_image_detect")
            if "ai_image_detect" in ids:
                matched_ids.extend(
                    cid
                    for word, other_ids in seen.items()
                    if any(
                        trigger.casefold() == (p + word).casefold() for p in prefixes
                    )
                    for cid in other_ids
                    if cid not in _PREFIX_REQUIRED_COMMANDS
                )
        matched_ids = list(dict.fromkeys(matched_ids))
        if len(matched_ids) > 1:
            conflicts[trigger] = matched_ids
    # 外层前缀也可能组成别人的完整触发词；按实际参数语法检查反向冲突。
    argument_commands = {"live_status", "rust_player_bind", "rust_player_shop_redeem"}
    fuzzy_commands = set(COMMAND_DEFAULTS) - (
        _PREFIX_REQUIRED_COMMANDS | argument_commands | {"rust_player_shop_list"}
    )
    for command_id in _PREFIX_REQUIRED_COMMANDS:
        entry = config.get(command_id)
        if not entry or not entry.enabled:
            continue
        for trigger in entry.triggers:
            for prefix in prefixes:
                head = prefix + trigger
                stripped = _strip_command_prefix(head, prefixes)
                candidates = [head] + ([stripped.strip()] if stripped else [])
                match_head = head
                if command_id == "dynamic_extract":
                    # 提取正则忽略大小写，交集检查也需覆盖对应的真实输入。
                    match_head = head.casefold()
                    candidates = [candidate.casefold() for candidate in candidates]
                matched_ids = []
                for other_trigger, ids in seen.items():
                    if command_id == "dynamic_extract":
                        other_trigger = other_trigger.casefold()
                    for cid in ids:
                        if cid in fuzzy_commands:
                            shared_input = (
                                match_head.casefold().startswith(
                                    other_trigger.casefold()
                                )
                                if cid == "ai_image_detect"
                                else match_head.startswith(other_trigger)
                            )
                        elif cid in argument_commands:
                            shared_input = any(
                                candidate == other_trigger
                                or (
                                    candidate.startswith(other_trigger)
                                    and len(candidate) > len(other_trigger)
                                    and candidate[len(other_trigger)].isspace()
                                )
                                for candidate in candidates
                            )
                        elif (
                            command_id == "dynamic_extract"
                            and cid == "rust_player_shop_list"
                        ):
                            shared_input = any(
                                candidate.startswith(other_trigger)
                                and (
                                    not (suffix := candidate[len(other_trigger) :])
                                    or suffix.isdigit()
                                )
                                for candidate in candidates
                            )
                        else:
                            shared_input = False
                        if shared_input:
                            matched_ids.append(cid)
                if matched_ids:
                    conflicts[head] = list(
                        dict.fromkeys(
                            conflicts.get(head, []) + matched_ids + [command_id]
                        )
                    )
    return conflicts


def validation_error(
    config: Dict[str, CommandAliasEntry], extra_prefixes: list[str] | None = None
) -> str | None:
    """Return a Chinese error message if *config* is invalid to persist, else None."""
    for command_id, entry in config.items():
        if entry.enabled and not entry.triggers:
            label = COMMAND_LABELS.get(command_id, command_id)
            return f"「{label}」已启用但未配置触发词"

    conflicts = find_trigger_conflicts(config, extra_prefixes)
    if conflicts:
        parts = [
            f"{trigger}（{'、'.join(COMMAND_LABELS.get(cid, cid) for cid in ids)}）"
            for trigger, ids in conflicts.items()
        ]
        return f"触发词冲突: {'; '.join(parts)}"

    return None


def resolve_entry(
    command_id: str, config: Dict[str, CommandAliasEntry]
) -> CommandAliasEntry:
    return config.get(command_id) or default_entry(command_id)


def trigger_alternation(
    command_id: str, config: Dict[str, CommandAliasEntry]
) -> str | None:
    """Regex-escaped ``a|b|c`` alternation of enabled triggers, or None if disabled/empty."""
    entry = resolve_entry(command_id, config)
    if not entry.enabled or not entry.triggers:
        return None
    return "|".join(re.escape(t) for t in sorted(entry.triggers, key=len, reverse=True))


def _configured_command_starts() -> frozenset[str]:
    """NoneBot's ``COMMAND_START`` (fixed at process startup; see ``env.example``)."""
    try:
        from nonebot import get_driver

        starts = {str(s) for s in get_driver().config.command_start if s}
    except Exception:
        starts = set()
    return frozenset(starts) if starts else frozenset({"/"})


def _extra_prefixes() -> frozenset[str]:
    """习惯性前缀：默认见 :data:`DEFAULT_EXTRA_PREFIXES`，可在 Web Admin → 设置 →
    命令 中自定义（存于 DB，热更新，与 COMMAND_START 无关）。"""
    from shared.config.service import get_config_service

    return frozenset(get_config_service().get_snapshot().command_extra_prefixes)


def command_prefixes(extra_prefixes: list[str] | None = None) -> frozenset[str]:
    """Prefixes accepted before a trigger word: configured ``COMMAND_START`` plus
    the configurable convenience prefixes."""
    extra = _extra_prefixes() if extra_prefixes is None else frozenset(extra_prefixes)
    return _configured_command_starts() | extra


def prefix_alternation(prefixes: frozenset[str] | None = None) -> str:
    """Regex-escaped ``a|b|c`` alternation of :func:`command_prefixes`, longest first.

    For commands (``dynamic_extract``/``group_special_title``) that embed the
    prefix directly into a larger custom regex instead of using
    :func:`match_plain`/:func:`match_command_arg`.
    """
    return "|".join(
        re.escape(p)
        for p in sorted(
            command_prefixes() if prefixes is None else prefixes, key=len, reverse=True
        )
    )


def _strip_command_prefix(
    text: str, prefixes: frozenset[str] | None = None
) -> str | None:
    if prefixes is None:
        prefixes = command_prefixes()
    for prefix in sorted(prefixes, key=len, reverse=True):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return None


def _exact_trigger(text: str, command_id: str, entry: CommandAliasEntry) -> bool:
    if command_id == "ai_image_detect":
        folded = text.casefold()
        return any(folded == trigger.casefold() for trigger in entry.triggers)
    return text in entry.triggers


def _best_own_match_length(
    text: str, command_id: str, entry: CommandAliasEntry
) -> int | None:
    """Length of the longest trigger in *entry* that matches *text* as a
    prefix/suffix, or ``None`` if none match. An exact match is always the
    longest possible match (its length equals ``len(text)``)."""
    triggers = entry.triggers
    if command_id == "ai_image_detect":
        text = text.casefold()
        triggers = [t.casefold() for t in triggers]
    lengths = [len(t) for t in triggers if text.startswith(t) or text.endswith(t)]
    return max(lengths) if lengths else None


def _more_specific_match_elsewhere(
    text: str,
    command_id: str,
    own_best: int,
    config: Dict[str, CommandAliasEntry],
) -> bool:
    """Whether another *enabled* command has a strictly longer (more specific)
    prefix/suffix match for *text* than this command's best match, or an
    equally-long match that wins a deterministic tie-break.

    触发词若有前缀/后缀重叠（如 "动态" 与 "最新动态"），同一条消息可能同时
    模糊命中多个命令——不仅限于整条消息恰好等于另一命令触发词（那是长度
    ``len(text)`` 的极限情形），句子中间嵌了重叠触发词（如 "请看最新动态"
    同时以 "动态"/"最新动态" 结尾）也会如此。这里让更长、更具体的触发词
    优先命中。

    若两个不同命令的最佳匹配长度相同（如触发词 "最新" 与 "动态" 都是 2
    个字，"最新动态" 同时以两者为前缀/后缀），仅比较长度无法分出胜负，两条
    命令的 :func:`match_plain` 会同时返回 ``True``——实际生效的一个取决于
    调用方插件里 if/elif 的偶然书写顺序，而不是本模块的确定性行为（见
    issue：Break ties between fuzzy @ trigger matches）。这里以 command_id
    的字典序作为平局裁决（较小者胜出），保证任意调用顺序下同一输入只有
    一个命令命中。
    """
    return any(
        other_id != command_id
        and other_id not in _PREFIX_REQUIRED_COMMANDS
        and other_entry.enabled
        and (other_best := _best_own_match_length(text, other_id, other_entry))
        is not None
        and (
            other_best > own_best or (other_best == own_best and other_id < command_id)
        )
        for other_id, other_entry in config.items()
    )


def match_plain(
    text: str,
    command_id: str,
    config: Dict[str, CommandAliasEntry],
    *,
    is_tome: bool = False,
    prefixes: frozenset[str] | None = None,
) -> bool:
    """Whole-message trigger match: bare text, prefixed text, or ``@机器人`` mention.

    在 ``@机器人`` 模糊匹配（消息以触发词开头/结尾即命中）下，若触发词有前缀/
    后缀重叠，本命令的最佳匹配若比别的已启用命令的最佳匹配更短，则让位，避免
    被错误分派（见 :func:`_more_specific_match_elsewhere`）。

    自定义前缀（或部署的 ``COMMAND_START``）恰好是某个触发词的开头时（如前缀
    "s" 与触发词 "status"），裸触发词也可能被 :func:`_strip_command_prefix`
    剥掉一段而不再是合法触发词——这里剥完不匹配时要继续回退检查原始裸文本，
    不能直接判定不匹配（裸触发词必须始终可用）。
    """
    entry = resolve_entry(command_id, config)
    if not entry.enabled or not entry.triggers:
        return False
    text = text.strip()
    if is_tome:
        own_best = _best_own_match_length(text, command_id, entry)
        if own_best is None:
            return False
        return not _more_specific_match_elsewhere(text, command_id, own_best, config)
    if _exact_trigger(text, command_id, entry):
        return True
    # 存量带前缀触发词优先于剥离前缀后的触发词，避免旧配置重复响应。
    if _shadowed_by_exact_trigger_elsewhere(text, command_id, config):
        return False
    stripped = _strip_command_prefix(text, event_prefixes(config, prefixes))
    return stripped is not None and _exact_trigger(stripped.strip(), command_id, entry)


def _shadowed_by_exact_trigger_elsewhere(
    candidate: str,
    command_id: str,
    config: Dict[str, CommandAliasEntry],
) -> bool:
    """Whether another *enabled* command has *candidate* (the whole message)
    as one of its exact triggers.

    命令 A 的触发词若恰好是命令 B 触发词的空格前缀（如 A="查看"，B="查看
    列表"），``match_command_arg`` 会把整句 "查看 列表" 拆成 A 的触发词 +
    参数 "列表"；但 B 的 ``match_plain`` 精确匹配整句同样会命中，导致两条
    命令同时响应（其中 A 因参数不是合法房间号而给出一条多余的错误回复）。
    这里让 B 的整句精确匹配（消费了完整消息，天然比 A 的前缀更具体）优先，
    A 让位（见 issue：Reject aliases that shadow argument commands）。
    """
    return any(
        other_id != command_id
        and other_id not in _PREFIX_REQUIRED_COMMANDS
        and other_entry.enabled
        and _exact_trigger(candidate, other_id, other_entry)
        for other_id, other_entry in config.items()
    )


def _match_command_arg(
    text: str,
    command_id: str,
    config: Dict[str, CommandAliasEntry],
    *,
    prefixes: frozenset[str] | None = None,
) -> tuple[str, str] | None:
    """Return the actual trigger and trailing arg, or None if unmatched."""
    entry = resolve_entry(command_id, config)
    if not entry.enabled or not entry.triggers:
        return None
    text = text.strip()
    if text not in entry.triggers and _shadowed_by_exact_trigger_elsewhere(
        text, command_id, config
    ):
        return None
    candidates = [text]
    stripped = _strip_command_prefix(text, event_prefixes(config, prefixes))
    if stripped is not None:
        candidates.append(stripped.strip())
    for candidate in candidates:
        for trigger in sorted(entry.triggers, key=len, reverse=True):
            if candidate == trigger:
                return trigger, ""
            if (
                candidate.startswith(trigger)
                and candidate[len(trigger)].isspace()
                and not _shadowed_by_exact_trigger_elsewhere(
                    candidate, command_id, config
                )
            ):
                return trigger, candidate[len(trigger) :].strip()
    return None


def match_command_arg(
    text: str,
    command_id: str,
    config: Dict[str, CommandAliasEntry],
    *,
    prefixes: frozenset[str] | None = None,
) -> str | None:
    """Match ``[prefix]trigger[ arg]``; return the trailing arg or None."""
    command = _match_command_arg(text, command_id, config, prefixes=prefixes)
    return command[1] if command else None
