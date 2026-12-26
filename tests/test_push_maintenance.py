"""Push queue maintenance must retain target decisions across edits and restarts."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import event, func, insert, select
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushChannelState,
    PushDeliveryRecord,
    PushQueueItem,
    PushQueueTarget,
    PushTargetClock,
)
from shared.push import (
    ChannelAvailabilityService,
    PlannedTarget,
    PushEnqueueRequest,
    PushQueueStore,
    ensure_utc,
)
from shared.push import queue_store as storage

isolated_push_db = _isolated_push_db


def request(event_id, *groups, event_type="dynamic"):
    return PushEnqueueRequest(
        "bilibili",
        "live_monitor" if event_type == "live_end" else "dynamic_monitor",
        event_type,
        "100",
        event_id,
        "offline",
        [PlannedTarget("group", gid) for gid in groups],
    )


async def claim(session, store, ids, *, recipients=None, **batch_options):
    async with session() as db, db.begin():
        batch = PushBatch(total_items=len(ids), **batch_options)
        db.add(batch)
        await db.flush()
        accepted, results = await store.claim_for_release(
            ids, batch_id=batch.id, recipients=recipients, session=db
        )
        assert set(accepted) == set(ids)
        return batch.id, results


async def test_revoke_batches_items_targets_and_history_atomically(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    count = 1001
    async with session() as db, db.begin():
        await db.execute(
            insert(PushQueueItem),
            [
                dict(
                    dedupe_key=f"dynamic:100:{i}",
                    source_plugin="dynamic_monitor",
                    source_key="100",
                    platform="bilibili",
                    event_type="dynamic",
                    event_id=str(i),
                    enqueue_reason="offline",
                )
                for i in range(1, count + 1)
            ],
        )
        await db.execute(
            insert(PushQueueTarget),
            [
                dict(item_id=i, channel="onebot", target_type="group", target_id=gid)
                for i in range(1, count + 1)
                for gid in (["1001"] if i % 2 else ["1001", "1002"])
            ],
        )

    async def retire(db):
        await store.revoke_removed(
            db,
            "dynamic_monitor",
            "100",
            {("group", "1002")},
            previous={("group", "1001"), ("group", "1002")},
        )

    async with session() as db:
        await retire(db)
        await db.rollback()
    assert await store.count_pending() == count

    channels = ChannelAvailabilityService()
    await channels.record_process_startup()
    writing = asyncio.Event()
    queries = []
    async with session() as db:
        engine = db.get_bind()

        def count_query(conn, cursor, sql, *args):
            queries.append(sql)
            if sql.startswith(f"UPDATE {PushChannelState.__tablename__} "):
                writing.set()

        event.listen(engine, "before_cursor_execute", count_query)
        try:
            async with db.begin():
                await retire(db)
                # Race a real SQLite write while the last page is still uncommitted.
                connect = asyncio.create_task(
                    channels.record_channel_connected("onebot")
                )
                await asyncio.wait_for(writing.wait(), 3)
                assert not connect.done()
            assert (await connect).available
        finally:
            event.remove(engine, "before_cursor_execute", count_query)
    assert len(queries) < 80
    assert not any("payload_json" in sql for sql in queries)
    assert (await channels.load_from_db())["onebot"].available
    assert await store.count_pending() == count // 2
    async with session() as db, db.begin():
        await retire(db)
        assert (
            await db.scalar(select(func.count()).select_from(PushDeliveryRecord))
            == (count + 1) // 2
        )
        record = await db.scalar(select(PushDeliveryRecord))
        assert record.outcome == "expired" and record.target_skipped == 1
        assert json.loads(record.targets_json)[0]["status"] == "unsubscribed"
        assert (await db.get(PushQueueItem, 1)).recipients_retired
    kept = await store.get_item(2)
    assert [t.status for t in kept.targets] == ["unsubscribed", "pending"]


async def test_mixed_receipts_and_ignored_end_stays_ignored(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    mixed = (await store.enqueue(request("mixed", "1001", "QQ_OPENID"))).item_id
    bid, results = await claim(session, store, [mixed], recipients={("group", "1001")})
    row = await store.get_item(mixed)
    assert results[0].current_status == row.status == "pending"
    ignored, results = await store.ignore_items(
        [mixed], expected_versions={mixed: row.version}
    )
    row = await store.get_item(mixed)
    assert ignored == [mixed] and results[0].current_status == row.status == "sending"
    assert [t.owner_batch_id for t in row.targets] == [bid, None]
    assert [t.status for t in row.targets] == ["pending", "skipped"]
    async with session() as db:
        record = await db.scalar(select(PushDeliveryRecord))
        assert (record.action, record.outcome) == ("ignore", "partial")
        assert [t["target_id"] for t in json.loads(record.targets_json)] == [
            "QQ_OPENID"
        ]

    end = (await store.enqueue(request("live", "1001", event_type="live_end"))).item_id
    assert (await store.ignore_items([end]))[1][0].current_status == "ignored"
    async with session() as db:
        record = await db.scalar(
            select(PushDeliveryRecord).where(PushDeliveryRecord.queue_item_id == end)
        )
        assert (record.action, record.outcome) == ("ignore", "ignored")
    await store.recover_interrupted_items()
    late = await store.enqueue(request("live", "1002", event_type="live_end"))
    assert late.action == "ignored" and late.item_id == end
    assert (await store.get_item(end)).status == "ignored"
    assert not (await store.claim_for_release([end], batch_id=bid))[0]


async def test_cleanup_reads_payloads_in_bounded_pages(isolated_push_db, monkeypatch):
    session, _ = isolated_push_db
    store = PushQueueStore()
    rows = 513
    async with session() as db, db.begin():
        await db.execute(
            insert(PushQueueItem),
            [
                dict(
                    dedupe_key=f"dynamic:100:{i}",
                    source_plugin="dynamic_monitor",
                    source_key="100",
                    platform="bilibili",
                    event_type="dynamic",
                    event_id=str(i),
                    enqueue_reason="offline",
                    payload_json=json.dumps({"ref": f"push-media://{i:064x}"}),
                )
                for i in range(rows)
            ],
        )

    sizes = []
    collect = storage.collect_referenced_media_names

    def capture(payloads):
        sizes.append(len(payloads))
        return collect(payloads)

    names = set()

    def prune(referenced, **kwargs):
        names.update(referenced)
        return 0

    monkeypatch.setattr(storage, "collect_referenced_media_names", capture)
    monkeypatch.setattr(storage, "prune_unreferenced_media", prune)
    assert await store.cleanup_terminal_items() == (0, 0)
    assert sum(sizes) == rows and max(sizes) < 100
    assert names == {f"{i:064x}" for i in range(rows)}


async def reserve(store, bid, *members):
    plans = await store.plan_epochs(bid)
    for member in members:
        assert await store.reserve_part(
            bid, member.id, member.part_progress, plans[member.id]
        )


async def test_restart_counts_each_plan_once_and_keeps_confirmed_progress(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    ids = [(await store.enqueue(request(str(i), "1001"))).item_id for i in range(3)]
    shared = (await store.enqueue(request("mixed", "1002", "1003", "1004"))).item_id
    bid, _ = await claim(
        session,
        store,
        ids + [shared],
        recipients={("group", "1001"), ("group", "1002")},
        created_by="operator",
        interval_seconds=45,
    )
    automatic, _ = await claim(
        session, store, [shared], recipients={("group", "1003")}, trigger_mode="auto"
    )
    for i, status in zip(ids, ["sent", "rejected", "sent"], strict=True):
        await store.mark_target_outcome(i, "group", "1001", status=status, batch_id=bid)
    # The dispatcher commits the audit before its progress counters.
    async with session() as db, db.begin():
        item = await store.get_item(ids[0], session=db)
        await store.finalize_item_after_attempt(ids[0], batch_id=bid, session=db)
        await store.record_delivery(
            store._item_record(
                item,
                item.targets,
                trigger_mode="manual",
                action="release",
                outcome="success",
                reason="ok",
                batch_id=bid,
            ),
            session=db,
        )
    await store.update_target_progress(
        shared, "group", "1002", batch_id=bid, part_progress=2, total_parts=3
    )
    a, b, _ = (await store.get_item(shared)).targets
    await reserve(store, bid, a)
    await reserve(store, automatic, b)
    assert await store.recover_interrupted_items() == (1, 2)
    assert await store.recover_interrupted_items() == (0, 0)
    item = await store.get_item(shared)
    assert item.status == "pending"
    assert [t.status for t in item.targets] == ["uncertain", "uncertain", "pending"]
    assert item.targets[0].part_progress == 2
    assert all(
        t.owner_batch_id is None and t.in_flight_part is None for t in item.targets
    )
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (batch.completed_items, batch.failed_items, batch.aborted_items) == (
            2,
            1,
            1,
        )
        assert (await db.get(PushBatch, automatic)).aborted_items == 1
        records = (await db.scalars(select(PushDeliveryRecord))).all()
        assert len(records) == 5
        assert {
            (
                r.batch_id,
                r.action,
                r.outcome,
                json.loads(r.targets_json)[0]["target_id"],
            )
            for r in records
            if r.queue_item_id == shared
        } == {
            (bid, "release", "aborted", "1002"),
            (automatic, "push", "aborted", "1003"),
        }
        manual = await db.get(PushTargetClock, ("onebot", "group", "1002"))
        assert manual.manual_deadline - manual.last_sent_at == timedelta(seconds=45)
        assert (
            await db.get(PushTargetClock, ("onebot", "group", "1003"))
        ).manual_deadline is None
        assert await db.get(PushTargetClock, ("onebot", "group", "1004")) is None


@pytest.mark.parametrize("mode", ["expire", "unsubscribe", "already_aborted"])
async def test_restart_inflight_terminal_target_is_not_sendable(isolated_push_db, mode):
    session, _ = isolated_push_db
    store = PushQueueStore()
    i = (await store.enqueue(request("1", "1001"))).item_id
    bid, _ = await claim(session, store, [i])
    await reserve(store, bid, (await store.get_item(i)).targets[0])
    deadline = utcnow() + timedelta(minutes=1)
    async with session() as db, db.begin():
        db.add(
            PushTargetClock(
                channel="onebot",
                target_type="group",
                target_id="1001",
                last_sent_at=utcnow() - timedelta(seconds=1),
                manual_deadline=deadline,
            )
        )
        if mode == "already_aborted":
            (await db.get(PushBatch, bid)).status = "aborted"
        if mode != "unsubscribe":
            await store.expire_item(i, reason="已失效", session=db)
        else:
            await store.revoke_removed(db, "dynamic_monitor", "100", set())
    assert await store.recover_interrupted_items() == (
        0,
        0 if mode == "already_aborted" else 1,
    )
    assert await store.recover_interrupted_items() == (0, 0)
    row = await store.get_item(i)
    target = row.targets[0]
    assert row.status == "expired" and row.current_batch_id is None
    assert target.owner_batch_id is None and target.in_flight_part is None
    assert "不能重发" in target.last_error
    assert not (await store.claim_for_release([i], batch_id=bid, allow_uncertain=True))[
        0
    ]
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (
            batch.completed_items == 0 and batch.aborted_items + batch.failed_items == 1
        )
        clock = await db.get(PushTargetClock, ("onebot", "group", "1001"))
        assert ensure_utc(clock.manual_deadline) == deadline
        records = (
            await db.scalars(
                select(PushDeliveryRecord).where(PushDeliveryRecord.batch_id == bid)
            )
        ).all()
        assert len(records) == 1
        assert "不能重发" in json.loads(records[0].targets_json)[0]["error"]


async def test_restart_preserves_confirmation_after_expiration(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("1", "1001"))).item_id
    bid, _ = await claim(session, store, [item])
    await reserve(store, bid, (await store.get_item(item)).targets[0])
    assert await store.expire_item(item, reason="已下播", batch_id=bid)
    await store.update_target_progress(
        item, "group", "1001", batch_id=bid, part_progress=1, total_parts=1
    )
    assert await store.recover_interrupted_items() == (0, 0)
    assert await store.recover_interrupted_items() == (0, 0)
    row = await store.get_item(item)
    assert row.status == "expired" and row.targets[0].status == "sent"
    assert row.targets[0].owner_batch_id is None
    async with session() as db:
        records = await db.scalars(
            select(PushDeliveryRecord)
            .where(PushDeliveryRecord.batch_id == bid)
            .order_by(PushDeliveryRecord.id)
        )
        assert [(r.action, r.outcome, r.target_succeeded) for r in records] == [
            ("expire", "expired", 0),
            ("release", "success", 1),
        ]
        batch = await db.get(PushBatch, bid)
        assert batch.status == "completed" and not batch.abort_requested
        assert (batch.completed_items, batch.failed_items, batch.aborted_items) == (
            1,
            0,
            0,
        )
