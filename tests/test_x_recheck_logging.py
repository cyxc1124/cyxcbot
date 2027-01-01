"""X deferred checks log one current result, even across a session replacement."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin
from test_x_monitor_logging import make_monitor

from shared.config.proxy import ProxyConfig
from utils.x_api.client import XApiClient


@pytest.mark.parametrize(
    "change",
    [None, "stop", "remove", "generation", "session", "config", "closed", "revoked"],
)
async def test_x_recheck_only_reports_current_http_failure(plugin, change):
    monitor = make_monitor(plugin, 1)
    monitor.dispatcher = MagicMock()
    monitor._timeline = plugin("x_monitor", "timeline").TweetTimeline(monitor)
    entered, finish = asyncio.Event(), asyncio.Event()
    first_done = asyncio.Event()
    calls = 0

    async def collect(name, generation, client):
        nonlocal calls
        calls += 1
        entered.set()
        if calls == 1:
            await first_done.wait()
            return True
        await finish.wait()
        return await client.fetch_user_tweets("1") is not None

    monitor._timeline.collect = collect
    output = []
    handler = logger.add(output.append, level="DEBUG", diagnose=False)
    first = asyncio.create_task(monitor._check_target("user1"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        entered.clear()
        assert await monitor._check_target("user1") is None
        first_done.set()
        assert await first
        await asyncio.wait_for(entered.wait(), 2)
        monitor.last_check_at = "newer"
        if change == "stop":
            monitor.is_running = False
        elif change == "remove":
            monitor.config.x_monitor_mapping.clear()
        elif change == "generation":
            monitor._bump_check_generation("user1")
        elif change == "session":
            monitor.client = XApiClient(MagicMock(), "test")
        elif change == "closed":
            monitor.session.closed = True
        elif change == "revoked":
            monitor.client.bearer = ""
        elif change == "config":
            monitor.config = monitor.config.model_copy(update={"monitor_interval": 333})
    finally:
        first_done.set()
        finish.set()
        await monitor._drain_pending_deliveries()
        logger.remove(handler)
    assert calls == 2
    warnings = [
        line.record["message"] for line in output if line.record["level"].no >= 30
    ]
    if change is None:
        assert warnings == ["X 监控补查 user1 失败: HTTP 429"]
        assert monitor.last_check_at != "newer"
    else:
        assert not warnings
        assert monitor.last_check_at == "newer"
        assert all("补查 user1" not in line for line in output)


@pytest.mark.parametrize("pause", ["proxy_error", "remove_token", "session_closed"])
async def test_x_coalesced_recheck_does_not_run_after_polling_pauses(
    plugin, monkeypatch, pause
):
    mod = plugin("x_monitor", "x_monitor")
    monitor = make_monitor(plugin, 1)
    monitor.config.x_api_bearer = "test"
    monitor.last_tweet_ids["user1"] = "42"
    monitor.session.close = AsyncMock()
    monitor.dispatcher = MagicMock()
    timeline = monitor._timeline = plugin("x_monitor", "timeline").TweetTimeline(
        monitor
    )
    entered, finish = asyncio.Event(), asyncio.Event()

    async def collect(*args):
        entered.set()
        await finish.wait()
        return True

    timeline.collect = collect
    timeline.check = AsyncMock(wraps=timeline.check)
    logs = []
    handler = logger.add(logs.append, level="DEBUG", diagnose=False)
    first = asyncio.create_task(monitor._check_target("user1"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await monitor._check_target("user1") is None
        if pause == "session_closed":
            monitor.session.closed = True
        else:
            replacement = MagicMock(closed=False, close=AsyncMock())
            create = MagicMock(return_value=replacement)
            if pause == "proxy_error":
                update = {"x_proxy": ProxyConfig(enabled=True, host="proxy.invalid")}
                create.side_effect = RuntimeError("private-marker")
            else:
                update = {"x_api_bearer": ""}
            config = monitor.config.model_copy(update=update)
            monkeypatch.setattr(mod.Config, "from_service", lambda: config)
            monkeypatch.setattr(mod, "create_session", create)
            await monitor.reload_config()
            if pause == "proxy_error":
                assert monitor.client is monitor.session is None
            else:
                assert monitor.session_ready and not monitor.client.bearer
        assert monitor._target_ids() == []
        monitor.last_check_at = "newer"
        logs.clear()
    finally:
        finish.set()
        await first
        await monitor._drain_pending_deliveries()
        logger.remove(handler)
    assert monitor.last_check_at == "newer"
    assert timeline.check.await_count == 1
    assert not monitor._target_delivery_checks
    assert not any("补查" in line for line in logs)
