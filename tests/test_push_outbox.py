"""Durability, replay and recovery boundaries exercised against file SQLite."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_push_maintenance import request
from test_push_queue import isolated_push_db as _fixture

from shared.db.defaults import utcnow
from shared.db.models import (
    PushBatch,
    PushChannelState,
    PushDispatchJob,
    PushPlanTarget,
)
from shared.push import PushQueueStore, outbox

isolated_push_db = _fixture


async def stage(db, store, key="701"):
    i = (await store.enqueue(request(key, "10001"), session=db)).item_id
    batch = PushBatch(total_items=1)
    db.add(batch)
    await db.flush()
    ids, _ = await store.claim_for_release([i], batch_id=batch.id, session=db)
    assert ids == [i]
    ticket = outbox.stage_job(db, batch.id, "first")
    return i, batch.id, ticket


async def test_outbox_commits_with_approval_and_rejects_rolled_back_ticket(
    isolated_push_db,
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db:
        _, _, old = await stage(db, store)
        await db.rollback()
    async with session() as db, db.begin():
        for model in (PushDispatchJob, PushBatch, PushPlanTarget):
            assert await db.scalar(select(model)) is None
        i, bid, ticket = await stage(db, store)
    async with session() as db, db.begin():
        assert await outbox.plan_items(db, bid) == [i]
        assert not await outbox.take_job(db, bid, "first", "a", ticket=old)
        assert not await outbox.take_job(db, bid, "restart", "a", ticket=ticket)
        assert await outbox.due_jobs(db, "first", shutdown=True) == [bid]
        assert await outbox.due_jobs(db, "restart", shutdown=True) == []
        assert await outbox.take_job(db, bid, "first", "a", ticket=ticket)


async def test_only_one_worker_and_no_takeover_by_timeout(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        _, bid, ticket = await stage(db, store)

    async def worker(owner):
        async with session() as db, db.begin():
            return await outbox.take_job(db, bid, "first", owner, ticket=ticket)

    claims = await asyncio.gather(*(worker(str(i)) for i in range(4)))
    (claim,) = [c for c in claims if c]
    async with session() as db, db.begin():
        assert await outbox.renew(db, claim)
        assert not await outbox.lock_claim(db, bid)
        with outbox.executing(claim):
            assert await outbox.lock_claim(db, bid)
            assert await db.scalar(select(outbox.claim_is_current(bid)))
        assert not await db.scalar(select(outbox.claim_is_current(bid)))
        assert not await outbox.take_for_recovery(db, bid, "other", cancel_ready=True)
        await db.execute(
            update(PushDispatchJob)
            .where(PushDispatchJob.batch_id == bid)
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
    assert not await worker("late")
    async with session() as db, db.begin():
        assert not await outbox.renew(db, claim)
        assert await outbox.due_jobs(db, "first") == [bid]
        cleanup = await outbox.take_for_recovery(db, bid, "other")
        assert cleanup is not None
        with outbox.executing(claim):
            assert not await outbox.lock_claim(db, bid)
            assert not await db.scalar(select(outbox.claim_is_current(bid)))
        assert not await outbox.take_for_recovery(db, bid, "concurrent")
        await outbox.retire_claim(db, claim)
        assert await outbox.lock_claim(
            db, bid, cleanup.token, phase="settling", allow_legacy=False
        )


@pytest.mark.parametrize("receipt", [None, "confirmed", "unknown"])
async def test_aborted_lease_only_renews_until_receipt_is_saved(
    isolated_push_db, receipt
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        item_id, bid, ticket = await stage(db, store)
        claim = await outbox.take_job(db, bid, "first", "worker", ticket=ticket)
    with outbox.executing(claim):
        if receipt:
            target = (await store.get_item(item_id)).targets[0]
            attempt = await store.reserve_part(
                bid, target.id, 0, (await store.plan_epochs(bid))[target.id]
            )
            assert attempt
        async with session() as db, db.begin():
            (await db.get(PushBatch, bid)).abort_requested = True
        if receipt:
            async with session() as db, db.begin():
                assert await outbox.renew(db, claim)
                assert not await outbox.take_for_recovery(db, bid, "sweep")
            if receipt == "confirmed":
                await store.update_target_progress(
                    item_id,
                    "group",
                    "10001",
                    batch_id=bid,
                    attempt_id=attempt,
                    part_progress=1,
                    total_parts=1,
                    receipt=receipt,
                    part_key="body:0",
                )
            else:
                await store.mark_target_outcome(
                    item_id,
                    "group",
                    "10001",
                    batch_id=bid,
                    attempt_id=attempt,
                    status="uncertain",
                )
            target = (await store.get_item(item_id)).targets[0]
            assert target.status == ("sent" if receipt == "confirmed" else "uncertain")
        async with session() as db, db.begin():
            assert not await outbox.renew(db, claim)
            assert await outbox.lock_claim(db, bid)


@pytest.mark.parametrize("remove_subscription", [False, True])
async def test_lease_requires_a_current_recipient_without_pending_receipts(
    isolated_push_db, remove_subscription
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        item, bid, ticket = await stage(db, store)
        claim = await outbox.take_job(db, bid, "first", "worker", ticket=ticket)
    row = await store.get_item(item)
    async with session() as db, db.begin():
        if remove_subscription:
            await store.revoke_removed(db, row.source_plugin, row.source_key, set())
        else:
            state = await db.get(PushChannelState, "onebot")
            assert state.available
            state.epoch += 1
    async with session() as db, db.begin():
        assert not await outbox.renew(db, claim)
        assert await outbox.lock_claim(db, bid, claim.token)
    await store.recover_interrupted_items()
    row = await store.get_item(item)
    assert row.status == ("expired" if remove_subscription else "pending")
    assert row.targets[0].owner_batch_id is None
    assert await store.recover_interrupted_items() == (0, 0)


async def test_abort_persisted_before_claim_is_binding(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        _, bid, ticket = await stage(db, store)
        await db.execute(
            update(PushBatch).where(PushBatch.id == bid).values(abort_requested=True)
        )
    async with session() as db, db.begin():
        assert not await outbox.take_job(db, bid, "first", "a", ticket=ticket)
        assert await outbox.take_for_recovery(db, bid, "a", cancel_ready=True)
        await outbox.close_jobs(db, [bid])
        assert not await outbox.lock_claim(db, bid)
        assert not await outbox.take_for_recovery(db, bid, "a", cancel_ready=True)


@pytest.mark.parametrize(
    "point", ["rollback", "commit", "claimed", "reserved", "confirmed"]
)
async def test_process_exit_never_replays_a_plan(isolated_push_db, point):
    """Lose the process at a real SQLite commit boundary, without a graceful finally."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    session, tmp_path = isolated_push_db
    root = Path(__file__).resolve().parents[1]
    code = (
        "import os,sys,asyncio; "
        "from test_push_outbox import _crash; "
        "asyncio.run(_crash(sys.argv[1],sys.argv[2]))"
    )
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-c",
            code,
            point,
            f"sqlite+aiosqlite:///{tmp_path / 'push_queue_test.db'}",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(root), str(root / "tests")]),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
        },
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 42, result.stderr.decode(errors="replace")[-800:]
    store = PushQueueStore()
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    rows, count = await store.list_items(status=None)
    if point == "rollback":
        assert count == 0
        return
    (row,) = rows
    assert row.status == ("completed" if point == "confirmed" else "pending")
    (target,) = row.targets
    assert target.status == {"confirmed": "sent", "reserved": "uncertain"}.get(
        point, "pending"
    )
    assert target.owner_batch_id is target.in_flight_part is None
    async with session() as db:
        assert not await outbox.due_jobs(db, "after")
        job = await db.scalar(select(PushDispatchJob))
        assert job.phase == outbox.CLOSED


async def _crash(point, url):
    import os

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from shared.db.models import PushChannelState
    from shared.push import approvals, queue_store

    factory = async_sessionmaker(create_async_engine(url), expire_on_commit=False)
    queue_store.get_session = factory
    store = PushQueueStore()
    async with factory() as db, db.begin():
        epoch = (await db.get(PushChannelState, "onebot")).epoch
        event = await approvals.stage_event(
            store,
            request("909", "10001"),
            session=db,
            run_id="before",
            auto_targets={("group", "10001")},
            epochs={"onebot": epoch},
            interval_seconds=15,
            closing=lambda: False,
        )
        assert event.batch_id
        if point == "rollback":
            os._exit(42)
    if point == "commit":
        os._exit(42)
    async with factory() as db, db.begin():
        claim = await outbox.take_job(
            db, event.batch_id, "before", "worker", ticket=event.ticket
        )
    assert claim
    if point == "claimed":
        os._exit(42)
    with outbox.executing(claim):
        target = (await store.get_item(event.item_id)).targets[0]
        attempt = await store.reserve_part(
            event.batch_id, target.id, 0, epoch, part_key="body:0"
        )
        assert attempt
        if point == "confirmed":
            await store.update_target_progress(
                event.item_id,
                "group",
                "10001",
                batch_id=event.batch_id,
                attempt_id=attempt,
                part_progress=1,
                total_parts=1,
                receipt="confirmed",
            )
        os._exit(42)


@pytest.mark.parametrize("same_source", [True, False])
async def test_ordered_work_excludes_time_behind_a_live_predecessor(
    isolated_push_db, monkeypatch, same_source
):
    from shared.db.models import PushChannelState
    from shared.push.approvals import stage_event

    session, _ = isolated_push_db
    store = PushQueueStore()
    now = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: now)

    async def submit(key, source):
        req = request(key, "10001")
        req.source_key = source
        async with session() as db, db.begin():
            epoch = (await db.get(PushChannelState, "onebot")).epoch
            return await stage_event(
                store,
                req,
                session=db,
                run_id="boot",
                auto_targets={("group", "10001")},
                interval_seconds=15,
                epochs={"onebot": epoch},
                closing=lambda: False,
            )

    first = await submit("a", "100")
    async with session() as db, db.begin():
        assert await outbox.take_job(
            db, first.batch_id, "boot", "worker", ticket=first.ticket
        )
    other = await submit("b", "100" if same_source else "101")
    now += timedelta(seconds=16)
    async with session() as db, db.begin():
        reap = await outbox.take_for_recovery(
            db, other.batch_id, "worker", run_id="boot"
        )
        assert bool(reap) != same_source
        granted = await outbox.take_job(
            db, other.batch_id, "boot", "worker", ticket=other.ticket
        )
        assert bool(granted) == same_source


@pytest.mark.parametrize("renewal", [False, True])
async def test_waiting_for_a_writer_cannot_extend_an_expired_ticket(
    isolated_push_db, monkeypatch, renewal
):
    from sqlalchemy import event, text

    session, _ = isolated_push_db
    store = PushQueueStore()
    now = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: now)
    async with session() as db, db.begin():
        _, bid, ticket = await stage(db, store)
        if renewal:
            claim = await outbox.take_job(db, bid, "first", "worker", ticket=ticket)
            assert claim
    expiry = now + (outbox.LEASE if renewal else outbox.HANDOFF)
    entered = asyncio.Event()

    async def delayed():
        async with session() as db, db.begin():
            if renewal:
                return await outbox.renew(db, claim)
            return await outbox.take_job(db, bid, "first", "worker", ticket=ticket)

    async with session() as writer:
        await writer.execute(text("BEGIN IMMEDIATE"))

        @event.listens_for(writer.get_bind(), "before_cursor_execute")
        def writing(conn, cursor, sql, *args):
            if sql.startswith(f"UPDATE {PushDispatchJob.__tablename__} "):
                entered.set()

        worker = asyncio.create_task(delayed())
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert not worker.done()
            now = expiry
        finally:
            await writer.commit()
    assert not await worker
    async with session() as db:
        assert await outbox.due_jobs(db, "first") == [bid]
