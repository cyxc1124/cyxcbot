"""Overlapping manual and scheduled checks share one follow-up poll."""

import asyncio
from types import SimpleNamespace

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin

from admin.services import monitor_bridge
from shared.monitor.check_cycle import SUCCESS_HEARTBEAT_CYCLES


@pytest.fixture
def messages():
    records = []
    sink = logger.add(
        lambda line: records.append(line.record["message"]), level="DEBUG"
    )
    try:
        yield records
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("source", ["dynamic", "x"])
async def test_overlapping_checks_report_one_deferred_poll(
    source, plugin, monkeypatch, messages
):
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def collect(key, *_):
        nonlocal calls
        if key != target:
            return key == "200"
        calls += 1
        started.set()
        await release.wait()
        return calls == 2 and source == "x"

    if source == "dynamic":
        target, suffix = "100", "uids"
        mod = plugin("dynamic_monitor", "dynamic_monitor")
        config = mod.Config(dynamic_monitor_mapping={target: []})
        monitor = mod.DynamicMonitor(config)
        trigger = monitor_bridge.trigger_dynamic_check
        monkeypatch.setattr(
            monitor_bridge, "get_dynamic_monitor_instance", lambda: monitor
        )
    else:
        target, suffix = "alice", "usernames"
        mod = plugin("x_monitor", "x_monitor")
        config = mod.Config(x_monitor_mapping={target: []})
        monitor = mod.XMonitor(config)
        monitor.session = SimpleNamespace(closed=False)
        monitor.client = SimpleNamespace(bearer="test")
        trigger = monitor_bridge.trigger_x_check
        monkeypatch.setattr(monitor_bridge, "get_x_monitor_instance", lambda: monitor)

    service = SimpleNamespace(get_snapshot=lambda: config)
    monkeypatch.setattr(monitor_bridge, "get_config_service", lambda: service)
    monitor.is_running = True
    monitor._timeline = SimpleNamespace(check=collect, collect=collect)
    first = asyncio.create_task(monitor._check_target(target))
    try:
        await asyncio.wait_for(started.wait(), 3)
        response = await asyncio.wait_for(trigger(), 3)
        assert not response["success"]
        assert "待补查" in response["message"]
        assert response["result"] == {
            f"checked_{suffix}": [],
            f"failed_{suffix}": [],
            f"deferred_{suffix}": [target],
        }
        for _ in range(SUCCESS_HEARTBEAT_CYCLES):
            await monitor._check_all_targets()
            await monitor._check_next_target()
        assert monitor.last_check_at is None
        assert any("手动" in line and "待补查" in line for line in messages)
        assert not any("全部成功" in line for line in messages)
        mapping = getattr(config, f"{source}_monitor_mapping")
        mapping.update({"200": [], "300": []})
        mixed = await trigger()
        assert mixed["success"]
        assert mixed["result"] == {
            f"checked_{suffix}": ["200"],
            f"failed_{suffix}": ["300"],
            f"deferred_{suffix}": [target],
        }
        assert "1 个成功，1 个失败" in mixed["message"]
        assert any("待补查" in line and "1 个失败" in line for line in messages)
        assert calls == 1
    finally:
        release.set()
        await first
        await monitor._drain_pending_deliveries()
    assert calls == 2
    status = "成功" if source == "x" else "失败"
    assert any(f"补查 {target} {status}" in line for line in messages)


@pytest.mark.parametrize("change", ["stop", "remove", "replace"])
@pytest.mark.parametrize("source", ["dynamic", "x"])
async def test_recheck_ignores_result_that_became_stale(
    source, change, plugin, messages
):
    if source == "dynamic":
        mod = plugin("dynamic_monitor", "dynamic_monitor")
        target = "100"
        monitor = mod.DynamicMonitor(mod.Config(dynamic_monitor_mapping={target: []}))
    else:
        mod = plugin("x_monitor", "x_monitor")
        target = "alice"
        monitor = mod.XMonitor(mod.Config(x_monitor_mapping={target: []}))
        monitor.session = SimpleNamespace(closed=False)
        monitor.client = SimpleNamespace(bearer="test")
    monitor.is_running = True
    monitor.last_check_at = "previous"
    started = asyncio.Event()
    release = asyncio.Event()

    async def check(_):
        started.set()
        await release.wait()
        return change == "replace"

    recheck = asyncio.create_task(monitor._recheck((target, 0), check))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if change == "stop":
            monitor.is_running = False
        elif change == "remove":
            getattr(monitor.config, f"{source}_monitor_mapping").pop(target)
        else:
            monitor._bump_check_generation(target)
    finally:
        release.set()
        await recheck

    assert not monitor._target_delivery_checks
    assert monitor.last_check_at == "previous"
    assert not any(f"补查 {target}" in line for line in messages)
