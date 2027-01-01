"""A shielded X archive must report failures lost to cancelled waiters exactly once."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_push_legacy_time import plugin as plugin

from shared.push.types import MEDIA_STATUS_DEFERRED


@pytest.fixture
def archive(plugin):
    module = plugin("x_monitor", "push_handler")
    item = SimpleNamespace(id=41, payload_json="{}", media_status=MEDIA_STATUS_DEFERRED)
    read = AsyncMock()
    owner = SimpleNamespace(
        _stopped=False, dispatcher=SimpleNamespace(store=SimpleNamespace(get_item=read))
    )
    handler = module.XPushHandler(owner)
    rows = []
    sink = logger.add(rows.append, level="WARNING", diagnose=True)
    try:
        yield handler, item, read, rows
    finally:
        logger.remove(sink)
    assert not handler.downloads and not handler._archive_waiters
    assert all(
        "private-marker" not in row and row.record["exception"] is None for row in rows
    )


@pytest.mark.parametrize("timing", ["cancel_first", "fail_first", "multiple"])
async def test_no_remaining_waiter_warns_once_even_when_completion_races_cancel(
    archive, timing
):
    handler, item, read, rows = archive
    started, release = asyncio.Event(), asyncio.Event()
    waiters = []

    async def fail(_):
        started.set()
        await release.wait()
        if timing == "fail_first":
            # The download finishes before the waiter's next event-loop turn.
            asyncio.get_running_loop().call_soon(waiters[0].cancel)
        raise OSError("private-marker")

    read.side_effect = fail
    waiters.append(asyncio.create_task(handler.prepare_message(item, at_all=False)))
    if timing == "multiple":
        waiters.append(asyncio.create_task(handler.archive(item, background=True)))
    async with asyncio.timeout(2):
        await started.wait()
        task = handler.downloads[item.id]
        if timing == "fail_first":
            release.set()
        else:
            for waiter in waiters:
                waiter.cancel()
        for waiter in waiters:
            with pytest.raises(asyncio.CancelledError):
                await waiter
        if timing != "fail_first":
            assert not task.done() and not rows
        release.set()
        await asyncio.wait([task])
        await asyncio.sleep(0)
    read.assert_awaited_once()
    (warning,) = rows
    assert "消息 41 后台归档失败" in warning and "OSError" in warning


@pytest.mark.parametrize("status", ["error", "stopped", "success"])
async def test_remaining_waiter_or_normal_stop_does_not_duplicate_diagnostic(
    archive, status
):
    handler, item, read, rows = archive
    started, release = asyncio.Event(), asyncio.Event()

    async def load(_):
        started.set()
        await release.wait()
        if status == "error":
            raise OSError("private-marker")
        return None

    read.side_effect = load
    async with asyncio.timeout(2):
        first = asyncio.create_task(handler.archive(item, background=status == "error"))
        second = asyncio.create_task(
            handler.archive(item, background=status != "error")
        )
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        if status == "stopped":
            handler.m._stopped = True
            await handler.stop()
        else:
            release.set()
        if status == "error":
            with pytest.raises(OSError):
                await second
        else:
            assert await second is None
    read.assert_awaited_once()
    assert not rows


async def test_batch_releases_last_preparation_before_archive_fails(archive):
    from shared.push import dispatcher, execution

    handler, item, read, rows = archive
    active = dispatcher._ActiveBatchState(12, asyncio.Event(), {})
    batch = execution.BatchExecution(handler.d, active, [item.id], "test", False, 1)
    started, release = asyncio.Event(), asyncio.Event()

    async def fail(_):
        started.set()
        await release.wait()
        raise OSError("private-marker")

    read.side_effect = fail
    outer = asyncio.create_task(handler.prepare_message(item, at_all=False))
    batch.prepared[item.id] = (None, outer)
    async with asyncio.timeout(2):
        await started.wait()
        task = handler.downloads[item.id]
        await batch._release_prepared(item.id)
        assert outer.cancelled() and not task.done()
        release.set()
        await asyncio.wait([task])
        await asyncio.sleep(0)
    assert not batch.prepared
    assert len(rows) == 1 and "OSError" in rows[0]


@pytest.mark.parametrize("mode", ["background", "shared", "canceled", "initial_read"])
async def test_history_and_manual_release_share_one_diagnostic(archive, plugin, mode):
    from shared.monitor.background_task import spawn_background_task

    handler, item, read, rows = archive
    handler.d.x_uncommitted_pages = {}
    handler.m._handler = handler
    item.targets = []
    timeline = plugin("x_monitor", "timeline").TweetTimeline(handler.m)
    plan = SimpleNamespace(item_id=item.id, ticket=None)
    running, release = asyncio.Event(), asyncio.Event()

    async def load(_):
        if read.await_count == 1 and mode != "initial_read":
            return item
        running.set()
        await release.wait()
        raise OSError("private-marker")

    read.side_effect = load
    async with asyncio.timeout(2):
        background = spawn_background_task(
            "X 历史归档", timeline.deliver("sample", plan)
        )
        await running.wait()
        if mode in ("shared", "canceled"):
            manual = asyncio.create_task(handler.prepare_message(item, at_all=False))
            await asyncio.sleep(0)
            assert not manual.done()
            if mode == "canceled":
                manual.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await manual
        release.set()
        if mode == "shared":
            with pytest.raises(OSError):
                await manual  # The foreground batch owns the diagnostic.
        await background
        await asyncio.sleep(0)

    assert read.await_count == (1 if mode == "initial_read" else 2)
    if mode == "shared":
        assert not rows
    else:
        (line,) = rows
        assert "消息 41" in line and "OSError" in line
        assert line.record["level"].name == "WARNING"
