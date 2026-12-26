"""Shutdown closes dispatch immediately and preserves previously committed plans."""

import asyncio

import pytest
from push_collection import stage_collected
from sqlalchemy import event as sql_event
from sqlalchemy.orm import Session
from test_push_dispatcher import (
    PlannedTarget,
    PreparedPushMessage,
    PushDispatcher,
    TargetSendResult,
    _FakeHandler,
    _part_request,
)
from test_push_dispatcher import dispatcher_env as _fixture

from shared.db.models import PushBatch
from shared.push.execution import BatchExecution

dispatcher_env = _fixture


async def _stage(dispatcher, event_id="500", group="10001"):
    async with dispatcher.session() as db, db.begin():
        return await stage_collected(
            dispatcher,
            _part_request(event_id, group),
            session=db,
            auto_targets={("group", group)},
        )


async def test_shutdown_stops_sends_even_while_manual_claim_holds_lock(
    dispatcher_env, monkeypatch
):
    store, d, _, _, _ = dispatcher_env
    sent = []
    submitted, receipt = asyncio.Event(), asyncio.Event()
    claimed, commit = asyncio.Event(), asyncio.Event()

    async def prepare(*args, **kwargs):
        return PreparedPushMessage({}, total_parts_by_channel={"onebot": 2})

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        sent.append(1)
        submitted.set()
        await receipt.wait()
        await on_part_sent(1)
        if await can_send.before_part() and can_send.take_permit():
            sent.append(2)
        return TargetSendResult(False, part_progress=1, total_parts=2)

    handler = _FakeHandler(
        active_groups={"100": {"10001", "10002"}}, on_send=send, prepare_fn=prepare
    )
    d.register_handler("dynamic_monitor", handler)
    first = (await store.enqueue(_part_request("501"))).item_id
    second = (await store.enqueue(_part_request("502", "10002"))).item_id
    running = await d.release_items([first], command_id="first")
    await asyncio.wait_for(submitted.wait(), 2)
    claim = store.claim_for_release

    async def pause(*args, **kwargs):
        result = await claim(*args, **kwargs)
        claimed.set()
        await commit.wait()
        return result

    monkeypatch.setattr(store, "claim_for_release", pause)
    pending = asyncio.create_task(d.release_items([second], command_id="second"))
    await asyncio.wait_for(claimed.wait(), 2)
    stop = asyncio.create_task(d.shutdown())
    await asyncio.wait_for(d._active_batches[running.batch_id].abort_event.wait(), 2)
    conflict = await asyncio.wait_for(d.release_items([second]), 1)
    assert not conflict.accepted_ids and conflict.results[0].status == "conflict"
    commit.set()
    assert not (await pending).accepted_ids
    staged = await _stage(d, "503", "10002")
    assert staged.batch_id is None and d.start_auto(staged) is None
    assert not (await d.release_items([second], command_id="second")).accepted_ids
    assert not stop.done()
    receipt.set()
    await asyncio.wait_for(stop, 2)
    assert sent == [1]
    assert (await store.get_item(first)).targets[0].part_progress == 1
    assert (await store.get_item(second)).status == "pending"
    assert (await store.get_item(staged.item_id)).status == "pending"
    assert not (await d.release_items([second])).accepted_ids
    assert (
        await d.release_items([first], command_id="first")
    ).batch_id == running.batch_id
    assert len(await d.list_batches()) == 1


@pytest.mark.parametrize("mode", ["committed", "late", "late_with_handoff"])
async def test_shutdown_settles_unstarted_auto_plan(dispatcher_env, mode):
    store, d, _, _, _ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    async with d.session() as db, db.begin():
        event = await stage_collected(
            d, _part_request("504"), session=db, auto_targets={("group", "10001")}
        )
        if mode != "committed":
            await d.shutdown()
    if mode == "committed":
        await d.shutdown()
    elif mode == "late_with_handoff":
        await d.start_auto(event)
    batch = await d.get_batch(event.batch_id)
    assert batch.started_at is None
    assert batch.status == "aborted" and batch.aborted_items == 1
    assert (await store.get_item(event.item_id)).targets[0].owner_batch_id is None
    await d.start_auto(event)
    assert not handler.sent_log and not d._active_batches
    assert (await d.list_records())[1] == 1


@pytest.mark.parametrize("cancel", ["immediate", "next_tick", "abort"])
async def test_early_cancel_does_not_strand_auto_owner(dispatcher_env, cancel):
    store, d, _, _, _ = dispatcher_env
    event = await _stage(d)
    task = d.start_auto(event)
    assert d.start_auto(event) is task
    if cancel == "abort":
        await d.abort_batch(event.batch_id)
    else:
        if cancel == "next_tick":
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert event.batch_id not in d._active_batches
    batch = await d.get_batch(event.batch_id)
    assert batch.status == "aborted" and batch.aborted_items == 1
    item = await store.get_item(event.item_id)
    assert item.status == "pending" and item.targets[0].owner_batch_id is None
    assert (await d.abort_batch(event.batch_id)).status == "aborted"
    assert (await d.list_records())[1] == 1


async def test_auto_claim_survives_replay_and_failed_audit(dispatcher_env, monkeypatch):
    store, d, limiter, channels, _ = dispatcher_env
    other = PushDispatcher(store=store, channel_service=channels, rate_limiter=limiter)
    calls = []

    async def unknown(*args, can_send, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        calls.append(1)
        return TargetSendResult(False, error="unknown")

    async def blocked(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    handler = _FakeHandler(active_groups={"100": {"10001"}}, on_send=unknown)
    for dispatcher in (d, other):
        dispatcher.register_handler("dynamic_monitor", handler)
    event = await _stage(d)
    with monkeypatch.context() as patch:
        patch.setattr(store, "record_delivery", blocked)
        await asyncio.gather(d.start_auto(event), other.start_auto(event))
    batch = await d.get_batch(event.batch_id)
    assert batch.started_at is not None and batch.status == "running"
    assert (await store.get_item(event.item_id)).targets[0].status == "uncertain"
    await d.start_auto(event)
    assert (await d.get_batch(event.batch_id)).status == "running"
    assert calls == [1]
    await d.abort_batch(event.batch_id)
    assert not (await d.release_items([event.item_id])).accepted_ids


@pytest.mark.parametrize("abort", [False, True])
async def test_orphan_reuses_partial_audit_before_counting(
    dispatcher_env, monkeypatch, abort
):
    store, d, _, _, _ = dispatcher_env
    delivered = asyncio.Event()

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if target.target_id == "10001":
            assert await can_send.before_part()
            assert can_send.take_permit()
            await on_part_sent(1)
            delivered.set()
            return TargetSendResult(True, part_progress=1)
        await delivered.wait()
        if abort:
            await can_send.execution.active.abort_event.wait()
        return TargetSendResult(False, actually_attempted=False)

    async def interrupted(*args, **kwargs):
        raise RuntimeError("batch update unavailable")

    handler = _FakeHandler(active_groups={"100": {"10001", "10002"}}, on_send=send)
    d.register_handler("dynamic_monitor", handler)
    req = _part_request("505")
    req.targets.append(PlannedTarget("group", "10002"))
    item_id = (await store.enqueue(req)).item_id
    with monkeypatch.context() as patch:
        patch.setattr(BatchExecution, "_progress", interrupted)
        result = await d.release_items([item_id])
        await asyncio.wait_for(delivered.wait(), 2)
        if abort:
            await d.abort_batch(result.batch_id)
        await d.wait_for_batch(result.batch_id)
    batch = await d.abort_batch(result.batch_id)
    assert (batch.failed_items, batch.aborted_items) == ((0, 1) if abort else (1, 0))
    records, total = await d.list_records()
    assert total == 1 and records[0][0].outcome == "partial"


@pytest.mark.parametrize("next_tick", [False, True])
async def test_cancel_at_commit_keeps_single_manual_worker(dispatcher_env, next_tick):
    store, d, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    item = (await store.enqueue(_part_request("506"))).item_id

    def cancel_caller(_):
        if next_tick:
            asyncio.get_running_loop().call_soon(caller.cancel)
        else:
            caller.cancel()

    sql_event.listen(Session, "after_commit", cancel_caller, once=True)
    try:
        caller = asyncio.create_task(d.release_items([item], command_id="cmd"))
        with pytest.raises(asyncio.CancelledError):
            await caller
    finally:
        sql_event.remove(Session, "after_commit", cancel_caller)
    replay = await d.release_items([item], command_id="cmd")
    await d.wait_for_batch(replay.batch_id)
    assert (await d.get_batch(replay.batch_id)).status == "completed"
    assert (await store.get_item(item)).targets[0].owner_batch_id is None
    assert len(handler.sent_log) == len(await d.list_batches()) == 1


@pytest.mark.parametrize("mode", ["abort", "wait", "other_dispatcher"])
async def test_waiter_cannot_discard_in_flight_receipt(dispatcher_env, mode):
    store, d, limiter, channels, _ = dispatcher_env
    submitted, receipt = asyncio.Event(), asyncio.Event()

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        submitted.set()
        await receipt.wait()
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    handler = _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    d.register_handler("dynamic_monitor", handler)
    event = await _stage(d)
    worker = d.start_auto(event)
    await asyncio.wait_for(submitted.wait(), 2)
    try:
        if mode == "other_dispatcher":
            other = PushDispatcher(
                store=store, channel_service=channels, rate_limiter=limiter
            )
            await other.start_auto(event)
            batch = await asyncio.wait_for(other.abort_batch(event.batch_id), 2)
            assert batch.abort_requested and batch.status == "running"
        else:
            if mode == "abort":
                waiter = asyncio.create_task(d.abort_batch(event.batch_id))
                await asyncio.wait_for(
                    d._active_batches[event.batch_id].abort_event.wait(), 2
                )
            else:
                waiter = asyncio.create_task(d.wait_for_batch(event.batch_id))
                await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
    finally:
        receipt.set()
        await worker
    target = (await store.get_item(event.item_id)).targets[0]
    assert (target.status, target.part_progress, target.owner_batch_id) == (
        "sent",
        1,
        None,
    )
    assert (await d.get_batch(event.batch_id)).status == "completed"
    assert len(handler.sent_log) == 1


async def test_late_commits_ignore_rollback_and_isolate_cleanup_errors(
    dispatcher_env, monkeypatch
):
    store, d, *_ = dispatcher_env
    finalize = d._finalize_orphaned_aborted_batch
    calls = []

    async def fail_first(batch_id, **kwargs):
        calls.append(batch_id)
        if len(calls) == 1:
            raise RuntimeError("cleanup unavailable")
        await finalize(batch_id, **kwargs)

    monkeypatch.setattr(d, "_finalize_orphaned_aborted_batch", fail_first)
    async with d.session() as db:

        async def stage(key):
            return await stage_collected(
                d, _part_request(key), session=db, auto_targets={("group", "10001")}
            )

        rolled_back = await stage("700")
        await db.rollback()
        listeners = len(db.sync_session.dispatch.after_transaction_end)
        async with db.begin():
            first = await stage("701")
            nested = await db.begin_nested()
            discarded = await stage("702")
            await nested.rollback()
            second = await stage("703")
            await d.shutdown()
        assert first.batch_id == rolled_back.batch_id
        assert second.batch_id == discarded.batch_id
        assert len(db.sync_session.dispatch.after_transaction_end) == listeners
        assert "push.staged_auto" not in db.info
    assert calls == [first.batch_id, second.batch_id]
    assert (await d.get_batch(second.batch_id)).status == "aborted"
    await store.recover_interrupted_items()
    assert (await d.get_batch(first.batch_id)).status == "aborted"
    assert await store.count_pending() == 2


async def test_repeated_cancel_cannot_interrupt_manual_handoff(
    dispatcher_env, monkeypatch
):
    from sqlalchemy.ext.asyncio import AsyncSession

    store, d, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    item = (await store.enqueue(_part_request("704"))).item_id
    committed, resume = asyncio.Event(), asyncio.Event()
    commit = AsyncSession.commit

    async def pause_after_commit(db):
        await commit(db)
        committed.set()
        await resume.wait()

    monkeypatch.setattr(AsyncSession, "commit", pause_after_commit)
    caller = asyncio.create_task(d.release_items([item], command_id="cmd"))
    await asyncio.wait_for(committed.wait(), 2)
    caller.cancel()
    await asyncio.sleep(0)
    caller.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    replay = await d.release_items([item], command_id="cmd")
    await d.wait_for_batch(replay.batch_id)
    assert (await d.get_batch(replay.batch_id)).status == "completed"
    assert len(handler.sent_log) == 1


async def test_late_manual_commit_after_shutdown_scan_returns_to_pending(
    dispatcher_env, monkeypatch
):
    from sqlalchemy.ext.asyncio import AsyncSession

    store, d, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    iid = (await store.enqueue(_part_request("705"))).item_id
    saving, resume = asyncio.Event(), asyncio.Event()
    commit = AsyncSession.commit

    async def pause_before_commit(db):
        saving.set()
        await resume.wait()
        await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", pause_before_commit)
    pending = asyncio.create_task(d.release_items([iid], command_id="late"))
    try:
        await asyncio.wait_for(saving.wait(), 2)
        await asyncio.wait_for(d.shutdown(timeout=0.1), 2)
        assert not pending.done() and not await d.list_batches()
    finally:
        resume.set()
        result = await pending
    assert result.accepted_ids == [iid]
    assert not handler.sent_log and not d._active_batches
    assert (await d.get_batch(result.batch_id)).status == "aborted"
    assert (await store.get_item(iid)).status == "pending"


async def test_abort_unstarted_manual_batch_without_local_worker(dispatcher_env):
    _, dispatcher, *_ = dispatcher_env
    async with dispatcher.session() as db, db.begin():
        batch = PushBatch(created_by="admin")
        db.add(batch)
        await db.flush()
        batch_id = batch.id
    result = await dispatcher.abort_batch(batch_id)
    assert result.status == "aborted" and result.finished_at is not None
    assert not await dispatcher.list_batches(status="running")


async def test_expired_approval_has_no_right_to_send_after_reconciliation(
    dispatcher_env,
):
    from datetime import timedelta

    from shared.db.defaults import utcnow
    from shared.db.models import PushDispatchJob

    store, d, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    event = await _stage(d)
    await d.reconcile()
    assert (await store.get_item(event.item_id)).status == "queued"
    async with d.session() as db, db.begin():
        job = await db.get(PushDispatchJob, event.batch_id)
        job.expires_at = utcnow() - timedelta(seconds=1)
    await d.reconcile()
    await d.start_auto(event)
    assert not handler.sent_log
    assert (await store.get_item(event.item_id)).status == "pending"
    assert (await d.get_batch(event.batch_id)).status == "aborted"
    assert await store.count_pending() == 1
    await d.release_items([event.item_id], wait_for_completion=True)
    assert len(handler.sent_log) == 1


@pytest.mark.parametrize("cancelled", [True, False])
async def test_lost_commit_return_and_delivery_without_caller(
    dispatcher_env, monkeypatch, cancelled
):
    from sqlalchemy.ext.asyncio import AsyncSession

    store, d, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    iid = (await store.enqueue(_part_request("866"))).item_id
    original = AsyncSession.commit

    async def lose_reply(db):
        await original(db)
        if cancelled:
            caller.cancel()
        raise ConnectionError("reply lost")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", lose_reply)
        caller = asyncio.create_task(d.release_items([iid], command_id="one"))
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await caller
        else:
            assert (await caller).accepted_ids == [iid]
    replay = await d.release_items([iid], command_id="one", wait_for_completion=True)
    assert replay.batch_status == "completed"
    assert len(handler.sent_log) == 1
    assert len(await d.list_batches()) == 1
