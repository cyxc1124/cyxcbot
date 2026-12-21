"""Exercise the same partial deliveries across both executor commit boundaries."""

import asyncio
from types import SimpleNamespace

import pytest
import test_push_interrupted_counts as counts
from sqlalchemy import select
from test_push_maintenance import claim, request
from test_push_recovery_contract import _take

from shared.db.models import PushAttempt, PushBatch, PushDeliveryRecord
from shared.push import PushQueueStore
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


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize(
    "receipt", [None, "not_sent", "confirmed", "rejected", "unknown"]
)
async def test_expired_delivery_audits_only_actual_submissions(
    isolated_push_db, worker, receipt
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("pin", "1001", event_type="pinned"))).item_id
    bid, _ = await claim(session, store, [item])
    if receipt is None:
        assert await store.expire_item(item, reason="置顶已失效")
    owner = await _take(session, bid)
    with executing(owner):
        epochs = await store.plan_epochs(bid)
        if receipt:
            target = (await store.get_item(item)).targets[0]
            attempt = await store.reserve_part(bid, target.id, 0, epochs[target.id])
            assert attempt
            assert await store.expire_item(item, reason="置顶已失效")
            if receipt == "unknown":
                await store.mark_target_outcome(
                    item,
                    "group",
                    "1001",
                    batch_id=bid,
                    attempt_id=attempt,
                    status="uncertain",
                )
            else:
                await store.update_target_progress(
                    item,
                    "group",
                    "1001",
                    batch_id=bid,
                    attempt_id=attempt,
                    part_progress=int(receipt == "confirmed"),
                    total_parts=1,
                    receipt=receipt,
                    part_key="body:0",
                )
        if worker:
            execution = BatchExecution(
                SimpleNamespace(session=session, store=store),
                _ActiveBatchState(bid, asyncio.Event(), {}, claim=owner),
                [item],
                "admin",
                False,
                15,
            )
            execution.epochs = epochs
            await execution.finish()
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (batch.status, batch.failed_items, batch.aborted_items) == (
            "failed",
            1,
            0,
        )
        assert (await db.scalars(select(PushAttempt.status))).all() == (
            [receipt] if receipt else []
        )
        records = (
            await db.scalars(select(PushDeliveryRecord).order_by(PushDeliveryRecord.id))
        ).all()
    assert records[0].action == "expire"
    if receipt in (None, "not_sent"):
        assert len(records) == 1
    else:
        _, audit = records
        assert audit.action == "release" and audit.batch_id == bid
        assert audit.outcome == ("partial" if receipt == "confirmed" else "expired")
        assert (
            "送达情况待核实" if receipt == "unknown" else "收到回执"
        ) in audit.reason
    target = (await store.get_item(item)).targets[0]
    assert target.owner_batch_id is target.in_flight_part is None
