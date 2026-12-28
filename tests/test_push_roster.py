"""A snapshot owns its recipients. A sibling ignore only closes new admissions."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_queue import isolated_push_db as _isolated_push_db
from test_push_receipts import start

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDeliveryRecord, PushPlanTarget
from shared.notify.x_delivery import CONFIRMED_TARGET
from shared.push import (
    PlannedTarget,
    PushQueueStore,
    build_request_from_legacy_pending_delivery,
    build_request_from_legacy_x_pending,
)
from shared.push.decisions import read_decisions
from shared.push.outbox import executing
from shared.push.permit import SubmissionPermit
from shared.push.subscriptions import capture_subscriptions, update_subscriptions

isolated_push_db = _isolated_push_db

A, B, C = "original-openid", "10002", "10003"
KINDS = ["dynamic", "video", "pinned", "tweet", "live_start", "live_end"]


async def legacy_requests(factory, kind):
    source = (
        "x_monitor"
        if kind == "tweet"
        else "live_monitor"
        if kind.startswith("live_")
        else "dynamic_monitor",
        "100",
    )
    async with factory() as db, db.begin():
        await update_subscriptions(
            db, *source, {("group", g) for g in (A, B, C)}, fresh=True
        )
    scope = await capture_subscriptions(*source, [A, B, C], [])
    stamp = utcnow().timestamp()

    def make(target, text, sent=False):
        if kind == "tweet":
            plan = build_request_from_legacy_x_pending(
                "100",
                tweet_id="201",
                fingerprint=f"fp{text}",
                group_entries=[(target, CONFIRMED_TARGET if sent else 0)],
                user_entries=[],
            )
        else:
            plan = build_request_from_legacy_pending_delivery(
                platform="bilibili",
                source_plugin=source[0],
                source_key="100",
                event_id="100:201" if kind.startswith("live_") else "201",
                event_type=kind,
                pending_data={
                    "groups": [] if sent else [target],
                    "created_at": stamp,
                    "created_at_verified": True,
                    "message": [{"type": "text", "data": {"text": text}}],
                },
                confirmed_groups=[target] if sent else [],
            )
        return replace(
            plan, subscription_scope=scope, pin_round=1 if kind == "pinned" else None
        )

    return make


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "sequence",
    [
        "receipt_ignore",
        "ignore_receipt",
        "ignore_cleanup_receipt",
        "ignore_cleanup_pending",
        "ignore_approve_receipt",
        "approve_ignore_cleanup_receipt",
    ],
)
async def test_independent_original_snapshots(isolated_push_db, kind, sequence):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, kind)
    left = await store.enqueue(make(A, "A"), reopen_terminal=kind == "pinned")
    right = await store.enqueue(make("00" + B, "B"))
    assert left.item_id and right.item_id and left.item_id != right.item_id
    owner = None
    for step in sequence.split("_"):
        if step == "ignore":
            assert (await store.ignore_items([left.item_id]))[0] == [left.item_id]
            assert (await store.enqueue(make(C, "B"))).action == "ignored"
            assert (await store.enqueue(make(A, "A"))).action == "ignored"
        elif step == "cleanup":
            assert (
                await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
            )[0] == 1
        elif step == "approve":
            owner, tid, epoch = await start(factory, store, right.item_id)
        elif step == "receipt":
            proof = make(B, "B", True)
            if "ignore_receipt" in sequence:
                proof.targets.append(PlannedTarget("group", C))
            result = await store.enqueue(proof)
            assert result.item_id == right.item_id and not result.added_targets
        else:
            await store.enqueue(make(B, "B"))
    if owner:
        with executing(owner):
            assert not await store.reserve_part(owner.batch_id, tid, 0, epoch)
        async with factory() as db:
            plan = await db.get(PushPlanTarget, (owner.batch_id, tid))
            assert plan.stop_reason == "legacy_confirmed" and plan.stopped_at
            assert not await db.scalar(select(PushAttempt.id))
    await store.recover_interrupted_items()
    if owner:
        await check_audit(factory, owner.batch_id, "pending")
    row = await store.get_item(right.item_id)
    assert [t.target_id for t in row.targets] == [B]
    assert (await store.enqueue(make(C, "C"))).action == "ignored"
    if "pending" in sequence:
        assert row.status == row.targets[0].status == "pending"
        worker, tid, epoch = await start(factory, store, row.id)
        with executing(worker):
            attempt = await store.reserve_part(worker.batch_id, tid, 0, epoch)
            assert attempt
            await store.update_target_progress(
                row.id,
                "group",
                B,
                batch_id=worker.batch_id,
                attempt_id=attempt,
                total_parts=1,
                part_progress=1,
                receipt="confirmed",
            )
            assert not await store.reserve_part(worker.batch_id, tid, 0, epoch)
    else:
        assert row.status == "completed" and row.targets[0].status == "sent"
        assert not (await store.claim_for_release([row.id], batch_id=100))[0]
        assert not await store.count_pending()
        assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
            0
        ] >= 1
        async with factory() as db:
            facts, _ = await read_decisions(db, make(B, "B"))
            assert facts["*"] == facts[f"group:{A}"] == "ignored"
            assert facts[f"group:{B}"] == "sent"
        assert not (await store.enqueue(make(B, "B"))).accepted


async def check_audit(factory, batch_id, status):
    async with factory() as db:
        audit = (
            await db.scalars(select(PushDeliveryRecord).filter_by(batch_id=batch_id))
        ).one()
        (target,) = json.loads(audit.targets_json)
        assert target["status"] == status
        assert target["part_progress"] == int(status == "sent")
        assert audit.target_succeeded == int(status == "sent")
        if status == "pending":
            assert not target.get("error") and not audit.target_failed


@pytest.mark.parametrize(
    "result", ["rollback", "not_sent", "confirmed", "rejected", "unknown"]
)
async def test_receipt_retires_only_unspent_permit(isolated_push_db, result):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    item = (await store.enqueue(make(B, "B"))).item_id
    worker, tid, epoch = await start(factory, store, item)
    bid = worker.batch_id
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "snapshot", total_parts=1)
        attempt = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        row = await store.get_item(item)
        permit = SubmissionPermit(bid, row, row.targets[0], attempt, watch_policy=False)
        await permit.begin()
        assert await store.get_claimed_target(item, bid, tid, attempt)
        if result in ("confirmed", "rejected", "unknown"):
            assert permit.take(attempt)
        async with factory() as db:
            await store.enqueue(make(B, "B", True), session=db)
            assert not permit.take(attempt) and permit.waiting
            if result == "rollback":
                await db.rollback()
            else:
                await db.commit()
        assert not permit.waiting and not permit.take(attempt)
        await permit.begin()
        current = await store.get_claimed_target(item, bid, tid, attempt)
        if result == "rollback":
            assert current and permit.take(attempt)
            return
        assert current is None
        if result == "unknown":
            await store.mark_target_outcome(
                item, "group", B, batch_id=bid, attempt_id=attempt, status="uncertain"
            )
        else:
            await store.update_target_progress(
                item,
                "group",
                B,
                batch_id=bid,
                attempt_id=attempt,
                total_parts=1,
                part_progress=int(result == "confirmed"),
                receipt=result,
            )
        assert not await store.reserve_part(bid, tid, 0, epoch)
    await store.recover_interrupted_items()
    async with factory() as db:
        assert (await db.get(PushAttempt, attempt)).status == result
    assert (await store.get_item(item)).targets[0].status == "sent"

    await store.recover_interrupted_items()
    await check_audit(
        factory,
        bid,
        {
            "unknown": "uncertain",
            "confirmed": "sent",
            "rejected": "failed",
            "not_sent": "pending",
        }[result],
    )


@pytest.mark.parametrize("kind", ["dynamic", "tweet", "live_start"])
async def test_original_identity_and_body_are_both_required(isolated_push_db, kind):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, kind)
    plan = make(B, "B")
    proof = make(B, "B", True)
    original = plan.subscription_scope[f"group:{B}"]
    alias = {f"group:00{B}": original}
    item = (await store.enqueue(replace(plan, subscription_scope=alias))).item_id
    assert item
    for other in (
        make(B, "A", True),
        replace(proof, subscription_scope={}),
        replace(
            proof, subscription_scope=None, observed_at=None, event_time_reliable=False
        ),
        replace(proof, subscription_scope={f"group:{B}": "other"}),
        replace(proof, subscription_scope={**alias, f"group:{B}": "other"}),
        replace(proof, at_all_configured=True),
    ):
        await store.enqueue(other)
        row = await store.get_item(item)
        assert row.status == "pending" and row.version == 1
    assert not (await store.enqueue(make(C, "C"))).accepted
    # A time-bound receipt can prevent an ordinary retry but cannot prove delivery.
    await store.enqueue(
        replace(
            proof,
            subscription_scope=None,
            event_time=utcnow(),
            event_time_reliable=True,
        )
    )
    row = await store.get_item(item)
    assert row.version == 2 and row.targets[0].status == "uncertain"
    assert row.targets[0].sent_at is None
    assert not (await store.claim_for_release([item], batch_id=100))[0]
    assert (await store.enqueue(proof)).item_id == item
    row = await store.get_item(item)
    assert row.status == "completed"
    assert row.targets[0].subscription_id == original
    assert (await store.enqueue(proof)).action == "already_completed"


async def test_modern_poll_cannot_expand_old_unknown_roster(isolated_push_db):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    old = replace(make(B, "B"), subscription_scope=None)
    item = (await store.enqueue(old)).item_id
    assert (await store.enqueue(make(C, "C"))).action == "skipped"
    await store.enqueue(make(B, "B", True))
    assert (await store.get_item(item)).status == "completed"
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    assert (await store.enqueue(make(C, "C"))).action == "skipped"


@pytest.mark.parametrize("case", ["fingerprint", "prefix", "progress"])
async def test_approved_part_conflict_or_progress_requires_new_decision(
    isolated_push_db, case
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    item = (await store.enqueue(make(B, "B"))).item_id
    worker, tid, epoch = await start(factory, store, item)
    bid = worker.batch_id
    conflict = case != "progress"
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "original", total_parts=2)
        incoming = PlannedTarget(
            "group",
            B,
            part_progress=2 if case == "fingerprint" else 1,
            total_parts=2,
            had_at_all_prefix=(case == "prefix"),
            plan_fingerprint="other" if case == "fingerprint" else "original",
            status="sent" if conflict else "pending",
        )
        await store.enqueue(replace(make(B, "B"), targets=[incoming]))
        assert not await store.reserve_part(bid, tid, 0, epoch)
        assert not await store.reserve_part(bid, tid, 1, epoch)
    await store.recover_interrupted_items()
    await check_audit(factory, bid, "pending")
    row = await store.get_item(item)
    target = row.targets[0]
    assert target.status == ("uncertain" if conflict else "pending")
    assert target.part_progress == int(not conflict)
    assert target.plan_fingerprint == "original"
    if conflict:
        assert not (await store.claim_for_release([item], batch_id=100))[0]
    else:
        retry, tid, epoch = await start(factory, store, item)
        with executing(retry):
            assert not await store.reserve_part(retry.batch_id, tid, 0, epoch)
            assert await store.reserve_part(retry.batch_id, tid, 1, epoch)


@pytest.mark.parametrize("reverse", [True, False])
async def test_legacy_x_roster_flag_and_alias_handoffs(isolated_push_db, reverse):
    groups = [("00" + B, 0), (B, 1), ("00" + C, 0), (C, -2)]
    if reverse:
        groups.reverse()

    def plan(fp, entries):
        return build_request_from_legacy_x_pending(
            "name",
            tweet_id="201",
            fingerprint=fp,
            group_entries=entries,
            user_entries=[],
        )

    initial = plan("roster:fp", groups)
    assert [(t.target_id, t.part_progress) for t in initial.targets] == [(B, 1)]
    store = PushQueueStore()
    item = (await store.enqueue(initial)).item_id
    assert (await store.enqueue(plan("fp", [(B, CONFIRMED_TARGET)]))).item_id == item
    assert (await store.get_item(item)).status == "completed"


@pytest.mark.parametrize("kind", ["live_start", "live_end"])
async def test_room_spelling_does_not_transfer_original_claim(isolated_push_db, kind):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    alias = "live_monitor", "0100"
    async with factory() as db, db.begin():
        await update_subscriptions(db, *alias, {("group", B)}, fresh=True)
    scope = await capture_subscriptions(*alias, [B], [])
    make = await legacy_requests(factory, kind)
    original = replace(
        make(B, "B"), source_key="0100", event_id="0100:201", subscription_scope=scope
    )
    item = (await store.enqueue(original)).item_id
    duplicate = make(B, "B", True)
    assert (await store.enqueue(duplicate)).action == "skipped"
    duplicate.targets.append(PlannedTarget("group", C))
    other = await store.enqueue(duplicate)
    assert [t.target_id for t in (await store.get_item(other.item_id)).targets] == [C]
    assert (await store.ignore_items([other.item_id]))[0] == [other.item_id]
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    row = await store.get_item(item)
    assert row.source_key == "0100" and row.targets[0].status == "pending"
    proof = replace(original, event_id="100:201", targets=make(B, "B", True).targets)
    await store.enqueue(proof)
    row = await store.get_item(item)
    assert row.targets[0].status == "sent"
    assert row.targets[0].subscription_id == scope[f"group:{B}"]


async def test_late_receipt_after_release_preserves_first_audit(isolated_push_db):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    item = (await store.enqueue(make(B, "B"))).item_id
    owner, _, _ = await start(factory, store, item)
    await store.recover_interrupted_items()
    await check_audit(factory, owner.batch_id, "pending")
    assert (await store.get_item(item)).targets[0].status == "pending"
    receipt = make(B, "B", True)
    assert (await store.enqueue(receipt)).item_id == item
    assert (await store.enqueue(receipt)).action == "already_completed"
    assert (await store.get_item(item)).targets[0].status == "sent"
    assert not (await store.claim_for_release([item], batch_id=100))[0]
    await store.recover_interrupted_items()
    await check_audit(factory, owner.batch_id, "pending")
