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


@pytest.mark.parametrize("worker", ["restart", "finish", "audit_then_restart"])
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
        if worker != "restart":
            execution = BatchExecution(
                SimpleNamespace(session=session, store=store),
                _ActiveBatchState(bid, asyncio.Event(), {}, claim=owner),
                [item],
                "admin",
                False,
                15,
            )
            execution.epochs = epochs
            if worker == "audit_then_restart":
                assert await execution._settle_item(item, False)
            else:
                await execution.finish()
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (batch.status, batch.failed_items, batch.aborted_items) == (
            "completed" if receipt == "confirmed" else "failed",
            int(receipt != "confirmed"),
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
        assert (
            audit.outcome
            == {
                "confirmed": "success",
                "rejected": "failed",
                "unknown": "expired",
            }[receipt]
        )
        assert audit.target_succeeded == int(receipt == "confirmed")
        assert audit.target_failed == int(receipt == "rejected")
        assert "来源已失效" in audit.reason
        assert ("送达情况待核实" in audit.reason) == (receipt == "unknown")
    target = (await store.get_item(item)).targets[0]
    assert target.owner_batch_id is target.in_flight_part is None


@pytest.mark.parametrize("stop", ["before_audit", "after_audit", "finish"])
@pytest.mark.parametrize("second", ["preparing", "unknown"])
async def test_abort_then_expiration_keeps_confirmed_plan_member(
    isolated_push_db, stop, second
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (
        await store.enqueue(request("pin", "1001", "1002", event_type="pinned"))
    ).item_id
    bid, _ = await claim(session, store, [item])
    owner = await _take(session, bid)
    with executing(owner):
        first, other = (await store.get_item(item)).targets
        epochs = await store.plan_epochs(bid)
        part = await store.reserve_part(bid, first.id, 0, epochs[first.id])
        await store.update_target_progress(
            item,
            "group",
            "1001",
            batch_id=bid,
            attempt_id=part,
            receipt="confirmed",
            part_key="body:0",
            part_progress=1,
            total_parts=1,
        )
        if second == "unknown":
            pending = await store.reserve_part(bid, other.id, 0, epochs[other.id])
        async with session() as db, db.begin():
            (await db.get(PushBatch, bid)).abort_requested = True
        assert await store.expire_item(item, reason="置顶已失效")
        if second == "unknown":
            await store.mark_target_outcome(
                item,
                "group",
                "1002",
                batch_id=bid,
                attempt_id=pending,
                status="uncertain",
            )

        execution = BatchExecution(
            SimpleNamespace(session=session, store=store),
            _ActiveBatchState(bid, asyncio.Event(), {}, claim=owner),
            [item],
            "admin",
            False,
            15,
        )
        execution.epochs = epochs
        if stop == "after_audit":
            assert await execution._settle_item(item, False) == "aborted"
        elif stop == "finish":
            await execution.finish()
            assert execution.finished == {item: "aborted"}

    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (batch.status, batch.aborted_items, batch.failed_items) == (
            "aborted",
            1,
            0,
        )
        expire, audit = (
            await db.scalars(select(PushDeliveryRecord).order_by(PushDeliveryRecord.id))
        ).all()
        assert expire.action == "expire" and expire.batch_id is None
        assert (audit.batch_id, audit.action, audit.outcome) == (
            bid,
            "release",
            "partial",
        )
        assert audit.counted_as_aborted and (
            audit.target_succeeded,
            audit.target_total,
        ) == (1, 2)
        assert ("待核实" in audit.reason) == (second == "unknown")
    row = await store.get_item(item)
    assert row.status == "expired"
    assert all(
        t.owner_batch_id is None and t.in_flight_part is None for t in row.targets
    )
