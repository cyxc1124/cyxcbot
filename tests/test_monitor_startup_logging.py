"""Startup logs describe the polling service and the optional browser independently."""

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import _load_plugin

import utils.screenshot.screenshot as ss


@pytest.fixture
def messages():
    lines = []
    handler = logger.add(lambda row: lines.append(row.record["message"]), level="INFO")
    try:
        yield lines
    finally:
        logger.remove(handler)


@pytest.mark.parametrize("kind", ["dynamic", "live"])
@pytest.mark.parametrize(
    "outcome", ["disabled", "ready", "resource", "scheduler", "cancel"]
)
async def test_connect_reports_start_only_after_registration(
    kind, outcome, monkeypatch, messages
):
    plugin = _load_plugin(f"startup_logging_{kind}", f"{kind}_monitor")
    mod = plugin.dynamic_monitor if kind == "dynamic" else plugin.live_monitor_mod
    connect = getattr(plugin, f"_start_{kind}_on_connect")
    instance = f"{kind}_monitor_instance"
    cls = mod.DynamicMonitor if kind == "dynamic" else mod.LiveMonitor
    label = "动态监控" if kind == "dynamic" else "直播监控"
    monkeypatch.setattr(plugin, "is_console_bot", lambda _: False)
    monkeypatch.setattr(mod, "_ensure_config_reload_registered", MagicMock())
    monkeypatch.setattr(mod, instance, None)
    monkeypatch.setattr(mod, "_lifecycle_lock", asyncio.Lock())
    if kind == "dynamic":
        monkeypatch.setattr(mod, "get_push_dispatcher", MagicMock())
    else:
        monkeypatch.setattr(cls, "_init_room_states", AsyncMock(return_value=1))
        monkeypatch.setattr(cls, "_start_danmaku_clients", AsyncMock())
    config = mod.Config(
        **{f"{kind}_monitor_mapping": {} if outcome == "disabled" else {"1": ["2"]}}
    )
    monkeypatch.setattr(mod.Config, "from_service", lambda: config)
    init = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(cls, "init_resources", init)
    monkeypatch.setattr(cls, "stop_monitoring", stop)
    register = MagicMock()
    monkeypatch.setattr(mod, "register_poll_job", register)
    if outcome == "resource":
        init.side_effect = RuntimeError("untrusted")
    elif outcome == "scheduler":
        register.side_effect = RuntimeError("untrusted")
    elif outcome == "cancel":
        init.side_effect = asyncio.CancelledError

    messages.clear()
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await connect(SimpleNamespace(self_id=1))
    else:
        await connect(SimpleNamespace(self_id=1))
    if outcome == "ready":
        owner = getattr(mod, instance)
        assert owner.is_running
        await owner.drain_reload_tasks()
        await connect(SimpleNamespace(self_id=2))
        register.assert_called_once()
        stop.assert_not_awaited()
        (ready,) = [line for line in messages if label + "已启动" in line]
        if kind == "live":
            assert "后台连接中" in ready and "等待复查" in ready
            owner._start_danmaku_clients.assert_awaited_once()
    else:
        assert getattr(mod, instance) is None
        assert not any(label + "已启动" in line for line in messages)
        if outcome == "disabled":
            init.assert_not_awaited()
            stop.assert_not_awaited()
        else:
            stop.assert_awaited_once()
        if outcome in ("scheduler", "resource"):
            assert sum("启动" + label + "失败" in line for line in messages) == 1
    assert not any("初始化完成" in line or "untrusted" in line for line in messages)


@pytest.mark.parametrize(
    "mode", ["missing", "disconnected", "ready", "card", "disabled"]
)
async def test_screenshot_readiness_does_not_block_monitor(mode, monkeypatch, messages):
    plugin = _load_plugin("startup_logging_dynamic", "dynamic_monitor")
    mod = plugin.dynamic_monitor
    monkeypatch.setattr(ss, "PLAYWRIGHT_AVAILABLE", mode != "missing")
    monkeypatch.setattr(ss.BilibiliConfig, "get_bilibili_cookie", lambda: "")
    monkeypatch.setattr(ss, "dynamic_screenshot", ss.DynamicScreenshot())
    monkeypatch.setattr(ss, "_screenshot_semaphore", asyncio.Semaphore(2))
    monkeypatch.setattr(ss, "_close_lock", asyncio.Lock())
    browser = SimpleNamespace(is_connected=lambda: mode != "disconnected")
    resources = AsyncExitStack()
    closed = AsyncMock()
    resources.push_async_callback(closed)
    init = AsyncMock(return_value=(SimpleNamespace(browser=browser), resources))
    monkeypatch.setattr(ss, "_init_browser", init)
    service = AsyncMock(wraps=ss.init_screenshot_service)
    monkeypatch.setattr(mod, "init_screenshot_service", service)
    monkeypatch.setattr(mod.aiohttp, "ClientSession", MagicMock())
    cfg = mod.Config(
        dynamic_monitor_mapping={"1": ["2"]},
        enable_screenshot=mode != "disabled",
        image_mode="card" if mode == "card" else "screenshot",
    )
    owner = mod.DynamicMonitor(cfg)
    owner._load_persisted_states = AsyncMock()
    owner._connect_queue = AsyncMock()
    owner._schedule_poll_job = MagicMock()
    messages.clear()
    await owner.start_monitoring()
    assert owner.is_running
    assert sum("动态监控已启动" in line for line in messages) == 1
    assert sum("动态截图服务已启动" in line for line in messages) == int(
        mode == "ready"
    )
    assert not any(
        "浏览器初始化成功" in line or "浏览器初始化完成" in line for line in messages
    )
    if mode in ("card", "disabled"):
        service.assert_not_awaited()
        assert any("未启用" in line for line in messages)
    elif mode == "ready":
        assert ss.dynamic_screenshot.browser_alive
        await ss.close_screenshot_service()
        closed.assert_awaited_once()
    else:
        assert any("暂不可用" in line for line in messages)
        if mode == "missing":
            init.assert_not_awaited()
            assert any("playwright" in line.lower() for line in messages)
        else:
            closed.assert_awaited_once()
