"""One preparation owner reports its failure, independently of recipient cleanup."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.push import dispatcher, execution  # noqa: E402
from shared.push.contracts import PreparedPushMessage, ReleaseValidationResult  # noqa: E402
from shared.push.types import CHANNEL_ONEBOT, TARGET_STATUS_PENDING  # noqa: E402


@pytest.fixture
def warnings():
    rows = []
    sink = logger.add(rows.append, level="WARNING", diagnose=True)
    try:
        yield rows
    finally:
        logger.remove(sink)
    assert all(
        "private-marker" not in row and row.record["exception"] is None for row in rows
    )


def batch(count):
    targets = [
        SimpleNamespace(
            id=i,
            target_id=str(i),
            target_type="group",
            status=TARGET_STATUS_PENDING,
            channel=CHANNEL_ONEBOT,
            owner_batch_id=42,
        )
        for i in range(1, count + 1)
    ]
    item = SimpleNamespace(
        id=17, source_plugin="x_monitor", source_key="sample", targets=targets
    )
    store = SimpleNamespace(
        mark_sending=AsyncMock(return_value=True), mark_target_outcome=AsyncMock()
    )
    owner = dispatcher.PushDispatcher(store=store)
    active = dispatcher._ActiveBatchState(
        42, asyncio.Event(), {CHANNEL_ONEBOT: asyncio.Event()}
    )
    handler = SimpleNamespace(
        get_active_targets=AsyncMock(
            return_value=({t.target_id for t in targets}, set())
        ),
        validate_before_release=AsyncMock(
            return_value=ReleaseValidationResult("valid")
        ),
        prepare_message=AsyncMock(return_value=PreparedPushMessage(payload="text")),
    )
    owner.register_handler(item.source_plugin, handler)
    run = execution.BatchExecution(owner, active, [item.id], "test", False, 1)
    run._online = lambda _: True
    run._registrations = owner._handlers.copy()
    run.epochs = dict.fromkeys(range(1, count + 1), 1)
    run.validation_channels[item.id] = CHANNEL_ONEBOT
    run.remaining[item.id] = count
    run._recipients[item.source_plugin, item.source_key, "group"] = {
        t.target_id: [t] for t in targets
    }
    run._finish_item = AsyncMock()
    run._deliver_prepared = AsyncMock()
    return run, item, handler


@pytest.mark.parametrize("stage", ["mark", "render"])
async def test_shared_failure_does_not_multiply_across_recipients(warnings, stage):
    run, item, handler = batch(100)
    operation = run.store.mark_sending if stage == "mark" else handler.prepare_message
    operation.side_effect = OSError("private-marker")
    await asyncio.gather(*(run._pipeline([(item, t)]) for t in item.targets))
    operation.assert_awaited_once()
    run._deliver_prepared.assert_not_awaited()
    run._finish_item.assert_awaited_once_with(item.id)
    assert run.remaining[item.id] == 0 and not run.prepared
    assert run.reasons[item.id] == ["执行失败，等待重新确认"]
    (line,) = warnings
    assert "批次 42 消息 17 共享准备失败" in line
    assert "100 个目标" in line and "OSError" in line


async def test_cancelling_one_waiter_preserves_other_target_diagnostics(warnings):
    run, item, handler = batch(3)
    started, release = asyncio.Event(), asyncio.Event()

    async def render(*args, **kwargs):
        started.set()
        await release.wait()
        return PreparedPushMessage(payload="text")

    handler.prepare_message.side_effect = render
    run._deliver_prepared.side_effect = ValueError("private-marker")
    async with asyncio.timeout(2):
        first, *others = [
            asyncio.create_task(run._pipeline([(item, t)])) for t in item.targets
        ]
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        await asyncio.gather(*others)
    handler.prepare_message.assert_awaited_once()
    assert run._deliver_prepared.await_count == 2
    run._finish_item.assert_awaited_once_with(item.id)
    assert len(warnings) == 2 and all("ValueError" in row for row in warnings)
    for key in (2, 3):
        assert any(f"目标 {key} " in row for row in warnings)


async def test_handler_change_still_retires_each_target(warnings):
    run, item, handler = batch(2)
    run.dispatcher.unregister_handler(item.source_plugin)
    await asyncio.gather(*(run._pipeline([(item, t)]) for t in item.targets))
    handler.prepare_message.assert_not_awaited()
    assert run.store.mark_target_outcome.await_count == 2
    assert not warnings


async def test_validation_error_keeps_unverifiable_stop_and_hides_cause(warnings):
    run, item, handler = batch(5)
    run._stop = AsyncMock()
    handler.validate_before_release.side_effect = OSError("private-marker")
    await asyncio.gather(*(run._pipeline([(item, t)]) for t in item.targets))
    run._stop.assert_awaited_once_with(item.id, "unverifiable", None)
    handler.prepare_message.assert_not_awaited()
    run._finish_item.assert_awaited_once_with(item.id)
    (line,) = warnings
    assert "来源复核失败" in line and "OSError" in line


async def test_aborted_preparation_does_not_become_a_failure(warnings):
    run, item, handler = batch(3)
    handler.prepare_message.side_effect = dispatcher.DispatchAbortedError("中止")
    await asyncio.gather(*(run._pipeline([(item, t)]) for t in item.targets))
    assert item.id in run.aborted
    assert not run.reasons[item.id] and not warnings
    run._finish_item.assert_awaited_once_with(item.id)
