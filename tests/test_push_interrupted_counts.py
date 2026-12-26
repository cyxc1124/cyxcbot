"""A partial delivery and the batch counter it contributes to are distinct facts."""

import pytest
from sqlalchemy import select
from test_push_maintenance import claim, reserve
from test_push_maintenance import request as push_request
from test_push_queue import isolated_push_db as _isolated_push_db
from test_push_recovery_contract import _take

from shared.db.models import PushBatch, PushDeliveryRecord
from shared.push import PushQueueStore
from shared.push.outbox import executing

isolated_push_db = _isolated_push_db


@pytest.fixture(
    params=["failed", "aborted", "expired", "expired_in_flight", "expired_abort"]
)
async def partial_delivery(isolated_push_db, request):
    session, _ = isolated_push_db
    store = PushQueueStore()
    case = request.param
    expired = case.startswith("expired")
    groups = ["1001"] if case in {"expired", "expired_abort"} else ["1001", "1002"]
    event = push_request("100:123", *groups, event_type="live_end")
    item = (await store.enqueue(event)).item_id
    bid, _ = await claim(session, store, [item])
    owner = await _take(session, bid)
    with executing(owner):
        first, *others = (await store.get_item(item)).targets
        epoch = (await store.plan_epochs(bid))[first.id]
        part = await store.reserve_part(bid, first.id, 0, epoch)
        assert part
        if case == "expired_abort":
            async with session() as db, db.begin():
                (await db.get(PushBatch, bid)).abort_requested = True
        if expired:
            if others:
                await reserve(store, bid, *others)
            assert await store.expire_item(item, batch_id=bid, reason="场次失效")
        await store.update_target_progress(
            item,
            "group",
            "1001",
            batch_id=bid,
            part_progress=1,
            total_parts=1,
            attempt_id=part,
            receipt="confirmed",
            part_key="body:0",
        )
        if not expired:
            await store.mark_target_outcome(
                item, "group", "1002", batch_id=bid, status="failed"
            )
        if case == "aborted":
            async with session() as db, db.begin():
                (await db.get(PushBatch, bid)).abort_requested = True
    return session, store, owner, bid, item, case


async def check_partial_delivery(partial_delivery):
    session, store, _, bid, item, case = partial_delivery
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    requested = case in {"aborted", "expired_abort"}
    # All required body parts were confirmed, even when the source was
    # invalidated during the final send. A stop cannot undo that receipt.
    completed = case in {"expired", "expired_abort"}
    aborted = case in {"aborted", "expired_in_flight"}
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert batch.abort_requested is requested
        assert batch.status == (
            "completed" if completed else "aborted" if aborted else "failed"
        )
        assert (batch.completed_items, batch.failed_items, batch.aborted_items) == (
            int(completed),
            int(not aborted and not completed),
            int(aborted),
        )
        record = (
            await db.scalars(
                select(PushDeliveryRecord).where(
                    PushDeliveryRecord.batch_id == bid,
                    PushDeliveryRecord.action == "release",
                )
            )
        ).one()
        assert record.outcome == ("success" if completed else "partial")
        assert record.counted_as_aborted is aborted
        assert record.target_succeeded == 1
        assert record.target_failed == int(not case.startswith("expired"))
    row = await store.get_item(item)
    assert row.status == ("expired" if case.startswith("expired") else "pending")
    assert row.targets[0].status == "sent"
    if case == "expired_in_flight":
        assert row.targets[1].status == "uncertain"
    assert all(t.owner_batch_id is t.in_flight_part is None for t in row.targets)


async def test_restart_before_partial_audit(partial_delivery):
    await check_partial_delivery(partial_delivery)
