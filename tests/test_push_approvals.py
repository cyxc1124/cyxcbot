"""Approvals, membership and dispatch credentials must commit as a unit."""

import asyncio
import hashlib

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_maintenance import request
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.models import PushBatch, PushDispatchJob, PushPlanTarget, PushQueueItem
from shared.push import PushQueueStore, outbox
from shared.push.approvals import IntervalConflict, approve_release, stage_event

isolated_push_db = _isolated_push_db


async def _stage(store, session, *groups, closing=lambda: False):
    return await stage_event(
        store,
        request("automatic", "100", "200"),
        session=session,
        run_id="run",
        auto_targets={("group", g) for g in groups},
        interval_seconds=20,
        auto_rate_limit_enabled=True,
        epochs={"onebot": 1},
        closing=closing,
    )


async def _approve(store, factory, item_id, **kwargs):
    options = dict(
        run_id="run",
        resolve_interval=lambda v: 15 if v is None else v,
        epochs={"onebot": 1},
        closing=lambda: False,
        command_id="release",
    )
    options.update(kwargs)
    return await approve_release(store, factory, [item_id, item_id], **options)


async def test_auto_cursor_rollback_and_replay(isolated_push_db):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    async with factory() as db:
        staged = await _stage(store, db, "100")
        assert staged.ticket and staged.ticket not in repr(staged)
        await db.rollback()
    async with factory() as db, db.begin():
        for model in (PushQueueItem, PushBatch, PushPlanTarget, PushDispatchJob):
            assert await db.scalar(select(model)) is None
        event = await _stage(store, db, "100")
        assert event.ticket and event.ticket != staged.ticket
    async with factory() as db, db.begin():
        replay = await _stage(store, db, "100", "200")
        assert replay.item_id == event.item_id
        assert replay.batch_id is replay.ticket is None
        job = (await db.scalars(select(PushDispatchJob))).one()
        assert job.claim_token == event.ticket and job.auto_rate_limit_enabled
        assert (await db.get(PushBatch, event.batch_id)).started_at is None
        assert not await outbox.take_job(
            db, event.batch_id, "run", "worker", ticket=staged.ticket
        )
        assert await outbox.take_job(
            db, event.batch_id, "run", "worker", ticket=event.ticket
        )
    item = await store.get_item(event.item_id)
    assert {t.target_id: t.owner_batch_id for t in item.targets} == {
        "100": event.batch_id,
        "200": None,
    }


@pytest.mark.parametrize("mode", ["automatic", "manual", "unkeyed"])
async def test_close_after_selection_rolls_back_only_approval(
    isolated_push_db, monkeypatch, mode
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    stop = asyncio.Event()
    claim = store.claim_for_release

    async def closing_claim(*args, **kwargs):
        result = await claim(*args, **kwargs)
        assert result[0]
        stop.set()
        return result

    monkeypatch.setattr(store, "claim_for_release", closing_claim)
    if mode == "automatic":
        async with factory() as db, db.begin():
            result = await _stage(store, db, "100", closing=stop.is_set)
            item_id = result.item_id
    else:
        item_id = (await store.enqueue(request("manual", "100"))).item_id
        result = await _approve(
            store,
            factory,
            item_id,
            closing=stop.is_set,
            command_id="release" if mode == "manual" else None,
        )
        assert result.results[0].status == "conflict"
    assert result.batch_id is result.ticket is None
    async with factory() as db:
        for model in (PushPlanTarget, PushDispatchJob):
            assert await db.scalar(select(model)) is None
        if mode == "manual":
            decision = (await db.scalars(select(PushBatch))).one()
            assert decision.trigger_mode == "command" and decision.finished_at
            assert await _approve(store, factory, item_id, run_id="restart") == result
        else:
            assert await db.scalar(select(PushBatch)) is None
    item = await store.get_item(item_id)
    assert item.status == "pending" and item.version == 1
    assert all(t.owner_batch_id is None for t in item.targets)


async def test_concurrent_command_gets_one_ticket(isolated_push_db, monkeypatch):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    item_id = (await store.enqueue(request("concurrent", "100"))).item_id
    barrier = asyncio.Barrier(2)
    scalar = AsyncSession.scalar

    async def pause(db, stmt, *args, **kwargs):
        result = await scalar(db, stmt, *args, **kwargs)
        if result is None and "shared_db_pushbatch.command_key =" in str(stmt):
            await asyncio.wait_for(barrier.wait(), 3)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "scalar", pause)
        a, b = await asyncio.gather(
            *(
                _approve(PushQueueStore(), factory, item_id, run_id=name)
                for name in ("first", "second")
            )
        )
    assert a == b and a.accepted_ids == [item_id]
    assert bool(a.ticket) != bool(b.ticket)
    async with factory() as db:
        batch = (await db.scalars(select(PushBatch))).one()
        job = (await db.scalars(select(PushDispatchJob))).one()
        assert job.claim_token == (a.ticket or b.ticket)
        assert job.claim_token not in repr(a) + repr(b) + batch.result_json
        assert batch.started_at is None and job.batch_id == batch.id == a.batch_id
        # Existing command rows use the original JSON encoding and field order.
        old_params = f"[[{item_id}], null, false, null, false]"
        assert (
            batch.request_signature == hashlib.sha256(old_params.encode()).hexdigest()
        )
    replay = await _approve(
        store, factory, item_id, closing=lambda: True, resolve_interval=lambda _: 90
    )
    assert replay == a and replay.ticket is None
    with pytest.raises(ValueError, match="同一操作标识"):
        await _approve(store, factory, item_id, allow_uncertain=True)


@pytest.mark.parametrize("committed", [True, False])
async def test_command_commit_failure_only_reads_back(
    isolated_push_db, monkeypatch, committed
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    item_id = (await store.enqueue(request("commit", "100"))).item_id
    commit = AsyncSession.commit
    attempts = 0

    async def broken(db):
        nonlocal attempts
        attempts += 1
        if committed:
            await commit(db)
        raise ConnectionError("commit failed or lost acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", broken)
        if committed:
            result = await _approve(store, factory, item_id)
            assert result.ticket
        else:
            with pytest.raises(ConnectionError):
                await _approve(store, factory, item_id)
    assert attempts == 1
    if committed:
        replay = await _approve(store, factory, item_id)
        assert replay == result and replay.ticket is None
        async with factory() as db:
            job = (await db.scalars(select(PushDispatchJob))).one()
            assert job.claim_token == result.ticket
    else:
        assert (await store.get_item(item_id)).status == "pending"
        async with factory() as db:
            assert await db.scalar(select(PushBatch)) is None
            assert await db.scalar(select(PushDispatchJob)) is None


async def test_no_members_no_job_and_rejected_command_stays_rejected(isolated_push_db):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    async with factory() as db, db.begin():
        event = await _stage(store, db, "300")
        assert event.ticket is event.batch_id is None
    with pytest.raises(IntervalConflict, match="间隔已变更"):
        await _approve(
            store, factory, event.item_id, expected_interval_seconds=20, command_id=None
        )
    stale = await _approve(
        store,
        factory,
        event.item_id,
        expected_versions={event.item_id: 0},
        command_id=None,
    )
    assert stale.results[0].status == "conflict"
    rejected = await _approve(store, factory, event.item_id, epochs={})
    assert rejected.ticket is rejected.batch_id is None
    assert await _approve(store, factory, event.item_id) == rejected
    async with factory() as db:
        assert await db.scalar(select(PushDispatchJob)) is None
        assert (await db.scalars(select(PushBatch))).one().trigger_mode == "command"


@pytest.mark.parametrize("committed", [True, False])
async def test_interval_conflict_requires_durable_rejection(
    isolated_push_db, monkeypatch, committed
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    iid = (await store.enqueue(request("interval", "100"))).item_id
    commit = AsyncSession.commit

    async def broken(db):
        if committed:
            await commit(db)
        raise ConnectionError("commit failed or lost acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", broken)
        with pytest.raises(IntervalConflict if committed else ConnectionError) as error:
            await _approve(store, factory, iid, expected_interval_seconds=20)
    if committed:
        assert "15 秒" in str(error.value)
        with pytest.raises(IntervalConflict, match="15 秒"):
            await _approve(
                store, factory, iid, expected_interval_seconds=20, closing=lambda: True
            )
    async with factory() as db:
        batch = await db.scalar(select(PushBatch))
        if committed:
            assert batch.trigger_mode == "command" and batch.finished_at
        else:
            assert batch is None
        assert await db.scalar(select(PushDispatchJob)) is None
        assert await db.scalar(select(PushPlanTarget)) is None
