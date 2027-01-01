"""更新 B 站调度失败后，相同配置仍重试，WebSocket 单独生效。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin

from shared.config import service


@pytest.fixture
def runtime(plugin, monkeypatch):
    cfg = service.ConfigService()
    monkeypatch.setattr(cfg, "load", AsyncMock(return_value=cfg.snapshot))
    monkeypatch.setattr(service, "get_config_service", lambda: cfg)
    lines = []
    sink = logger.add(lines.append, level="INFO", diagnose=False)

    def create(kind, *, ws=True):
        mod = plugin(f"{kind}_monitor", f"{kind}_monitor")
        setattr(cfg.snapshot, f"{kind}_monitor_mapping", {"123": ["456"]})
        cfg.snapshot.live_monitor_use_websocket = ws
        cfg.snapshot.dynamic_enable_screenshot = False
        cfg.register_reload_callback(mod._on_config_reload)
        config = mod.Config.from_service()
        if kind == "live":
            owner = mod.LiveMonitor(config)
            owner.room_states["123"] = mod.LiveRoomState(room_id=123)
            owner.initialized_rooms["123"] = True
            monkeypatch.setattr(mod.api_manager, "init", AsyncMock())
            monkeypatch.setattr(mod, "LIVE_DANMAKU_CLIENT_START_GAP_SECONDS", 0)
        else:
            owner = mod.DynamicMonitor(config)
            owner.last_dynamic_ids["123"] = 99
            owner.initialized_uids["123"] = True
        owner.is_running = True
        monkeypatch.setattr(mod, f"{kind}_monitor_instance", owner)
        monkeypatch.setattr(
            mod,
            "register_poll_job",
            Mock(side_effect=[OSError("private-schedule"), None]),
        )
        return mod, owner

    try:
        yield create, cfg, lines
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(lines)


async def _fail_then_retry(cfg, lines):
    await cfg.reload()
    assert any("回调失败" in line for line in lines)
    assert not any("配置已热重载" in line or "配置热重载完成" in line for line in lines)
    lines.clear()
    await cfg.reload()
    assert any("配置已热重载" in line for line in lines)
    assert any("配置热重载完成" in line for line in lines)
    await cfg.reload()


@pytest.mark.parametrize("change_mode", [True, False])
async def test_dynamic_retry_reuses_progress(runtime, change_mode):
    create, cfg, lines = runtime
    mod, owner = create("dynamic")
    cfg.snapshot.dynamic_monitor_interval = 120
    cfg.snapshot.dynamic_monitor_use_stagger = not change_mode
    await _fail_then_retry(cfg, lines)
    assert mod.register_poll_job.call_count == 2
    params = mod.register_poll_job.call_args.kwargs
    assert params["monitor_interval"] == 120
    assert params["use_stagger_poll"] is not change_mode
    assert owner.last_dynamic_ids == {"123": 99}


async def test_live_disable_revokes_callbacks_even_before_reschedule(
    runtime, monkeypatch
):
    create, cfg, lines = runtime
    mod, owner = create("live")
    client = AsyncMock()
    monkeypatch.setattr(mod, "DanmakuClient", Mock(return_value=client))
    await owner._start_single_danmaku_client("123")
    owner._handle_live_signal = AsyncMock()
    owner._handle_preparing_signal = AsyncMock()
    cfg.snapshot.live_monitor_use_websocket = False

    async def stopping():
        await client.on_live()
        await client.on_preparing(0)

    client.stop.side_effect = stopping
    await cfg.reload()
    client.stop.assert_awaited_once()
    await client.on_live()
    owner._handle_live_signal.assert_not_awaited()
    owner._handle_preparing_signal.assert_not_awaited()
    assert not owner._danmaku_clients
    assert any("回调失败" in line for line in lines)
    assert not any("配置已热重载" in line for line in lines)
    await cfg.reload()
    await cfg.reload()
    assert mod.register_poll_job.call_count == 2
    assert mod.register_poll_job.call_args.args == (owner._check_all_targets, 60)
    client.stop.assert_awaited_once()
    assert any("WebSocket=关闭" in line for line in lines)


async def test_live_enable_does_not_duplicate_handshake_on_schedule_retry(
    runtime, monkeypatch
):
    create, cfg, lines = runtime
    mod, owner = create("live", ws=False)
    client = AsyncMock()
    monkeypatch.setattr(mod, "DanmakuClient", Mock(return_value=client))
    cfg.snapshot.live_monitor_use_websocket = True
    await _fail_then_retry(cfg, lines)
    await owner.drain_reload_tasks()
    client.start.assert_awaited_once()
    assert mod.register_poll_job.call_count == 2
    assert mod.register_poll_job.call_args.args == (owner._check_all_targets, 300)


async def test_live_cancelled_switch_retries_with_latest_interval(runtime):
    create, cfg, lines = runtime
    mod, owner = create("live")
    owner._stop_danmaku_clients = AsyncMock(side_effect=[asyncio.CancelledError, True])
    cfg.snapshot.live_monitor_use_websocket = False
    with pytest.raises(asyncio.CancelledError):
        await owner.reload_config()
    assert not any("配置已热重载" in line for line in lines)
    cfg.snapshot.live_monitor_interval = 145
    await _fail_then_retry(cfg, lines)
    assert owner._stop_danmaku_clients.await_count == 2
    assert mod.register_poll_job.call_count == 2
    assert mod.register_poll_job.call_args.args == (owner._check_all_targets, 145)
