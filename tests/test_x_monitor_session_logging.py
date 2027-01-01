"""X 会话的重载结果和轮询资格应保持一致。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin

from shared.config import service


@pytest.fixture
def runtime(plugin, monkeypatch):
    mod = plugin("x_monitor", "x_monitor")
    cfg = service.ConfigService()
    cfg.snapshot.x_monitor_mapping = {"alice": ["10001"]}
    cfg.snapshot.x_api_bearer = "private-first"
    cfg.register_reload_callback(mod._on_config_reload)
    monkeypatch.setattr(cfg, "load", AsyncMock(return_value=cfg.snapshot))
    monkeypatch.setattr(service, "get_config_service", lambda: cfg)
    monkeypatch.setattr(mod, "get_config_service", lambda: cfg)
    monkeypatch.setattr(mod.XMonitor, "_connect_queue", AsyncMock())
    monkeypatch.setattr(mod.XMonitor, "_load_persisted_states", AsyncMock())
    monkeypatch.setattr(mod, "register_poll_job", Mock())
    monkeypatch.setattr(mod, "remove_poll_job", Mock())
    create = Mock(
        side_effect=lambda _: SimpleNamespace(closed=False, close=AsyncMock())
    )
    monkeypatch.setattr(mod, "create_session", create)
    logs = []
    sink = logger.add(logs.append, level="INFO", diagnose=False)
    try:
        yield mod, cfg, create, logs
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(logs)


async def test_failed_rebuild_is_degraded_until_retry_with_same_config(runtime):
    mod, cfg, create, logs = runtime
    await cfg.reload()
    instance = mod.x_monitor_instance
    assert instance._target_ids() == ["alice"]
    assert any("配置热重载完成" in line for line in logs)
    assert not any("会话已恢复" in line for line in logs)
    old = instance.session
    instance.last_tweet_ids["alice"] = "42"
    fresh = SimpleNamespace(closed=False, close=AsyncMock())
    create.side_effect = [ValueError("private-session"), fresh]
    cfg.snapshot.x_api_bearer = "private-second"
    logs.clear()
    await cfg.reload()
    assert mod.x_monitor_instance is instance
    assert instance.client is instance.session is None
    old.close.assert_awaited_once()
    assert instance._target_ids() == []
    assert instance.last_tweet_ids == {"alice": "42"}
    assert any("暂停轮询" in line for line in logs)
    assert any(
        "模块降级" in line and line.record["level"].name == "WARNING" for line in logs
    )
    assert not any("配置热重载完成" in line or "配置已热重载" in line for line in logs)

    logs.clear()
    await cfg.reload()
    await cfg.reload()
    assert instance.client.session is fresh
    assert instance._target_ids() == ["alice"]
    assert instance.last_tweet_ids == {"alice": "42"}
    assert create.call_count == 3
    assert sum("X 监控会话已恢复" in line for line in logs) == 1
    assert not any("模块降级" in line for line in logs)


async def test_clearing_token_is_an_intentional_pause(runtime):
    mod, cfg, _, logs = runtime
    await cfg.reload()
    cfg.snapshot.x_api_bearer = ""
    logs.clear()
    await cfg.reload()
    await cfg.reload()
    assert mod.x_monitor_instance._target_ids() == []
    assert sum("未配置 Bearer Token" in line for line in logs) == 1
    assert not any("模块降级" in line or "会话已恢复" in line for line in logs)


async def test_empty_subscription_does_not_require_session(runtime):
    mod, cfg, create, logs = runtime
    cfg.snapshot.x_monitor_mapping = {}
    await cfg.reload()
    assert mod.x_monitor_instance is None
    create.assert_not_called()
    assert not any("模块降级" in line for line in logs)
