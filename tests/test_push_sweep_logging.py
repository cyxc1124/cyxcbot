"""Regression tests for the dispatcher's periodic reconciliation logs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.push import dispatcher  # noqa: E402


@pytest.fixture
def sweep_logs():
    records = []
    sink = dispatcher.logger.add(
        lambda line: records.append(line.record),
        filter=lambda record: record["function"] == "_sweep",
        diagnose=False,
    )
    try:
        yield records
    finally:
        dispatcher.logger.remove(sink)


async def test_sweep_summarizes_failures_and_resets_after_recovery(
    monkeypatch, sweep_logs
):
    owner = dispatcher.PushDispatcher()
    # Slow checks cross minute boundaries without changing the retry delay.
    times = iter([0, 57, 60, 117, 120, 123, 126, 129, 132])
    now = next(times)

    async def sleep(delay):
        nonlocal now
        assert delay == 3
        now = next(times)

    reconcile = AsyncMock(
        side_effect=[
            TimeoutError,
            TimeoutError,
            ValueError,
            TimeoutError,
            TimeoutError,
            None,
            None,
            TimeoutError,
            asyncio.CancelledError,
        ]
    )
    monkeypatch.setattr(dispatcher, "monotonic", lambda: now)
    monkeypatch.setattr(dispatcher, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(owner, "reconcile", reconcile)
    with pytest.raises(asyncio.CancelledError):
        await owner._sweep()

    assert [record["level"].name for record in sweep_logs] == [
        "WARNING",
        "WARNING",
        "WARNING",
        "INFO",
        "WARNING",
    ]
    assert sweep_logs[0]["exception"].type is TimeoutError
    assert sweep_logs[1]["exception"] is None
    assert "连续失败 3 次" in sweep_logs[1]["message"]
    assert "ValueError" in sweep_logs[1]["message"]
    assert "连续失败 5 次" in sweep_logs[2]["message"]
    assert "连续失败 5 次，持续 123 秒" in sweep_logs[3]["message"]
    assert sweep_logs[4]["exception"].type is TimeoutError


async def test_sweep_cancellation_during_sleep_does_not_report_recovery(
    monkeypatch, sweep_logs
):
    owner = dispatcher.PushDispatcher()
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(dispatcher, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(owner, "reconcile", AsyncMock(side_effect=TimeoutError))
    with pytest.raises(asyncio.CancelledError):
        await owner._sweep()

    sleep.assert_awaited_once_with(3)
    assert len(sweep_logs) == 1
    assert sweep_logs[0]["exception"].type is TimeoutError
