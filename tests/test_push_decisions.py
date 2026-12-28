"""Retained routing evidence is independent of both queue bodies and audit details."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import event, func, insert, select, text
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDecision,
    PushDeliveryRecord,
    PushQueueItem,
    PushQueueTarget,
    PushSubscriptionState,
)
from shared.push import PlannedTarget, PushEnqueueRequest, PushQueueStore, decisions
from shared.push.decisions import read_decisions, sent_receipts
from shared.push.subscriptions import update_subscriptions

isolated_push_db = _isolated_push_db


def plan(kind="live_end", source="0777", event="0777:123", groups=("1001",), **options):
    return PushEnqueueRequest(
        "bilibili",
        "live_monitor" if kind.startswith("live_") else "dynamic_monitor",
        kind,
        source,
        event,
        "offline",
        [PlannedTarget("group", group) for group in groups],
        **options,
    )


@pytest.mark.parametrize("cleanup", [False, True])
async def test_ignored_alias_is_not_eligible_even_for_late_recipients(
    isolated_push_db, cleanup
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first = (await store.enqueue(plan())).item_id
    async with session() as db:
        assert (await store.ignore_items([first], session=db))[0] == [first]
        assert (await read_decisions(db, plan()))[0]["*"] == "ignored"
        await db.rollback()
        assert not (await read_decisions(db, plan()))[0]
    assert (await store.ignore_items([first]))[0] == [first]
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
        async with session() as db, db.begin():
            await db.execute(PushDeliveryRecord.__table__.delete())
    retry = plan(source="777", event="777:123", groups=("01001", "1002"))
    assert (await store.enqueue(retry)).action == "ignored"
    assert not await store.count_pending()
    assert (await store.enqueue(plan(event="777:124"))).accepted
    assert (await store.enqueue(plan(kind="live_start"))).accepted


async def test_partial_ignore_and_receipt_keep_original_members(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first = plan(
        "live_start", groups=("1001", "1002"), observed_at=utcnow() - timedelta(hours=1)
    )
    async with session() as db, db.begin():
        db.add(
            PushSubscriptionState(
                source_plugin="live_monitor",
                source_key="0777",
                members={"group:1001": "A", "group:1002": "B"},
            )
        )
        batch = PushBatch(total_items=1)
        db.add(batch)
        await db.flush()
        bid = batch.id
    item = (await store.enqueue(first)).item_id
    assert (
        await store.claim_for_release(
            [item], batch_id=bid, recipients={("group", "1001")}
        )
    )[0]
    assert (await store.ignore_items([item]))[0] == [item]
    async with session() as db:
        assert (await read_decisions(db, first))[0] == {"group:1002": "ignored"}
    await store.mark_target_outcome(item, "group", "1001", status="sent", batch_id=bid)
    await store.finalize_item_after_attempt(item, batch_id=bid)
    # The target was released, but the batch still needs the item to settle.
    assert await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)) == (
        0,
        0,
    )
    await store.recover_interrupted_items()
    alias = plan(
        "live_start",
        source="777",
        event="777:123",
        groups=("1001", "1002", "1003", "1004"),
    )
    async with session() as db, db.begin():
        db.add(
            PushSubscriptionState(
                source_plugin="live_monitor",
                source_key="777",
                members={
                    f"group:{gid}": gid for gid in ("1001", "1002", "1003", "1004")
                },
                joined_at={"group:1004": utcnow().isoformat()},
            )
        )
    now = utcnow() + timedelta(days=31)
    async with session() as db:
        assert await store.cleanup_terminal_items(now=now, session=db) == (1, 0)
        assert (await read_decisions(db, alias))[0]["group:1001"] == "sent"
        await db.rollback()
    assert await store.get_item(item)
    assert await store.cleanup_terminal_items(now=now) == (1, 0)
    async with session() as db:
        assert await sent_receipts(db, "bilibili", "live_start", "777", "777:123") == [
            ("0777", "group:1001", "A")
        ]
        assert (await read_decisions(db, alias))[1] == first.observed_at
    retry = await store.enqueue(alias)
    assert retry.accepted
    assert [t.target_id for t in (await store.get_item(retry.item_id)).targets] == [
        "1003"
    ]


@pytest.mark.parametrize("clean_first", [False, True])
async def test_new_pin_round_is_not_suppressed_by_retired_items(
    isolated_push_db, clean_first
):
    store = PushQueueStore()
    request = plan("pinned", "42", "55")
    first = (await store.enqueue(request)).item_id
    assert (await store.ignore_items([first]))[0]
    now = utcnow() + timedelta(days=31)
    if clean_first:
        assert (await store.cleanup_terminal_items(now=now))[0] == 1
    assert (await store.enqueue(request)).action == "ignored"
    new = await store.enqueue(request, reopen_terminal=True)
    assert new.action == "created" and new.item_id != first
    assert (await store.cleanup_terminal_items(now=now))[0] == int(not clean_first)
    assert (await store.enqueue(request)).item_id == new.item_id
    assert await store.count_pending() == 1


async def test_cleanup_cannot_restore_a_superseded_pin_decision(
    isolated_push_db, monkeypatch
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    pin = plan("pinned", "42", "55")
    old = await store.enqueue(pin)
    assert (await store.ignore_items([old.item_id]))[0] == [old.item_id]
    other = plan("dynamic", "42", "56")
    assert await store.expire_item((await store.enqueue(other)).item_id, reason="失效")

    read, resume = asyncio.Event(), asyncio.Event()
    write = decisions._write_decisions
    holder = None

    async def pause(db, entries):
        nonlocal holder
        if db.get_bind().dialect.name == "postgresql":
            holder = await db.scalar(select(func.pg_backend_pid()))
        read.set()
        await resume.wait()
        await write(db, entries)

    monkeypatch.setattr(decisions, "_write_decisions", pause)
    cleanup = asyncio.create_task(
        store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    )
    try:
        async with asyncio.timeout(3):
            await read.wait()
            if holder is None:
                fresh = await store.enqueue(pin, reopen_terminal=True)
            else:
                # PostgreSQL holds the cleanup row lock until commit. Confirm
                # that rotation is blocked before allowing cleanup to proceed.
                rotate = asyncio.create_task(store.enqueue(pin, reopen_terminal=True))
                try:
                    async with session() as observer:
                        while not await observer.scalar(
                            text(
                                "SELECT EXISTS (SELECT FROM pg_stat_activity "
                                "WHERE :holder = ANY(pg_blocking_pids(pid)))"
                            ),
                            {"holder": holder},
                        ):
                            await asyncio.sleep(0.01)
                    assert not rotate.done()
                finally:
                    resume.set()
                    fresh = await rotate
            assert fresh.item_id != old.item_id
    finally:
        resume.set()
        assert (await cleanup)[0] == 2

    async with session() as db:
        assert await read_decisions(db, pin) == ({}, None)
        assert (await read_decisions(db, other))[0] == {
            "group:1001": "expired",
            "*": "expired",
        }
    replay = await store.enqueue(plan("pinned", "42", "55", groups=("1001", "1002")))
    assert replay.action == "merged" and replay.item_id == fresh.item_id
    row = await store.get_item(fresh.item_id)
    assert [t.target_id for t in row.targets] == ["1001", "1002"]


async def test_bulk_cleanup_preserves_compact_receipts_and_removes_attempts(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    count = 805
    ids = range(1, count + 1)
    async with session() as db, db.begin():
        await db.execute(
            insert(PushQueueItem),
            [
                dict(
                    dedupe_key=f"snapshot:{i}",
                    source_plugin="dynamic_monitor",
                    source_key="42",
                    platform="bilibili",
                    event_type="video",
                    event_id=str(i),
                    enqueue_reason="offline",
                    status="completed",
                    resolved_at=utcnow() - timedelta(days=31),
                )
                for i in ids
            ],
        )
        await db.execute(
            insert(PushQueueTarget),
            [
                dict(
                    item_id=i,
                    channel="onebot",
                    target_type="group",
                    target_id="1001",
                    status="sent",
                )
                for i in ids
            ],
        )
        db.add(PushAttempt(target_pk=1, batch_id=1, part_key="body", status="sent"))
        engine = db.get_bind()
    queries = []

    def capture(conn, cursor, sql, *args):
        queries.append(sql)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await store.cleanup_terminal_items() == (count, 0)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(queries) < 65
    assert not any("payload_json" in q and "WHERE" in q for q in queries)
    async with session() as db:
        assert await db.scalar(select(func.count()).select_from(PushDecision)) == count
        assert await db.scalar(select(PushAttempt.id)) is None
    assert (
        await store.enqueue(plan("dynamic", "42", "805"))
    ).action == "already_completed"


@pytest.mark.parametrize("cleanup", [False, True])
async def test_retired_recipients_cannot_move_first_observation(
    isolated_push_db, cleanup
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    original = plan(
        "dynamic",
        "42",
        "9",
        event_time_reliable=False,
        observed_at=utcnow() - timedelta(hours=2),
    )
    first = await store.enqueue(original)
    async with session() as db, db.begin():
        await store.revoke_removed(
            db, "dynamic_monitor", "42", set(), previous={("group", "1001")}
        )
        await update_subscriptions(
            db, "dynamic_monitor", "42", {("group", "1001"), ("group", "1002")}
        )
    assert (await store.get_item(first.item_id)).status == "expired"
    if cleanup:
        assert await store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31)
        ) == (1, 0)
        async with session() as db:
            assert await read_decisions(db, original) == ({}, original.observed_at)
    retry = replace(
        original,
        observed_at=utcnow(),
        targets=[PlannedTarget("group", "1001"), PlannedTarget("group", "1002")],
    )
    assert (await store.enqueue(retry)).action == "skipped"
    assert not await store.count_pending()
    assert (await store.enqueue(replace(retry, event_id="10"))).accepted


async def test_cleaned_global_pin_expiration_excludes_late_targets(isolated_push_db):
    store = PushQueueStore()
    first = plan("pinned", "42", "55", groups=("1001",))
    late = plan("pinned", "42", "55", groups=("1002",))
    assert await store.expire_item(
        (await store.enqueue(first)).item_id, reason="置顶失效"
    )
    assert (await store.enqueue(late)).action == "already_expired"
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    restarted = PushQueueStore()
    assert (await restarted.enqueue(late)).action == "already_expired"
    assert await restarted.count_pending() == 0
    assert (await restarted.enqueue(late, reopen_terminal=True)).action == "created"


@pytest.mark.parametrize("cleanup", [False, True])
async def test_pin_round_rejects_late_capture_after_repin(isolated_push_db, cleanup):
    store = PushQueueStore()
    first = plan(
        "pinned",
        "42",
        "55",
        groups=("1001",),
        pin_round=1,
        observed_at=utcnow(),
        payload={"body": "old"},
    )
    pending = await store.enqueue(first, reopen_terminal=True)
    assert pending.action == "created"
    assert await store.expire_item(pending.item_id, reason="取消置顶")
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
    second = replace(first, pin_round=2, observed_at=utcnow(), payload={"body": "new"})
    current = await store.enqueue(second, reopen_terminal=True)
    assert current.action == "created"
    late = replace(
        first, targets=[PlannedTarget("group", "1002")], observed_at=utcnow()
    )
    for old in (late, replace(late, pin_round=None), replace(late, pin_round=3)):
        assert (await store.enqueue(old)).action == "skipped"
    assert await store.count_pending() == 1
    merged = await store.enqueue(replace(late, pin_round=2, payload=second.payload))
    assert merged.item_id == current.item_id and merged.added_targets == 1
    assert (await store.ignore_items([current.item_id]))[0]
    if cleanup:
        await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    restarted = PushQueueStore()
    assert (await restarted.enqueue(late, reopen_terminal=True)).action == "skipped"
    assert (await restarted.enqueue(second, reopen_terminal=True)).action == "ignored"
    assert await restarted.count_pending() == 0
    assert (
        await restarted.enqueue(replace(second, pin_round=3), reopen_terminal=True)
    ).action == "created"
