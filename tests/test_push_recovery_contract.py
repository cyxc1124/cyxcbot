"""Settlement across audit commits, process death and changes of execution ownership."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from test_push_maintenance import claim, request, reserve
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushBatch,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
    PushTargetClock,
)
from shared.push import PushQueueStore
from shared.push.outbox import (
    executing,
    retire_claim,
    stage_job,
    take_for_recovery,
    take_job,
)
from shared.push.stops import record_stop

isolated_push_db = _isolated_push_db


@pytest.mark.parametrize(
    "expected,requested,counts",
    [
        ("failed", False, (0, 2, 0)),
        ("partial", False, (1, 1, 0)),
        ("aborted", False, (0, 0, 2)),
        ("aborted", True, (0, 0, 2)),
        ("completed", False, (2, 0, 0)),
    ],
)
async def test_restart_after_last_audit_preserves_outcome_and_abort_intent(
    isolated_push_db, expected, requested, counts
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    ids = [(await store.enqueue(request(str(i), "1001"))).item_id for i in range(2)]
    bid, _ = await claim(session, store, ids, abort_requested=requested)
    for i, item_id in enumerate(ids):
        aborted = expected == "aborted"
        if not aborted:
            await store.mark_target_outcome(
                item_id,
                "group",
                "1001",
                status="sent" if i < counts[0] else "failed",
                batch_id=bid,
            )
        async with session() as db, db.begin():
            _, outcome = await store.finalize_item_after_attempt(
                item_id, batch_id=bid, aborted=aborted, session=db
            )
            item = await store.get_item(item_id, session=db)
            await store.record_delivery(
                store._item_record(
                    item,
                    item.targets,
                    trigger_mode="manual",
                    action="release",
                    outcome=outcome,
                    reason="",
                    counted_as_aborted=aborted,
                    batch_id=bid,
                ),
                session=db,
            )
    await asyncio.gather(
        store.recover_interrupted_items(), store.recover_interrupted_items()
    )
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert batch.status == expected
        assert batch.abort_requested is requested
        assert (
            batch.completed_items,
            batch.failed_items,
            batch.aborted_items,
        ) == counts
        assert (
            await db.scalar(select(func.count()).select_from(PushDeliveryRecord)) == 2
        )


async def _take(session, bid):
    async with session() as db, db.begin():
        ticket = stage_job(db, bid, "current-run")
        owner = await take_job(db, bid, "current-run", "sender", ticket=ticket)
        assert owner is not None
        return owner


async def test_reap_only_owned_plan_and_fence_previous_worker(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item_id = (await store.enqueue(request("shared", "1001", "1002"))).item_id
    a, _ = await claim(session, store, [item_id], recipients={("group", "1001")})
    b, _ = await claim(session, store, [item_id], recipients={("group", "1002")})
    old, other = await _take(session, a), await _take(session, b)
    t1, t2 = (await store.get_item(item_id)).targets
    with executing(old):
        await reserve(store, a, t1)
    with executing(other):
        await reserve(store, b, t2)
    async with session() as db, db.begin():
        await retire_claim(db, old)
        reaper = await take_for_recovery(db, a, "sweeper")
        assert reaper is not None
    with executing(old):
        assert await store.finalize_item_after_attempt(item_id, batch_id=a) is None
        assert await store.recover_interrupted_items(batch_id=a) == (0, 0)
    assert await store.recover_interrupted_items(
        batch_id=b, claim_token=other.token
    ) == (0, 0)
    async with session() as db:
        assert await store.recover_interrupted_items(
            batch_id=a, claim_token=reaper.token, session=db
        ) == (1, 1)
        await db.rollback()
    async with session() as db:
        assert (await db.get(PushDispatchJob, a)).phase == "settling"
        assert (
            await db.scalar(select(func.count()).select_from(PushDeliveryRecord)) == 0
        )
        assert await db.get(PushTargetClock, ("onebot", "group", "1001")) is None

    async def reap():
        return await store.recover_interrupted_items(
            batch_id=a, claim_token=reaper.token
        )

    assert sorted(await asyncio.gather(reap(), reap())) == [(0, 0), (1, 1)]
    item = await store.get_item(item_id)
    assert item.current_batch_id == b and item.status == "pending"
    t1, t2 = item.targets
    assert (t1.status, t1.owner_batch_id, t1.in_flight_part) == (
        "uncertain",
        None,
        None,
    )
    assert (t2.status, t2.owner_batch_id, t2.in_flight_part) == ("pending", b, 0)
    async with session() as db:
        assert (await db.get(PushDispatchJob, a)).phase == "closed"
        assert (await db.get(PushDispatchJob, b)).phase == "claimed"
        assert (await db.get(PushBatch, b)).status == "running"
        assert not (await db.get(PushBatch, a)).abort_requested
        assert await db.get(PushTargetClock, ("onebot", "group", "1001"))
        assert await db.get(PushTargetClock, ("onebot", "group", "1002")) is None
        attempts = await db.execute(select(PushAttempt.batch_id, PushAttempt.status))
        assert dict(attempts.all()) == {a: "unknown", b: "reserved"}
        audit = (await db.scalars(select(PushDeliveryRecord))).one()
        assert audit.batch_id == a
        assert [t["target_id"] for t in json.loads(audit.targets_json)] == ["1001"]


async def test_startup_closes_jobs_and_attempts_without_automatic_replay(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    first, second = [
        (await store.enqueue(request(str(i), "1001"))).item_id for i in range(2)
    ]
    a, _ = await claim(session, store, [first])
    b, _ = await claim(session, store, [second])
    old = await _take(session, a)
    with executing(old):
        await reserve(store, a, (await store.get_item(first)).targets[0])
    async with session() as db, db.begin():
        stage_job(db, b, "old-run")
        (await db.get(PushDispatchJob, a)).expires_at = utcnow() - timedelta(seconds=1)
    with executing(old):
        assert await store.finalize_item_after_attempt(first, batch_id=a) is None
    assert await store.recover_interrupted_items() == (2, 2)
    assert await store.recover_interrupted_items() == (0, 0)
    assert (await store.get_item(first)).targets[0].status == "uncertain"
    assert (await store.get_item(second)).targets[0].status == "pending"
    async with session() as db, db.begin():
        jobs = (await db.scalars(select(PushDispatchJob))).all()
        assert len(jobs) == 2 and all(
            j.phase == "closed" and j.claim_token is None for j in jobs
        )
        assert await take_job(db, b, "old-run", "late-worker") is None
        assert (await db.scalars(select(PushAttempt.status))).one() == "unknown"
        assert (
            await db.scalar(select(func.count()).select_from(PushDeliveryRecord)) == 2
        )


async def test_restart_after_failure_before_audit(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item_id = (await store.enqueue(request("failed", "1001"))).item_id
    bid, _ = await claim(session, store, [item_id])
    await store.mark_target_outcome(
        item_id, "group", "1001", batch_id=bid, status="failed"
    )
    assert await store.recover_interrupted_items() == (1, 0)
    item = await store.get_item(item_id)
    assert (item.status, item.last_outcome) == ("pending", "failed")
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert batch.status == "failed" and not batch.abort_requested
        assert (await db.scalars(select(PushDeliveryRecord.outcome))).one() == "failed"


@pytest.mark.parametrize("first_part", ["missing", "confirmed"])
async def test_expired_audit_only_counts_confirmed_body(isolated_push_db, first_part):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item_id = (await store.enqueue(request("late", "1001"))).item_id
    bid, _ = await claim(session, store, [item_id])
    target = (await store.get_item(item_id)).targets[0]
    epoch = (await store.plan_epochs(bid))[target.id]
    attempt = None
    if first_part == "confirmed":
        attempt = await store.reserve_part(bid, target.id, 0, epoch)
    await store.update_target_progress(
        item_id,
        "group",
        "1001",
        batch_id=bid,
        part_progress=1,
        total_parts=2,
        attempt_id=attempt,
        receipt=first_part,
        part_key="body:0",
    )
    assert await store.reserve_part(bid, target.id, 1, epoch)
    assert await store.expire_item(item_id, batch_id=bid, reason="下播")
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        outcomes = await db.scalars(
            select(PushDeliveryRecord.outcome).where(
                PushDeliveryRecord.action == "release"
            )
        )
        assert outcomes.one() == ("partial" if first_part == "confirmed" else "aborted")


@pytest.mark.parametrize(
    "unknown, recorded_abort", [(False, False), (True, False), (False, True)]
)
async def test_expired_reaper_uses_only_this_batch_attempts(
    isolated_push_db, unknown, recorded_abort
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (
        await store.enqueue(request("pin", "1001", "1002", "1003", event_type="pinned"))
    ).item_id
    first, second, third = (await store.get_item(item)).targets
    # A prior approval confirmed part of the same recipient's body.
    old, _ = await claim(session, store, [item], recipients={("group", "1001")})
    await reserve(store, old, first)
    await store.update_target_progress(
        item,
        "group",
        "1001",
        batch_id=old,
        part_progress=1,
        total_parts=2,
    )
    await store.finalize_item_after_attempt(item, batch_id=old, aborted=True)
    async with session() as db, db.begin():
        (await db.get(PushBatch, old)).status = "aborted"

    current, _ = await claim(
        session, store, [item], recipients={("group", "1001"), ("group", "1002")}
    )
    other, _ = await claim(
        session, store, [item], recipients={("group", "1003")}, trigger_mode="auto"
    )
    worker, active = await _take(session, current), await _take(session, other)
    if unknown:
        with executing(worker):
            attempt = await store.reserve_part(
                current, second.id, 0, (await store.plan_epochs(current))[second.id]
            )
            await store.mark_target_outcome(
                item,
                "group",
                "1002",
                batch_id=current,
                attempt_id=attempt,
                status="uncertain",
            )
    with executing(active):
        late = await store.reserve_part(
            other, third.id, 0, (await store.plan_epochs(other))[third.id]
        )
        assert late is not None
    async with session() as db, db.begin():
        (await db.get(PushBatch, current)).abort_requested = True
        if recorded_abort:
            await record_stop(db, current, "aborted")
        assert await store.expire_item(item, reason="置顶失效", session=db)
        await retire_claim(db, worker)
        reaper = await take_for_recovery(db, current, "sweeper")
    assert await store.recover_interrupted_items(
        batch_id=current, claim_token=reaper.token
    ) == (0, 1)
    row = await store.get_item(item)
    assert row.status == "expired" and row.targets[0].part_progress == 1
    assert (row.targets[2].owner_batch_id, row.targets[2].in_flight_part) == (other, 0)
    async with session() as db:
        batch = await db.get(PushBatch, current)
        # A bare legacy batch flag cannot override a member's recorded
        # expiration when this batch has no attempt or delivery audit.
        reasons = list(
            await db.scalars(
                select(PushPlanTarget.stop_reason).where(
                    PushPlanTarget.batch_id == current
                )
            )
        )
        assert reasons == ["aborted" if recorded_abort else "source_expired"] * 2
        assert (batch.aborted_items, batch.failed_items) == (
            (1, 0) if recorded_abort or unknown else (0, 1)
        )
        audits = (
            await db.scalars(
                select(PushDeliveryRecord).where(PushDeliveryRecord.batch_id == current)
            )
        ).all()
        assert len(audits) == int(unknown)
        if unknown:
            audit = audits[0]
            assert audit.outcome == "expired" and "待核实" in audit.reason
            assert audit.counted_as_aborted
            assert [t["target_id"] for t in json.loads(audit.targets_json)] == [
                "1001",
                "1002",
            ]
    with executing(active):
        await store.update_target_progress(
            item,
            "group",
            "1003",
            batch_id=other,
            attempt_id=late,
            receipt="confirmed",
            part_key="body:0",
            part_progress=1,
            total_parts=1,
        )
    assert await store.recover_interrupted_items() == (0, 0)
    async with session() as db:
        audit = (
            await db.scalars(
                select(PushDeliveryRecord).where(PushDeliveryRecord.batch_id == other)
            )
        ).one()
        assert (
            audit.action,
            audit.outcome,
            audit.target_succeeded,
            audit.target_total,
        ) == ("push", "success", 1, 1)
        assert (await db.get(PushBatch, other)).completed_items == 1
