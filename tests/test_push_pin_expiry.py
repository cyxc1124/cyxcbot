"""An ended pin round cannot be revived by a second body or a delayed poll."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_maintenance import claim, request
from test_push_queue import isolated_push_db as isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import PushDeliveryRecord, PushQueueItem
from shared.push import PlannedTarget, PushQueueStore


def pin(group="1001", *, event="42", number=1):
    return replace(
        request(event, group, event_type="pinned"),
        pin_round=number,
        payload={"body": group},
        subscription_scope={f"group:{g}": "" for g in ("1001", "1002", "1003")},
    )


@pytest.mark.parametrize("closed_by", ["source", "item", "batch"])
async def test_closure_stops_every_snapshot_but_not_the_next_round(
    isolated_push_db, closed_by
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    first = await store.enqueue(pin(), reopen_terminal=True)
    second = await store.enqueue(pin("1002"))
    assert first.item_id != second.item_id
    batch, _ = await claim(factory, store, [first.item_id])
    assert not await store.expire_item(
        first.item_id, reason="旧批次", batch_id=batch + 1
    )
    async with factory() as db:
        assert await store.expire_item(first.item_id, reason="取消置顶", session=db)
        assert (await store.get_item(second.item_id, session=db)).status == "expired"
        await db.rollback()
    assert (await store.get_item(second.item_id)).status == "pending"

    if closed_by == "source":
        assert (
            await store.expire_by_source(
                "dynamic_monitor", "100", ["pinned"], reason="取消置顶"
            )
            == 2
        )
    else:
        assert await store.expire_item(
            first.item_id,
            reason="取消置顶",
            batch_id=batch if closed_by == "batch" else None,
        )
    assert (await store.get_item(first.item_id)).status == "expired"
    assert (await store.get_item(second.item_id)).status == "expired"
    async with factory() as db:
        history = (
            await db.scalars(
                select(PushDeliveryRecord).order_by(PushDeliveryRecord.queue_item_id)
            )
        ).all()
        assert [row.target_total for row in history] == [1, 1]
        assert history[0].batch_id == (batch if closed_by == "batch" else None)
        assert history[1].batch_id is None
    assert (
        await store.enqueue(pin("1003"), reopen_terminal=True)
    ).action == "already_expired"
    fresh = await store.enqueue(pin(number=2), reopen_terminal=True)
    assert fresh.action == "created"
    assert not await store.expire_item(first.item_id, reason="旧轮复核")
    assert (await store.enqueue(pin("1003"), reopen_terminal=True)).action == "skipped"
    await store.recover_interrupted_items()
    assert (await store.get_item(fresh.item_id)).status == "pending"
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 2
    assert (await store.enqueue(pin("1002", number=2))).added_targets == 1


@pytest.mark.parametrize("first", ["empty", "completed", "retired"])
@pytest.mark.parametrize("cleanup", [False, True])
async def test_source_closes_even_without_an_active_item_and_preserves_exclusions(
    isolated_push_db, first, cleanup
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    plan = pin()
    if first == "empty":
        plan.targets = []
    elif first == "completed":
        plan.targets = [PlannedTarget("group", "1001", status="sent")]
    row = await store.enqueue(plan, reopen_terminal=True)
    if first == "retired":
        async with factory() as db, db.begin():
            await store.revoke_removed(
                db, "dynamic_monitor", "100", {("group", "1002"), ("group", "1003")}
            )
    if cleanup:
        await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    excluded = await store.enqueue(
        replace(plan, event_id="420", targets=[]), reopen_terminal=True
    )
    assert not excluded.item_id
    other = replace(pin("1002"), source_key="1000")
    await store.enqueue(replace(other, targets=[]), reopen_terminal=True)
    assert (
        await store.expire_by_source(
            "dynamic_monitor",
            "100",
            ["pinned"],
            reason="置顶已变更",
            exclude_event_id="420",
        )
        == 0
    )
    if not cleanup and row.item_id:
        prior = await store.get_item(row.item_id)
        assert prior.status == ("completed" if first == "completed" else "expired")
        assert prior.recipients_retired == (first == "retired")
    store = PushQueueStore()
    await store.recover_interrupted_items()
    assert (
        await store.enqueue(pin("1002"), allow_reopen_expired=True)
    ).action == "already_expired"
    assert (await store.enqueue(pin("1002", event="420"))).added_targets == 1
    assert (await store.enqueue(other)).added_targets == 1
    assert (
        await store.enqueue(pin("1002", number=2), reopen_terminal=True)
    ).action == "created"


@pytest.mark.parametrize("cleanup", [False, True])
async def test_recovery_retires_only_active_siblings_of_a_legacy_expired_pin(
    isolated_push_db, cleanup
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    first = await store.enqueue(pin(), reopen_terminal=True)
    sibling = await store.enqueue(pin("1002"))
    untouched = await store.enqueue(pin(event="43"), reopen_terminal=True)
    # A previous release closed only one snapshot and deferred the marker to cleanup.
    async with factory() as db, db.begin():
        old = await db.get(PushQueueItem, first.item_id)
        old.status = "expired"
        old.resolved_at = utcnow()
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
    for _ in range(2):
        await store.recover_interrupted_items()
        assert (await store.get_item(sibling.item_id)).status == "expired"
        assert (await store.get_item(untouched.item_id)).status == "pending"
    assert (
        await store.enqueue(pin(number=2), reopen_terminal=True)
    ).action == "created"


async def test_batch_expiry_audits_only_approved_targets_across_bodies(
    isolated_push_db,
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    first = await store.enqueue(pin(), reopen_terminal=True)
    other = pin("1002")
    other.targets.append(PlannedTarget("group", "1003"))
    second = await store.enqueue(other)
    batch, _ = await claim(
        factory,
        store,
        [first.item_id, second.item_id],
        recipients={("group", "1001"), ("group", "1002")},
    )
    assert await store.expire_item(second.item_id, batch_id=batch, reason="置顶取消")
    async with factory() as db:
        rows = (await db.scalars(select(PushDeliveryRecord))).all()
        assert len(rows) == 2
        assert all(r.batch_id == batch and r.target_total == 1 for r in rows)
    assert (await store.get_item(first.item_id)).status == "expired"
    assert (await store.get_item(second.item_id)).status == "expired"


async def test_pin_closure_serializes_with_a_late_snapshot(isolated_push_db):
    store = PushQueueStore()
    first = await store.enqueue(pin(), reopen_terminal=True)
    closed, late = await asyncio.gather(
        store.expire_item(first.item_id, reason="已取消置顶"),
        PushQueueStore().enqueue(pin("1002")),
    )
    assert closed
    assert late.action in {"merged", "already_expired"}
    assert not await store.count_pending()
    assert (await store.enqueue(pin("1003"))).action == "already_expired"
    assert (
        await store.enqueue(pin(number=2), reopen_terminal=True)
    ).action == "created"


@pytest.mark.parametrize("cleanup", [False, True])
async def test_partial_ignore_and_retirement_do_not_expire_sibling(
    isolated_push_db, cleanup
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    plan = pin()
    plan.targets.append(PlannedTarget("group", "1002"))
    first = await store.enqueue(plan, reopen_terminal=True)
    other = await store.enqueue(pin("1003"))
    batch, _ = await claim(
        factory, store, [first.item_id], recipients={("group", "1001")}
    )
    assert (await store.ignore_items([first.item_id]))[0] == [first.item_id]
    async with factory() as db, db.begin():
        await store.revoke_removed(
            db, "dynamic_monitor", "100", {("group", "1002"), ("group", "1003")}
        )
    await store.finalize_item_after_attempt(first.item_id, batch_id=batch)
    retired = await store.get_item(first.item_id)
    assert retired.recipients_retired
    assert [t.status for t in retired.targets] == ["unsubscribed", "skipped"]
    assert await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)) == (
        0,
        0,
    )
    await store.recover_interrupted_items()
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
    await store.recover_interrupted_items()
    assert (await store.get_item(other.item_id)).status == "pending"
    assert await store.count_pending() == 1
    assert (await store.enqueue(pin("1002"))).action == "ignored"
    assert await store.expire_item(other.item_id, reason="取消置顶")
    assert (await store.enqueue(pin("1003"))).action == "already_expired"
