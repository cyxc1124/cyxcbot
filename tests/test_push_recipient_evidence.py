"""Check recipient evidence in the persistent queue independently of scheduling."""

from dataclasses import replace

import pytest
from test_push_maintenance import claim, request
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_recovery_contract import _take
from test_push_unified_settlement import _submit

from shared.db.defaults import utcnow
from shared.push import (
    PlannedTarget,
    PushQueueStore,
    build_request_from_legacy_dynamic_entry,
    build_request_from_legacy_pending_delivery,
)
from shared.push.subscriptions import update_subscriptions
from shared.push.types import REASON_LEGACY_PENDING, REASON_OFFLINE_BACKLOG


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("case", ["failed_then_sent", "pending_then_unknown"])
async def test_same_recipient(isolated_push_db, reverse, case):
    store = PushQueueStore()
    msg = request("201", "10001")
    failed = case == "failed_then_sent"
    first = PlannedTarget(
        "group",
        "0010001",
        status="failed" if failed else "pending",
        plan_fingerprint="body",
        total_parts=1,
    )
    second = replace(
        first,
        target_id="10001",
        status="sent" if failed else "uncertain",
        sent_at=utcnow() if failed else None,
        part_progress=int(failed),
    )
    msg.targets = [second, first] if reverse else [first, second]
    out = await store.enqueue(msg)
    target = (await store.get_item(out.item_id)).targets[0]
    assert target.status == second.status


@pytest.mark.parametrize("reason", [REASON_LEGACY_PENDING, REASON_OFFLINE_BACKLOG])
async def test_import(isolated_push_db, reason):
    session, _ = isolated_push_db
    store = PushQueueStore()
    source = ("dynamic_monitor", "100")
    group = {("group", "10001")}
    async with session() as db, db.begin():
        await update_subscriptions(db, *source, group, fresh=True)
    msg = build_request_from_legacy_pending_delivery(
        platform="bilibili",
        source_plugin=source[0],
        source_key=source[1],
        event_id="201",
        event_type="dynamic",
        pending_data={
            "groups": ["10001"],
            "message": [{"type": "text", "data": {"text": "old"}}],
        },
        enqueue_reason=reason,
    )
    for names in [set(), group]:
        async with session() as db, db.begin():
            await store.revoke_removed(db, *source, names)
    result = await store.enqueue(msg)
    assert not result.item_id


@pytest.mark.parametrize("rotate", [False, True])
async def test_reopening(isolated_push_db, rotate):
    session, _ = isolated_push_db
    store = PushQueueStore()
    msg = build_request_from_legacy_dynamic_entry(
        "100",
        {
            "dynamic_id": "201",
            "groups": ["10001", "OPENID_B"],
            "message": [{"type": "text", "data": {"text": "legacy"}}],
        },
    )
    assert msg.payload["is_pinned"] is False
    out = await store.enqueue(msg)
    bid, _ = await claim(session, store, [out.item_id], recipients={("group", "10001")})
    worker = await _take(session, bid)
    target = next(
        t for t in (await store.get_item(out.item_id)).targets if t.target_id == "10001"
    )
    await _submit(store, out.item_id, worker, target, "confirmed")
    await store.recover_interrupted_items()
    async with session() as db, db.begin():
        await store.revoke_removed(
            db,
            "dynamic_monitor",
            "100",
            {("group", "10001")},
            previous={("group", "10001"), ("group", "OPENID_B")},
        )
    row = await store.get_item(out.item_id)
    assert row.status == "expired" and row.recipients_retired
    again = await store.enqueue(msg, reopen_terminal=rotate)
    assert again.action != "created"


@pytest.mark.parametrize(
    "conflict", ["unknown", "different", "partial", "confirmed", "layout"]
)
def test_alias_reduction_is_order_independent(conflict):
    from itertools import permutations

    from shared.push.roster import index_targets

    pending = PlannedTarget("group", "000123", plan_fingerprint="body", total_parts=2)
    failed = replace(pending, status="failed")
    evidence = replace(pending, status="sent", sent_at=utcnow(), part_progress=2)
    if conflict == "unknown":
        evidence = replace(pending, status="uncertain")
    if conflict == "different":
        evidence = replace(evidence, plan_fingerprint="another")
    if conflict == "partial":
        evidence = replace(evidence, part_progress=1)
    if conflict == "layout":
        failed = replace(failed, part_progress=1, had_at_all_prefix=True)
    msg = request("one", "123")
    results = [
        index_targets(replace(msg, targets=list(rows)))["group:123"]
        for rows in permutations([pending, failed, evidence])
    ]
    assert all(r == results[0] for r in results)
    assert results[0].status == ("sent" if conflict == "confirmed" else "uncertain")


async def test_unknown_evidence_stops_previously_pending_member(isolated_push_db):
    store = PushQueueStore()
    msg = request("201", "0010001")
    item = (await store.enqueue(msg)).item_id
    msg.targets.append(PlannedTarget("group", "10001", status="uncertain"))
    await store.enqueue(msg)
    assert (await store.get_item(item)).targets[0].status == "uncertain"


@pytest.mark.parametrize(
    "repeat",
    [
        "control",
        "unchanged",
        "legacy",
        "same_unknown",
        "uncertain_diff",
        "aliases",
        "conflict",
    ],
)
async def test_authorized_retry(isolated_push_db, repeat):
    from test_push_receipts import start
    from test_push_roster import B, legacy_requests

    from shared.db.models import PushPlanTarget
    from shared.push.outbox import executing

    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    req = make(B, "B")
    a = replace(
        req.targets[0],
        part_progress=1,
        total_parts=2,
        plan_fingerprint="body",
        status="uncertain",
    )
    item = (await store.enqueue(replace(req, targets=[a]))).item_id
    owner, tid, epoch = await start(factory, store, item, retry=True)
    if repeat == "same_unknown":
        await store.enqueue(replace(req, targets=[a]))
    elif repeat == "uncertain_diff":
        await store.enqueue(replace(req, targets=[replace(a, total_parts=3)]))
    elif repeat == "aliases":
        b = replace(a, status="pending")
        await store.enqueue(
            replace(req, targets=[b, replace(b, target_id="00" + B, total_parts=3)])
        )
    elif repeat == "conflict":
        await store.enqueue(
            replace(req, targets=[replace(a, status="pending", total_parts=3)])
        )
    elif repeat == "legacy":
        await store.enqueue(make(B, "B"))
    elif repeat == "unchanged":
        await store.enqueue(replace(req, targets=[replace(a, status="pending")]))
    async with factory() as db:
        plan = await db.get(PushPlanTarget, (owner.batch_id, tid))
        reason = plan.stop_reason
    with executing(owner):
        attempt = await store.reserve_part(
            owner.batch_id, tid, 1, epoch, part_key="body:1"
        )
    if repeat in ("conflict", "uncertain_diff", "aliases"):
        assert attempt is None and reason == "legacy_conflict"
    else:
        assert attempt and reason is None
