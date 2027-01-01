"""An individual toggle must not implicitly approve unseen sessions."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_message_policy_official_sessions import load_handlers

from admin.schemas.groups import GroupMessagePolicyUpdateRequest
from admin.schemas.private import PrivateMessagePolicyUpdateRequest


@pytest.mark.parametrize("scope", ["group", "private"])
@pytest.mark.parametrize(
    "fresh,explicit,allowed",
    [
        (["1001", "official_B", "1003"], False, False),
        (["1001", "official_B", "official_C"], False, False),
        (["1001", "1003"], False, False),
        (["1001"], False, False),
        ([], False, False),
        (["official_B", "1001"], False, True),
        (["1001", "official_B", "1003"], True, True),
    ],
)
async def test_enabling_last_session_rechecks_full_roster(
    scope, fresh, explicit, allowed
):
    is_group = scope == "group"
    id_key = "group_id" if is_group else "user_id"
    snapshot = SimpleNamespace(
        message_group_restrict=True,
        message_private_restrict=True,
        message_enabled_group_ids=["1001", "historical"],
        message_enabled_user_ids=["1001", "historical"],
    )

    def row(value):
        return {id_key: value, "source": "onebot" if value.isdigit() else "official"}

    rows = [row("1001"), row("official_B")]
    handlers, service = load_handlers(scope, snapshot, rows, "ok")
    initial = await handlers["get_message_policy"](None)
    visible = initial.groups if is_group else initial.users
    request = (
        GroupMessagePolicyUpdateRequest
        if is_group
        else PrivateMessagePolicyUpdateRequest
    )
    body = request(
        restrict=False,
        expected_roster_ids=None
        if explicit
        else [getattr(item, id_key) for item in visible],
    )
    rows[:] = [row(value) for value in fresh]
    if allowed:
        result = await handlers["update_message_policy"](body, None)
        assert result.restrict is False
        service.set_settings.assert_awaited_once()
    else:
        with pytest.raises(HTTPException, match="名单已变化") as conflict:
            await handlers["update_message_policy"](body, None)
        assert conflict.value.status_code == 409
        service.set_settings.assert_not_awaited()
        service.reload.assert_not_awaited()
        assert snapshot.message_group_restrict and snapshot.message_private_restrict


@pytest.mark.parametrize("scope", ["group", "private"])
@pytest.mark.parametrize("fetch_status", ["incomplete", "offline"])
async def test_automatic_enable_still_rejects_incomplete_rosters(scope, fetch_status):
    is_group = scope == "group"
    snapshot = SimpleNamespace(
        message_group_restrict=True,
        message_private_restrict=True,
        message_enabled_group_ids=[],
        message_enabled_user_ids=[],
    )
    key = "group_id" if is_group else "user_id"
    rows = [{key: "official_B", "source": "official"}]
    handlers, service = load_handlers(scope, snapshot, rows, fetch_status)
    request = (
        GroupMessagePolicyUpdateRequest
        if is_group
        else PrivateMessagePolicyUpdateRequest
    )
    with pytest.raises(HTTPException) as failure:
        await handlers["update_message_policy"](
            request(restrict=False, expected_roster_ids=["official_B"]), None
        )
    assert failure.value.status_code == 503
    service.set_settings.assert_not_awaited()
