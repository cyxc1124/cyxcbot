"""A long-running manual batch can outlive retention of its first confirmed item."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, insert, select
from test_push_maintenance import claim, request
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_recovery_contract import _take
from test_push_unified_settlement import _submit

from shared.db.defaults import utcnow
from shared.db.models import PushBatch, PushDeliveryRecord, PushQueueItem
from shared.push import PlannedTarget, PushQueueStore
from shared.push.dispatcher import _ActiveBatchState
from shared.push.execution import BatchExecution
from shared.push.outbox import executing


async def test_sqlite_retention_seeks_audits_by_queue_item(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        conn = await db.connection()
        if conn.dialect.name != "sqlite":
            pytest.skip("SQLite EXPLAIN QUERY PLAN")
        db.add(PushBatch(id=5, status="running"))
        await db.flush()
        source = dict(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type="dynamic",
            source_key="1",
        )
        await db.execute(
            insert(PushQueueItem),
            [
                dict(
                    **source,
                    id=i,
                    event_id=str(i),
                    dedupe_key=f"evt:{i}",
                    enqueue_reason="offline",
                    status="completed",
                    resolved_at=utcnow() - timedelta(days=31),
                )
                for i in (1, 2)
            ],
        )
        # Only the first item's audit links it to the running batch.
        audit = dict(**source, trigger_mode="auto", action="push", outcome="success")
        await db.execute(
            insert(PushDeliveryRecord),
            [
                dict(**audit, event_id="1", queue_item_id=1, batch_id=5),
                dict(**audit, event_id="2", queue_item_id=2),
                *(dict(**audit, event_id=str(i)) for i in range(3, 5001)),
            ],
        )

        statements = []

        def capture(_, cursor, sql, parameters, *args):
            if "shared_db_pushdeliveryrecord" in sql:
                statements.append((sql, parameters))

        event.listen(conn.sync_connection, "before_cursor_execute", capture)
        try:
            assert await store.cleanup_terminal_items(session=db) == (1, 0)
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", capture)

        assert {sql.split()[0] for sql, _ in statements} >= {
            "SELECT",
            "DELETE",
            "UPDATE",
        }
        for sql, parameters in statements:
            plan = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)
            steps = [step[3] for step in plan]
            assert any(
                "SEARCH" in step and "ix_pushdeliveryrecord_item_batch" in step
                for step in steps
            ), steps
        assert (await db.scalars(select(PushQueueItem.id))).all() == [1]
        assert (
            await db.scalar(select(func.count()).select_from(PushDeliveryRecord))
            == 5000
        )
        assert (
            await db.execute(
                select(PushDeliveryRecord.event_id, PushDeliveryRecord.queue_item_id)
                .where(PushDeliveryRecord.event_id.in_(["1", "2"]))
                .order_by(PushDeliveryRecord.event_id)
            )
        ).all() == [("1", 1), ("2", None)]


@pytest.mark.parametrize("cleanup", [False, True])
async def test_retention_never_erases_running_batch_success(isolated_push_db, cleanup):
    session, _ = isolated_push_db
    store = PushQueueStore()
    ids = [(await store.enqueue(request(str(i), "10001"))).item_id for i in (1, 2)]
    bid, _ = await claim(session, store, ids)
    worker = await _take(session, bid)
    with executing(worker):
        execution = BatchExecution(
            SimpleNamespace(session=session, store=store),
            _ActiveBatchState(bid, asyncio.Event(), {}, claim=worker),
            ids,
            "admin",
            False,
            15,
        )
        await _submit(
            store,
            ids[0],
            worker,
            (await store.get_item(ids[0])).targets[0],
            "confirmed",
        )
        await execution._finish_item(ids[0])
        async with session() as db:
            prior = await db.get(PushBatch, bid)
            assert prior.completed_items == 1 and prior.status == "running"
        if cleanup:
            # Advance only the retention cutoff, equivalent to a batch that outlives it.
            await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
        await _submit(
            store,
            ids[1],
            worker,
            (await store.get_item(ids[1])).targets[0],
            "confirmed",
        )
    # The process exits after the second receipt and before its audit.
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        audits = (
            await db.execute(
                select(
                    PushDeliveryRecord.execution_key,
                    PushDeliveryRecord.queue_item_id,
                    PushDeliveryRecord.outcome,
                ).order_by(PushDeliveryRecord.id)
            )
        ).all()

        assert len(audits) == 2 and [a.outcome for a in audits] == [
            "success",
            "success",
        ]
        assert (
            batch.completed_items == 2
            and not batch.aborted_items
            and batch.status == "completed"
        )
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 2


@pytest.mark.parametrize("sent_first", [True, False])
async def test_duplicate_address_preserves_body_receipt(isolated_push_db, sent_first):
    store = PushQueueStore()
    req = request("201", "10001", "10002")
    a = PlannedTarget("group", "0010001", plan_fingerprint="body:201")
    b = replace(
        a,
        target_id="10001",
        status="sent",
        part_progress=1,
        total_parts=1,
        sent_at=utcnow(),
    )
    req.targets = [*([b, a] if sent_first else [a, b]), req.targets[1]]
    out = await store.enqueue(req)
    row = await store.get_item(out.item_id)
    assert {t.target_id: t.status for t in row.targets} == {
        "10001": "sent",
        "10002": "pending",
    }


async def test_compatibility_rotation_requires_expired_cycle(isolated_push_db):
    store = PushQueueStore()
    req = request("202", "10001")
    req.targets = [
        replace(
            req.targets[0],
            status="sent",
            sent_at=utcnow(),
            total_parts=1,
            part_progress=1,
        )
    ]
    out = await store.enqueue(req)
    assert (await store.get_item(out.item_id)).status == "completed"
    req.targets = request("202", "10001").targets
    again = await store.enqueue(req, reopen_terminal=True)
    assert again.action == "already_completed" and again.item_id == out.item_id
