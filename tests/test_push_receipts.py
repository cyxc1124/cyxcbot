"""A cursor is not a transport receipt. Exercise the durable worker boundary."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_maintenance import request
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushBatch, PushDispatchJob, PushTargetClock
from shared.push import PushQueueStore
from shared.push.outbox import executing, stage_job, take_job
from shared.push.receipts import StaleReceiptError, discard_unsubmitted

isolated_push_db = _isolated_push_db
GROUP = "OPENID_A"


async def start(session, store, item, *, prefix=False, retry=False):
    async with session() as db, db.begin():
        batch = PushBatch(total_items=1, at_all=prefix)
        db.add(batch)
        await db.flush()
        accepted, _ = await store.claim_for_release(
            [item], batch_id=batch.id, session=db, allow_uncertain=retry
        )
        assert accepted == [item]
        stage_job(db, batch.id, "run")
    async with session() as db, db.begin():
        worker = await take_job(db, batch.id, "run", "worker")
        assert worker
    target = (await store.get_item(item)).targets[0]
    epoch = (await store.plan_epochs(batch.id))[target.id]
    return worker, target.id, epoch


@pytest.mark.parametrize("submitted", [False, True])
async def test_abort_after_reservation_closes_submission_but_accepts_receipt(
    isolated_push_db, submitted
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("abort", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    assert await store.reserve_part(bid, tid, 0, epoch) is None
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "snapshot")
        assert not await store.freeze_render(tid, bid, 0, "changed")
        attempt = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        assert attempt and await store.get_claimed_target(item, bid, tid, attempt)
        async with session() as db, db.begin():
            (await db.get(PushBatch, bid)).abort_requested = True
        assert await store.get_claimed_target(item, bid, tid, attempt) is None
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=attempt,
            total_parts=1,
            part_progress=int(submitted),
            receipt="confirmed" if submitted else "not_sent",
        )
        assert not await store.reserve_part(bid, tid, 0, epoch)
    target = (await store.get_item(item)).targets[0]
    assert target.status == ("sent" if submitted else "pending")
    assert target.in_flight_part is None
    async with session() as db:
        assert (await db.get(PushAttempt, attempt)).status == (
            "confirmed" if submitted else "not_sent"
        )


@pytest.mark.parametrize("lost", ["expired", "token", "phase", "attempt"])
async def test_late_receipt_rolls_back_clock_and_preserves_new_attempt(
    isolated_push_db, lost
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("late", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        first = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=first,
            part_progress=0,
            receipt="rejected",
        )
        second = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        assert first and second and first != second
        async with session() as db, db.begin():
            job = await db.get(PushDispatchJob, bid)
            if lost == "expired":
                job.expires_at = utcnow() - timedelta(seconds=1)
            elif lost == "token":
                job.claim_token = "replacement"
            elif lost == "phase":
                job.phase = "settling"
        stale = first if lost == "attempt" else second
        assert await store.get_claimed_target(item, bid, tid, stale) is None
        target = (await store.get_item(item)).targets[0]
        with pytest.raises(StaleReceiptError):
            async with session() as db, db.begin():
                await discard_unsubmitted(db, bid, target, stale)
        with pytest.raises(StaleReceiptError):
            async with session() as db, db.begin():
                db.add(
                    PushTargetClock(
                        channel="official_qq",
                        target_type="group",
                        target_id=GROUP,
                        last_sent_at=utcnow(),
                    )
                )
                await store.update_target_progress(
                    item,
                    "group",
                    GROUP,
                    batch_id=bid,
                    attempt_id=stale,
                    session=db,
                    part_progress=1,
                    total_parts=1,
                    receipt="confirmed",
                )
    async with session() as db:
        assert await db.scalar(select(PushTargetClock)) is None
        assert (await db.get(PushAttempt, first)).status == "rejected"
        assert (await db.get(PushAttempt, second)).status == "reserved"
    assert (await store.get_item(item)).targets[0].in_flight_part == 0


@pytest.mark.parametrize("missing", [False, True])
async def test_dropped_prefix_missing_last_part_cannot_resolve_unknown(
    isolated_push_db, missing
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("tail", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item, prefix=True)
    bid = worker.batch_id
    with executing(worker):
        prefix = await store.reserve_part(bid, tid, 0, epoch, part_key="prefix")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=prefix,
            part_progress=1,
            total_parts=3,
            had_at_all_prefix=True,
            receipt="confirmed",
        )
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            part_key="body:0",
            part_progress=2,
            total_parts=3,
            had_at_all_prefix=True,
            receipt="missing",
        )
        last = await store.reserve_part(bid, tid, 2, epoch, part_key="body:1")
        assert last
        await store.mark_target_outcome(
            item, "group", GROUP, batch_id=bid, attempt_id=last, status="uncertain"
        )
        await store.finalize_item_after_attempt(item, batch_id=bid)
    worker, _, _ = await start(session, store, item, retry=True)
    bid = worker.batch_id
    with executing(worker):
        attempt = (
            None
            if missing
            else await store.reserve_part(bid, tid, 2, epoch, part_key="body:1")
        )
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            part_key="body:1",
            attempt_id=attempt,
            part_progress=2,
            total_parts=2,
            had_at_all_prefix=False,
            receipt="missing" if missing else "confirmed",
        )
        expected = "uncertain" if missing else "sent"
        assert (await store.get_item(item)).targets[0].status == expected
        await store.mark_target_outcome(
            item, "group", GROUP, batch_id=bid, status="sent"
        )
        assert (await store.get_item(item)).targets[0].status == expected
    async with session() as db:
        assert (
            await db.execute(
                select(PushAttempt.part_key, PushAttempt.status).order_by(
                    PushAttempt.id
                )
            )
        ).all() == [
            ("prefix", "confirmed"),
            ("body:0", "missing"),
            ("body:1", "unknown"),
            ("body:1", "missing" if missing else "confirmed"),
        ]


@pytest.mark.parametrize("legacy", [False, True])
async def test_recovery_and_new_prefix_do_not_erase_unknown_body(
    isolated_push_db, legacy
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("prefix", GROUP))).item_id
    if legacy:
        await store.mark_target_outcome(item, "group", GROUP, status="uncertain")
    else:
        worker, tid, epoch = await start(session, store, item)
        with executing(worker):
            first = await store.reserve_part(
                worker.batch_id, tid, 0, epoch, part_key="body:0"
            )
        await store.recover_interrupted_items()
        async with session() as db:
            assert (await db.get(PushAttempt, first)).status == "unknown"
    worker, tid, epoch = await start(session, store, item, prefix=True, retry=True)
    bid = worker.batch_id
    with executing(worker):
        prefix = await store.reserve_part(bid, tid, 0, epoch, part_key="prefix")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=prefix,
            part_progress=1,
            total_parts=2,
            had_at_all_prefix=True,
            receipt="confirmed",
        )
        assert (await store.get_item(item)).targets[0].status == "uncertain"
        body = await store.reserve_part(bid, tid, 1, epoch, part_key="body:0")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=body,
            part_progress=2,
            total_parts=2,
            had_at_all_prefix=True,
            receipt="confirmed",
        )
        assert (await store.get_item(item)).targets[0].status == "sent"


async def test_unknown_manual_cannot_resubmit_without_new_approval(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("unknown", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "snapshot")
        first = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        assert first and await store.get_claimed_target(item, bid, tid, first)
        await store.mark_target_outcome(
            item, "group", GROUP, batch_id=bid, attempt_id=first, status="uncertain"
        )
        assert (await store.get_item(item)).targets[0].status == "uncertain"
        second = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        assert not (
            second and await store.get_claimed_target(item, bid, tid, second)
        ), f"allowed second submission {second} after unknown {first}"


async def test_partial_body_confirmation_not_enough_for_sent(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("partial", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "snapshot")
        first = await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=first,
            part_progress=1,
            total_parts=2,
            receipt="confirmed",
        )
        second = await store.reserve_part(bid, tid, 1, epoch, part_key="body:1")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=second,
            part_progress=1,
            total_parts=2,
            receipt="rejected",
        )
        await store.mark_target_outcome(
            item, "group", GROUP, batch_id=bid, status="sent"
        )
        t = (await store.get_item(item)).targets[0]
        assert t.status != "sent", (t.status, t.part_progress, t.total_parts)


async def test_no_standalone_in_managed_job(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("standalone", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "snapshot")
        await store.mark_target_outcome(
            item, "group", GROUP, batch_id=bid, status="sent", standalone=True
        )
        t = (await store.get_item(item)).targets[0]
        assert t.status != "sent", (t.status, t.part_progress, t.total_parts)


async def test_legacy_body_unknown_survives_uncertain_then_confirmed_prefix(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("legacy_prefix", GROUP))).item_id
    await store.mark_target_outcome(item, "group", GROUP, status="uncertain")
    worker, tid, epoch = await start(session, store, item, prefix=True, retry=True)
    bid = worker.batch_id
    with executing(worker):
        prefix = await store.reserve_part(bid, tid, 0, epoch, part_key="prefix")
        assert prefix
        await store.mark_target_outcome(
            item, "group", GROUP, batch_id=bid, attempt_id=prefix, status="uncertain"
        )
    await store.recover_interrupted_items()
    assert (await store.get_item(item)).targets[0].status == "uncertain"
    worker, tid, epoch = await start(session, store, item, prefix=True, retry=True)
    bid = worker.batch_id
    with executing(worker):
        prefix = await store.reserve_part(bid, tid, 0, epoch, part_key="prefix")
        assert prefix
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=bid,
            attempt_id=prefix,
            receipt="confirmed",
            part_progress=1,
            total_parts=2,
            had_at_all_prefix=True,
        )
    await store.recover_interrupted_items()
    target = (await store.get_item(item)).targets[0]
    assert target.status == "uncertain", (
        target.status,
        target.part_progress,
        target.total_parts,
    )


async def test_explicit_onebot_prefix_records_its_own_unknown_attempt(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("onebot-prefix", "10001"))).item_id
    worker, tid, epoch = await start(session, store, item, prefix=True)
    bid = worker.batch_id
    with executing(worker):
        assert await store.freeze_render(tid, bid, 0, "same", total_parts=2)
        aid = await store.reserve_part(bid, tid, 0, epoch, part_key="prefix")
        assert aid is not None
        await store.mark_target_outcome(
            item, "group", "10001", batch_id=bid, attempt_id=aid, status="uncertain"
        )
        assert not await store.reserve_part(bid, tid, 0, epoch, part_key="body:0")
    target = (await store.get_item(item)).targets[0]
    assert (target.status, target.part_progress, target.total_parts) == (
        "uncertain",
        0,
        2,
    )


async def test_dropping_unknown_prefix_does_not_require_resending_confirmed_body(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    iid = (await store.enqueue(request("drop", GROUP))).item_id
    prev, tid, epoch = await start(session, store, iid, prefix=True)
    with executing(prev):
        aid = await store.reserve_part(prev.batch_id, tid, 0, epoch, part_key="prefix")
        await store.mark_target_outcome(
            iid,
            "group",
            GROUP,
            batch_id=prev.batch_id,
            attempt_id=aid,
            status="uncertain",
        )
    await store.recover_interrupted_items()
    current, tid, epoch = await start(session, store, iid, prefix=False, retry=True)
    with executing(current):
        body = await store.reserve_part(
            current.batch_id, tid, 0, epoch, part_key="body:0"
        )
        await store.update_target_progress(
            iid,
            "group",
            GROUP,
            batch_id=current.batch_id,
            attempt_id=body,
            part_progress=1,
            total_parts=1,
            had_at_all_prefix=False,
            receipt="confirmed",
        )
    await store.recover_interrupted_items()
    assert (await store.get_item(iid)).status == "completed"
    async with session() as db:
        assert (await db.get(PushAttempt, aid)).status == "unknown"
        assert (await db.get(PushAttempt, body)).status == "confirmed"
