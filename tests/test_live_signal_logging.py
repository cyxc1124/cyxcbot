"""Exercise background room initialization and WebSocket checks without real requests."""

import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import _load_plugin


@pytest.fixture
def live(monkeypatch):
    mod = _load_plugin("signal_logging_live", "live_monitor").live_monitor_mod
    sessions = import_module(f"{mod.__package__}.sessions")
    config = mod.Config(live_monitor_mapping={"1": ["2"]}, use_websocket=False)
    owner = mod.LiveMonitor(
        config, dispatcher=SimpleNamespace(begin_collection=AsyncMock())
    )
    owner.is_running = True
    owner._sessions = sessions.LiveSessions(owner)
    owner.room_states["1"] = mod.LiveRoomState(room_id=1)
    owner.initialized_rooms["1"] = False
    monkeypatch.setattr(mod.api_manager, "init", AsyncMock())
    owner._delete_persisted_state = AsyncMock()
    fetch = AsyncMock(return_value=(None, None))
    monkeypatch.setattr(sessions.api_manager, "get_room_and_user_info", fetch)
    records = []
    sink = logger.add(records.append, level="WARNING", diagnose=False)
    try:
        yield mod, owner, fetch, records
    finally:
        logger.remove(sink)
    assert not owner._sessions.active
    assert all(
        "private-" not in line and not line.record["exception"] for line in records
    )


async def test_reload_reports_one_summary_for_missing_and_failed_new_rooms(
    live, monkeypatch
):
    mod, owner, fetch, records = live
    updated = mod.Config(
        live_monitor_mapping={str(i): ["2"] for i in range(1, 12)},
        use_websocket=False,
    )
    monkeypatch.setattr(mod.Config, "from_service", lambda: updated)

    async def room_info(room_id):
        if room_id == 3:
            raise RuntimeError("private-session")
        return None, None

    fetch.side_effect = room_info
    await owner.reload_config()
    await owner.drain_reload_tasks()
    assert fetch.await_count == 10
    assert not any(owner.initialized_rooms.values())
    (warning,) = records
    assert "新增房间初查" in warning and "10 个失败" in warning
    assert "RuntimeError，待补查 × 1" in warning
    assert "场次未确认，待补查 × 9" in warning
    examples = warning.record["message"].split("失败目标示例 ")[1].rstrip(")")
    assert len(examples.split(", ")) == 5


async def test_signal_failures_are_limited_per_room_without_suppressing_checks(
    live, monkeypatch
):
    mod, owner, fetch, records = live
    owner.config.live_monitor_mapping["2"] = ["2"]
    owner.room_states["2"] = mod.LiveRoomState(room_id=2)
    now = 0
    monkeypatch.setattr(mod, "monotonic", lambda: now)
    assert not await owner._handle_live_signal("1")
    now = 59
    assert not await owner._handle_preparing_signal("1", None)
    assert not await owner._handle_preparing_signal("2", None)
    now = 60
    fetch.side_effect = OSError("private-live")
    assert not await owner._handle_preparing_signal("1", 1)
    assert fetch.await_count == 4
    first, second, third = records
    assert "1 开播信号复核未完成" in first
    assert "2 关播信号复核未完成" in second
    assert "1 关播信号复核未完成" in third and "OSError" in third


@pytest.mark.parametrize("signal", [False, True])
@pytest.mark.parametrize("outcome", ["stale", "removed", "stop", "cancel", "ok"])
async def test_check_does_not_warn_for_obsolete_cancelled_or_valid_results(
    live, signal, outcome
):
    mod, owner, _, records = live

    async def poll(key, state):
        if outcome == "stale":
            owner.config = owner.config.model_copy()
            raise RuntimeError("private-old-config")
        if outcome == "removed":
            owner.room_states[key] = mod.LiveRoomState(room_id=int(key))
        if outcome == "stop":
            owner.is_running = False
        if outcome == "cancel":
            raise asyncio.CancelledError
        return outcome == "ok"

    owner._sessions.poll = poll
    task = (
        owner._handle_live_signal("1")
        if signal
        else owner._apply_reload_changes(["1"], [], start_all=False)
    )
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        if signal:
            assert result is (outcome == "ok")
    assert not records
