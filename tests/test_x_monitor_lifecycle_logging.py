"""X 监控只在调度就绪、资源全部释放之后报告相应的成功状态。"""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from apscheduler.jobstores.base import JobLookupError
from nonebot.log import logger
from test_bilibili_official_links import _load_plugin


@pytest.fixture
def lifecycle(monkeypatch):
    plugin = _load_plugin("logging_x_lifecycle", "x_monitor")
    mod = plugin.x_monitor
    config = mod.Config(
        x_monitor_mapping={"alice": ["10001"]}, x_api_bearer="private-key"
    )
    monkeypatch.setattr(mod.Config, "from_service", lambda: config)
    monkeypatch.setattr(mod, "x_monitor_instance", None)
    monkeypatch.setattr(mod, "_lifecycle_lock", asyncio.Lock())
    monkeypatch.setattr(mod, "_ensure_config_reload_registered", Mock())
    session = SimpleNamespace(closed=False, close=AsyncMock())
    monkeypatch.setattr(mod, "create_session", Mock(return_value=session))
    monkeypatch.setattr(mod.XMonitor, "_load_persisted_states", AsyncMock())
    dispatcher = Mock()
    monkeypatch.setattr(mod, "get_push_dispatcher", lambda: dispatcher)
    scheduler = Mock()
    monkeypatch.setattr(
        sys.modules[mod.remove_poll_job.__module__], "scheduler", scheduler
    )
    lines = []
    sink = logger.add(lines.append, level="INFO", diagnose=False)
    try:
        yield plugin, scheduler, session, lines
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(lines)


@pytest.mark.parametrize("fault", ["register", "resource", "cancel"])
async def test_failed_start_cleans_resources_without_claiming_success(lifecycle, fault):
    plugin, scheduler, session, lines = lifecycle
    mod = plugin.x_monitor

    def remove(job_id):
        assert sys.exception() is None
        raise JobLookupError(job_id)

    scheduler.remove_job.side_effect = remove
    if fault == "register":
        scheduler.add_job.side_effect = OSError("private-scheduler")
    elif fault == "resource":
        mod.XMonitor._load_persisted_states.side_effect = OSError("private-storage")
    else:
        mod.XMonitor._load_persisted_states.side_effect = asyncio.CancelledError

    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await plugin._on_startup()
    else:
        await plugin._on_startup()

    assert mod.x_monitor_instance is None
    scheduler.remove_job.assert_called_once()
    session.close.assert_awaited_once()
    assert not any("已启动" in line or "完全停止" in line for line in lines)
    diagnostics = [line.record for line in lines if line.record["level"].no >= 30]
    if fault == "cancel":
        assert not diagnostics
    else:
        (failure,) = diagnostics
        assert failure["level"].name == "ERROR"
        assert "启动 X 监控失败" in failure["message"]
        assert "OSError" in failure["message"]


@pytest.mark.parametrize(
    "fault", ["none", "unregister", "timeline", "scheduler", "reload", "drain", "close"]
)
async def test_shutdown_keeps_cleaning_after_individual_failures(lifecycle, fault):
    plugin, scheduler, session, lines = lifecycle
    mod = plugin.x_monitor

    def register(*args, **kwargs):
        assert not mod.x_monitor_instance.is_running
        assert not any("X 监控已启动" in line for line in lines)

    scheduler.add_job.side_effect = register
    await plugin._on_startup()
    await mod.start_x_monitor()
    owner = mod.x_monitor_instance
    assert owner.is_running
    scheduler.add_job.assert_called_once()
    assert sum("X 监控已启动" in line for line in lines) == 1
    owner.dispatcher.get_handler.return_value = owner._handler
    owner._timeline.stop = AsyncMock()
    owner._cancel_reload_tasks = AsyncMock()
    owner._drain_pending_deliveries = AsyncMock()
    steps = {
        "unregister": owner.dispatcher.unregister_handler,
        "timeline": owner._timeline.stop,
        "scheduler": scheduler.remove_job,
        "reload": owner._cancel_reload_tasks,
        "drain": owner._drain_pending_deliveries,
        "close": session.close,
    }
    if fault != "none":
        steps[fault].side_effect = RuntimeError("private-shutdown")
    lines.clear()
    await plugin._on_shutdown()
    await plugin._on_shutdown()
    assert mod.x_monitor_instance is None
    assert not owner.is_running and owner._stopped
    assert owner.session is owner.client is None
    for step in steps.values():
        step.assert_called_once()
        if isinstance(step, AsyncMock):
            step.assert_awaited_once()
    assert sum("正在停止 X 监控" in line for line in lines) == 1
    assert sum("完全停止" in line for line in lines) == int(fault == "none")
    failures = [line.record for line in lines if line.record["level"].no >= 30]
    assert len(failures) == int(fault != "none")
    if failures:
        assert "RuntimeError" in failures[0]["message"]
        assert failures[0]["level"].name == "WARNING"


async def test_shutdown_propagates_cancel_without_announcing_success(lifecycle):
    plugin, _, session, lines = lifecycle
    await plugin._on_startup()
    session.close.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await plugin._on_shutdown()
    assert not any("完全停止" in line for line in lines)
    assert not any(line.record["level"].no >= 30 for line in lines)
