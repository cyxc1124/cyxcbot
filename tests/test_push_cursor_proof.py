"""A cursor has to carry its own layout evidence through approval and recovery."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from test_push_alias_evidence import setup
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_maintenance import claim
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_receipts import start
from test_push_roster import B, legacy_requests

from shared.db.models import PushPlanTarget
from shared.push import PlannedTarget, PushQueueStore, queue_store
from shared.push.outbox import executing


@pytest.mark.parametrize("marker_offset", [0, 1, 2])
@pytest.mark.parametrize("split", ["same", "separate", "approved", "recovered"])
@pytest.mark.parametrize("reverse", [True, False])
async def test_cannot_attach_digest_to_unproven_cursor(
    dispatcher_env, marker_offset, split, reverse
):
    store, req, release = await setup(dispatcher_env)
    cursor = PlannedTarget("group", "OPENID_A", part_progress=2, total_parts=3)
    hint = replace(cursor, plan_fingerprint="body:201", part_progress=marker_offset)
    first, second = (hint, cursor) if reverse else (cursor, hint)
    if split == "same":
        item = (await store.enqueue(replace(req, targets=[first, second]))).item_id
    else:
        item = (await store.enqueue(replace(req, targets=[first]))).item_id
        if split in ("approved", "recovered"):
            batch, _ = await claim(queue_store.get_session, store, [item])
        if split == "recovered":
            await store.recover_interrupted_items()
        await store.enqueue(replace(req, targets=[second]))
        if split == "approved":
            async with queue_store.get_session() as db:
                member = await db.scalar(
                    select(PushPlanTarget).where(PushPlanTarget.batch_id == batch)
                )
                assert member.stop_reason == "legacy_conflict"
            await store.recover_interrupted_items()
    target, sent = await release(item)
    assert not sent and target.status == "uncertain"
    if not reverse:
        assert not target.plan_fingerprint


@pytest.mark.parametrize("prior_prefix", [False, True])
@pytest.mark.parametrize("body_count", [None, 1, 2, 3])
async def test_compare_body_count_before_permit(
    isolated_push_db, prior_prefix, body_count
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    req = make(B, "B")
    t = replace(
        req.targets[0],
        part_progress=1,
        total_parts=2 + int(prior_prefix),
        had_at_all_prefix=prior_prefix,
        plan_fingerprint="old",
    )
    item = (await store.enqueue(replace(req, targets=[t]))).item_id
    owner, tid, _ = await start(factory, store, item)
    with executing(owner):
        allowed = await store.freeze_render(
            tid,
            owner.batch_id,
            1,
            "new",
            compatible_fingerprints=frozenset({"old"}),
            total_parts=body_count,
        )
    assert allowed is (body_count == 2)
    row = (await store.get_item(item)).targets[0]
    assert row.plan_fingerprint == ("new" if allowed else "old")
    assert row.part_progress == 1 and row.total_parts == t.total_parts


@pytest.mark.parametrize("frozen", [False, True])
async def test_unbound_cursor_requires_original_segments(isolated_push_db, frozen):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "dynamic")
    req = make(B, "B")
    t = replace(req.targets[0], part_progress=1)
    item = (await store.enqueue(replace(req, targets=[t]))).item_id
    owner, tid, _ = await start(factory, store, item)
    with executing(owner):
        assert (
            await store.freeze_render(
                tid, owner.batch_id, 1, "body", total_parts=2, frozen_segments=frozen
            )
            is frozen
        )


@pytest.mark.parametrize("status", ["rejected", "uncertain"])
@pytest.mark.parametrize("approved", [False, True])
async def test_imported_stop_cannot_be_ignored(isolated_push_db, status, approved):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    make = await legacy_requests(factory, "tweet")
    req = make(B, "B")
    item = (await store.enqueue(req)).item_id
    if approved:
        owner, tid, epoch = await start(factory, store, item)
    proof = replace(req.targets[0], status=status)
    await store.enqueue(replace(req, targets=[proof]))
    if approved:
        with executing(owner):
            assert not await store.reserve_part(owner.batch_id, tid, 0, epoch)
        await store.recover_interrupted_items()
    assert (await store.get_item(item)).targets[0].status == status
    assert not (await store.claim_for_release([item], batch_id=100))[0]


@pytest.mark.parametrize("stage", ["failed", "approved", "recovered"])
@pytest.mark.parametrize(
    "hint", ["matching", "wrong_digest", "wrong_count", "late_count"]
)
async def test_new_bound_after_first_observation(dispatcher_env, stage, hint):
    store, req, release = await setup(dispatcher_env)
    empty = PlannedTarget(
        "group", "OPENID_A", status="failed" if stage == "failed" else "pending"
    )
    cursor = replace(empty, part_progress=1, plan_fingerprint="body:201")
    bound = replace(
        empty,
        plan_fingerprint="other" if hint == "wrong_digest" else "body:201",
        total_parts=2 if hint == "matching" else 3,
    )

    async def ingest(observation):
        return (await store.enqueue(replace(req, targets=[observation]))).item_id

    item = await ingest(cursor if hint == "late_count" else empty)
    if stage != "failed":
        await claim(queue_store.get_session, store, [item])
    if stage == "recovered":
        await store.recover_interrupted_items()
    await ingest(bound)
    if hint != "late_count":
        await ingest(cursor)
    if stage == "approved":
        await store.recover_interrupted_items()
    _, sent = await release(item)
    assert sent == (["body:1"] if hint == "matching" else [])


@pytest.mark.parametrize("materialized", [False, True])
@pytest.mark.parametrize(
    "stop", ["done", "unknown", "confirmed", "rejected", "partial"]
)
async def test_x_roster_stop_does_not_certify_another_render(
    isolated_push_db, materialized, stop
):
    from shared.notify.x_delivery import (
        COMPLETED_TARGET,
        CONFIRMED_TARGET,
        REJECTED_TARGET,
        UNKNOWN_TARGET,
    )
    from shared.push import build_request_from_legacy_x_pending

    store = PushQueueStore()

    def snapshot(fp, offset):
        return build_request_from_legacy_x_pending(
            "alice",
            tweet_id="201",
            fingerprint="roster:" + fp,
            group_entries=[("OPENID_A", offset)],
            user_entries=[],
            tweet_payload={"text": "original"} if materialized else None,
        )

    item = (await store.enqueue(snapshot("", 0))).item_id
    result = {
        "done": COMPLETED_TARGET,
        "unknown": UNKNOWN_TARGET,
        "rejected": REJECTED_TARGET,
        "confirmed": CONFIRMED_TARGET,
        "partial": 1,
    }
    for _ in range(2):
        await store.enqueue(snapshot("v2:later", result[stop]))
        await store.recover_interrupted_items()
    row = (await store.get_item(item)).targets[0]
    assert row.status == "uncertain" and row.sent_at is None
    assert row.part_progress == 0 and not row.plan_fingerprint
    assert not (await store.claim_for_release([item], batch_id=100))[0]
