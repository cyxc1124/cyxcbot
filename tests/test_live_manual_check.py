from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from admin.services import monitor_bridge


@pytest.fixture
def monitor(monkeypatch):
    snapshot = SimpleNamespace(live_monitor_mapping={"001": [], "2": []})
    service = SimpleNamespace(get_snapshot=lambda: snapshot)
    instance = SimpleNamespace(
        is_running=True, check_room_now=AsyncMock(), run_manual_check=AsyncMock()
    )
    monkeypatch.setattr(monitor_bridge, "get_config_service", lambda: service)
    monkeypatch.setattr(monitor_bridge, "get_live_monitor_instance", lambda: instance)
    return instance


@pytest.mark.parametrize("result", [None, {}, RuntimeError("check failed")])
async def test_failed_live_check_identifies_requested_room(monitor, result):
    monitor.check_room_now.side_effect = [result]
    response = await monitor_bridge.trigger_live_check("001")
    assert not response["success"]
    assert "001" in response["message"]
    assert response["result"] == {"rooms": [], "failed_room_ids": ["001"]}
    monitor.check_room_now.assert_awaited_once_with("001")
    monitor.run_manual_check.assert_not_awaited()


async def test_live_check_returns_details_for_offline_room(monitor):
    detail = {"room_id": 1, "is_living": False}
    monitor.check_room_now.return_value = detail
    response = await monitor_bridge.trigger_live_check("001")
    assert response["success"]
    assert response["message"] == "Checked 1 room(s)"
    assert response["result"] == {"rooms": [detail]}


async def test_batch_live_check_keeps_partial_success(monitor):
    monitor.run_manual_check.return_value = {"checked": ["001"], "failed": ["2"]}
    response = await monitor_bridge.trigger_live_check()
    monitor.run_manual_check.assert_awaited_once_with(["001", "2"])
    monitor.check_room_now.assert_not_awaited()
    assert response["success"]
    assert response["result"] == {
        "rooms": [{"room_id": "001", "checked": True}],
        "failed_room_ids": ["2"],
    }
