"""Pin reverts depend on body receipts for each continuous subscription."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import event
from test_push_maintenance import request
from test_push_queue import isolated_push_db as _isolated_push_db
from test_push_receipts import start

from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState
from shared.push import PushQueueStore
from shared.push.outbox import executing
from shared.push.pin_origins import pin_origins_with_receipts

isolated_push_db = _isolated_push_db
GROUP = "OPENID_A"


@pytest.mark.parametrize(
    "key,result,expected",
    [
        ("prefix", "confirmed", 101),
        ("prefix", "unknown", 101),
        ("body:0", "missing", 101),
        ("body:0", "confirmed", 202),
        ("body:0", "unknown", 202),
    ],
)
async def test_pin_receipts_survive_ignore_and_cleanup(
    isolated_push_db, key, result, expected
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    prefix = key == "prefix"
    req = replace(
        request("202", GROUP, event_type="pinned"),
        at_all_configured=prefix,
        payload={"previous_pinned_id": 101},
    )
    item = (await store.enqueue(req)).item_id
    async with session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100", pinned_dynamic_id=202, pinned_queue_item_id=item
            )
        )

    def origin(state, row, *, in_flight=True):
        return pin_origins_with_receipts(state, row, include_in_flight=in_flight)[
            "group:" + GROUP
        ][1]

    worker, tid, epoch = await start(session, store, item, prefix=prefix)
    bid = worker.batch_id
    with executing(worker):
        attempt = None
        if result != "missing":
            attempt = await store.reserve_part(bid, tid, 0, epoch, part_key=key)
            assert attempt is not None
            async with session() as db:
                state = await db.get(DynamicMonitorState, "100")
                row = await store.get_item(item, session=db)
                assert origin(state, row) == (101 if prefix else 202)
                assert origin(state, row, in_flight=False) == 101
        if result == "unknown":
            await store.mark_target_outcome(
                item,
                "group",
                GROUP,
                batch_id=bid,
                attempt_id=attempt,
                status="uncertain",
            )
        else:
            await store.update_target_progress(
                item,
                "group",
                GROUP,
                batch_id=bid,
                attempt_id=attempt,
                part_key=key,
                part_progress=1,
                total_parts=2,
                had_at_all_prefix=prefix,
                receipt=result,
            )
        await store.finalize_item_after_attempt(item, batch_id=bid, aborted=True)

    row = await store.get_item(item)
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert origin(state, row) == expected
        assert origin(state, await store.get_by_dedupe_key(row.dedupe_key)) == expected
    assert (await store.ignore_items([item]))[0] == [item]
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert origin(state, await store.get_item(item, session=db)) == expected
    assert await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)) == (
        0,
        0,
    )
    await store.recover_interrupted_items()
    deleted, _ = await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    assert deleted == 1
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pinned_queue_item_id is None
        assert state.pin_origins == {"group:" + GROUP: ["", expected]}


async def test_legacy_body_cursor_survives_retry_without_advancing_other_targets(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    groups = [GROUP, "OPENID_B", "OPENID_C", "OPENID_D"]
    req = replace(
        request("202", *groups, event_type="pinned"),
        payload={"previous_pinned_id": 101},
    )
    item = (await store.enqueue(req)).item_id
    for gid, progress, prefix in zip(
        groups, (1, 1, 2, 0), (False, True, True, False), strict=True
    ):
        await store.update_target_progress(
            item,
            "group",
            gid,
            part_progress=progress,
            total_parts=3,
            had_at_all_prefix=prefix,
        )
    await store.mark_target_outcome(item, "group", "OPENID_D", status="uncertain")
    async with session() as db, db.begin():
        db.add(
            DynamicMonitorState(
                uid="100", pinned_dynamic_id=202, pinned_queue_item_id=item
            )
        )
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        attempt = await store.reserve_part(bid, tid, 1, epoch, part_key="body:1")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=attempt,
            part_progress=1,
            receipt="rejected",
        )
        await store.finalize_item_after_attempt(item, batch_id=bid, aborted=True)
    assert (await store.ignore_items([item]))[0] == [item]
    async with session() as db:
        state = await db.get(DynamicMonitorState, "100")
        assert state.pin_origins == {
            "group:OPENID_A": ["", 202],
            "group:OPENID_B": ["", 101],
            "group:OPENID_C": ["", 202],
            "group:OPENID_D": ["", 202],
        }


async def test_ordinary_lookup_never_reads_pin_attempts(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("202", GROUP))).item_id
    queries = []

    def record(conn, cursor, sql, *args):
        queries.append(sql)

    async with session() as db:
        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", record)
        try:
            row = await store.get_item(item)
            await store.get_by_dedupe_key(row.dedupe_key)
        finally:
            event.remove(engine, "before_cursor_execute", record)
    assert len(queries) <= 4
    assert not any("pushattempt" in sql for sql in queries)
