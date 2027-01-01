"""Startup logs describe the polling service and the optional browser independently."""

import asyncio
import sys
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from nonebot.log import logger
from test_bilibili_official_links import _load_plugin

import utils.screenshot.screenshot as ss
from shared.logging.broadcast import LogEntry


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


@pytest.mark.parametrize("kind", ["dynamic", "live"])
@pytest.mark.parametrize("fault", ["missing", "remove", "close", "stop"])
async def test_real_startup_cleanup_does_not_chain_or_repeat_failure(
    monkeypatch, kind, fault
):
    plugin = _load_plugin(f"startup_logging_{kind}", f"{kind}_monitor")
    mod = plugin.dynamic_monitor if kind == "dynamic" else plugin.live_monitor_mod
    cls = mod.DynamicMonitor if kind == "dynamic" else mod.LiveMonitor
    instance = f"{kind}_monitor_instance"
    monkeypatch.setattr(mod, instance, None)
    monkeypatch.setattr(mod, "_lifecycle_lock", asyncio.Lock())
    monkeypatch.setattr(mod, "_ensure_config_reload_registered", MagicMock())
    if kind == "dynamic":
        monkeypatch.setattr(mod, "get_push_dispatcher", MagicMock())
        config = mod.Config(
            dynamic_monitor_mapping={"1": ["2"]}, enable_screenshot=False
        )
    else:
        monkeypatch.setattr(mod, "close_card_image_downloader", AsyncMock())
        config = mod.Config(live_monitor_mapping={"1": ["2"]})
    monkeypatch.setattr(mod.Config, "from_service", lambda: config)

    owners = []
    private_cause = "private-cause-marker"
    private_message = "private-init-marker"
    private_cleanup = "private-cleanup-marker"
    contexts = []

    def fail_cleanup():
        contexts.append(sys.exception())
        try:
            raise ValueError(private_cause)
        except ValueError as cause:
            raise OSError(private_cleanup) from cause

    session = SimpleNamespace(closed=False, close=AsyncMock())
    if fault == "close":
        session.close.side_effect = fail_cleanup

    async def fail_after_open(owner):
        owners.append(owner)
        if fault == "stop":
            owner._cancel_reload_tasks = AsyncMock(side_effect=fail_cleanup)
        if kind == "dynamic":
            owner.session = session
        else:
            owner._ws_session = session
        try:
            raise ValueError(private_cause)
        except ValueError as cause:
            raise ConnectionError(private_message) from cause

    monkeypatch.setattr(cls, "init_resources", fail_after_open)
    scheduler = AsyncIOScheduler()
    remove_job = scheduler.remove_job

    def remove(job_id):
        if fault == "remove":
            fail_cleanup()
        contexts.append(sys.exception())
        remove_job(job_id)  # 没有已注册任务，真实调度器会抛 JobLookupError。

    monkeypatch.setattr(scheduler, "remove_job", remove)
    monkeypatch.setattr(
        sys.modules[mod.remove_poll_job.__module__], "scheduler", scheduler
    )
    output = []
    sink = logger.add(output.append, level="WARNING", diagnose=False)
    try:
        await getattr(mod, f"start_{kind}_monitor")()
    finally:
        logger.remove(sink)
    session.close.assert_awaited_once()
    assert not owners[0].is_running
    assert getattr(mod, instance) is None
    assert contexts and all(context is None for context in contexts)
    assert "private-" not in "".join(output)
    assert len(output) == 1 + int(fault != "missing")
    _assert_safe_error(output[0], "ERROR", "ConnectionError", "fail_after_open")
    if fault != "missing":
        _assert_safe_error(output[1], "WARNING", "OSError", "fail_cleanup")
        if fault == "remove":
            assert output[1].record["function"] == "remove_poll_job"


def _assert_safe_error(error, level, name, origin):
    assert error.record["level"].name == level
    assert "Traceback (most recent call last)" in error
    assert f"in {origin}" in error
    assert "direct cause" not in error and "During handling" not in error
    summary = LogEntry.from_loguru_record(error.record).message
    assert name in summary
    assert "test_monitor_startup_logging.py:" in summary and origin in summary
    assert "private-" not in summary
    detail = error.record["exception"]
    assert detail.traceback is not None
    assert detail.value.args == (name,)
    assert detail.value.__context__ is detail.value.__cause__ is None


async def test_live_reload_initializes_new_room_during_first_poll(
    monkeypatch, messages
):
    mod = _load_plugin("startup_logging_live", "live_monitor").live_monitor_mod
    owner = mod.LiveMonitor(
        mod.Config(live_monitor_mapping={"1": ["2"]}, use_websocket=False)
    )
    owner.room_states["1"] = mod.LiveRoomState(room_id=1)
    updated = owner.config.model_copy(
        update={"live_monitor_mapping": {"1": ["2"], "2": ["3"]}}
    )
    monkeypatch.setattr(mod.Config, "from_service", lambda: updated)
    monkeypatch.setattr(mod.api_manager, "init", AsyncMock())
    owner.init_resources = AsyncMock()
    owner._delete_persisted_state = AsyncMock()
    register = MagicMock()
    monkeypatch.setattr(mod, "register_poll_job", register)
    waiting, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def initialize(room_id):
        calls.append(room_id)
        if room_id == "1":
            waiting.set()
            await release.wait()
        owner.initialized_rooms[room_id] = True
        return True

    owner._initialize_room = initialize
    startup = asyncio.create_task(owner.start_monitoring())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        await owner.reload_config()
        await owner.drain_reload_tasks()
        assert calls == ["1", "2"]
        assert owner.initialized_rooms["2"]
        register.assert_not_called()
        assert not any("直播监控已启动" in line for line in messages)
    finally:
        release.set()
        await startup
    register.assert_called_once()
    assert owner.initialized_rooms == {"1": True, "2": True}
    assert sum("直播监控已启动" in line for line in messages) == 1


@pytest.mark.parametrize("kind", ["dynamic", "live"])
@pytest.mark.parametrize("fault", ["none", "close", "remove", "cancel"])
async def test_shutdown_reports_once_and_releases_independent_resources(
    kind, fault, monkeypatch, messages
):
    plugin = _load_plugin(f"startup_logging_{kind}", f"{kind}_monitor")
    mod = plugin.dynamic_monitor if kind == "dynamic" else plugin.live_monitor_mod
    session = SimpleNamespace(closed=False, close=AsyncMock())
    last = AsyncMock()
    if kind == "dynamic":
        owner = mod.DynamicMonitor(
            mod.Config(enable_screenshot=True, image_mode="screenshot")
        )
        owner.session = session
        monkeypatch.setattr(mod, "close_screenshot_service", last)
    else:
        owner = mod.LiveMonitor(mod.Config())
        owner._ws_session = session
        monkeypatch.setattr(mod, "close_card_image_downloader", last)
        monkeypatch.setattr(plugin.api_manager, "close", AsyncMock())
    owner.is_running = True
    monkeypatch.setattr(mod, f"{kind}_monitor_instance", owner)
    monkeypatch.setattr(mod, "_lifecycle_lock", asyncio.Lock())
    scheduler = MagicMock()
    monkeypatch.setattr(
        sys.modules[mod.remove_poll_job.__module__], "scheduler", scheduler
    )
    if fault == "close":
        session.close.side_effect = OSError("private-close")
    elif fault == "remove":
        scheduler.remove_job.side_effect = OSError("private-remove")
    elif fault == "cancel":
        session.close.side_effect = asyncio.CancelledError

    messages.clear()
    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await plugin._shutdown_monitor()
    else:
        await plugin._shutdown_monitor()
        assert getattr(mod, f"{kind}_monitor_instance") is None
        scheduler.remove_job.assert_called_once()
        last.assert_awaited_once()
        if kind == "live":
            plugin.api_manager.close.assert_awaited_once()
    session.close.assert_awaited_once()
    assert not owner.is_running
    assert sum("监控已停止" in line for line in messages) == int(fault == "none")
    assert sum("OSError" in line for line in messages) == int(
        fault in ("close", "remove")
    )
    assert not any("完全停止" in line or "private-" in line for line in messages)


async def test_live_client_stop_failure_keeps_closing_other_clients(
    monkeypatch, messages
):
    mod = _load_plugin("startup_logging_live", "live_monitor").live_monitor_mod
    owner = mod.LiveMonitor(mod.Config())
    first = AsyncMock(side_effect=OSError("private-client"))
    second = AsyncMock()
    owner._danmaku_clients.update(
        {
            "1": SimpleNamespace(stop=first),
            "2": SimpleNamespace(stop=second),
        }
    )
    monkeypatch.setattr(mod, "remove_poll_job", MagicMock())
    monkeypatch.setattr(mod, "close_card_image_downloader", AsyncMock())
    messages.clear()
    assert await owner.stop_monitoring() is False
    first.assert_awaited_once()
    second.assert_awaited_once()
    mod.close_card_image_downloader.assert_awaited_once()
    assert not owner._danmaku_clients
    assert len(messages) == 1 and "OSError" in messages[0]
    assert "private-" not in messages[0]
