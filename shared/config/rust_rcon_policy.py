"""Rust RCON per-group / per-user policy resolution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from shared.config.rust_rcon import RustRconBindingRecord
    from shared.config.rust_rcon_custom import RustRconCustomCommandRecord
    from shared.config.types import AppConfigSnapshot


@dataclass(frozen=True)
class RustRconGroupPolicyRecord:
    group_id: str
    enabled: bool = False


@dataclass(frozen=True)
class RustRconUserPolicyRecord:
    user_id: str
    enabled: bool = False
    name: str | None = None


def is_rust_rcon_enabled(
    snapshot: AppConfigSnapshot,
    *,
    group_id: str | None = None,
    user_id: str | None = None,
    is_private: bool = False,
) -> bool:
    """Return whether Rust RCON commands are allowed in the chat context."""
    if is_private:
        if user_id:
            override = snapshot.rust_rcon_user_policies.get(str(user_id).strip())
            if override:
                return override.enabled
        return False

    if group_id:
        override = snapshot.rust_rcon_group_policies.get(str(group_id).strip())
        if override:
            return override.enabled

    return False


def match_rcon_invocation(
    snapshot: AppConfigSnapshot, event: object
) -> tuple[RustRconBindingRecord | RustRconCustomCommandRecord, str] | None:
    """Resolve the OneBot command owner. Execution still requires its own QQ allowlist."""
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent

    from shared.config.command_aliases import command_prefixes
    from shared.config.rust_rcon import match_rust_rcon_binding
    from shared.config.rust_rcon_custom import match_rust_rcon_custom_command

    if not isinstance(event, GroupMessageEvent | PrivateMessageEvent):
        return None
    bindings = snapshot.rust_rcon_bindings
    if not bindings:
        return None
    if isinstance(event, GroupMessageEvent):
        if not event.is_tome() or not is_rust_rcon_enabled(
            snapshot, group_id=str(event.group_id)
        ):
            return None
    elif not is_rust_rcon_enabled(
        snapshot, user_id=str(event.user_id), is_private=True
    ):
        return None

    text = event.get_plaintext().strip()
    prefixes = command_prefixes(snapshot.command_extra_prefixes)
    if isinstance(event, GroupMessageEvent):
        custom = match_rust_rcon_custom_command(
            text,
            snapshot.rust_rcon_custom_commands,
            enabled_binding_ids={binding.id for binding in bindings if binding.enabled},
            prefixes=prefixes,
        )
        if custom is not None:
            return custom
    return match_rust_rcon_binding(text, bindings, prefixes=prefixes)
