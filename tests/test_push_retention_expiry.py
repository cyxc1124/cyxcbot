"""A source can expire an active plan between receipt and audit."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_maintenance import claim, request
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_recovery_contract import _take
from test_push_unified_settlement import _submit

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushBatch, PushDeliveryRecord, PushPlanTarget
from shared.push import PushQueueStore
from shared.push.outbox import executing


@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("expire", ["no_cleanup", "worker", "source"])
async def test_external_expire_keeps_running_members(isolated_push_db, expire, size):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (
        await store.enqueue(
            request("201", *["10001", "10002"][:size], event_type="pinned")
        )
    ).item_id
    bid, _ = await claim(session, store, [item])
    worker = await _take(session, bid)
    with executing(worker):
        target = (await store.get_item(item)).targets[0]
        await _submit(store, item, worker, target, "confirmed")
        if expire == "worker":
            assert await store.expire_item(item, reason="pin changed", batch_id=bid)
        else:
            assert (
                await store.expire_by_source(
                    "dynamic_monitor", "100", ["pinned"], reason="pin changed"
                )
                == 1
            )
    row = await store.get_item(item)
    assert row.status == "expired" and row.targets[0].status == "sent"
    assert all(
        t.owner_batch_id is None and t.in_flight_part is None for t in row.targets
    )
    async with session() as db:
        assert (await db.get(PushBatch, bid)).status == "running"
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"]
        assert len(list(await db.scalars(select(PushPlanTarget)))) == size
    if expire != "no_cleanup":
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 0
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        audits = (
            await db.execute(
                select(
                    PushDeliveryRecord.batch_id,
                    PushDeliveryRecord.queue_item_id,
                    PushDeliveryRecord.action,
                    PushDeliveryRecord.outcome,
                    PushDeliveryRecord.target_succeeded,
                ).order_by(PushDeliveryRecord.id)
            )
        ).all()
        attempts = list(await db.scalars(select(PushAttempt.status)))
        assert [a.target_succeeded for a in audits if a.action == "release"] == [1]
        assert not batch.aborted_items and attempts == ["confirmed"]
