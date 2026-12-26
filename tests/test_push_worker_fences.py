"""Single-runtime checks at the last scheduling and transport boundaries."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import event, update
from test_push_dispatcher import TargetSendResult, _FakeHandler
from test_push_dispatcher import dispatcher_env as _fixture
from test_push_shutdown import _stage

from shared.db.defaults import utcnow
from shared.db.models import PushDispatchJob
from shared.push import outbox

dispatcher_env = _fixture


@pytest.mark.parametrize("reconcile", [False, True])
async def test_claim_expires_after_final_read_before_transport(
    dispatcher_env, monkeypatch, reconcile
):
    store, d, *_ = dispatcher_env
    current = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: current)
    read = store.get_claimed_target
    packets = []

    async def expire(item_id, batch_id, target_id, attempt_id=None):
        nonlocal current
        result = await read(item_id, batch_id, target_id, attempt_id)
        if attempt_id:
            assert result is not None
            current += outbox.LEASE
            if reconcile:
                await d.reconcile()
        return result

    async def send(*args, can_send, on_part_sent, **kwargs):
        if await can_send.before_part() and can_send.take_permit():
            packets.append(1)
            await on_part_sent(1)
        return TargetSendResult(bool(packets), actually_attempted=bool(packets))

    monkeypatch.setattr(store, "get_claimed_target", expire)
    d.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    )
    staged = await _stage(d)
    await d.start_auto(staged)
    await d.reconcile()
    item = await store.get_item(staged.item_id)
    assert not packets and item.status == "pending"
    assert item.targets[0].owner_batch_id is None


async def test_failed_recovery_does_not_block_subsequent_pages(
    dispatcher_env, monkeypatch
):
    store, d, *_ = dispatcher_env
    events = [await _stage(d, str(901 + i)) for i in range(3)]
    async with d.session() as db, db.begin():
        await db.execute(
            update(PushDispatchJob).values(expires_at=utcnow() - timedelta(seconds=1))
        )
    due = outbox.due_jobs
    recover = store.recover_interrupted_items

    async def two_per_page(*args, **kwargs):
        return await due(*args, limit=2, **kwargs)

    async def fail_first(*args, **kwargs):
        if kwargs["batch_id"] == events[0].batch_id:
            raise RuntimeError("first audit unavailable")
        return await recover(*args, **kwargs)

    monkeypatch.setattr(outbox, "due_jobs", two_per_page)
    with monkeypatch.context() as mp:
        mp.setattr(store, "recover_interrupted_items", fail_first)
        await d.reconcile()
    assert await store.count_pending() == 2
    assert (await d.get_batch(events[0].batch_id)).status == "running"
    await d.reconcile()
    assert await store.count_pending() == 3


@pytest.mark.parametrize("disconnect", [False, True])
async def test_stop_retains_lease_for_outstanding_receipt(
    dispatcher_env, monkeypatch, disconnect
):
    store, d, *_ = dispatcher_env
    renewed = asyncio.Queue()
    submitted = asyncio.Event()
    actual = outbox.renew
    now = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: now)
    monkeypatch.setattr(outbox, "LEASE", timedelta(seconds=1.5))

    async def renew(db, claim):
        nonlocal now
        active = d._active_batches[claim.batch_id]
        stopped = (
            active.channel_abort_events["onebot"].is_set()
            if disconnect
            else active.abort_event.is_set()
        )
        # Exercise two real renewals across the original lease without making
        # their validity depend on whether the host schedules a tick in 1.5 s.
        if stopped:
            now += timedelta(milliseconds=800)
        updated = await actual(db, claim)
        if updated and stopped:
            event.listen(
                db.sync_session,
                "after_commit",
                lambda _: renewed.put_nowait(updated.expires_at),
                once=True,
            )
        return updated

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        original = now + outbox.LEASE
        submitted.set()
        first = await asyncio.wait_for(renewed.get(), 3)
        second = await asyncio.wait_for(renewed.get(), 3)
        assert original < now < first < second
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    monkeypatch.setattr(outbox, "renew", renew)
    d.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    )
    plan = await _stage(d)
    task = d.start_auto(plan)
    await asyncio.wait_for(submitted.wait(), 3)
    if disconnect:
        await d.channel_service.record_channel_disconnected(
            "onebot", still_connected=False
        )
        await d.channel_service.record_channel_connected("onebot")
        await task
        batch = await d.get_batch(plan.batch_id)
    else:
        batch = await d.abort_batch(plan.batch_id)
        await task
    assert batch.status == "completed"
    assert batch.abort_requested is not disconnect
    assert (await store.get_item(plan.item_id)).targets[0].status == "sent"
