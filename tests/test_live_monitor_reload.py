"""Tests for live monitor config hot reload."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from shared.config.types import AppConfigSnapshot
from utils.bilibili_api import LiveStatus

ROOT = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = ROOT / "plugins"
PLUGIN_ROOT = PLUGINS_ROOT / "live_monitor"

_TOUCHED_MODULE_KEYS = (
    "plugins",
    "plugins.live_monitor",
    "plugins.live_monitor.models",
    "plugins.live_monitor.config",
    "plugins.live_monitor.live_monitor",
    "plugins.live_monitor.danmaku_client",
    "plugins.live_monitor.card_generator",
    "plugins.live_monitor.sender",
    "nonebot_plugin_apscheduler",
    "nonebot_plugin_orm",
)


def _ensure_package(name: str, path: Path) -> types.ModuleType:
    if name in sys.modules:
        module = sys.modules[name]
        if not getattr(module, "__path__", None):
            module.__path__ = [str(path)]
        return module
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module
    return module


def _load_module(qualified_name: str, filename: str):
    path = PLUGIN_ROOT / filename
    spec = importlib.util.spec_from_file_location(
        qualified_name,
        path,
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[qualified_name] = module
    spec.loader.exec_module(module)
    return module


def _mock_db_session() -> AsyncMock:
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get_bind = MagicMock()
    session.sync_session = MagicMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=session)
    tx.__aexit__ = AsyncMock(return_value=None)
    session.begin = MagicMock(return_value=tx)
    session.get = AsyncMock(return_value=None)
    session.delete = AsyncMock()
    session.add = MagicMock()
    return session


def _import_live_monitor_modules():
    _ensure_package("plugins", PLUGINS_ROOT)
    _ensure_package("plugins.live_monitor", PLUGIN_ROOT)

    sys.modules.setdefault(
        "nonebot_plugin_apscheduler",
        MagicMock(scheduler=MagicMock()),
    )
    db_session = _mock_db_session()
    sys.modules.setdefault(
        "nonebot_plugin_orm",
        MagicMock(get_session=MagicMock(return_value=db_session)),
    )
    sys.modules.setdefault(
        "plugins.live_monitor.danmaku_client",
        MagicMock(DanmakuClient=MagicMock()),
    )
    sys.modules.setdefault(
        "plugins.live_monitor.card_generator",
        MagicMock(
            PrefetchImages=MagicMock(),
            prefetch_card_images=AsyncMock(),
        ),
    )
    sys.modules.setdefault(
        "plugins.live_monitor.sender",
        MagicMock(LiveNotificationSender=MagicMock()),
    )

    models_mod = _load_module("plugins.live_monitor.models", "models.py")
    config_mod = _load_module("plugins.live_monitor.config", "config.py")
    monitor_mod = _load_module("plugins.live_monitor.live_monitor", "live_monitor.py")
    monitor_mod.LIVE_DANMAKU_CLIENT_START_GAP_SECONDS = 0
    return config_mod.Config, monitor_mod.LiveMonitor, models_mod.LiveRoomState


@pytest.fixture
def live_monitor_modules() -> Iterator[tuple[Any, Any, Any]]:
    snapshot = {key: sys.modules.get(key) for key in _TOUCHED_MODULE_KEYS}
    try:
        yield _import_live_monitor_modules()
    finally:
        for key in _TOUCHED_MODULE_KEYS:
            original = snapshot[key]
            if original is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = original


def _make_monitor(
    Config: Any,
    LiveMonitor: Any,
    LiveRoomState: Any,
    room_ids: list[str],
):
    config = Config(
        live_monitor_mapping={room_id: ["group1"] for room_id in room_ids},
        use_websocket=True,
    )
    monitor = LiveMonitor(config)
    monitor._state_store.persist = AsyncMock()
    monitor.is_running = True
    for room_id in room_ids:
        monitor.room_states[room_id] = LiveRoomState(room_id=int(room_id))
        monitor.initialized_rooms[room_id] = True
    return monitor


async def _run_stale_start_during_restart(
    monitor: Any,
    *,
    replacement_start: Any = None,
    restart_expects_error: bool = False,
    restart_error_match: str | None = None,
) -> tuple[AsyncMock, AsyncMock]:
    """在 stale start 尚未完成时触发 restart，并等待 stale start 失败。"""
    stale_start_gate = asyncio.Event()
    stale_client = AsyncMock()
    replacement_client = AsyncMock()

    async def slow_then_fail() -> None:
        stale_start_gate.set()
        await asyncio.sleep(0.05)
        raise ConnectionError("stale start failed")

    stale_client.start = slow_then_fail
    if replacement_start is not None:
        replacement_client.start = replacement_start

    with patch(
        "plugins.live_monitor.live_monitor.DanmakuClient",
        side_effect=[stale_client, replacement_client],
    ):
        stale_task = asyncio.create_task(monitor._start_single_danmaku_client("111"))
        await stale_start_gate.wait()
        if restart_expects_error:
            with pytest.raises(ConnectionError, match=restart_error_match):
                await monitor._restart_single_danmaku_client("111")
        else:
            await monitor._restart_single_danmaku_client("111")
        with pytest.raises(ConnectionError, match="stale start failed"):
            await stale_task

    return stale_client, replacement_client


@pytest.mark.asyncio
async def test_reload_config_removes_deleted_room_state_and_websocket(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])
    removed_client = AsyncMock()
    monitor._danmaku_clients["111"] = removed_client
    monitor._danmaku_clients["222"] = AsyncMock()

    reduced_config = Config(
        live_monitor_mapping={"222": ["group1"]},
        use_websocket=True,
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=reduced_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    assert "111" not in monitor.room_states
    assert "111" not in monitor.initialized_rooms
    assert "111" not in monitor._danmaku_clients
    assert "111" not in monitor._danmaku_client_epoch
    removed_client.stop.assert_awaited_once()
    assert "222" in monitor.room_states
    assert "222" in monitor._danmaku_clients


@pytest.mark.asyncio
async def test_reload_config_deletes_persisted_state_for_removed_room(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])

    reduced_config = Config(
        live_monitor_mapping={"222": ["group1"]},
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=reduced_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_delete_persisted_state",
            new_callable=AsyncMock,
        ) as delete_state,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    delete_state.assert_awaited_once_with("111")


@pytest.mark.asyncio
async def test_check_all_rooms_only_polls_configured_targets(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["222"])
    monitor.room_states["999"] = LiveRoomState(room_id=999)
    monitor.initialized_rooms["999"] = True

    checked: list[str] = []

    async def fake_check(room_id: str) -> bool:
        checked.append(room_id)
        return True

    monitor._check_room_status = fake_check  # type: ignore[method-assign]
    monitor._cycle_logger.emit_summary = lambda: None  # type: ignore[method-assign]

    await monitor._check_all_targets()

    assert checked == ["222"]


@pytest.mark.asyncio
async def test_run_manual_check_reports_checked_and_failed(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])

    async def fake_check(room_id: str) -> bool:
        return room_id == "111"

    monitor._check_room_status = fake_check  # type: ignore[method-assign]
    monitor._touch_last_check_at = lambda: None  # type: ignore[method-assign]

    result = await monitor.run_manual_check(["111", "222"])

    assert result == {"checked": ["111"], "failed": ["222"]}


@pytest.mark.asyncio
async def test_reload_config_restarts_websocket_clients_when_cookie_changes(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])
    monitor.config.bilibili_cookie = None
    old_client_111 = AsyncMock()
    old_client_222 = AsyncMock()
    monitor._danmaku_clients["111"] = old_client_111
    monitor._danmaku_clients["222"] = old_client_222

    updated_config = Config(
        live_monitor_mapping={"111": ["group1"], "222": ["group1"]},
        use_websocket=True,
        bilibili_cookie="DedeUserID=123; buvid3=abc",
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_start_single_danmaku_client",
            new_callable=AsyncMock,
        ) as start_client,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    old_client_111.stop.assert_awaited_once()
    old_client_222.stop.assert_awaited_once()
    assert start_client.await_count == 2
    start_client.assert_any_await("111")
    start_client.assert_any_await("222")


@pytest.mark.asyncio
async def test_reload_config_keeps_websocket_clients_when_cookie_unchanged(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    cookie = "DedeUserID=123; buvid3=abc"
    monitor.config.bilibili_cookie = cookie
    existing_client = AsyncMock()
    monitor._danmaku_clients["111"] = existing_client

    unchanged_config = Config(
        live_monitor_mapping={"111": ["group1"]},
        use_websocket=True,
        bilibili_cookie=cookie,
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=unchanged_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_restart_single_danmaku_client",
            new_callable=AsyncMock,
        ) as restart_client,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    existing_client.stop.assert_not_awaited()
    restart_client.assert_not_awaited()
    assert monitor._danmaku_clients["111"] is existing_client


@pytest.mark.asyncio
async def test_reload_config_continues_cookie_reload_when_one_room_fails(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])
    monitor.config.bilibili_cookie = None
    monitor._danmaku_clients["111"] = AsyncMock()
    monitor._danmaku_clients["222"] = AsyncMock()

    updated_config = Config(
        live_monitor_mapping={"111": ["group1"], "222": ["group1"]},
        use_websocket=True,
        bilibili_cookie="DedeUserID=123; buvid3=abc",
    )

    async def restart_side_effect(room_id: str) -> None:
        if room_id == "111":
            raise ConnectionError("websocket reconnect failed")

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_restart_single_danmaku_client",
            side_effect=restart_side_effect,
        ) as restart_client,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    assert restart_client.await_count == 2
    restart_client.assert_any_await("111")
    restart_client.assert_any_await("222")


@pytest.mark.asyncio
async def test_reload_config_cookie_reload_before_new_room_start(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config.bilibili_cookie = None
    monitor._danmaku_clients["111"] = AsyncMock()

    updated_config = Config(
        live_monitor_mapping={"111": ["group1"], "333": ["group1"]},
        use_websocket=True,
        bilibili_cookie="DedeUserID=123; buvid3=abc",
    )
    call_order: list[tuple[str, str]] = []

    async def track_restart(room_id: str) -> None:
        call_order.append(("restart", room_id))

    async def track_start(room_id: str) -> None:
        call_order.append(("start", room_id))

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_restart_single_danmaku_client",
            side_effect=track_restart,
        ),
        patch.object(
            monitor,
            "_start_single_danmaku_client",
            side_effect=track_start,
        ),
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    assert call_order == [("restart", "111"), ("start", "333")]


@pytest.mark.asyncio
async def test_reload_config_cookie_reload_continues_when_new_room_start_fails(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config.bilibili_cookie = None
    old_client = AsyncMock()
    monitor._danmaku_clients["111"] = old_client

    updated_config = Config(
        live_monitor_mapping={"111": ["group1"], "333": ["group1"]},
        use_websocket=True,
        bilibili_cookie="DedeUserID=123; buvid3=abc",
    )

    async def start_side_effect(room_id: str) -> None:
        if room_id == "333":
            raise ConnectionError("new room start failed")

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_restart_single_danmaku_client",
            new_callable=AsyncMock,
        ) as restart_client,
        patch.object(
            monitor,
            "_start_single_danmaku_client",
            side_effect=start_side_effect,
        ) as start_client,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    restart_client.assert_awaited_once_with("111")
    start_client.assert_awaited_once_with("333")


@pytest.mark.asyncio
async def test_reload_config_continues_when_one_room_removal_fails(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])

    reduced_config = Config(
        live_monitor_mapping={"222": ["group1"]},
        use_websocket=True,
    )

    async def remove_side_effect(room_id: str) -> None:
        if room_id == "111":
            raise RuntimeError("remove failed")

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=reduced_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_remove_room",
            side_effect=remove_side_effect,
        ) as remove_room,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    assert remove_room.await_count == 1
    assert "222" in monitor.room_states


@pytest.mark.asyncio
async def test_restart_single_danmaku_client_preserves_old_client_on_start_failure(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    old_client = AsyncMock()
    monitor._danmaku_clients["111"] = old_client

    with (
        patch.object(
            monitor,
            "_start_single_danmaku_client",
            AsyncMock(side_effect=ConnectionError("start failed")),
        ),
        pytest.raises(ConnectionError, match="start failed"),
    ):
        await monitor._restart_single_danmaku_client("111")

    assert monitor._danmaku_clients["111"] is old_client
    old_client.stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_single_danmaku_client_stops_old_client_after_successful_start(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    old_client = AsyncMock()
    new_client = AsyncMock()
    monitor._danmaku_clients["111"] = old_client

    async def fake_start(room_id: str) -> None:
        monitor._danmaku_clients[room_id] = new_client

    with patch.object(
        monitor,
        "_start_single_danmaku_client",
        side_effect=fake_start,
    ):
        await monitor._restart_single_danmaku_client("111")

    old_client.stop.assert_awaited_once()
    assert monitor._danmaku_clients["111"] is new_client


@pytest.mark.asyncio
async def test_start_single_danmaku_client_removes_failed_client_from_registry(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    failed_client = AsyncMock()
    failed_client.start = AsyncMock(side_effect=ConnectionError("start failed"))

    with (
        patch(
            "plugins.live_monitor.live_monitor.DanmakuClient",
            return_value=failed_client,
        ),
        pytest.raises(ConnectionError, match="start failed"),
    ):
        await monitor._start_single_danmaku_client("111")

    assert "111" not in monitor._danmaku_clients


@pytest.mark.asyncio
async def test_start_single_danmaku_client_can_retry_after_start_failure(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    failed_client = AsyncMock()
    failed_client.start = AsyncMock(side_effect=ConnectionError("start failed"))
    success_client = AsyncMock()

    with patch(
        "plugins.live_monitor.live_monitor.DanmakuClient",
        side_effect=[failed_client, success_client],
    ):
        with pytest.raises(ConnectionError):
            await monitor._start_single_danmaku_client("111")
        await monitor._start_single_danmaku_client("111")

    assert monitor._danmaku_clients["111"] is success_client
    success_client.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_single_danmaku_client_blocks_concurrent_start_while_in_flight(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    start_gate = asyncio.Event()
    in_flight_client = AsyncMock()

    async def slow_start() -> None:
        start_gate.set()
        await asyncio.sleep(0.05)

    in_flight_client.start = slow_start
    duplicate_client = AsyncMock()

    with patch(
        "plugins.live_monitor.live_monitor.DanmakuClient",
        side_effect=[in_flight_client, duplicate_client],
    ) as create_client:
        first_task = asyncio.create_task(monitor._start_single_danmaku_client("111"))
        await start_gate.wait()
        await monitor._start_single_danmaku_client("111")
        await first_task

    create_client.assert_called_once()
    duplicate_client.start.assert_not_awaited()
    assert monitor._danmaku_clients["111"] is in_flight_client


@pytest.mark.asyncio
async def test_stale_start_failure_does_not_remove_replacement_client(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    _, replacement_client = await _run_stale_start_during_restart(monitor)

    assert monitor._danmaku_clients["111"] is replacement_client
    replacement_client.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_start_failure_does_not_remove_restored_client_after_restart_failure(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    async def replacement_fail() -> None:
        raise ConnectionError("replacement start failed")

    stale_client, _ = await _run_stale_start_during_restart(
        monitor,
        replacement_start=replacement_fail,
        restart_expects_error=True,
        restart_error_match="replacement start failed",
    )

    assert monitor._danmaku_clients["111"] is stale_client


@pytest.mark.asyncio
async def test_persist_state_skips_inactive_room(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config = Config(live_monitor_mapping={})

    with patch("plugins.live_monitor.state_store.get_session") as get_session:
        await monitor._persist_state("111")

    get_session.assert_not_called()


@pytest.mark.asyncio
async def test_check_room_status_does_not_mutate_after_target_removed_during_fetch(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.room_states["111"].previous_status = LiveStatus.PREPARING

    class FakeRoomInfo:
        live_status = LiveStatus.LIVE
        live_start_time = 1000

    async def fetch_after_disable(*_args, **_kwargs):
        monitor.config = Config(live_monitor_mapping={})
        return (FakeRoomInfo(), None)

    with (
        patch(
            "plugins.live_monitor.live_monitor.api_manager.get_room_and_user_info",
            side_effect=fetch_after_disable,
        ),
        patch.object(monitor._delivery, "_send_notification", AsyncMock()) as notify,
        patch.object(monitor, "_persist_state", AsyncMock()) as persist,
    ):
        result = await monitor._check_room_status("111")

    assert result is True
    assert monitor.room_states["111"].previous_status == LiveStatus.PREPARING
    notify.assert_not_awaited()
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_initialize_room_does_not_mutate_after_target_removed_during_fetch(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.initialized_rooms["111"] = False

    class FakeRoomInfo:
        live_status = LiveStatus.LIVE
        live_start_time = 1000

        def is_living(self) -> bool:
            return True

    async def fetch_after_disable(*_args, **_kwargs):
        monitor.config = Config(live_monitor_mapping={})
        return (FakeRoomInfo(), None)

    with (
        patch(
            "plugins.live_monitor.live_monitor.api_manager.get_room_and_user_info",
            side_effect=fetch_after_disable,
        ),
        patch.object(monitor, "_persist_state", AsyncMock()) as persist,
    ):
        result = await monitor._initialize_room("111")

    assert result is False
    assert monitor.initialized_rooms["111"] is False
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_live_monitor_registers_config_reload_once(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    _Config, _LiveMonitor, _LiveRoomState = live_monitor_modules
    monitor_mod = sys.modules["plugins.live_monitor.live_monitor"]
    monitor_mod._config_reload_registered = False
    monitor_mod.live_monitor_instance = None

    config = _Config(live_monitor_mapping={"111": ["group1"]})
    fake_monitor = AsyncMock()
    fake_monitor.start_monitoring = AsyncMock()

    with (
        patch.object(monitor_mod, "Config") as config_cls,
        patch.object(monitor_mod, "LiveMonitor", return_value=fake_monitor),
        patch.object(
            monitor_mod.get_config_service(),
            "register_reload_callback",
        ) as register,
    ):
        config_cls.from_service.return_value = config
        await monitor_mod.start_live_monitor()
        await monitor_mod.stop_live_monitor()
        await monitor_mod.start_live_monitor()

    assert register.call_count == 1
    monitor_mod._config_reload_registered = False
    monitor_mod.live_monitor_instance = None


@pytest.mark.asyncio
async def test_reenabled_room_reset_after_stale_inflight_check_repollutes_memory(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """停用后进行中的检查可能把旧基准写回内存，重新启用时必须强制重置。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    disabled_config = Config(live_monitor_mapping={})
    reenabled_config = Config(
        live_monitor_mapping={"111": ["group1"]},
        use_websocket=True,
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=disabled_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_delete_persisted_state",
            new_callable=AsyncMock,
        ),
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    # 模拟停用后过期检查把 initialized=true 的旧基准写回内存（DB 已被拦截）
    monitor.room_states["111"] = LiveRoomState(room_id=111)
    monitor.room_states["111"].previous_status = LiveStatus.LIVE
    monitor.initialized_rooms["111"] = True

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=reenabled_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_delete_persisted_state",
            new_callable=AsyncMock,
        ) as delete_state,
        patch.object(
            monitor,
            "_initialize_room",
            new_callable=AsyncMock,
        ) as initialize_room,
        patch.object(
            monitor,
            "_start_single_danmaku_client",
            new_callable=AsyncMock,
        ),
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    assert monitor.initialized_rooms["111"] is False
    assert monitor.room_states["111"].previous_status == LiveStatus.PREPARING
    delete_state.assert_awaited_once_with("111")
    initialize_room.assert_awaited_once_with("111")


class _FakeLiveRoomInfo:
    live_status = LiveStatus.LIVE
    live_start_time = 1000


class _FakePreparingRoomInfo:
    live_status = LiveStatus.PREPARING


async def _run_stale_handler_during_disable_reenable(
    monitor: Any,
    Config: Any,
    LiveRoomState: Any,
    *,
    stale_previous_status: LiveStatus,
    fresh_previous_status: LiveStatus,
    handler,
    room_info: Any,
) -> tuple[Any, AsyncMock]:
    """在 fetch 进行中模拟停用→重启用替换 room_states，等待过期 handler 完成。"""
    monitor.room_states["111"].previous_status = stale_previous_status
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def slow_fetch(*_args, **_kwargs):
        fetch_started.set()
        await release_fetch.wait()
        return (room_info, None)

    with (
        patch(
            "plugins.live_monitor.live_monitor.api_manager.get_room_and_user_info",
            side_effect=slow_fetch,
        ),
        patch.object(monitor._delivery, "_send_notification", AsyncMock()) as notify,
    ):
        stale_task = asyncio.create_task(handler())
        await fetch_started.wait()

        monitor.config = Config(live_monitor_mapping={})
        monitor.room_states.pop("111")

        monitor.config = Config(live_monitor_mapping={"111": ["group1"]})
        fresh_state = LiveRoomState(room_id=111)
        fresh_state.previous_status = fresh_previous_status
        monitor.room_states["111"] = fresh_state
        monitor.initialized_rooms["111"] = True

        release_fetch.set()
        await stale_task

    return fresh_state, notify


@pytest.mark.asyncio
async def test_stale_check_skips_notification_when_all_targets_cleared_via_sync(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """清空全部目标时 sync 须先 reload_config，否则 in-flight 检查会误推送。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor_mod = sys.modules["plugins.live_monitor.live_monitor"]
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.room_states["111"].previous_status = LiveStatus.PREPARING
    monitor_mod.live_monitor_instance = monitor

    empty_config = Config(live_monitor_mapping={})
    snapshot = AppConfigSnapshot()

    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def slow_fetch(*_args, **_kwargs):
        fetch_started.set()
        await release_fetch.wait()
        return (_FakeLiveRoomInfo(), None)

    try:
        with (
            patch(
                "plugins.live_monitor.live_monitor.Config.from_service",
                return_value=empty_config,
            ),
            patch(
                "plugins.live_monitor.live_monitor.api_manager.init",
                new_callable=AsyncMock,
            ),
            patch(
                "plugins.live_monitor.live_monitor.api_manager.get_room_and_user_info",
                side_effect=slow_fetch,
            ),
            patch.object(monitor, "_delete_persisted_state", new_callable=AsyncMock),
            patch.object(
                monitor._delivery, "_send_notification", AsyncMock()
            ) as notify,
            patch.object(monitor_mod, "stop_live_monitor", new_callable=AsyncMock),
        ):
            stale_task = asyncio.create_task(monitor._check_room_status("111"))
            await fetch_started.wait()

            await monitor_mod.sync_from_config_reload(snapshot)

            release_fetch.set()
            await stale_task

        notify.assert_not_awaited()
        assert "111" not in monitor.room_states
    finally:
        monitor_mod.live_monitor_instance = None


@pytest.mark.asyncio
async def test_stale_check_skips_notification_after_disable_reenable_replaces_state(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """停用并重启用会替换 room_states 条目，过期轮询不得基于 detached 状态误推送。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    fresh_state, notify = await _run_stale_handler_during_disable_reenable(
        monitor,
        Config,
        LiveRoomState,
        stale_previous_status=LiveStatus.PREPARING,
        fresh_previous_status=LiveStatus.LIVE,
        handler=lambda: monitor._check_room_status("111"),
        room_info=_FakeLiveRoomInfo(),
    )

    notify.assert_not_awaited()
    assert monitor.room_states["111"] is fresh_state
    assert monitor.room_states["111"].previous_status == LiveStatus.LIVE


@pytest.mark.asyncio
async def test_stale_live_signal_skips_notification_after_disable_reenable_replaces_state(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """WebSocket 开播信号路径：过期 fetch 不得在停用重启用后基于 detached 状态误推送。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    fresh_state, notify = await _run_stale_handler_during_disable_reenable(
        monitor,
        Config,
        LiveRoomState,
        stale_previous_status=LiveStatus.PREPARING,
        fresh_previous_status=LiveStatus.LIVE,
        handler=lambda: monitor._handle_live_signal("111"),
        room_info=_FakeLiveRoomInfo(),
    )

    notify.assert_not_awaited()
    assert monitor.room_states["111"] is fresh_state
    assert monitor.room_states["111"].previous_status == LiveStatus.LIVE


@pytest.mark.asyncio
async def test_stale_preparing_signal_skips_notification_after_disable_reenable_replaces_state(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """WebSocket 关播信号路径：过期 fetch 不得在停用重启用后基于 detached 状态误推送。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    fresh_state, notify = await _run_stale_handler_during_disable_reenable(
        monitor,
        Config,
        LiveRoomState,
        stale_previous_status=LiveStatus.LIVE,
        fresh_previous_status=LiveStatus.PREPARING,
        handler=lambda: monitor._handle_preparing_signal("111", round_status=None),
        room_info=_FakePreparingRoomInfo(),
    )

    notify.assert_not_awaited()
    assert monitor.room_states["111"] is fresh_state
    assert monitor.room_states["111"].previous_status == LiveStatus.PREPARING


@pytest.mark.asyncio
async def test_stale_danmaku_client_callback_ignored_after_client_replaced(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """Cookie 热重载等场景下旧 WebSocket 客户端回调不得触发通知处理。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    old_client = AsyncMock()
    replacement_client = AsyncMock()

    with patch(
        "plugins.live_monitor.live_monitor.DanmakuClient",
        side_effect=[old_client, replacement_client],
    ):
        await monitor._start_single_danmaku_client("111")
        stale_on_live = old_client.on_live
        await monitor._restart_single_danmaku_client("111")

    with patch.object(
        monitor, "_handle_live_signal", new_callable=AsyncMock
    ) as handle_live:
        await stale_on_live()

    handle_live.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_danmaku_clients_retries_failed_room_on_subsequent_call(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])

    failed_client = AsyncMock()
    failed_client.start = AsyncMock(side_effect=ConnectionError("start failed"))
    success_client = AsyncMock()

    with (
        patch(
            "plugins.live_monitor.live_monitor.DanmakuClient",
            side_effect=[failed_client, success_client],
        ),
        patch(
            "plugins.live_monitor.live_monitor.asyncio.sleep",
            new_callable=AsyncMock,
        ),
    ):
        await monitor._start_danmaku_clients()
        assert "111" not in monitor._danmaku_clients

        await monitor._start_danmaku_clients()

    assert monitor._danmaku_clients["111"] is success_client
    success_client.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_reload_config_starts_websocket_for_rooms_without_active_client(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config.bilibili_cookie = None
    assert "111" not in monitor._danmaku_clients

    updated_config = Config(
        live_monitor_mapping={"111": ["group1"]},
        use_websocket=True,
        bilibili_cookie="DedeUserID=123; buvid3=abc",
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_restart_single_danmaku_client",
            new_callable=AsyncMock,
        ) as restart_client,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    restart_client.assert_awaited_once_with("111")


@pytest.mark.asyncio
async def test_reload_config_restarts_websocket_clients_on_logout(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config.bilibili_cookie = "DedeUserID=123; buvid3=abc"
    old_client = AsyncMock()
    monitor._danmaku_clients["111"] = old_client

    logged_out_config = Config(
        live_monitor_mapping={"111": ["group1"]},
        use_websocket=True,
        bilibili_cookie=None,
    )

    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=logged_out_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(
            monitor,
            "_start_single_danmaku_client",
            new_callable=AsyncMock,
        ) as start_client,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()

    old_client.stop.assert_awaited_once()
    start_client.assert_awaited_once_with("111")


@pytest.mark.asyncio
async def test_websocket_session_does_not_keep_cookies_between_accounts(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    monitor = _make_monitor(*live_monitor_modules, ["111"])
    with (
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init", new_callable=AsyncMock
        ),
        patch(
            "plugins.live_monitor.live_monitor.init_card_image_downloader",
            new_callable=AsyncMock,
        ),
        patch.object(monitor, "_load_persisted_states", new_callable=AsyncMock),
        patch.object(monitor, "_connect_queue"),
    ):
        try:
            await monitor.init_resources()
            jar = monitor._ws_session.cookie_jar
            assert isinstance(jar, aiohttp.DummyCookieJar)
            jar.update_cookies({"old_session": "test"})
            assert not list(jar)
        finally:
            if monitor._ws_session is not None:
                await monitor._ws_session.close()


@pytest.mark.asyncio
async def test_cancelled_cookie_reload_waits_for_detached_client_cleanup(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    monitor = _make_monitor(*live_monitor_modules, ["111"])
    monitor.config.bilibili_cookie = "DedeUserID=111"
    updated = monitor.config.model_copy(update={"bilibili_cookie": None})
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_stop() -> None:
        started.set()
        await release.wait()
        closed.set()

    old = AsyncMock()
    old.stop.side_effect = slow_stop
    monitor._danmaku_clients["111"] = old
    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init", new_callable=AsyncMock
        ) as init_api,
    ):
        reload_task = asyncio.create_task(monitor.reload_config())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert not monitor._danmaku_clients
            for _ in range(2):
                reload_task.cancel()
                await asyncio.sleep(0)
                assert not reload_task.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(reload_task, timeout=1)

    assert closed.is_set()
    old.stop.assert_awaited_once()
    init_api.assert_not_awaited()
    assert not monitor._reload_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("new_cookie", [None, "DedeUserID=222"])
async def test_cookie_change_failure_revokes_old_client_and_retries_current_identity(
    live_monitor_modules: tuple[Any, Any, Any], new_cookie: str | None
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config.bilibili_cookie = "DedeUserID=111"
    old, failed, current = AsyncMock(), AsyncMock(), AsyncMock()
    monitor._danmaku_clients["111"] = old
    updated = monitor.config.model_copy(update={"bilibili_cookie": new_cookie})

    async def fail_start() -> None:
        old.stop.assert_awaited_once()
        raise ConnectionError("start failed")

    failed.start.side_effect = fail_start
    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=updated,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init", new_callable=AsyncMock
        ),
        patch.object(
            monitor, "_delete_persisted_state", new_callable=AsyncMock
        ) as delete_state,
        patch(
            "plugins.live_monitor.live_monitor.DanmakuClient",
            side_effect=[failed, current],
        ) as create,
    ):
        await monitor.reload_config()
        await monitor.drain_reload_tasks()
        delete_state.assert_not_awaited()
        assert "111" not in monitor._danmaku_clients
        old.stop.assert_awaited_once()
        failed.stop.assert_awaited_once()

        await monitor.reload_config()
        await monitor.drain_reload_tasks()
        assert monitor._danmaku_clients == {"111": current}
        assert [call.kwargs["cookie"] for call in create.call_args_list] == [
            new_cookie
        ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("next_change", ["replace", "remove", "disable"])
async def test_late_cookie_restart_failure_cannot_restore_revoked_client(
    live_monitor_modules: tuple[Any, Any, Any], next_change: str
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.config.bilibili_cookie = "DedeUserID=111"
    old, pending, current = AsyncMock(), AsyncMock(), AsyncMock()
    monitor._danmaku_clients["111"] = old
    switching = monitor.config.model_copy(update={"bilibili_cookie": "DedeUserID=222"})
    updates = {
        "replace": {"bilibili_cookie": "DedeUserID=333"},
        "remove": {"live_monitor_mapping": {}},
        "disable": {"use_websocket": False},
    }
    latest = switching.model_copy(update=updates[next_change])
    started, release, connected = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def late_failure() -> None:
        started.set()
        await release.wait()
        raise ConnectionError("superseded")

    pending.start.side_effect = late_failure
    current.start.side_effect = connected.set
    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            side_effect=[switching, latest],
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init", new_callable=AsyncMock
        ),
        patch("plugins.live_monitor.live_monitor.register_poll_job"),
        patch.object(monitor, "_delete_persisted_state", new_callable=AsyncMock),
        patch(
            "plugins.live_monitor.live_monitor.DanmakuClient",
            side_effect=[pending, current],
        ) as create,
    ):
        try:
            await monitor.reload_config()
            await asyncio.wait_for(started.wait(), timeout=1)
            await monitor.reload_config()
            if next_change == "replace":
                await asyncio.wait_for(connected.wait(), timeout=1)
        finally:
            release.set()
            await monitor.drain_reload_tasks()

    old.stop.assert_awaited_once()
    pending.stop.assert_awaited_once()
    current.stop.assert_not_awaited()
    if next_change == "replace":
        assert create.call_args.kwargs["cookie"] == latest.bilibili_cookie
        assert monitor._danmaku_clients == {"111": current}
    else:
        assert not monitor._danmaku_clients
        assert not monitor._danmaku_client_epoch


def test_plugins_package_available_after_live_monitor_tests() -> None:
    import importlib

    plugins = importlib.import_module("plugins")
    assert getattr(plugins, "__path__", None)

    spec = importlib.util.find_spec("plugins.video_monitor")
    assert spec is not None


@pytest.mark.asyncio
async def test_reload_config_does_not_block_on_new_room_init_and_connect(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """新增房间的基准初始化与弹幕连接在后台跑，保存配置的请求不应等它。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    release = asyncio.Event()

    async def slow_init(room_id: str) -> bool:
        await release.wait()
        return True

    new_config = Config(
        live_monitor_mapping={"111": ["group1"], "222": ["group1"]},
        use_websocket=True,
    )
    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=new_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch.object(monitor, "_initialize_room", side_effect=slow_init),
        patch.object(
            monitor, "_start_single_danmaku_client", new_callable=AsyncMock
        ) as start_client,
    ):
        await asyncio.wait_for(monitor.reload_config(), timeout=1)
        start_client.assert_not_awaited()
        release.set()
        await monitor.drain_reload_tasks()

    start_client.assert_awaited_once_with("222")


@pytest.mark.asyncio
async def test_stop_monitoring_cancels_pending_reload_tasks(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    started = asyncio.Event()

    async def hang(room_id: str) -> bool:
        started.set()
        await asyncio.Event().wait()
        return True

    new_config = Config(
        live_monitor_mapping={"111": ["group1"], "222": ["group1"]},
        use_websocket=True,
    )
    with (
        patch(
            "plugins.live_monitor.live_monitor.Config.from_service",
            return_value=new_config,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.init",
            new_callable=AsyncMock,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.close",
            new_callable=AsyncMock,
        ),
        patch("plugins.live_monitor.live_monitor.remove_poll_job"),
        patch(
            "plugins.live_monitor.live_monitor.close_card_image_downloader",
            new_callable=AsyncMock,
        ),
        patch.object(monitor, "_initialize_room", side_effect=hang),
    ):
        await monitor.reload_config()
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(monitor.stop_monitoring(), timeout=1)

    assert not monitor._reload_tasks


@pytest.mark.asyncio
async def test_start_danmaku_clients_stops_when_websocket_disabled_midway(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """后台启动批次进行中关闭 WebSocket，后续房间不应再被连接。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])

    async def disable_after_first(room_id: str) -> None:
        monitor.config.use_websocket = False

    with patch.object(
        monitor, "_start_single_danmaku_client", side_effect=disable_after_first
    ) as start_client:
        await monitor._start_danmaku_clients()

    start_client.assert_awaited_once_with("111")


@pytest.mark.asyncio
async def test_start_danmaku_clients_skips_room_removed_midway(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111", "222"])

    async def remove_second(room_id: str) -> None:
        monitor.config.live_monitor_mapping.pop("222", None)

    with patch.object(
        monitor, "_start_single_danmaku_client", side_effect=remove_second
    ) as start_client:
        await monitor._start_danmaku_clients()

    start_client.assert_awaited_once_with("111")


@pytest.mark.asyncio
async def test_stop_danmaku_clients_tolerates_concurrent_registration(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    first = AsyncMock()

    async def register_other_during_stop() -> None:
        monitor._danmaku_clients["222"] = AsyncMock()

    first.stop.side_effect = register_other_during_stop
    monitor._danmaku_clients["111"] = first

    await monitor._stop_danmaku_clients()

    assert monitor._danmaku_clients == {}


@pytest.mark.asyncio
async def test_stop_monitoring_keeps_shared_api_manager_open(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    """api_manager 与 B 站链接解析共用，监控停止（如 Bot 断线）不能关掉它。"""
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    monitor.is_running = True

    with (
        patch("plugins.live_monitor.live_monitor.remove_poll_job"),
        patch(
            "plugins.live_monitor.live_monitor.close_card_image_downloader",
            new_callable=AsyncMock,
        ),
        patch(
            "plugins.live_monitor.live_monitor.api_manager.close",
            new_callable=AsyncMock,
        ) as shared_close,
    ):
        await monitor.stop_monitoring()

    shared_close.assert_not_awaited()


@pytest.mark.asyncio
async def test_init_room_states_tolerates_rooms_added_during_startup(
    live_monitor_modules: tuple[Any, Any, Any],
) -> None:
    Config, LiveMonitor, LiveRoomState = live_monitor_modules
    monitor = _make_monitor(Config, LiveMonitor, LiveRoomState, ["111"])
    seen: list[str] = []

    async def initialize(room_id: str) -> bool:
        seen.append(room_id)
        # 启动期间配置热重载新增房间。
        monitor.room_states["222"] = LiveRoomState(room_id=222)
        return True

    with patch.object(monitor, "_initialize_room", side_effect=initialize):
        await monitor._init_room_states()

    assert seen == ["111"]
