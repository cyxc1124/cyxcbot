"""A scan with failed batch recoveries must not report a healthy sweep."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.push import dispatcher  # noqa: E402


@pytest.fixture
def scan(monkeypatch):
    owner = dispatcher.PushDispatcher()
    logs = []
    sink = dispatcher.logger.add(
        lambda line: logs.append(line.record),
        filter=lambda record: record["name"] in {"shared", dispatcher.__name__},
        diagnose=False,
    )

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(scalar=AsyncMock(return_value=3))

    async def page(db, run_id, *, after_id, shutdown):
        # The last page straddles the high-water mark.
        return [1, 2] if not after_id else [3, 4]

    monkeypatch.setattr(owner, "session", session)
    monkeypatch.setattr(dispatcher.outbox, "due_jobs", page)
    monkeypatch.setattr(owner, "restore_deadlines", AsyncMock())
    try:
        yield owner, logs
    finally:
        dispatcher.logger.remove(sink)


async def test_batch_failures_share_the_sweep_warning_window(scan, monkeypatch):
    owner, logs = scan
    times = iter([0, 3, 6, 9, 12, 60, 63, 66])
    now = next(times)
    attempts = []

    async def sleep(delay):
        nonlocal now
        assert delay == 3
        now = next(times, None)
        if now is None:
            owner.stop_delivery()

    async def recover(bid, *, staged_only):
        attempts.append(bid)
        if now <= 60 and bid in (1, 3):
            raise ValueError("private-marker")

    monkeypatch.setattr(owner, "_finalize_orphaned_aborted_batch", recover)
    monkeypatch.setattr(dispatcher, "monotonic", lambda: now)
    monkeypatch.setattr(dispatcher, "asyncio", SimpleNamespace(sleep=sleep))
    await owner._sweep()

    assert attempts == [1, 2, 3] * 8
    assert [r["level"].name for r in logs] == ["WARNING", "WARNING", "INFO"]
    for record in logs[:2]:
        assert "2 个批次" in record["message"]
        assert "ValueError" in record["message"]
        assert "private-marker" not in record["message"]
        assert record["exception"] is None
    assert "连续失败 6 次" in logs[1]["message"]
    assert "巡检已恢复" in logs[2]["message"]
    assert "持续 63 秒" in logs[2]["message"]


async def test_query_recovery_waits_for_a_clean_batch_scan(scan, monkeypatch):
    owner, logs = scan
    owner.restore_deadlines.side_effect = [TimeoutError, None, None]
    poll = 0

    async def sleep(delay):
        nonlocal poll
        assert not any("巡检已恢复" in r["message"] for r in logs) or poll == 2
        poll += 1
        if poll == 3:
            owner.stop_delivery()

    async def recover(bid, *, staged_only):
        if poll == 1:
            raise ValueError

    monkeypatch.setattr(owner, "_finalize_orphaned_aborted_batch", recover)
    monkeypatch.setattr(dispatcher, "asyncio", SimpleNamespace(sleep=sleep))
    await owner._sweep()
    assert [r["level"].name for r in logs] == ["WARNING", "INFO"]
    assert "连续失败 2 次" in logs[1]["message"]


async def test_shutdown_continues_after_bad_batches_and_cancellation_propagates(
    scan, monkeypatch
):
    owner, logs = scan
    recover = AsyncMock(
        side_effect=[TimeoutError, None, ValueError, asyncio.CancelledError]
    )
    monkeypatch.setattr(owner, "_finalize_orphaned_aborted_batch", recover)
    await owner.shutdown()
    assert [call.args[0] for call in recover.await_args_list] == [1, 2, 3]
    assert all(call.kwargs["staged_only"] for call in recover.await_args_list)
    assert len(logs) == 1 and "2 个批次" in logs[0]["message"]
    with pytest.raises(asyncio.CancelledError):
        await owner.reconcile()
    assert len(logs) == 1


async def test_deadline_recovery_outside_a_scan_still_warns(scan, monkeypatch):
    owner, logs = scan
    monkeypatch.setattr(
        owner, "_finalize_orphaned_aborted_batch", AsyncMock(side_effect=TimeoutError)
    )
    await owner._recover_due(8)
    assert len(logs) == 1
    assert logs[0]["level"].name == "WARNING"
    assert "回收推送批次 8 失败" in logs[0]["message"]


async def test_failed_batch_before_query_error_uses_one_sweep_warning(
    scan, monkeypatch
):
    owner, logs = scan
    pages = AsyncMock(
        side_effect=[
            [1, 2],
            TimeoutError("private-query"),
            [1, 2],
            TimeoutError("private-query"),
            [],
        ]
    )
    monkeypatch.setattr(dispatcher.outbox, "due_jobs", pages)
    recover = AsyncMock(side_effect=[ValueError("private-batch"), None] * 2)
    monkeypatch.setattr(owner, "_finalize_orphaned_aborted_batch", recover)

    async def sleep(delay):
        if pages.await_count == 5:
            owner.stop_delivery()

    monkeypatch.setattr(
        dispatcher,
        "asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )
    await owner._sweep()
    assert [row["level"].name for row in logs] == ["WARNING", "INFO"]
    warning = logs[0]["message"]
    assert "1 个批次" in warning and "批次 1（ValueError）" in warning
    assert "TimeoutError" in warning and "private-" not in warning
    assert logs[0]["exception"] is None
    assert "连续失败 2 次" in logs[1]["message"]


@pytest.mark.parametrize(
    ("shutdown", "error"),
    [
        (True, TimeoutError),
        (True, asyncio.CancelledError),
        (False, asyncio.CancelledError),
    ],
)
async def test_interrupted_scan_reports_prior_failures_and_propagates(
    scan, monkeypatch, shutdown, error
):
    owner, logs = scan
    monkeypatch.setattr(
        dispatcher.outbox,
        "due_jobs",
        AsyncMock(side_effect=[[1, 2], error("private-query")]),
    )
    monkeypatch.setattr(
        owner,
        "_finalize_orphaned_aborted_batch",
        AsyncMock(side_effect=ValueError("private-batch")),
    )
    with pytest.raises(error, match="private-query"):
        if shutdown:
            await owner.shutdown()
        else:
            await owner._sweep()
    assert len(logs) == 1 and logs[0]["level"].name == "WARNING"
    warning = logs[0]["message"]
    assert "2 个批次" in warning and "批次 2（ValueError）" in warning
    assert error.__name__ in warning and "private-" not in warning
    assert logs[0]["exception"] is None


async def test_sweep_does_not_rearm_expired_recovery_each_round(monkeypatch):
    owner = dispatcher.PushDispatcher()
    # SQLite 可返回无时区的 UTC 时间。
    expired = (dispatcher.utcnow() - timedelta(seconds=1)).replace(tzinfo=None)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=[(17, expired)]),
        scalar=AsyncMock(return_value=17),
    )

    @asynccontextmanager
    async def session():
        yield db

    attempts = AsyncMock(side_effect=TimeoutError("private-batch"))
    monkeypatch.setattr(owner, "session", session)
    monkeypatch.setattr(owner, "_finalize_orphaned_aborted_batch", attempts)
    monkeypatch.setattr(dispatcher.outbox, "due_jobs", AsyncMock(return_value=[17]))
    rounds = 0

    async def pause(delay):
        nonlocal rounds
        assert delay == 3
        # Allow zero-delay timer callbacks and their handoffs to run, if any.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if owner._reapers:
            await asyncio.gather(*owner._reapers)
        rounds += 1
        if rounds == 5:
            owner.stop_delivery()

    monkeypatch.setattr(
        dispatcher,
        "asyncio",
        SimpleNamespace(
            sleep=pause,
            get_running_loop=asyncio.get_running_loop,
            create_task=asyncio.create_task,
            CancelledError=asyncio.CancelledError,
        ),
    )
    warnings = []
    sink = dispatcher.logger.add(warnings.append, level="WARNING", diagnose=False)
    try:
        await owner._sweep()
    finally:
        dispatcher.logger.remove(sink)
    assert db.execute.await_count == rounds == attempts.await_count == 5
    assert len(warnings) == 1 and "批次 17" in warnings[0]
    assert not warnings[0].record["exception"]


async def test_restore_keeps_active_claim_and_outside_sweep_deadlines(monkeypatch):
    owner = dispatcher.PushDispatcher()
    expired = dispatcher.utcnow() - timedelta(seconds=1)
    future = expired + timedelta(minutes=1)
    claim = object()
    active = dispatcher._ActiveBatchState(1, asyncio.Event(), {}, claim=claim)
    owner._active_batches[1] = active
    recorded = asyncio.Event()
    recovered = asyncio.Event()
    record = AsyncMock(side_effect=lambda *_: recorded.set())
    recover = AsyncMock(side_effect=lambda *_: recovered.set())
    monkeypatch.setattr(owner, "_record_deadline", record)
    monkeypatch.setattr(owner, "_recover_due", recover)
    db = SimpleNamespace(execute=AsyncMock(return_value=[(1, expired), (2, future)]))
    try:
        await owner.restore_deadlines(db, sweeping=True)
        await asyncio.wait_for(recorded.wait(), 2)
        assert active.deadline_reached.is_set()
        record.assert_awaited_once_with(claim, expired)
        assert owner._deadlines[2][0] == future
        recover.assert_not_awaited()

        # Config reload has no following due_jobs scan and still needs the timer.
        db.execute.return_value = [(3, expired)]
        await owner.restore_deadlines(db)
        await asyncio.wait_for(recovered.wait(), 2)
        recover.assert_awaited_once_with(3)
    finally:
        owner._cancel_deadline(2)
        if owner._reapers:
            await asyncio.gather(*owner._reapers)
