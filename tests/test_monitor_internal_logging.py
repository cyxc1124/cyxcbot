"""Cycle-level diagnostics for internal live and X polling exceptions."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin
from test_x_monitor_logging import make_monitor as make_x_monitor


@pytest.fixture
def logs():
    lines = []
    handler = logger.add(lines.append, level="DEBUG", diagnose=True)
    try:
        yield lines
    finally:
        logger.remove(handler)
    assert not any("private-marker" in line for line in lines)
    assert all(line.record["exception"] is None for line in lines)


def warnings(lines):
    return [line.record["message"] for line in lines if line.record["level"].no >= 30]


def owner(plugin, source, count, worker):
    if source == "live":
        module = plugin("live_monitor", "live_monitor")
        mapping = {str(i): [] for i in range(1, count + 1)}
        monitor = module.LiveMonitor(module.Config(live_monitor_mapping=mapping))
        monitor.room_states = {key: object() for key in mapping}
        monitor.is_running = True
        monitor._sessions = plugin("live_monitor", "sessions").LiveSessions(monitor)
        monitor._sessions.poll = worker
    else:
        monitor = make_x_monitor(plugin, count)
        monitor.dispatcher = MagicMock()
        monitor._timeline = plugin("x_monitor", "timeline").TweetTimeline(monitor)
        monitor._timeline.collect = worker
    return monitor


async def fail(*args):
    try:
        raise ValueError("private-marker")
    except ValueError as exc:
        raise RuntimeError("private-marker") from exc


@pytest.mark.parametrize("source", ["live", "x"])
async def test_100_internal_errors_are_bounded_and_reset_each_cycle(
    plugin, source, logs
):
    recovered = False

    async def check(*args):
        if not recovered:
            await fail()
        return True

    monitor = owner(plugin, source, 100, check)
    logs.clear()
    await monitor._check_all_targets()
    first, summary = warnings(logs)
    assert (
        "RuntimeError" in first
        and "fail" in first
        and "test_monitor_internal_logging.py:" in first
    )
    assert "100 个失败" in summary and "RuntimeError × 100" in summary
    assert "user100" not in summary and "99" not in summary
    assert "失败目标示例" in summary
    assert monitor._cycle_logger.checked_count == 0

    recovered = True
    logs.clear()
    await monitor._check_all_targets()
    assert not warnings(logs)
    assert any("100 个目标, 全部成功" in line for line in logs)
    recovered = False
    logs.clear()
    await monitor._check_all_targets()
    assert warnings(logs) == [first, summary]


@pytest.mark.parametrize("source", ["live", "x"])
async def test_single_manual_internal_error_keeps_failed_id(plugin, source, logs):
    monitor = owner(plugin, source, 1, fail)
    logs.clear()
    ids = monitor._target_ids()
    assert await monitor.run_manual_check(ids) == {"checked": [], "failed": ids}
    detail, summary = warnings(logs)
    assert "手动" in detail and "RuntimeError" in detail
    assert "RuntimeError × 1" in summary
    assert monitor._cycle_logger.checked_count == 0


@pytest.mark.parametrize("source", ["live", "x"])
async def test_cancelled_poll_never_reports_failure(plugin, source, logs):
    async def cancel(*args):
        raise asyncio.CancelledError

    monitor = owner(plugin, source, 1, cancel)
    logs.clear()
    with pytest.raises(asyncio.CancelledError):
        await monitor._check_all_targets()
    assert not warnings(logs)
    assert not monitor._cycle_logger.checked_count


async def test_single_live_detail_check_does_not_rethrow_or_print_parameters(
    plugin, logs
):
    monitor = owner(plugin, "live", 1, fail)
    logs.clear()
    assert await monitor.check_room_now("1") is None
    [failure] = warnings(logs)
    assert "直播间 1" in failure and "RuntimeError" in failure


async def test_staggered_and_manual_x_checks_do_not_share_first_failure(plugin, logs):
    monitor = owner(plugin, "x", 2, fail)
    logs.clear()
    await monitor._check_next_target()
    await monitor.run_manual_check(["user1"])
    await monitor._check_next_target()
    first, manual_first, manual_summary, scheduled = warnings(logs)
    assert "手动" not in first and "手动" in manual_first
    assert "RuntimeError × 1" in manual_summary
    assert "RuntimeError × 2" in scheduled


@pytest.mark.parametrize(
    "source,mode",
    [
        ("live", "batch"),
        ("live", "manual"),
        ("x", "batch"),
        ("x", "manual"),
        ("x", "stagger"),
        ("x", "init"),
    ],
)
async def test_stop_cancels_active_checks_without_failure_summary_or_heartbeat(
    plugin, logs, monkeypatch, source, mode
):
    started = asyncio.Event()

    async def block(*args):
        started.set()
        await asyncio.Event().wait()

    monitor = owner(plugin, source, 1 if mode == "stagger" else 3, block)
    module = plugin(f"{source}_monitor", f"{source}_monitor")
    monkeypatch.setattr(module, "remove_poll_job", MagicMock(return_value=True))
    monitor.dispatcher = MagicMock()
    monitor._handler = AsyncMock()
    if source == "live":
        monkeypatch.setattr(module, "close_card_image_downloader", AsyncMock())
    else:
        monitor.session.close = AsyncMock()
    monitor.last_check_at = "previous"
    ids = monitor._target_ids()
    match mode:
        case "manual":
            run = monitor.run_manual_check(ids)
        case "batch":
            run = monitor._check_all_targets()
        case "stagger":
            run = monitor._check_next_target()
        case "init":
            run = monitor._init_new_usernames(ids)

    logs.clear()
    async with asyncio.timeout(3):
        task = asyncio.create_task(run)
        await started.wait()
        await monitor.stop_monitoring()
        result = await task
    if mode == "manual":
        assert result == {"checked": [], "failed": ids}
    assert not warnings(logs)
    assert not any("本轮检查完成" in line for line in logs)
    assert not monitor._cycle_logger.checked_count
    assert monitor.last_check_at == "previous"
