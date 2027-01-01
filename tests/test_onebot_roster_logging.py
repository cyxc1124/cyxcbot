"""A missing optional OneBot roster must not obscure real failures."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from admin.services import onebot_bridge as bridge


@pytest.fixture
def records(monkeypatch):
    monkeypatch.setattr(bridge, "_FRIEND_LIST_CACHE", None)
    monkeypatch.setattr(bridge, "_onebot_bots", lambda: {})
    logs = []
    sink = bridge.logger.add(
        lambda line: logs.append(line.record),
        level="DEBUG",
        filter=lambda record: record["file"].path == bridge.__file__,
        diagnose=False,
    )
    try:
        yield logs
    finally:
        bridge.logger.remove(sink)
    assert all("private-" not in log["message"] for log in logs)


@pytest.mark.parametrize(
    "kind,fetch",
    [
        ("group", bridge.get_group_list_with_status),
        ("c2c", bridge.get_friend_list_with_availability),
    ],
)
async def test_official_only_roster_is_routine_until_cache_fails(
    kind, fetch, records, monkeypatch
):
    session = SimpleNamespace(kind=kind, openid="private-id", name="private-name")
    sessions = AsyncMock(return_value=[session])
    monkeypatch.setattr(bridge, "list_sessions", sessions)
    for _ in range(20):
        rows, status = await fetch()
        assert status == "offline"
        assert [row["source"] for row in rows] == ["official"]
    assert sessions.await_count == 20
    assert records and all(log["level"].name == "DEBUG" for log in records)
    records.clear()
    sessions.side_effect = RuntimeError("private-response")
    assert await fetch() == ([], "incomplete")
    (warning,) = [log for log in records if log["level"].name != "DEBUG"]
    assert warning["level"].name == "WARNING"
    assert "会话缓存失败" in warning["message"]


async def test_disconnect_invalidates_old_friend_cache_without_repeated_alerts(
    records, monkeypatch
):
    bot = SimpleNamespace(
        self_id="1", call_api=AsyncMock(return_value=[{"user_id": "2"}])
    )
    bots = {"1": bot}
    monkeypatch.setattr(bridge, "_onebot_bots", lambda: bots)
    monkeypatch.setattr(bridge, "list_sessions", AsyncMock(return_value=[]))
    users, status = await bridge.get_friend_list_with_availability()
    assert status == "ok" and users[0]["user_id"] == "2"
    bots.clear()
    for _ in range(2):
        assert await bridge.get_friend_list_with_availability() == ([], "offline")
    assert all(log["level"].name == "DEBUG" for log in records)
    bots["1"] = bot
    bot.call_api.side_effect = RuntimeError("private-api")
    assert await bridge.get_friend_list_with_availability() == ([], "incomplete")
    assert bot.call_api.await_count == 2
    assert any(log["level"].name == "ERROR" for log in records)


@pytest.mark.parametrize("fetch", [bridge.get_onebot_groups, bridge.get_onebot_friends])
async def test_onebot_only_permissions_still_warn_when_unavailable(records, fetch):
    assert await fetch() == ([], "offline")
    (warning,) = records
    assert warning["level"].name == "WARNING"
    assert "OneBot" in warning["message"]
