"""The first stop belongs to the plan, independently of its final receipt."""

import asyncio

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_collection import _online
from test_push_receipts import start

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDeliveryRecord, PushPlanTarget
from shared.push import CHANNEL_ONEBOT, PushQueueStore, TargetSendResult, ensure_utc
from shared.push.outbox import executing, retire_claim, take_for_recovery


@pytest.mark.parametrize("when", ["before", "after", "old_unknown"])
@pytest.mark.parametrize("kind", ["retryable", "terminal", "handler_terminal"])
async def test_refusal_survives_revocation_or_earlier_unknown(platform_env, when, kind):
    d, handler, _ = await _online(platform_env)
    item = (await d.store.enqueue(claim_request("10001"))).item_id
    if when == "old_unknown":
        await d.store.mark_target_outcome(
            item, "group", "10001", status="uncertain", error="上次待核实"
        )
    terminal = kind != "retryable"
    calls = []

    async def revoke():
        async with d.session() as db, db.begin():
            await d.store.revoke_removed(db, "dynamic_monitor", "100", set())

    async def send(*args, can_send, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        calls.append(item)
        if when == "before":
            await revoke()
        # Identical text for both decisions. The handler may learn the
        # terminal classification after the protocol callback returns.
        if kind == "terminal":
            can_send.remember_terminal_rejection("同一条错误")
        else:
            can_send.remember_rejection("同一条错误")
        await can_send.not_sent(attempted=True)
        if when == "after":
            await revoke()
        return TargetSendResult(False, terminal_rejected=terminal, error="同一条错误")

    handler.on_send = send
    batch = await d.release_items(
        [item], allow_uncertain=True, interval_seconds=1, wait_for_completion=True
    )
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    assert await d.store.recover_interrupted_items() == (0, 0)
    assert not (await d.release_items([item])).accepted_ids
    assert calls == [item]
    target = (await d.store.get_item(item)).targets[0]
    if when == "old_unknown":
        assert (target.status, target.last_error) == ("uncertain", "上次待核实")
    elif when == "after" and kind == "terminal":
        assert target.status == "rejected"
    else:
        assert target.status == "unsubscribed"
    async with d.session() as db:
        plan = await db.get(PushPlanTarget, (batch.batch_id, target.id))
        assert plan.terminal_rejected is terminal
        assert list(
            await db.scalars(
                select(PushAttempt.status).where(PushAttempt.batch_id == batch.batch_id)
            )
        ) == ["rejected"]
        [audit] = list(
            await db.scalars(
                select(PushDeliveryRecord).where(
                    PushDeliveryRecord.execution_key == f"{batch.batch_id}:{item}"
                )
            )
        )
    assert (audit.target_failed, audit.target_rejected) == (
        int(not terminal),
        int(terminal),
    )


@pytest.mark.parametrize("terminal", [True, False])
async def test_restart_after_refusal_before_handler_result(isolated_push_db, terminal):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(claim_request("10001"))).item_id
    worker, target, epoch = await start(session, store, item)
    bid = worker.batch_id
    with executing(worker):
        attempt = await store.reserve_part(bid, target, 0, epoch)
        async with session() as db, db.begin():
            await store.revoke_removed(db, "dynamic_monitor", "100", set())
        await store.update_target_progress(
            item,
            "group",
            "10001",
            batch_id=bid,
            attempt_id=attempt,
            part_progress=0,
            receipt="rejected",
            terminal_rejected=terminal,
            keep_in_flight=True,
        )
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    target_row = (await store.get_item(item)).targets[0]
    assert target_row.status == "unsubscribed" and target_row.in_flight_part is None
    async with session() as db:
        [record] = list(
            await db.scalars(
                select(PushDeliveryRecord).where(
                    PushDeliveryRecord.execution_key == f"{bid}:{item}"
                )
            )
        )
        assert (record.target_rejected, record.target_failed) == (
            int(terminal),
            int(not terminal),
        )
        assert (await db.get(PushAttempt, attempt)).status == "rejected"


@pytest.mark.parametrize("later", ["abort", "expire"])
@pytest.mark.parametrize("reserved", [False, True])
async def test_source_stop_is_durable_before_handler_returns(
    platform_env, monkeypatch, later, reserved
):
    d, handler, _ = await _online(platform_env)
    item = (await d.store.enqueue(claim_request("10001"))).item_id
    checked, resume = asyncio.Event(), asyncio.Event()
    reserve = d.store.reserve_part
    times = {}

    async def revoke_after_reserve(*args, **kwargs):
        attempt = await reserve(*args, **kwargs)
        handler.active_groups["100"].clear()
        return attempt

    async def send(*args, can_send, **kwargs):
        if not reserved:
            handler.active_groups["100"].clear()
        times["start"] = utcnow()
        assert not await can_send.before_part()
        times["end"] = utcnow()
        checked.set()
        await resume.wait()
        return TargetSendResult(False, actually_attempted=False)

    monkeypatch.setattr(d.store, "reserve_part", revoke_after_reserve)
    handler.on_send = send
    batch = await d.release_items([item], interval_seconds=1)
    try:
        await asyncio.wait_for(checked.wait(), 5)
        target = (await d.store.get_item(item)).targets[0]
        assert target.status == "unsubscribed" and target.in_flight_part is None
        key = batch.batch_id, target.id
        async with d.session() as db:
            plan = await db.get(PushPlanTarget, key)
            assert plan.stop_reason == "unsubscribed"
            assert times["start"] <= ensure_utc(plan.stopped_at) <= times["end"]
        if later == "abort":
            await d.abort_batch(batch.batch_id, wait_for_completion=False)
        else:
            assert await d.store.expire_item(item, reason="来源结束")
    finally:
        resume.set()
        await d.wait_for_batch(batch.batch_id)
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    async with d.session() as db:
        after = await db.get(PushPlanTarget, key)
        assert (after.stop_reason, after.stopped_at) == (
            "unsubscribed",
            plan.stopped_at,
        )
        assert list(await db.scalars(select(PushAttempt.status))) == (
            ["not_sent"] if reserved else []
        )


@pytest.mark.parametrize(
    "later", ["abort", "disconnect", "expire", "revoke", "replace", "takeover"]
)
async def test_source_stop_queued_before_a_later_decision(
    platform_env, monkeypatch, later
):
    d, handler, _ = await _online(platform_env)
    item = (await d.store.enqueue(claim_request("10001"))).item_id
    handler.active_groups["100"].clear()
    queued, resume = asyncio.Event(), asyncio.Event()
    write = d.store.mark_target_outcome
    observed = []

    async def pause(*args, **kwargs):
        if kwargs["status"] == "unsubscribed":
            observed.append(kwargs["observed_at"])
            queued.set()
            await resume.wait()
        await write(*args, **kwargs)

    monkeypatch.setattr(d.store, "mark_target_outcome", pause)
    batch = await d.release_items([item], interval_seconds=1)
    recovery = None
    try:
        await asyncio.wait_for(queued.wait(), 5)
        if later == "abort":
            await d.abort_batch(batch.batch_id, wait_for_completion=False)
        elif later == "disconnect":
            await d.channel_service.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
        elif later == "expire":
            assert await d.store.expire_item(item, reason="来源结束")
        elif later == "revoke":
            async with d.session() as db, db.begin():
                await d.store.revoke_removed(db, "dynamic_monitor", "100", set())
        elif later == "takeover":
            async with d.session() as db, db.begin():
                await retire_claim(db, d._active_batches[batch.batch_id].claim)
                recovery = await take_for_recovery(db, batch.batch_id, "other")
                assert recovery is not None
        else:
            d.unregister_handler("dynamic_monitor")
            d.register_handler("dynamic_monitor", handler)
    finally:
        resume.set()
        await d.wait_for_batch(batch.batch_id)
    if recovery:
        await d.store.recover_interrupted_items(
            batch_id=batch.batch_id, claim_token=recovery.token
        )
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    target = (await d.store.get_item(item)).targets[0]
    assert target.owner_batch_id is None
    async with d.session() as db:
        assert not await db.scalar(select(PushAttempt.id))
        plan = await db.get(PushPlanTarget, (batch.batch_id, target.id))
        if later == "replace":
            assert target.status == "failed" and plan.stop_reason != "unsubscribed"
        elif later == "takeover":
            assert target.status == "pending" and plan.stop_reason != "unsubscribed"
        else:
            assert target.status == plan.stop_reason == "unsubscribed"
            assert [ensure_utc(plan.stopped_at)] == observed
