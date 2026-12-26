"""A historical stop can withdraw permission without supplying a body receipt."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_receipts import start
from test_push_roster import KINDS, A, B, legacy_requests

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushPlanTarget
from shared.push import PushQueueStore
from shared.push.outbox import executing
from shared.push.permit import SubmissionPermit


@pytest.mark.parametrize("kind", [*KINDS, "public"])
@pytest.mark.parametrize("order", ["same", "before", "after"])
async def test_time_bound_recipient_is_not_a_receipt(isolated_push_db, kind, order):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, "dynamic" if kind == "public" else kind)
    original = make(B, "body")
    if kind == "public":
        original = replace(
            original,
            imported_pending=False,
            enqueue_reason="offline_backlog",
            payload={
                "snapshot_kind": "rendered_message",
                "segments": original.payload["segments"],
            },
        )
    req = replace(
        original, subscription_scope=None, event_time=utcnow(), event_time_reliable=True
    )
    pending = req.targets[0]
    confirmed = make("00" + B, "body", True).targets[0]
    for targets in {
        "same": [[pending, confirmed]],
        "before": [[confirmed], [pending]],
        "after": [[pending], [confirmed]],
    }[order]:
        item = (
            await store.enqueue(
                replace(req, targets=targets), reopen_terminal=kind == "pinned"
            )
        ).item_id
        assert item
    await store.recover_interrupted_items()
    target = (await store.get_item(item)).targets[0]
    assert target.subscription_id == original.subscription_scope[f"group:{B}"] != ""
    assert target.status == "uncertain" and target.sent_at is None
    assert not (await store.claim_for_release([item], batch_id=100))[0]
    await store.enqueue(replace(original, targets=[confirmed]))
    assert (await store.get_item(item)).targets[0].status == "sent"


@pytest.mark.parametrize("status", ["skipped", "unsubscribed", "rejected"])
@pytest.mark.parametrize("order", ["same", "before", "after"])
@pytest.mark.parametrize("public", [False, True])
async def test_stop_survives_retention(isolated_push_db, status, order, public):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, "dynamic")
    plan = make(B, "body")
    if public:
        plan = replace(
            plan,
            subscription_scope=None,
            imported_pending=False,
            enqueue_reason="offline",
            payload={
                "snapshot_kind": "rendered_message",
                "segments": plan.payload["segments"],
            },
        )
    pending = plan.targets[0]
    stopped = replace(pending, status=status)
    for targets in {
        "same": [[pending, stopped]],
        "before": [[stopped], [pending]],
        "after": [[pending], [stopped]],
    }[order]:
        item = (await store.enqueue(replace(plan, targets=targets))).item_id
    target = (await store.get_item(item)).targets[0]
    assert target.status == status and target.sent_at is None
    assert (await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31)))[
        0
    ] == 1
    assert not (await store.enqueue(plan)).accepted
    assert not await store.count_pending()


@pytest.mark.parametrize("status", ["skipped", "unsubscribed"])
@pytest.mark.parametrize("order", ["same", "before", "after"])
async def test_unproven_receipt_cannot_replace_terminal_decision(
    isolated_push_db, status, order
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, "dynamic")
    req = replace(make(B, "body"), subscription_scope=None)
    stopped = replace(req.targets[0], status=status)
    proof = make("00" + B, "body", True).targets[0]
    for targets in {
        "same": [[stopped, proof]],
        "before": [[proof], [stopped]],
        "after": [[stopped], [proof]],
    }[order]:
        item = (await store.enqueue(replace(req, targets=targets))).item_id
    t = (await store.get_item(item)).targets[0]
    assert t.status == status and t.sent_at is None
    assert not (
        await store.claim_for_release([item], batch_id=100, allow_uncertain=True)
    )[0]


@pytest.mark.parametrize("status", ["sent", "skipped", "unsubscribed", "partial"])
@pytest.mark.parametrize("handoff", ["rollback", "pending", "confirmed", "unknown"])
async def test_late_stop_preserves_handoff(isolated_push_db, status, handoff):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, "dynamic")
    request = make(B, "body")
    if status in ("sent", "partial"):
        request = replace(request, subscription_scope=None)
    if status == "partial":
        incoming = replace(
            request.targets[0], part_progress=1, total_parts=2, plan_fingerprint="other"
        )
    else:
        incoming = replace(request.targets[0], status=status)
    item = (await store.enqueue(request)).item_id
    owner, tid, epoch = await start(session, store, item)
    bid = owner.batch_id
    with executing(owner):
        assert await store.freeze_render(tid, bid, 0, "snapshot", total_parts=1)
        aid = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        row = await store.get_item(item)
        permit = SubmissionPermit(bid, row, row.targets[0], aid, watch_policy=False)
        await permit.begin()
        assert await store.get_claimed_target(item, bid, tid, aid)
        if handoff in ("confirmed", "unknown"):
            assert permit.take(aid)
        async with session() as db:
            await store.enqueue(replace(request, targets=[incoming]), session=db)
            assert permit.waiting and not permit.take(aid)
            if handoff == "rollback":
                await db.rollback()
            else:
                await db.commit()
        await permit.begin()
        current = await store.get_claimed_target(item, bid, tid, aid)
        if handoff == "rollback":
            assert current and permit.take(aid)
            return
        assert current is None
        confirmed = handoff == "confirmed"
        result = "not_sent" if handoff == "pending" else handoff
        if handoff == "unknown":
            await store.mark_target_outcome(
                item, "group", B, batch_id=bid, attempt_id=aid, status="uncertain"
            )
        else:
            await store.update_target_progress(
                item,
                "group",
                B,
                batch_id=bid,
                attempt_id=aid,
                total_parts=1,
                part_progress=int(confirmed),
                receipt=result,
            )
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        assert (await db.get(PushAttempt, aid)).status == result
        member = await db.get(PushPlanTarget, (bid, tid))
        assert member.stop_reason == {
            "skipped": "legacy_skipped",
            "unsubscribed": "unsubscribed",
        }.get(status, "legacy_conflict")
    t = (await store.get_item(item)).targets[0]
    expected = status if status in ("skipped", "unsubscribed") else "uncertain"
    assert t.status == ("sent" if confirmed else expected)
    assert t.part_progress == int(confirmed) and t.plan_fingerprint == "snapshot"
    assert not (await store.claim_for_release([item], batch_id=100))[0]


@pytest.mark.parametrize("kind", ["dynamic", "pinned", "live_start", "live_end"])
@pytest.mark.parametrize("change", ["metadata", "body", "reminder"])
async def test_frozen_body_ignores_only_poll_metadata(isolated_push_db, kind, change):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, kind)
    request = replace(make(B, "body"), subscription_scope=None)
    item = (await store.enqueue(request, reopen_terminal=kind == "pinned")).item_id
    proof = make(B, "other" if change == "body" else "body", True)
    metadata = (
        {"room_info": {"online": 101}, "user_info": {"name": "new"}}
        if kind.startswith("live")
        else {"dynamic_id": "201", "uid": "100"}
    )
    proof = replace(
        proof,
        subscription_scope=None,
        payload={**proof.payload, **metadata, "at_all": change == "reminder"},
    )
    await store.enqueue(proof)
    target = (await store.get_item(item)).targets[0]
    assert target.status == ("uncertain" if change == "metadata" else "pending")
    assert target.sent_at is None


@pytest.mark.parametrize(
    "kind", ["dynamic", "pinned", "live_start", "live_end", "tweet"]
)
@pytest.mark.parametrize("scoped", [True, False])
@pytest.mark.parametrize("status", ["rejected", "skipped", "unsubscribed", "uncertain"])
async def test_second_channel_stop_after_first_retires(
    isolated_push_db, kind, scoped, status
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(session, kind)
    req = replace(make(A, "body"), event_time=utcnow(), event_time_reliable=True)
    if not scoped:
        req = replace(req, subscription_scope=None)
    first = (await store.enqueue(req, reopen_terminal=kind == "pinned")).item_id
    async with session() as db, db.begin():
        await store.revoke_removed(
            db, req.source_plugin, req.source_key, {("group", B)}
        )
    assert (await store.get_item(first)).recipients_retired
    second = replace(req, targets=make(B, "body").targets)
    await store.enqueue(
        replace(second, targets=[replace(second.targets[0], status=status)])
    )
    await store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    await store.recover_interrupted_items()
    out = await store.enqueue(second, reopen_terminal=kind == "pinned")
    if out.item_id:
        assert not (await store.claim_for_release([out.item_id], batch_id=100))[0]
    else:
        assert not await store.count_pending()
