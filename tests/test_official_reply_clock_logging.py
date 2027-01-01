"""Concurrent reply-clock failures should not repeat warnings or replay messages."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.adapter import outbound  # noqa: E402
from shared.push import rate_limiter  # noqa: E402


@pytest.fixture
def runtime(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    limiter = rate_limiter.TargetRateLimiter(clock=lambda: clock.now)
    db = SimpleNamespace(merge=AsyncMock(), begin=nullcontext)
    monkeypatch.setattr(rate_limiter, "get_session", lambda: nullcontext(db))
    monkeypatch.setattr(rate_limiter, "_limiter_instance", limiter)
    monkeypatch.setattr(outbound, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(outbound, "_OFFICIAL_STARTED_AT", -5.0)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 3.0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    records = []
    handler = logger.add(records.append, level="INFO", diagnose=True)
    try:
        yield limiter, db, clock, records
    finally:
        logger.remove(handler)
    assert all(
        "private-" not in line and line.record["exception"] is None for line in records
    )


async def test_concurrent_failures_count_commits_only_and_keep_original_interval(
    runtime,
):
    limiter, db, clock, records = runtime
    committed = []
    sent = []
    barrier = asyncio.Barrier(20)

    @asynccontextmanager
    async def transaction():
        yield
        await barrier.wait()
        committed.append(clock.now)
        if clock.now < 60:
            raise OSError("private-error")
        if clock.now == 60:
            raise TimeoutError("private-timeout")

    db.begin = transaction

    async def reply(i):
        async with outbound._official_reply_request(
            f"private-target-{i}", True, None, None, None
        ):
            sent.append((clock.now, i))

    for clock.now in (0, 3, 6):
        await asyncio.gather(*(reply(i) for i in range(20)))
        assert await outbound._official_reply_delay("private-target-0", group=True) == 3
    assert len(committed) == db.merge.await_count == len(sent) == len(set(sent)) == 60
    assert len(records) == 1
    assert "OSError" in records[0] and "进程内" in records[0]

    clock.now = 8.99
    await limiter.record_official_reply("group", "private-cooldown", 3)
    assert db.merge.await_count == 60
    assert len(records) == 1

    clock.now = 60
    await asyncio.gather(*(reply(i) for i in range(20)))
    assert len(records) == 2 and "61 次" in records[1] and "TimeoutError" in records[1]
    clock.now = 63
    await asyncio.gather(*(reply(i) for i in range(20)))
    assert len(committed) == db.merge.await_count == len(sent) == len(set(sent)) == 100
    assert len(records) == 3 and "已恢复" in records[2] and "80 次" in records[2]
    assert [line.record["level"].name for line in records] == [
        "WARNING",
        "WARNING",
        "INFO",
    ]


@pytest.mark.parametrize("existing_failure", [False, True])
async def test_stale_success_does_not_recover_newer_outage(runtime, existing_failure):
    limiter, db, clock, records = runtime
    if existing_failure:
        db.merge.side_effect = RuntimeError("private-previous")
        await limiter.record_official_reply("group", "private-previous", 3)
        db.merge.side_effect = None
        clock.now = 3
    start, finish = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def slow():
        yield
        start.set()
        await finish.wait()

    db.begin = slow
    stale = asyncio.create_task(limiter.record_official_reply("group", "private-a", 3))
    try:
        await asyncio.wait_for(start.wait(), 2)
        db.begin = nullcontext
        db.merge.side_effect = RuntimeError("private-error")
        await limiter.record_official_reply("user", "private-b", 3)
    finally:
        finish.set()
        await stale
    assert len(records) == 1 and "RuntimeError" in records[0]
    clock.now += 3
    db.merge.side_effect = None
    await limiter.record_official_reply("user", "private-b", 3)
    await limiter.record_official_reply("user", "private-b", 3)
    assert len(records) == 2 and "已恢复" in records[-1]
    assert f"{1 + existing_failure} 次" in records[-1]
    db.merge.side_effect = RuntimeError("private-again")
    await limiter.record_official_reply("user", "private-b", 3)
    assert len(records) == 3 and "1 次" in records[-1]


async def test_cancelled_write_does_not_signal_recovery_or_change_cooldown(runtime):
    limiter, db, clock, records = runtime
    db.merge.side_effect = OSError("private-error")
    await limiter.record_official_reply("group", "private-a", 3)
    clock.now = 3
    db.merge.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await limiter.record_official_reply("group", "private-a", 3)
    assert len(records) == 1
    db.merge.side_effect = None
    await limiter.record_official_reply("group", "private-a", 3)
    assert len(records) == 2 and "已恢复" in records[-1] and "1 次" in records[-1]


async def test_read_error_and_cooldown_do_not_count_as_write_failures(runtime):
    limiter, db, clock, records = runtime
    db.execute = AsyncMock(side_effect=OSError("private-read"))
    with pytest.raises(OSError):
        await limiter.official_reply_delay("group", "private-a", 3)
    await limiter.record_official_reply("group", "private-a", 3)
    db.merge.assert_not_awaited()
    clock.now = 3
    await limiter.record_official_reply("group", "private-a", 3)
    db.merge.assert_awaited_once()
    assert not records
