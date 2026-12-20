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
