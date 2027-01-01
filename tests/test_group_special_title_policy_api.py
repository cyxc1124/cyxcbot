"""Tests for group special title policy helpers."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from admin.schemas.group_special_title import GroupSpecialTitlePolicyUpdateRequest
from shared.config.types import AppConfigSnapshot
from shared.group_special_title_policy import (
    filter_enabled_group_ids_to_visible_groups,
    is_group_special_title_enabled_from_snapshot,
    special_title_policy_group_list_available,
    special_title_relevant_group_ids,
)


class _Snap:
    group_special_title_restrict = True
    group_special_title_enabled_group_ids = ["123", "999"]
    message_group_restrict = True
    message_enabled_group_ids = ["123", "999"]


def test_filter_preserves_ids_when_group_list_unavailable() -> None:
    assert filter_enabled_group_ids_to_visible_groups(
        ["123", "456"],
        [],
        group_list_available=False,
    ) == ["123", "456"]


def test_filter_clears_ids_when_no_visible_groups_but_list_available() -> None:
    assert (
        filter_enabled_group_ids_to_visible_groups(
            ["123", "456"],
            [],
            group_list_available=True,
        )
        == []
    )


def test_filter_removes_unknown_groups() -> None:
    groups = [{"group_id": "123", "group_name": "test", "member_count": 1}]
    assert filter_enabled_group_ids_to_visible_groups(["123", "456"], groups) == ["123"]


def test_relevant_group_ids_respects_title_whitelist() -> None:
    assert special_title_relevant_group_ids(_Snap()) == ["123", "999"]


def test_policy_unavailable_when_whitelisted_group_missing_from_fetch() -> None:
    snap = _Snap()
    raw_groups = [{"group_id": "123", "group_name": "a", "member_count": 1}]
    assert special_title_policy_group_list_available(True, raw_groups, snap) is False


def test_policy_available_when_all_whitelisted_groups_fetched() -> None:
    snap = _Snap()
    raw_groups = [
        {"group_id": "123", "group_name": "a", "member_count": 1},
        {"group_id": "999", "group_name": "b", "member_count": 2},
    ]
    assert special_title_policy_group_list_available(True, raw_groups, snap) is True


@pytest.fixture
def title_api(monkeypatch):
    from test_config_service_load_perf import _ensure_real_db_modules

    _ensure_real_db_modules()
    from admin.api.v1 import groups
    from admin.services import onebot_bridge

    snap = AppConfigSnapshot(
        message_enabled_group_ids=["123", "456", "OFFICIAL_GROUP"],
        group_special_title_enabled_group_ids=["123", "OFFICIAL_GROUP"],
        group_special_title_daily_limit=7,
    )

    async def save(updates):
        for key, value in updates.items():
            setattr(snap, key, json.loads(value))

    service = SimpleNamespace(
        get_snapshot=lambda: snap,
        set_settings=AsyncMock(side_effect=save),
        reload=AsyncMock(),
    )
    bot = SimpleNamespace(
        self_id="1",
        call_api=AsyncMock(return_value=[{"group_id": i} for i in (123, 456, 789)]),
    )
    bots = {"1": bot}
    monkeypatch.setattr(groups, "get_config_service", lambda: service)
    monkeypatch.setattr(onebot_bridge, "_onebot_bots", lambda: bots)
    official = AsyncMock(
        return_value=[
            SimpleNamespace(kind="group", openid="OFFICIAL_GROUP", name="官方群")
        ]
    )
    monkeypatch.setattr(onebot_bridge, "list_sessions", official)
    return groups, service, bots, official


@pytest.mark.parametrize("restrict", [True, False])
async def test_title_policy_only_uses_onebot_groups(title_api, restrict):
    api, svc, _, official = title_api
    snap = svc.get_snapshot()
    snap.group_special_title_restrict = restrict
    assert not is_group_special_title_enabled_from_snapshot("OFFICIAL_GROUP", snap)
    current = await api.get_special_title_policy(None)
    assert current.group_list_available
    assert [(g.group_id, g.source) for g in current.groups] == [
        ("123", "onebot"),
        ("456", "onebot"),
    ]
    assert current.enabled_group_ids == ["123"]
    body = GroupSpecialTitlePolicyUpdateRequest(
        restrict=True, enabled_group_ids=["456"]
    )
    saved = await api.update_special_title_policy(body, None)
    assert saved.enabled_group_ids == ["456"]
    assert saved.daily_limit == 7
    assert snap.group_special_title_enabled_group_ids == ["456"]
    assert is_group_special_title_enabled_from_snapshot("456", snap)
    official.assert_not_awaited()
    messages = await api.get_message_policy(None)
    assert ("OFFICIAL_GROUP", "official") in [
        (g.group_id, g.source) for g in messages.groups
    ]


@pytest.mark.parametrize("group_id", ["OFFICIAL_GROUP", "NEW_OFFICIAL", "789", "888"])
async def test_unsupported_title_target_rejects_entire_change(title_api, group_id):
    api, svc, *_ = title_api
    body = GroupSpecialTitlePolicyUpdateRequest(
        restrict=True, enabled_group_ids=["456", group_id], daily_limit=0
    )
    with pytest.raises(HTTPException, match="OneBot") as failure:
        await api.update_special_title_policy(body, None)
    assert failure.value.status_code == 400
    svc.set_settings.assert_not_awaited()
    svc.reload.assert_not_awaited()
    assert svc.get_snapshot().group_special_title_daily_limit == 7


@pytest.mark.parametrize("mode", ["ready", "offline", "incomplete"])
async def test_title_limit_save_preserves_existing_whitelist(title_api, mode):
    api, svc, bots, _ = title_api
    if mode == "offline":
        bots.clear()
    if mode == "incomplete":
        bots["2"] = SimpleNamespace(
            self_id="2", call_api=AsyncMock(side_effect=RuntimeError("offline"))
        )
    current = await api.get_special_title_policy(None)
    assert current.group_list_available == (mode == "ready")
    assert current.enabled_group_ids == ["123"]
    body = GroupSpecialTitlePolicyUpdateRequest(
        restrict=current.restrict,
        enabled_group_ids=current.enabled_group_ids,
        daily_limit=0,
    )
    saved = await api.update_special_title_policy(body, None)
    assert saved.daily_limit == 0
    svc.set_settings.assert_awaited_once_with({"group_special_title_daily_limit": "0"})
    assert svc.get_snapshot().group_special_title_enabled_group_ids == [
        "123",
        "OFFICIAL_GROUP",
    ]
    if mode != "ready":
        with pytest.raises(HTTPException) as failure:
            await api.update_special_title_policy(
                GroupSpecialTitlePolicyUpdateRequest(restrict=False), None
            )
        assert failure.value.status_code == 503
        assert svc.set_settings.await_count == 1
