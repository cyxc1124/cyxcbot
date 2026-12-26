"""A retry owns a new plan, while the target keeps its last delivery status."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from test_push_maintenance import request
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_receipts import GROUP, start

from shared.db.models import (
    PushBatch,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
)
from shared.push import PushQueueStore
from shared.push.dispatcher import _ActiveBatchState
from shared.push.execution import BatchExecution
from shared.push.outbox import executing, retire_claim, stage_job, take_for_recovery


async def _audit(session, bid, *, aborted):
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (await db.get(PushDispatchJob, bid)).phase == "closed"
        assert (batch.status, batch.failed_items, batch.aborted_items) == (
            ("aborted", 0, 1) if aborted else ("failed", 1, 0)
        )
        assert not batch.abort_requested
        record = (
            await db.scalars(
                select(PushDeliveryRecord).where(PushDeliveryRecord.batch_id == bid)
            )
        ).one()
        assert record.counted_as_aborted is aborted
        assert record.outcome == batch.status
        return record


@pytest.mark.parametrize("status", ["failed", "uncertain"])
@pytest.mark.parametrize("stop", ["startup", "handoff", "shutdown"])
async def test_untouched_retry_keeps_old_target_but_not_old_batch_failure(
    isolated_push_db, status, stop
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("retry", GROUP))).item_id
    old, tid, epoch = await start(session, store, item)
    with executing(old):
        attempt = await store.reserve_part(old.batch_id, tid, 0, epoch)
        if status == "failed":
            await store.update_target_progress(
                item,
                "group",
                GROUP,
                batch_id=old.batch_id,
                part_progress=0,
                attempt_id=attempt,
                receipt="rejected",
            )
            attempt = None
        await store.mark_target_outcome(
            item,
            "group",
            GROUP,
            status=status,
            batch_id=old.batch_id,
            attempt_id=attempt,
            error="上次发送失败",
        )
    await store.recover_interrupted_items()
    await _audit(session, old.batch_id, aborted=False)
    previous = (await store.get_item(item)).targets[0]
    if stop == "shutdown":
        worker, _, _ = await start(session, store, item, retry=True)
        bid = worker.batch_id
        async with session() as db, db.begin():
            await retire_claim(db, worker)
            reaper = await take_for_recovery(db, bid, "sweeper")
    else:
        async with session() as db, db.begin():
            batch = PushBatch(total_items=1)
            db.add(batch)
            await db.flush()
            bid = batch.id
            assert (
                await store.claim_for_release(
                    [item],
                    batch_id=bid,
                    session=db,
                    allow_uncertain=True,
                )
            )[0] == [item]
            stage_job(db, bid, "old-run")
        async with session() as db, db.begin():
            if stop == "startup":
                # Simulate an existing plan from before the marker migration.
                await db.execute(
                    update(PushPlanTarget)
                    .where(PushPlanTarget.batch_id == bid)
                    .values(failure_recorded=None)
                )
                reaper = None
            else:
                reaper = await take_for_recovery(db, bid, "sweeper", cancel_ready=True)
    if stop == "startup":
        assert await store.recover_interrupted_items() == (1, 1)
    else:
        assert reaper
        assert await store.recover_interrupted_items(
            batch_id=bid,
            claim_token=reaper.token,
        ) == (1, 1)
    assert await store.recover_interrupted_items() == (0, 0)
    record = await _audit(session, bid, aborted=True)
    assert record.target_failed == 0
    (snapshot,) = json.loads(record.targets_json)
    assert snapshot["status"] == "pending" and snapshot["error"] is None
    row = await store.get_item(item)
    (target,) = row.targets
    assert (row.status, row.last_outcome) == ("pending", "aborted")
    assert target.owner_batch_id is None
    assert (target.status, target.last_error) == (status, previous.last_error)


@pytest.mark.parametrize("previous", ["failed", "uncertain"])
@pytest.mark.parametrize(
    "action,aborted",
    [
        ("render", True),
        ("not_sent", True),
        ("prefix", True),
        ("body", True),
        ("failure", False),
        ("unknown", False),
        ("rejected", False),
    ],
)
async def test_retry_evidence_before_item_audit(
    isolated_push_db, previous, action, aborted
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("retry", GROUP))).item_id
    await store.mark_target_outcome(item, "group", GROUP, status=previous, error="same")
    worker, tid, epoch = await start(session, store, item, prefix=True, retry=True)
    bid = worker.batch_id
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "snapshot", total_parts=2)
        if action == "failure":
            await store.mark_target_outcome(
                item,
                "group",
                GROUP,
                status="failed",
                error="same",
                batch_id=bid,
            )
        elif action != "render":
            key = "prefix" if action == "prefix" else "body:0"
            part = await store.reserve_part(bid, tid, 0, epoch, part_key=key)
            assert part
            if action == "unknown":
                await store.mark_target_outcome(
                    item,
                    "group",
                    GROUP,
                    status="uncertain",
                    batch_id=bid,
                    attempt_id=part,
                )
            else:
                partial = action in ("prefix", "body")
                await store.update_target_progress(
                    item,
                    "group",
                    GROUP,
                    batch_id=bid,
                    attempt_id=part,
                    part_key=key,
                    part_progress=int(partial),
                    total_parts=2,
                    had_at_all_prefix=action == "prefix",
                    receipt="confirmed" if partial else action,
                )
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    record = await _audit(session, bid, aborted=aborted)
    row = await store.get_item(item)
    (target,) = row.targets
    assert row.status == "pending"
    assert target.part_progress == int(action in ("prefix", "body"))
    if action == "unknown" or (previous == "uncertain" and action != "body"):
        assert target.status == "uncertain"
    if aborted:
        assert record.target_failed == 0


@pytest.mark.parametrize("recover", [False, True])
async def test_current_failure_and_untouched_retry_in_one_partial_audit(
    isolated_push_db,
    recover,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("mix", GROUP, "OPENID_B", "OPENID_C"))).item_id
    for group in ("OPENID_B", "OPENID_C"):
        await store.mark_target_outcome(item, "group", group, status="failed")
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        attempt = await store.reserve_part(bid, tid, 0, epoch)
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=attempt,
            part_progress=1,
            total_parts=1,
            receipt="confirmed",
        )
        await store.mark_target_outcome(
            item,
            "group",
            "OPENID_B",
            batch_id=bid,
            status="failed",
        )
        if not recover:
            active = _ActiveBatchState(bid, asyncio.Event(), {}, claim=worker)
            active.abort_event.set()
            execution = BatchExecution(
                SimpleNamespace(session=session, store=store),
                active,
                [item],
                "admin",
                False,
                15,
            )
            execution.epochs = await store.plan_epochs(bid)
            await execution.finish()
            assert execution.finished == {item: "aborted"}
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert (batch.status, batch.aborted_items, batch.failed_items) == (
            "aborted",
            1,
            0,
        )
        record = (await db.scalars(select(PushDeliveryRecord))).one()
        assert record.outcome == "partial" and record.counted_as_aborted
        assert (record.target_succeeded, record.target_failed) == (1, 1)
        assert [t["status"] for t in json.loads(record.targets_json)] == [
            "sent",
            "failed",
            "pending",
        ]


async def test_confirmation_supersedes_early_failure_before_interrupted_body(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("part", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        await store.mark_target_outcome(
            item,
            "group",
            GROUP,
            status="failed",
            error="首次受阻",
            batch_id=bid,
        )
        attempt = await store.reserve_part(bid, tid, 0, epoch)
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=attempt,
            part_progress=1,
            total_parts=2,
            receipt="confirmed",
        )
    await store.recover_interrupted_items()
    record = await _audit(session, bid, aborted=True)
    assert record.target_failed == 0
    assert (await store.get_item(item)).targets[0].part_progress == 1
