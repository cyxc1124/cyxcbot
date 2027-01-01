"""Dynamic feed diagnostics at initialization, poll, and deferred boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin

from utils.bilibili_api import DynamicFetcher


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert not any("private-marker" in line for line in lines)


def warnings(lines):
    return [line.record["message"] for line in lines if line.record["level"].no >= 30]


def make_monitor(plugin, count=1):
    module = plugin("dynamic_monitor", "dynamic_monitor")
    ids = [str(i) for i in range(1, count + 1)]
    monitor = module.DynamicMonitor(
        module.Config(dynamic_monitor_mapping={uid: [] for uid in ids}),
        dispatcher=SimpleNamespace(
            begin_collection=AsyncMock(),
            pending_pin_changes={},
            publications=MagicMock(),
        ),
    )
    monitor.is_running = True
    timeline = monitor._timeline = module.DynamicTimeline(monitor)
    timeline.pins.reconcile = AsyncMock()
    timeline.migrate = AsyncMock()
    timeline.retry_publications = AsyncMock()
    timeline._baseline = AsyncMock()
    monitor.fetcher = DynamicFetcher(MagicMock())
    return monitor, monitor.fetcher.session.get.return_value.__aenter__.return_value


@pytest.mark.parametrize("mode", ["init", "batch"])
@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (503, "private-marker", "HTTP 503"),
        (200, "private-marker", "JSONDecodeError"),
        (200, '{"code": -352, "message": "private-marker"}', "API code=-352"),
    ],
)
async def test_many_feed_failures_have_one_safe_summary(
    mode, status, body, reason, plugin, logs
):
    monitor, response = make_monitor(plugin, 100)
    response.status = status
    response.text.return_value = body
    if mode == "init":
        await monitor._init_new_uids(monitor._target_ids())
    else:
        await monitor._check_all_targets()
    assert monitor.fetcher.session.get.call_count == 100
    assert not monitor.last_dynamic_ids and not monitor.initialized_uids
    monitor._timeline._baseline.assert_not_awaited()
    [summary] = warnings(logs)
    assert "100 个失败" in summary and f"{reason} × 100" in summary
    assert "失败目标示例 1, 2, 3, 4, 5)" in summary
    assert not any(line.record["exception"] for line in logs)


async def test_failing_second_page_cannot_advance_cursor(plugin, logs):
    monitor, response = make_monitor(plugin)
    monitor.initialized_uids["1"] = True
    monitor.last_dynamic_ids["1"] = 40
    monitor._timeline.pins.observe = AsyncMock()
    response.status = 200
    response.text.side_effect = [
        '{"code":0,"data":{"items":[{"id_str":"41","type":"DYNAMIC_TYPE_LIVE","modules":{}}],"has_more":true,"offset":"next"}}',
        "private-marker",
    ]
    result = await monitor.run_manual_check()
    assert response.text.await_count == 2
    assert result == {"checked": [], "failed": ["1"]}
    assert monitor.last_dynamic_ids == {"1": 40}
    [summary] = warnings(logs)
    assert "JSONDecodeError × 1" in summary


async def test_staggered_and_manual_reasons_are_isolated(plugin, logs):
    monitor, response = make_monitor(plugin, 2)
    response.status = 503
    await monitor._check_next_target()
    assert not warnings(logs)
    response.status = 429
    await monitor.run_manual_check(["1"])
    response.status = 200
    response.text.side_effect = TimeoutError("private-marker")
    await monitor._check_next_target()
    manual, staggered = warnings(logs)
    assert "HTTP 429 × 1" in manual and "503" not in manual
    assert "HTTP 503 × 1" in staggered and "TimeoutError × 1" in staggered
    assert "429" not in staggered


async def test_initial_failure_and_deferred_result_do_not_count_stale_targets(
    plugin, logs
):
    monitor, _ = make_monitor(plugin, 4)

    async def check(uid):
        if uid == "1":
            return None
        if uid == "2":
            monitor._bump_check_generation(uid)
        return uid == "3"

    monitor._check_user_dynamic = check
    await monitor._init_new_uids(monitor._target_ids())
    [summary] = warnings(logs)
    assert "1 个目标已合并" in summary and "2 个目标, 1 个失败" in summary
    assert "失败目标示例 4" in summary
    assert any("已失效" in line for line in logs)


async def test_cancelled_initial_poll_is_not_reported_as_completed(plugin, logs):
    monitor, _ = make_monitor(plugin)
    monitor._check_user_dynamic = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await monitor._init_new_uids(["1"])
    assert not warnings(logs)
    assert not any("检查完成" in line for line in logs)


async def test_deferred_poll_keeps_reason_after_first_poll_closed(plugin, logs):
    monitor, response = make_monitor(plugin)
    response.status = 429
    started, release = asyncio.Event(), asyncio.Event()
    collect = monitor._timeline.collect

    async def first_success(uid, generation):
        if not started.is_set():
            started.set()
            await release.wait()
            return True
        return await collect(uid, generation)

    monitor._timeline.collect = first_success
    first = asyncio.create_task(monitor._check_target("1"))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await monitor._init_new_uids(["1"])
        assert any("待补查" in line for line in logs)
        assert not any("全部成功" in line for line in logs)
    finally:
        release.set()
        assert await first
        await monitor._drain_pending_deliveries()
    assert warnings(logs) == ["动态监控补查 1 失败: HTTP 429"]


async def test_unexpected_errors_keep_one_traceback_without_original_text(plugin, logs):
    monitor, _ = make_monitor(plugin, 10)
    monitor._timeline.collect = AsyncMock(side_effect=RuntimeError("private-marker"))
    await monitor._check_all_targets()
    detail, summary = warnings(logs)
    assert "RuntimeError" in detail and "RuntimeError × 10" in summary
    assert sum(line.record["exception"] is not None for line in logs) == 1
    assert any("_collect" in line for line in logs)


def prepare_pin_poll(monitor, response):
    ids = monitor._target_ids()
    monitor.initialized_uids = dict.fromkeys(ids, True)
    monitor.last_dynamic_ids = dict.fromkeys(ids, 40)
    monitor._timeline._page_scopes = AsyncMock(return_value=[])
    monitor._timeline.pins.observe = AsyncMock(
        side_effect=RuntimeError("private-marker")
    )
    response.status = 200
    response.text.return_value = '{"code":0,"data":{"items":[]}}'


async def test_pin_observation_errors_have_one_safe_stack_and_bounded_summary(
    plugin, logs
):
    monitor, response = make_monitor(plugin, 10)
    prepare_pin_poll(monitor, response)
    result = await monitor.run_manual_check()
    assert result == {"checked": [], "failed": monitor._target_ids()}
    assert monitor._timeline.pins.observe.await_count == 10
    assert monitor._timeline._page_scopes.await_count == 10
    assert monitor.last_dynamic_ids == dict.fromkeys(monitor._target_ids(), 40)
    detail, summary = warnings(logs)
    assert "置顶变更未确认 RuntimeError" in detail
    assert "置顶变更未确认 RuntimeError × 10" in summary
    assert "失败目标示例 1, 2, 3, 4, 5)" in summary
    assert sum(line.record["exception"] is not None for line in logs) == 1


@pytest.mark.parametrize("stale", [True, False])
async def test_recheck_reports_pin_error_only_if_still_current(plugin, logs, stale):
    monitor, response = make_monitor(plugin)
    prepare_pin_poll(monitor, response)
    if stale:

        async def invalidate(*args, **kwargs):
            monitor._bump_check_generation("1")
            raise plugin("dynamic_monitor", "timeline").StalePoll()

        monitor._timeline.pins.observe.side_effect = invalidate
    await monitor._recheck(("1", 0), monitor._collect)
    if stale:
        assert not warnings(logs)
        assert monitor.last_check_at is None
    else:
        assert warnings(logs) == ["动态监控补查 1 失败: 置顶变更未确认 RuntimeError"]
