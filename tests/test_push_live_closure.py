"""Only a source invalidation closes every snapshot of the same event."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_receipts import start
from test_push_roster import A, B, C, legacy_requests

from shared.db.defaults import utcnow
from shared.db.models import PushQueueItem
from shared.push import PushQueueStore
from shared.push.decisions import read_decisions, sent_receipts
from shared.push.outbox import executing
from shared.push.subscriptions import capture_subscriptions, update_subscriptions


async def service_alias(factory):
    source = "live_monitor", "0100"
    async with factory() as db, db.begin():
        await update_subscriptions(
            db, *source, {("group", g) for g in (B, C)}, fresh=True
        )
    return await capture_subscriptions(*source, [B, C], [])


@pytest.mark.parametrize(
    "kind", ["dynamic", "video", "tweet", "live_start", "live_end"]
)
@pytest.mark.parametrize("operation", ["source", "item", "approved"])
async def test_event_expiry_prevents_late_replay_after_cleanup(
    isolated_push_db, kind, operation
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    live = kind.startswith("live_")
    alias = await service_alias(factory) if live else None
    make = await legacy_requests(factory, kind)
    left, right, late = make(A, "A"), make(B, "B"), make(C, "C")
    if live:
        right = replace(
            right, source_key="0100", event_id="00100:201", subscription_scope=alias
        )
    if kind in ("dynamic", "video"):
        right = replace(right, event_type="video" if kind == "dynamic" else "dynamic")
    first = await store.enqueue(left)
    sibling = await store.enqueue(right)
    assert first.item_id and sibling.item_id and first.item_id != sibling.item_id
    next_event = replace(left, event_id="100:2010" if live else "2010")
    separate = await store.enqueue(next_event)
    owner, tid, epoch = await start(factory, store, sibling.item_id)
    async with factory() as db:
        assert await store.expire_item(first.item_id, reason="失效", session=db)
        assert (await store.get_item(sibling.item_id, session=db)).status == "expired"
        await db.rollback()
    assert (await store.get_item(sibling.item_id)).status == "queued"
    if operation == "source":
        assert (
            await store.expire_by_source(
                left.source_plugin,
                "00100" if live else left.source_key,
                [kind],
                reason="已失效",
                exclude_event_id="0100:2010" if live else "2010",
            )
            == 2
        )
    elif operation == "approved":
        assert not await store.expire_item(
            first.item_id, batch_id=owner.batch_id, reason="错误的原消息"
        )
        with executing(owner):
            assert await store.expire_item(
                sibling.item_id, batch_id=owner.batch_id, reason="已失效"
            )
    else:
        assert await store.expire_item(first.item_id, reason="已失效")
    assert (await store.get_item(first.item_id)).status == "expired"
    assert (await store.get_item(sibling.item_id)).status == "expired"
    with executing(owner):
        assert not await store.reserve_part(owner.batch_id, tid, 0, epoch)
    assert (await store.enqueue(late)).action == "already_expired"
    await store.recover_interrupted_items()
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 2
    await store.recover_interrupted_items()
    assert (await store.get_item(separate.item_id)).status == "pending"
    assert (
        await store.enqueue(late, reopen_terminal=True, allow_reopen_expired=True)
    ).action == "already_expired"
    if live:
        assert (
            await store.enqueue(
                replace(
                    late,
                    source_key="0100",
                    event_id="0100:201",
                    subscription_scope=alias,
                )
            )
        ).action == "already_expired"
    assert await store.count_pending() == 1


@pytest.mark.parametrize("first", ["sent", "empty", "retired"])
async def test_end_of_live_session_keeps_start_receipts_and_opposite_direction(
    isolated_push_db, first
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "live_start")
    plan = make(A, "A", first == "sent")
    if first == "empty":
        plan.targets = []
    outcome = await store.enqueue(plan)
    if first == "retired":
        assert await store.expire_item(
            outcome.item_id, reason="目标退出", recipients_retired=True
        )
    await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    async with factory() as db:
        assert "*" not in (await read_decisions(db, plan))[0]
    assert not await store.expire_by_source(
        "live_monitor", "0100", ["live_start"], reason="已下播"
    )
    assert (await store.enqueue(make(B, "B"))).action == "already_expired"
    async with factory() as db:
        receipts = await sent_receipts(db, "bilibili", "live_start", "0100", "0100:201")
    if first == "sent":
        assert receipts == [
            ("100", f"group:{A}", plan.subscription_scope[f"group:{A}"])
        ]
        end = replace(make(A, "end"), event_type="live_end")
        assert (await store.enqueue(end)).added_targets == 1
    else:
        assert not receipts
    assert (
        await store.enqueue(replace(make(B, "B"), event_id="100:202"))
    ).added_targets == 1


@pytest.mark.parametrize("cleanup", [True, False])
async def test_recovery_repairs_preupgrade_live_sibling_only(isolated_push_db, cleanup):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    alias = await service_alias(factory)
    make = await legacy_requests(factory, "live_start")
    left = await store.enqueue(make(A, "left"))
    right = await store.enqueue(
        replace(
            make(B, "right"),
            source_key="0100",
            event_id="0100:201",
            subscription_scope=alias,
        )
    )
    end = await store.enqueue(replace(make(A, "end"), event_type="live_end"))
    async with factory() as db, db.begin():
        row = await db.get(PushQueueItem, left.item_id)
        row.status = "expired"
        row.resolved_at = utcnow()
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
    for _ in range(2):
        await store.recover_interrupted_items()
        assert (await store.get_item(right.item_id)).status == "expired"
        assert (await store.get_item(end.item_id)).status == "pending"


async def test_live_retirement_and_racing_expiry_are_distinct(isolated_push_db):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    alias = await service_alias(factory)
    make = await legacy_requests(factory, "live_start")
    left = await store.enqueue(make(A, "left"))
    right = await store.enqueue(make(B, "right"))
    assert await store.expire_item(
        left.item_id, reason="订阅移除", recipients_retired=True
    )
    await store.recover_interrupted_items()
    assert (await store.get_item(right.item_id)).status == "pending"
    late = replace(
        make(C, "late"),
        source_key="0100",
        event_id="00100:201",
        subscription_scope=alias,
    )
    closed, admission = await asyncio.gather(
        store.expire_item(right.item_id, reason="已下播"),
        PushQueueStore().enqueue(late),
    )
    assert closed and admission.action in {"merged", "already_expired"}
    assert not await store.count_pending()
    assert (await store.enqueue(late)).action == "already_expired"
