"""A repeated poll cannot grant delivery rights lost at capture or cleanup."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_maintenance import request
from test_push_queue import isolated_push_db as _isolated_push_db
from test_push_receipts import start

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDecision
from shared.push import PlannedTarget, PushQueueStore
from shared.push.approvals import stage_event
from shared.push.decisions import read_decisions, sent_receipts
from shared.push.outbox import executing
from shared.push.subscriptions import capture_subscriptions, update_subscriptions

isolated_push_db = _isolated_push_db


def event_request(kind, event_id):
    plan = request(event_id, "1001", event_type=kind)
    if kind == "tweet":
        plan.platform, plan.source_plugin = "x", "x_monitor"
    elif kind == "live_start":
        plan.source_plugin = "live_monitor"
    return plan


@pytest.mark.parametrize(
    "kind", ["dynamic", "tweet", "live_start", "live_end", "pinned"]
)
async def test_filtered_first_capture_retains_cutoff_in_cursor_transaction(
    isolated_push_db, kind
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    plan = event_request(kind, "100:5")
    source = (plan.source_plugin, plan.source_key)
    # Include the continuous member even when the first channel submits only 1001.
    groups = (
        ["1001", "1002"] if kind in ("dynamic", "tweet", "live_start") else ["1001"]
    )
    plan.subscription_scope = await capture_subscriptions(*source, groups, [])
    plan.observed_at = utcnow() - timedelta(minutes=5)
    plan.event_time_reliable = False
    kept = {("group", "1002")}
    async with factory() as db, db.begin():
        await store.revoke_removed(
            db, *source, kept, previous=kept | {("group", "1001")}
        )
    async with factory() as db:
        assert (await store.enqueue(plan, session=db)).action == "skipped"
        assert await read_decisions(db, plan) == ({}, plan.observed_at)
        await db.rollback()
    async with factory() as db, db.begin():
        assert await read_decisions(db, plan) == ({}, None)
        assert (await store.enqueue(plan, session=db)).action == "skipped"
        assert (
            await store.enqueue(replace(plan, observed_at=utcnow()), session=db)
        ).action == "skipped"
        assert await read_decisions(db, plan) == ({}, plan.observed_at)
        await update_subscriptions(db, *source, kept | {("group", "1001")})

    scope = await capture_subscriptions(*source, ["1001", "1002"], [])
    retry = replace(plan, subscription_scope=scope, observed_at=utcnow())
    if kind == "dynamic":
        retry.event_type = "video"
    assert (await store.enqueue(retry)).action == "skipped"
    assert not await store.count_pending()
    if kind == "pinned":
        assert (await store.enqueue(retry, reopen_terminal=True)).action == "created"
        return

    # A continuously subscribed late channel may be queued, never auto-approved.
    retry.targets.append(PlannedTarget("group", "1002"))
    async with factory() as db, db.begin():
        out = await stage_event(
            store,
            retry,
            session=db,
            run_id="run",
            epochs={"onebot": 1},
            auto_targets=kept,
            interval_seconds=15,
            closing=lambda: False,
        )
    assert out.action == "merged" and out.batch_id is None
    assert [t.target_id for t in (await store.get_item(out.item_id)).targets] == [
        "1002"
    ]


@pytest.mark.parametrize("clean_first", [False, True])
@pytest.mark.parametrize("first", ["removed", "replaced", "empty"])
async def test_new_pin_round_starts_even_when_first_channel_is_filtered(
    isolated_push_db, clean_first, first
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    source = ("dynamic_monitor", "100")
    groups = ["1001", "OPENID_B"]
    members = {("group", group) for group in groups}
    async with factory() as db, db.begin():
        await update_subscriptions(db, *source, members, previous=set())
    plan = request("202", "1001", event_type="pinned")
    old = (await store.enqueue(plan)).item_id
    assert (await store.ignore_items([old]))[0] == [old]
    cleanup = utcnow() + timedelta(days=31)
    if clean_first:
        assert await store.cleanup_terminal_items(now=cleanup) == (1, 0)

    plan.subscription_scope = await capture_subscriptions(*source, groups, [])
    if first == "empty":
        plan.targets = []
    async with factory() as db, db.begin():
        await store.revoke_removed(
            db, *source, {("group", "OPENID_B")}, previous=members
        )
        if first == "replaced":
            await update_subscriptions(db, *source, members)
    plan.observed_at = utcnow()
    async with factory() as db:
        result = await store.enqueue(plan, reopen_terminal=True, session=db)
        assert result.action == "skipped" and not result.item_id
        assert await read_decisions(db, plan) == ({}, plan.observed_at)
        await db.rollback()
        assert (await read_decisions(db, plan))[0]["*"] == "ignored"

    assert (await store.enqueue(plan, reopen_terminal=True)).action == "skipped"
    if not clean_first:
        assert (await store.get_item(old)).status == "ignored"
        assert await store.cleanup_terminal_items(now=cleanup) == (1, 0)
    async with factory() as db, db.begin():
        await update_subscriptions(db, *source, members)
    late = replace(
        plan,
        targets=[PlannedTarget("group", group) for group in groups],
        observed_at=utcnow(),
        subscription_scope=await capture_subscriptions(*source, groups, []),
    )
    async with factory() as db, db.begin():
        staged = await stage_event(
            store,
            late,
            session=db,
            run_id="run",
            epochs={"onebot": 1, "official_qq": 1},
            auto_targets=members,
            interval_seconds=15,
            closing=lambda: False,
        )
    assert staged.action == "merged" and staged.batch_id is None
    assert staged.item_id != old
    row = await store.get_item(staged.item_id)
    assert [(t.target_id, t.status) for t in row.targets] == [("OPENID_B", "pending")]
    assert (await store.enqueue(late)).added_targets == 0


@pytest.mark.parametrize("terminal", ["uncertain", "rejected", "expired"])
async def test_cleanup_closes_original_recipient_without_inventing_a_receipt(
    isolated_push_db, terminal
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    group = "OPENID_A"
    plan = request("100:123", group, event_type="live_end")
    async with factory() as db, db.begin():
        await update_subscriptions(
            db,
            "live_monitor",
            "100",
            {("group", group), ("group", "1002")},
            previous=set(),
        )
    item = (await store.enqueue(plan)).item_id
    identity = (await store.get_item(item)).targets[0].subscription_id
    assert identity
    owner, target, epoch = await start(factory, store, item)
    bid = owner.batch_id
    with executing(owner):
        first = await store.reserve_part(bid, target, 0, epoch, part_key="body:0")
        assert first
        if terminal == "uncertain":
            assert await store.expire_item(item, batch_id=bid, reason="场次失效")
        else:
            await store.update_target_progress(
                item,
                "group",
                group,
                batch_id=bid,
                attempt_id=first,
                part_key="body:0",
                part_progress=1,
                total_parts=2,
                receipt="confirmed",
            )
            if terminal == "rejected":
                second = await store.reserve_part(
                    bid, target, 1, epoch, part_key="body:1"
                )
                assert second
                await store.update_target_progress(
                    item,
                    "group",
                    group,
                    batch_id=bid,
                    attempt_id=second,
                    part_key="body:1",
                    part_progress=1,
                    total_parts=2,
                    receipt="rejected",
                )
                await store.mark_target_outcome(
                    item, "group", group, batch_id=bid, status="rejected"
                )
            await store.finalize_item_after_attempt(
                item, batch_id=bid, aborted=terminal == "expired"
            )
            if terminal == "expired":
                assert await store.expire_item(item, reason="场次失效")
    await store.recover_interrupted_items()
    async with factory() as db:
        assert (await db.get(PushAttempt, first)).status == (
            "unknown" if terminal == "uncertain" else "confirmed"
        )
    assert not (await store.enqueue(plan)).accepted
    assert await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)) == (
        1,
        0,
    )
    await store.recover_interrupted_items()
    async with factory() as db:
        assert await db.scalar(select(PushAttempt.id)) is None
        facts = [f for f in await db.scalars(select(PushDecision))]
        [fact] = [f for f in facts if f.target_key != "*"]
        assert [(f.target_key, f.decision) for f in facts if f.target_key == "*"] == (
            [("*", "expired")] if terminal in ("expired", "uncertain") else []
        )
        assert (fact.target_key, fact.subscription_id, fact.decision) == (
            "group:OPENID_A",
            identity,
            terminal,
        )
        assert not await sent_receipts(db, "bilibili", "live_end", "100", "100:123")

    retry = replace(plan, payload={"text": "changed"})
    for replay in (retry, replace(retry, source_key="0100", event_id="0100:123")):
        result = await store.enqueue(replay, allow_reopen_expired=True)
        assert not result.accepted and not result.item_id
    assert not await store.count_pending()
    # Late confirmation of a different original member must remain independent.
    retry.targets.append(PlannedTarget("group", "1002"))
    late = await store.enqueue(retry, allow_reopen_expired=True)
    if terminal in ("expired", "uncertain"):
        assert not late.accepted and not await store.count_pending()
        return
    assert late.action == "merged"
    assert [t.target_id for t in (await store.get_item(late.item_id)).targets] == [
        "1002"
    ]


@pytest.mark.parametrize("kind", ["dynamic", "tweet", "live_start"])
@pytest.mark.parametrize("other", [False, True])
async def test_replacement_before_first_poll_returns_does_not_inherit_event(
    isolated_push_db, other, kind
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    plan = event_request(kind, "123")
    source = plan.source_plugin, plan.source_key
    if other:
        plan.targets.append(PlannedTarget("group", "1002"))
    groups = ["1001", "1002"]
    plan.subscription_scope = await capture_subscriptions(*source, groups, [])
    current = {("group", key) for key in groups}
    async with factory() as db, db.begin():
        await update_subscriptions(db, *source, {("group", "1002")}, previous=current)
        await update_subscriptions(db, *source, current)
    plan.observed_at = utcnow()
    plan.event_time_reliable = False
    first = await store.enqueue(plan)
    assert first.action == ("created" if other else "skipped")
    fresh = await capture_subscriptions(*source, groups, [])
    replay = replace(plan, subscription_scope=fresh, observed_at=utcnow())
    result = await store.enqueue(replay)
    if other:
        assert result.item_id == first.item_id
        assert [t.target_id for t in (await store.get_item(first.item_id)).targets] == [
            "1002"
        ]
    else:
        assert not result.accepted and not await store.count_pending()
    assert (await store.enqueue(replace(replay, event_id="124"))).action == "created"


@pytest.mark.parametrize("kind", ["dynamic", "tweet", "live_start"])
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("later_scope", [None, {"group:1001": "", "group:1002": ""}])
async def test_original_roster_does_not_expand_on_replay(
    isolated_push_db, empty, later_scope, kind
):
    store = PushQueueStore()
    first = event_request(kind, "roster")
    first.subscription_scope = {} if empty else {"group:1001": ""}
    first.event_time_reliable = False
    first.observed_at = utcnow()
    result = await store.enqueue(first)
    if not empty:
        await store.mark_target_outcome(result.item_id, "group", "1001", status="sent")
        await store.finalize_item_after_attempt(result.item_id)
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 1
    replay = replace(
        first,
        event_type="video" if kind == "dynamic" else kind,
        observed_at=utcnow(),
        targets=[PlannedTarget("group", "1002")],
        subscription_scope=later_scope,
    )
    assert (await PushQueueStore().enqueue(replay)).action == "skipped"
    assert not await store.count_pending()


@pytest.mark.parametrize("kind", ["dynamic", "tweet", "live_start"])
async def test_legacy_retirement_keeps_late_receipts_without_approving(
    isolated_push_db, kind
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    plan = event_request(kind, "100:202")
    item = await store.enqueue(plan)
    async with factory() as db, db.begin():
        await store.revoke_removed(
            db,
            plan.source_plugin,
            plan.source_key,
            {("group", "1002"), ("group", "1003")},
        )
    receipt = replace(
        plan,
        targets=[
            PlannedTarget("group", "1002", status="sent"),
            PlannedTarget("group", "1003"),
        ],
    )
    assert (await store.enqueue(receipt)).action == "already_expired"
    assert (await store.get_item(item.item_id)).status == "expired"
    assert not await store.count_pending()
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    async with factory() as db:
        assert (await read_decisions(db, plan))[0] == {"group:1002": "sent"}
    retry = replace(plan, targets=[PlannedTarget("group", "1002")])
    assert (await store.enqueue(retry)).action == "already_completed"
    assert not await store.count_pending()


@pytest.mark.parametrize("cleanup", [False, True])
async def test_live_alias_uses_its_own_first_roster(isolated_push_db, cleanup):
    store = PushQueueStore()
    base = event_request("live_start", "100:202")
    for key, group in (("100", "1001"), ("0100", "1002")):
        plan = replace(
            base,
            source_key=key,
            targets=[PlannedTarget("group", group, status="sent")],
            subscription_scope={f"group:{group}": ""},
        )
        assert (await store.enqueue(plan)).added_targets == 1
    if cleanup:
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] == 2
    late = replace(
        base,
        source_key="0100",
        event_id="0100:202",
        targets=[PlannedTarget("group", "1003")],
        subscription_scope={"group:1002": "", "group:1003": ""},
    )
    assert (await store.enqueue(late)).action == "skipped"
    assert not await store.count_pending()
