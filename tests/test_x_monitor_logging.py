"""X request diagnostics and per-cycle aggregation without external services."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin

from utils.x_api.client import XApiClient


@pytest.fixture
def warnings():
    messages = []
    sink = logger.add(
        lambda msg: messages.append(msg.record["message"]),
        level="WARNING",
        filter=lambda record: "X " in record["message"],
    )
    try:
        yield messages
    finally:
        logger.remove(sink)


def make_monitor(plugin, count):
    module = plugin("x_monitor", "x_monitor")
    ids = {f"user{i}": str(i) for i in range(1, count + 1)}
    monitor = module.XMonitor(
        module.Config(x_monitor_mapping=dict.fromkeys(ids, []), x_user_ids=ids)
    )
    monitor.session = MagicMock(closed=False)
    monitor.client = XApiClient(monitor.session, "test")
    monitor.client.session.get.return_value.__aenter__.return_value.status = 429
    monitor.is_running = True
    return monitor


async def test_http_failure_logged_once_outside_poll(warnings):
    session = MagicMock()
    session.get.return_value.__aenter__.return_value.status = 429
    client = XApiClient(session, "test")
    assert await client.fetch_user_tweets("42") is None
    assert len(warnings) == 1
    assert "HTTP 429" in warnings[0] and "分页" not in warnings[0]


@pytest.mark.parametrize("start", ["batch", "init"])
async def test_100_rate_limits_produce_one_warning(plugin, warnings, start):
    monitor = make_monitor(plugin, 100)
    if start == "batch":
        await monitor._check_all_targets()
    else:
        await monitor._init_new_usernames(monitor._target_ids())
    assert monitor.client.session.get.call_count == 100
    assert len(warnings) == 1
    assert "HTTP 429 × 100" in warnings[0]
    assert "分页" not in warnings[0] and "user100" not in warnings[0]


async def test_staggered_and_manual_failure_counts_are_separate(plugin, warnings):
    monitor = make_monitor(plugin, 2)
    await monitor._check_next_target()
    assert not warnings
    response = monitor.client.session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.return_value = {"errors": [{"message": "private metadata"}]}
    outcome = await monitor.run_manual_check(["user1"])
    assert outcome["failed"] == ["user1"]
    assert len(warnings) == 1 and "分页不完整 × 1" in warnings[0]
    assert "HTTP 429" not in warnings[0] and "private metadata" not in warnings[0]

    response.json.side_effect = TimeoutError("private metadata")
    await monitor._check_next_target()
    assert len(warnings) == 2
    assert "HTTP 429 × 1" in warnings[1] and "TimeoutError × 1" in warnings[1]
    assert "分页" not in warnings[1] and "private metadata" not in warnings[1]
    await monitor._check_all_targets()
    assert len(warnings) == 3
    assert "TimeoutError × 2" in warnings[2] and "HTTP 429" not in warnings[2]


async def test_timeline_child_tasks_keep_failure_reasons_separate(plugin, warnings):
    monitor = make_monitor(plugin, 3)
    monitor.dispatcher = MagicMock()
    monitor._timeline = plugin("x_monitor", "timeline").TweetTimeline(monitor)

    async def collect(name, generation, client):
        if name == "user1":
            return await client.get_user_by_username(name) is not None
        return (
            await client.fetch_user_tweets(monitor.config.x_user_ids[name]) is not None
        )

    monitor._timeline.collect = collect

    def request(url, **kwargs):
        context = MagicMock()
        if "/2/tweets" in url:
            context.__aenter__.side_effect = TimeoutError("private metadata")
        else:
            context.__aenter__.return_value.status = 429
        return context

    monitor.client.session.get.side_effect = request
    result = await monitor.run_manual_check()
    assert result["failed"] == ["user1", "user2", "user3"]
    assert len(warnings) == 1
    assert "HTTP 429 × 2" in warnings[0] and "TimeoutError × 1" in warnings[0]
    assert "private metadata" not in warnings[0]


async def test_deferred_failure_escapes_finished_poll_context(plugin, warnings):
    monitor = make_monitor(plugin, 1)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def check(name):
        if not started.is_set():
            started.set()
            await finish.wait()
            return True
        return await monitor.client.fetch_user_tweets("1") is not None

    monitor._timeline = SimpleNamespace(check=check)
    first = asyncio.create_task(monitor._check_target("user1"))
    await started.wait()
    await monitor._check_target("user1")
    finish.set()
    assert await first
    await monitor._drain_pending_deliveries()
    assert sum("HTTP 429" in message for message in warnings) == 1
    assert all("分页" not in message for message in warnings)


async def test_new_users_do_not_warn_while_polling_is_paused(plugin, warnings):
    monitor = make_monitor(plugin, 2)
    monitor.client.bearer = ""
    await monitor._init_new_usernames(["user1", "user2"])
    monitor.client.session.get.assert_not_called()
    assert not warnings


async def test_initialization_does_not_claim_success_for_deferred_targets(
    plugin, monkeypatch
):
    from unittest.mock import AsyncMock

    monitor = make_monitor(plugin, 2)
    monkeypatch.setattr(monitor, "_check_target", AsyncMock(side_effect=[True, None]))
    lines = []
    sink = logger.add(
        lambda msg: lines.append(msg.record["message"]),
        level="DEBUG",
        filter=lambda record: "X 监控初始化" in record["message"],
    )
    try:
        await monitor._init_new_usernames(["user1", "user2"])
    finally:
        logger.remove(sink)
    assert any("1 个目标" in line and "待补查" in line for line in lines)
    assert not any("全部成功" in line for line in lines)
