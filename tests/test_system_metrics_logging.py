"""Sampler outages report stale data without losing the last good snapshot."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from nonebot.log import logger
from test_system_metrics import _sample_snapshot

from shared.monitor import system_metrics as metrics


@pytest.fixture
def records(monkeypatch):
    monkeypatch.setattr(metrics, "_cache", None)
    lines = []
    sink = logger.add(
        lines.append,
        level="INFO",
        filter=lambda record: record["function"] == "_sampler_loop",
        diagnose=True,
    )
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert all(
        line.record["exception"] is None and "private-marker" not in line
        for line in lines
    )


async def run_samples(monkeypatch, results):
    now = 0
    samples = iter(results)
    snapshots = []

    async def sample(collect):
        nonlocal now
        assert collect is metrics._collect_metrics_blocking
        entry = next(samples, None)
        if entry is None:
            raise asyncio.CancelledError
        now, result = entry
        if isinstance(result, Exception):
            raise result
        return result

    async def wait(delay):
        assert delay == metrics.SAMPLE_INTERVAL_SECONDS
        snapshots.append(metrics.get_cached_snapshot())

    monkeypatch.setattr(
        metrics, "asyncio", SimpleNamespace(to_thread=sample, sleep=wait)
    )
    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(asyncio.CancelledError):
        await metrics._sampler_loop()
    assert len(snapshots) == len(results)
    return snapshots


async def test_sampler_failure_age_summary_and_recovery(monkeypatch, records):
    previous = replace(_sample_snapshot(), sampled_at=10)
    recovered = replace(previous, sampled_at=80, memory_limit_mb=None)
    failures = [(t, OSError("private-marker")) for t in range(15, 75, 5)]
    cached = await run_samples(
        monkeypatch,
        [
            (10, previous),
            *failures,
            (75, TimeoutError("private-marker")),
            (80, recovered),
            (85, replace(recovered, sampled_at=85)),
            (90, OSError("private-marker")),
        ],
    )
    assert all(snap is previous for snap in cached[:14])
    assert cached[14] is recovered
    assert cached[-1].sampled_at == 85
    assert [line.record["level"].name for line in records] == [
        "WARNING",
        "WARNING",
        "INFO",
        "WARNING",
    ]
    first, summary, restored, again = records
    assert "OSError" in first and "连续失败 1 次" in first and "距今 5 秒" in first
    assert (
        "TimeoutError" in summary
        and "连续失败 13 次" in summary
        and "距今 65 秒" in summary
    )
    assert "采样已恢复" in restored and "13 次" in restored
    assert "连续失败 1 次" in again and "距今 5 秒" in again


async def test_sampler_no_cache_and_cancel_do_not_claim_recovery(monkeypatch, records):
    assert await run_samples(monkeypatch, [(0, RuntimeError("private-marker"))]) == [
        None
    ]
    [first] = records
    assert "尚无成功采样" in first and "RuntimeError" in first


async def test_sampler_optional_metric_missing_is_success(monkeypatch, records):
    snapshot = replace(_sample_snapshot(), memory_limit_mb=None)
    assert await run_samples(monkeypatch, [(0, snapshot)]) == [snapshot]
    assert not records
