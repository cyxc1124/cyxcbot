"""An imported checkpoint is independent of an active plan's own receipt."""

from dataclasses import replace

import pytest
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_receipts import start
from test_push_roster import B, legacy_requests

from shared.db.models import PushPlanTarget
from shared.push import PushQueueStore, build_request_from_legacy_x_pending
from shared.push.outbox import executing
from shared.push.subscriptions import capture_subscriptions, update_subscriptions


def _history(offset):
    return build_request_from_legacy_x_pending(
        "100",
        tweet_id="201",
        fingerprint="fp",
        group_entries=[("open-id", offset)],
        user_entries=[],
    )


async def test_undated_legacy_cannot_inherit_rejoin(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    src = ("x_monitor", "100")
    groups = {("group", "open-id")}
    async with session() as db, db.begin():
        await update_subscriptions(db, *src, groups, fresh=True)
    old = _history(0)
    before = await capture_subscriptions(*src, ["open-id"], [])
    async with session() as db, db.begin():
        await store.revoke_removed(db, *src, set(), previous=groups)
        await update_subscriptions(db, *src, groups)
    assert before != await capture_subscriptions(*src, ["open-id"], [])
    assert not (await store.enqueue(old)).accepted
    assert not (await store.enqueue(replace(old, subscription_scope=before))).accepted
    assert not await store.count_pending()


async def test_prefix_alone_cannot_complete_import(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, "dynamic")
    req = make(B, "B", True)
    req.targets = [
        replace(req.targets[0], part_progress=1, total_parts=2, had_at_all_prefix=True)
    ]
    item = (await store.enqueue(req)).item_id
    row = await store.get_item(item)
    assert row.status == "pending"
    assert row.targets[0].status == "uncertain" and row.targets[0].sent_at is None


@pytest.mark.parametrize("late", ["confirmed", "unknown"])
async def test_import_cannot_cover_unresolved_body(isolated_push_db, late):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(_history(0))).item_id
    owner, tid, epoch = await start(session, store, item)
    bid = owner.batch_id
    with executing(owner):
        assert await store.freeze_render(tid, bid, 0, "fp", total_parts=3)
        attempt = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        assert attempt
        if late == "confirmed":
            assert (await store.enqueue(_history(2))).item_id == item
            await store.update_target_progress(
                item,
                "group",
                "open-id",
                batch_id=bid,
                attempt_id=attempt,
                receipt="confirmed",
                part_progress=1,
                total_parts=3,
                part_key="body:0",
            )
        else:
            await store.mark_target_outcome(
                item,
                "group",
                "open-id",
                batch_id=bid,
                attempt_id=attempt,
                status="uncertain",
            )
    await store.recover_interrupted_items()
    if late == "unknown":
        assert (await store.enqueue(_history(2))).item_id == item
    assert await store.recover_interrupted_items() == (0, 0)
    target = (await store.get_item(item)).targets[0]
    offset = int(late == "confirmed")
    assert (target.status, target.part_progress) == ("uncertain", offset)
    # Explicit review can still resume from the unresolved part.
    owner, tid, epoch = await start(session, store, item, retry=True)
    with executing(owner):
        assert await store.freeze_render(
            tid, owner.batch_id, offset, "fp", total_parts=3
        )
        for index in range(offset, 3):
            key = f"body:{index}"
            attempt = await store.reserve_part(
                owner.batch_id, tid, index, epoch, part_key=key
            )
            assert attempt
            await store.update_target_progress(
                item,
                "group",
                "open-id",
                batch_id=owner.batch_id,
                attempt_id=attempt,
                receipt="confirmed",
                part_progress=index + 1,
                total_parts=3,
                part_key=key,
            )
    await store.recover_interrupted_items()
    assert (await store.get_item(item)).targets[0].status == "sent"


async def test_late_receipt_preserves_unsubscribe_stop(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, "dynamic")
    item = (await store.enqueue(make(B, "body"))).item_id
    owner, tid, epoch = await start(session, store, item)
    bid = owner.batch_id
    with executing(owner):
        assert await store.freeze_render(tid, bid, 0, "fp", total_parts=1)
        attempt = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        async with session() as db, db.begin():
            await store.revoke_removed(db, "dynamic_monitor", "100", set())
        await store.update_target_progress(
            item,
            "group",
            B,
            batch_id=bid,
            attempt_id=attempt,
            receipt="confirmed",
            part_progress=1,
            total_parts=1,
            part_key="body:0",
        )
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    assert (await store.get_item(item)).targets[0].status == "sent"
    async with session() as db:
        plan = await db.get(PushPlanTarget, (bid, tid))
        assert plan.stop_reason == "unsubscribed" and plan.stopped_at


@pytest.mark.parametrize("mode", ["finish", "restart", "lost_reply", "audit_failure"])
@pytest.mark.parametrize("before", [True, False])
async def test_final_body_receipt_finishes_despite_concurrent_legacy_offset(
    isolated_push_db, monkeypatch, mode, before
):
    from test_push_unified_settlement import _finish

    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(_history(0))).item_id
    owner, tid, epoch = await start(session, store, item)
    bid = owner.batch_id
    with executing(owner):
        assert await store.freeze_render(tid, bid, 0, "fp", total_parts=2)
        for index in range(2):
            key = f"body:{index}"
            aid = await store.reserve_part(bid, tid, index, epoch, part_key=key)
            assert aid
            if before and index == 1:
                assert (await store.enqueue(_history(2))).item_id == item
            await store.update_target_progress(
                item,
                "group",
                "open-id",
                batch_id=bid,
                attempt_id=aid,
                receipt="confirmed",
                part_progress=index + 1,
                total_parts=2,
                part_key=key,
            )
        if not before:
            assert (await store.enqueue(_history(2))).item_id == item
    batch, audit = await _finish(session, store, item, owner, mode, monkeypatch)
    target = (await store.get_item(item)).targets[0]
    assert batch.completed_items == 1 and audit.target_succeeded == 1
    assert (audit.outcome, target.status, target.part_progress) == (
        "success",
        "sent",
        2,
    )
