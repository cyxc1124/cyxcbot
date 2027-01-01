"""X deferred checks log one current result, even across a session replacement."""

import asyncio
from unittest.mock import MagicMock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin
from test_x_monitor_logging import make_monitor

from utils.x_api.client import XApiClient


@pytest.mark.parametrize(
    "change", [None, "stop", "remove", "generation", "session", "config"]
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
