"""Exercise the same partial deliveries across both executor commit boundaries."""

import asyncio
from types import SimpleNamespace

import pytest
import test_push_interrupted_counts as counts

from shared.db.models import PushBatch
from shared.push.dispatcher import _ActiveBatchState
from shared.push.execution import BatchExecution
from shared.push.outbox import executing

isolated_push_db = counts.isolated_push_db
partial_delivery = counts.partial_delivery


@pytest.mark.parametrize("stop_after_audit", [False, True])
async def test_partial_delivery_counters(partial_delivery, stop_after_audit):
    session, store, owner, bid, item, case = partial_delivery
    active = _ActiveBatchState(bid, asyncio.Event(), {}, claim=owner)
    if case == "aborted":
        active.abort_event.set()
    with executing(owner):
        execution = BatchExecution(
            SimpleNamespace(session=session, store=store),
            active,
            [item],
            "admin",
            False,
            15,
        )
        execution.epochs = await store.plan_epochs(bid)
        if stop_after_audit:
            assert await execution._settle_item(item, active.abort_event.is_set())
        else:
            await execution.finish()
            assert execution.finished.keys() == {item}
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        if stop_after_audit:
            assert batch.status == "running"
            assert batch.failed_items == batch.aborted_items == 0
        else:
            assert batch.status != "running"
    await counts.check_partial_delivery(partial_delivery)
