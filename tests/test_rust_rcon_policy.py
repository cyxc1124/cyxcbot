"""Tests for Rust RCON per-chat policy resolution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from shared.config.rust_rcon_policy import (
    RustRconGroupPolicyRecord,
    RustRconUserPolicyRecord,
    is_rust_rcon_enabled,
)
from shared.config.types import AppConfigSnapshot


def test_rust_rcon_disabled_by_default() -> None:
    snap = AppConfigSnapshot()
    assert not is_rust_rcon_enabled(snap, group_id="123")
    assert not is_rust_rcon_enabled(snap, user_id="456", is_private=True)


def test_rust_rcon_group_override() -> None:
    snap = AppConfigSnapshot(
        rust_rcon_group_policies={
            "123": RustRconGroupPolicyRecord(group_id="123", enabled=True),
        }
    )
    assert is_rust_rcon_enabled(snap, group_id="123")
    assert not is_rust_rcon_enabled(snap, group_id="999")


def test_rust_rcon_user_override() -> None:
    snap = AppConfigSnapshot(
        rust_rcon_user_policies={
            "456": RustRconUserPolicyRecord(user_id="456", enabled=True),
        }
    )
    assert is_rust_rcon_enabled(snap, user_id="456", is_private=True)
    assert not is_rust_rcon_enabled(snap, user_id="999", is_private=True)


@pytest.mark.parametrize("kind", ["group", "user"])
@pytest.mark.parametrize("method", ["update", "reset"])
@pytest.mark.parametrize("onebot", ["ready", "offline", "partial"])
async def test_rcon_revoke_depends_only_on_onebot_roster(
    monkeypatch, kind, method, onebot
):
    from test_config_service_load_perf import _ensure_real_db_modules

    _ensure_real_db_modules()
    from admin.api.v1 import rust_rcon_policies as api
    from admin.services import onebot_bridge as bridge

    snapshot = AppConfigSnapshot(
        message_enabled_group_ids=["123"],
        message_enabled_user_ids=["123"],
        rust_rcon_group_policies={"123": RustRconGroupPolicyRecord("123", True)},
        rust_rcon_user_policies={"123": RustRconUserPolicyRecord("123", True)},
    )
    delete = AsyncMock(side_effect=getattr(snapshot, f"rust_rcon_{kind}_policies").pop)
    service = SimpleNamespace(get_snapshot=lambda: snapshot, reload=AsyncMock())
    setattr(service, f"delete_rust_rcon_{kind}_policy", delete)
    monkeypatch.setattr(api, "get_config_service", lambda: service)
    bot = SimpleNamespace(
        self_id="1",
        call_api=AsyncMock(
            return_value=[{f"{kind}_id": 123, "group_name": "G", "nickname": "F"}]
        ),
    )
    bots = {} if onebot == "offline" else {"1": bot}
    if onebot == "partial":
        bots["2"] = SimpleNamespace(
            self_id="2", call_api=AsyncMock(side_effect=RuntimeError("offline"))
        )
    monkeypatch.setattr(bridge, "_onebot_bots", lambda: bots)
    official = AsyncMock(side_effect=RuntimeError("official roster unavailable"))
    monkeypatch.setattr(bridge, "list_sessions", official)
    # RCON 必须独立读取 OneBot，不得复用完整但过期的双来源好友缓存。
    monkeypatch.setattr(
        bridge, "_FRIEND_LIST_CACHE", (float("inf"), [], frozenset(bots))
    )

    if kind == "group":
        listing = await api.list_group_policies(None)
        rows, available = listing.groups, listing.group_list_available
        body = api.RustRconGroupPolicyUpdateRequest(enabled=False)
    else:
        listing = await api.list_user_policies(None)
        rows, available = listing.users, listing.friend_list_available
        body = api.RustRconUserPolicyUpdateRequest(enabled=False)
    assert available == (onebot == "ready")
    action = getattr(api, f"{method}_{kind}_policy")
    args = ("123", None) if method == "reset" else ("123", body, None)
    if onebot == "ready":
        assert len(rows) == 1 and rows[0].enabled
        response = await action(*args)
        assert not response.item.enabled
        assert (
            response.item.group_name if kind == "group" else response.item.nickname
        ) == ("G" if kind == "group" else "F")
        delete.assert_awaited_once_with("123")
        service.reload.assert_awaited_once()
    else:
        with pytest.raises(HTTPException) as error:
            await action(*args)
        assert error.value.status_code == 503
        delete.assert_not_awaited()
        service.reload.assert_not_awaited()
    official.assert_not_awaited()
