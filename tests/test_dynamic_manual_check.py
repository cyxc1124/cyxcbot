from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_push_legacy_time import plugin as plugin

from admin.services import monitor_bridge


@pytest.fixture
def monitor(plugin, monkeypatch):
    mod = plugin("dynamic_monitor", "dynamic_monitor")
    active = {"100": [], "200": ["1"]}
    snapshot = SimpleNamespace(
        dynamic_monitor_mapping=active,
        dynamic_subscription_mapping={"200": ["1"], "300": ["1"]},
    )
    service = SimpleNamespace(get_snapshot=lambda: snapshot)
    instance = mod.DynamicMonitor(mod.Config(dynamic_monitor_mapping=active))
    instance.is_running = True
    instance._timeline = SimpleNamespace(collect=AsyncMock(return_value=True))
    monkeypatch.setattr(monitor_bridge, "get_config_service", lambda: service)
    monkeypatch.setattr(
        monitor_bridge, "get_dynamic_monitor_instance", lambda: instance
    )
    return instance


@pytest.mark.parametrize("uid", ["", "  ", "300", "404"])
async def test_dynamic_check_rejects_blank_disabled_or_unknown_uid(monitor, uid):
    response = await monitor_bridge.trigger_dynamic_check(uid)
    assert not response["success"]
    assert "未找到已启用" in response["message"]
    assert response["result"] == {"checked_uids": [], "failed_uids": []}
    monitor._timeline.collect.assert_not_awaited()
    assert monitor.last_check_at is None


async def test_dynamic_check_only_checks_requested_active_uid(monitor):
    response = await monitor_bridge.trigger_dynamic_check(" 100 ")
    assert response["success"]
    assert response["result"] == {"checked_uids": ["100"], "failed_uids": []}
    monitor._timeline.collect.assert_awaited_once_with("100", 0)

    response = await monitor_bridge.trigger_dynamic_check()
    assert response["result"]["checked_uids"] == ["100", "200"]


async def test_dynamic_check_cannot_count_uid_removed_before_collection(monitor):
    monitor.config.dynamic_monitor_mapping.pop("100")
    response = await monitor_bridge.trigger_dynamic_check("100")
    assert not response["success"]
    assert response["result"] == {"checked_uids": [], "failed_uids": ["100"]}
    monitor._timeline.collect.assert_not_awaited()
