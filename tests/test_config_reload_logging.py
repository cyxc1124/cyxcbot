"""Reload diagnostics must distinguish a returned snapshot from applied settings."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules


@pytest.fixture
def runtime(monkeypatch):
    config_service, *_ = _ensure_real_db_modules()
    from shared.push import policy

    cfg = config_service()
    active = policy.parse_policy({policy.VERSION_KEY: "1"})
    cfg.observe_push_policy(active)
    cfg._apply_push_policy(active)
    cfg._push_loaded = policy.parse_policy({policy.VERSION_KEY: "2"})
    cfg.observe_push_policy(cfg._push_loaded)
    monkeypatch.setattr(cfg, "load", AsyncMock(return_value=cfg.snapshot))
    records = []
    sink = logger.add(
        lambda line: records.append(line.record),
        filter=lambda record: "配置热重载" in record["message"],
        diagnose=False,
    )
    try:
        yield cfg, records
    finally:
        logger.remove(sink)
    assert all(record["exception"] is None for record in records)
    assert all("private-" not in record["message"] for record in records)


async def test_reload_failure_preserves_snapshot_and_reports_pending_policy(runtime):
    cfg, records = runtime

    async def broken(_):
        raise RuntimeError("private-callback")

    async def cancelled(_):
        raise asyncio.CancelledError("private-cancellation")

    later = AsyncMock()
    remove_broken = cfg.register_reload_callback(broken)
    remove_cancelled = cfg.register_reload_callback(cancelled)
    cfg.register_reload_callback(later)
    assert await cfg.reload() is cfg.snapshot
    later.assert_awaited_once_with(cfg.snapshot)
    assert cfg.push_effective_version == 1
    (record,) = records
    assert record["level"].name == "ERROR"
    message = record["message"]
    assert "回调失败 1 个" in message and "回调已取消 1 个" in message
    assert __name__ in message and "broken（RuntimeError）" in message
    assert "cancelled（CancelledError）" in message
    assert "推送策略尚未完全应用（保存版本 2，生效版本 1）" in message
    assert "配置热重载完成" not in message

    remove_broken()
    remove_cancelled()
    assert await cfg.reload() is cfg.snapshot
    assert cfg.push_effective_version == 2
    assert records[-1]["level"].name == "INFO"
    assert records[-1]["message"] == "配置热重载完成"


async def test_cancelled_callback_with_unchanged_policy_does_not_report_pending(
    runtime,
):
    cfg, records = runtime
    cfg._apply_push_policy(cfg._push_loaded)
    cfg.register_reload_callback(AsyncMock(side_effect=asyncio.CancelledError))
    assert await cfg.reload() is cfg.snapshot
    (record,) = records
    assert record["level"].name == "WARNING"
    assert "回调已取消 1 个" in record["message"]
    assert "推送策略" not in record["message"]


@pytest.mark.parametrize("stop, swallow", [(True, False), (True, True), (False, False)])
async def test_interruption_does_not_announce_completion(runtime, stop, swallow):
    cfg, records = runtime
    entered = asyncio.Event()

    async def wait(_):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not swallow:
                raise

    later = AsyncMock()
    cfg.register_reload_callback(wait)
    cfg.register_reload_callback(later)
    async with asyncio.timeout(3):
        task = asyncio.create_task(cfg.reload())
        await entered.wait()
        if stop:
            cfg.stop_reloads()
        else:
            cfg._reload_task.cancel()
        if swallow:
            assert await task is cfg.snapshot
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
    later.assert_not_awaited()
    assert cfg.push_effective_version == 1
    (record,) = records
    assert record["level"].name == "WARNING"
    assert ("已停止" if stop else "已取消") in record["message"]
    assert "推送策略尚未完全应用" in record["message"]
    assert "配置热重载完成" not in record["message"]


async def test_newer_push_write_while_reload_runs_is_not_reported_applied(runtime):
    from shared.push import policy

    cfg, records = runtime

    async def update(_):
        cfg.observe_push_policy(policy.parse_policy({policy.VERSION_KEY: "3"}))

    cfg.register_reload_callback(update)
    assert await cfg.reload() is cfg.snapshot
    (record,) = records
    assert record["level"].name == "WARNING"
    assert "保存版本 3，生效版本 1" in record["message"]
    assert "配置热重载完成" not in record["message"]


async def test_load_failure_is_still_raised_without_logging_details(runtime):
    cfg, records = runtime
    cfg.load.side_effect = ValueError("private-load")
    with pytest.raises(ValueError, match="private-load"):
        await cfg.reload()
    (record,) = records
    assert record["level"].name == "ERROR"
    assert "执行失败（ValueError）" in record["message"]


@pytest.mark.parametrize("kind", ["dynamic", "live", "x"])
async def test_monitor_start_failure_is_degraded_but_policy_is_applied(
    runtime, monkeypatch, kind
):
    from unittest.mock import MagicMock

    from test_bilibili_official_links import _load_plugin

    cfg, records = runtime
    plugin = _load_plugin(f"reload_logging_{kind}", f"{kind}_monitor")
    mod = getattr(plugin, "live_monitor_mod" if kind == "live" else f"{kind}_monitor")
    mapping = f"{kind}_monitor_mapping"
    instance = f"{kind}_monitor_instance"
    setattr(cfg.snapshot, mapping, {"1": ["2"]})
    config = mod.Config(**{mapping: getattr(cfg.snapshot, mapping)})
    monkeypatch.setattr(mod.Config, "from_service", lambda: config)
    monkeypatch.setattr(mod, "_ensure_config_reload_registered", MagicMock())
    monkeypatch.setattr(mod, instance, None)
    if kind == "dynamic":
        monkeypatch.setattr(mod, "get_push_dispatcher", MagicMock())
    cls = getattr(mod, f"{kind.title()}Monitor")
    init = AsyncMock(side_effect=RuntimeError("startup"))
    monkeypatch.setattr(cls, "init_resources", init)
    monkeypatch.setattr(cls, "stop_monitoring", AsyncMock())
    cfg.register_reload_callback(mod._on_config_reload)
    later = AsyncMock()
    cfg.register_reload_callback(later)

    assert await cfg.reload() is cfg.snapshot
    init.assert_awaited_once()
    assert getattr(mod, instance) is None
    later.assert_awaited_once()
    assert cfg.push_effective_version == 2
    (record,) = records
    assert record["level"].name == "WARNING"
    assert "模块降级 1 个" in record["message"]
    assert mod.__name__ in record["message"]
    assert "推送策略" not in record["message"]
    assert "配置热重载完成" not in record["message"]

    setattr(cfg.snapshot, mapping, {})
    await cfg.reload()
    assert records[-1]["message"] == "配置热重载完成"
