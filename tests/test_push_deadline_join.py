"""A submission cutoff must not steal an active worker receipt."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_collection import _DispatchClock, _online, _stage

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushDeliveryRecord,
    PushPlanTarget,
    PushTargetClock,
)
from shared.push import TargetSendResult


@pytest.mark.parametrize("offset_us", [-1, 0, 1])
async def test_handoff_rechecks_deadline_even_if_timer_is_delayed(
    platform_env, monkeypatch, offset_us
):
    d, h, _ = await _online(platform_env)
    clock = _DispatchClock(d, monkeypatch)
    context = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    req = replace(claim_request("10001"), event_time=utcnow() - timedelta(seconds=58.7))
    cutoff = req.event_time + timedelta(minutes=1)
    handoff = cutoff + timedelta(microseconds=offset_us)
    permits = []

    async def send(item, prepared, target, *, on_part_sent, can_send, **_):
        assert await can_send.before_part()
        # The reservation is valid, but the timer callback has not run yet.
        clock.now = (handoff - clock.start).total_seconds()
        permits.append((utcnow(), can_send.take_permit()))
        if not permits[-1][1]:
            await can_send.not_sent()
            return TargetSendResult(False, actually_attempted=False)
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    plan = await _stage(d, context, req)
    await asyncio.wait_for(d.start_auto(plan), 6)
    assert permits == [(handoff, offset_us < 0)]
    row = await d.store.get_item(plan.item_id)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
        last = await db.scalar(select(PushTargetClock))
    if offset_us < 0:
        assert row.status == "completed" and attempts == ["confirmed"] and last
    else:
        assert row.status == "pending" and row.enqueue_reason == "online_timeout"
        assert attempts == ["not_sent"] and last is None


@pytest.mark.parametrize("outcome", ["rejected", "confirmed"])
@pytest.mark.parametrize("action", ["none", "reconcile", "abort"])
async def test_keep_timeout_on_late_receipt(platform_env, monkeypatch, action, outcome):
    d, h, _ = await _online(platform_env)
    timer = _DispatchClock(d, monkeypatch)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    calls = []

    async def send(item, prepared, target, *, on_part_sent, can_send, **_):
        assert await can_send.before_part()
        assert can_send.take_permit()
        calls.append(utcnow())
        timer.expire(plan.batch_id)
        await d._active_batches[plan.batch_id].deadline_reached.wait()
        if action == "abort":
            await d.abort_batch(plan.batch_id, wait_for_completion=False)
        if outcome == "confirmed":
            await on_part_sent(1)
        else:
            can_send.remember_rejection("平台明确拒绝")
            await can_send.not_sent(attempted=True)
        if action == "reconcile":
            await d.reconcile()
        return TargetSendResult(
            outcome == "confirmed",
            error="平台明确拒绝" if outcome == "rejected" else None,
        )

    h.on_send = send
    req = replace(claim_request("10001"), event_time=utcnow() - timedelta(seconds=58.7))
    plan = await _stage(d, c, req)
    assert d._deadlines[plan.batch_id][0] == req.event_time + timedelta(minutes=1)
    await asyncio.wait_for(d.start_auto(plan), 6)
    await d.reconcile()
    await d.store.recover_interrupted_items()
    assert await d.store.recover_interrupted_items() == (0, 0)
    row = await d.store.get_item(plan.item_id)
    batch = await d.get_batch(plan.batch_id)
    async with d.session() as db:
        [member] = list(await db.scalars(select(PushPlanTarget)))
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        [attempt] = list(await db.scalars(select(PushAttempt)))
        [clock] = list(await db.scalars(select(PushTargetClock)))
    assert clock.last_sent_at and audit.batch_id == batch.id
    assert len(calls) == 1 and attempt.status == outcome
    assert member.stop_reason == "deadline" and member.stopped_at
    if outcome == "rejected":
        assert row.enqueue_reason == "online_timeout"


@pytest.mark.parametrize("sweep", [False, True])
async def test_terminal_rejection_is_never_resubmitted(
    platform_env, monkeypatch, sweep
):
    d, h, _ = await _online(platform_env)
    timer = _DispatchClock(d, monkeypatch)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    calls = []

    async def send(item, prepared, target, *, on_part_sent, can_send, **_):
        assert await can_send.before_part()
        assert can_send.take_permit()
        calls.append(utcnow())
        if len(calls) == 1:
            timer.expire(plan.batch_id)
            await d._active_batches[plan.batch_id].deadline_reached.wait()
            can_send.remember_rejection("永久拒绝")
            await can_send.not_sent(attempted=True)
            if sweep:
                await d.reconcile()
            return TargetSendResult(False, terminal_rejected=True, error="永久拒绝")
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    plan = await _stage(
        d,
        c,
        replace(claim_request("10001"), event_time=utcnow() - timedelta(seconds=58.5)),
    )
    await asyncio.wait_for(d.start_auto(plan), 6)
    await d.reconcile()
    await d.store.recover_interrupted_items()
    assert await d.store.recover_interrupted_items() == (0, 0)
    row = await d.store.get_item(plan.item_id)
    async with d.session() as db:
        [member] = list(await db.scalars(select(PushPlanTarget)))
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        [clock] = list(await db.scalars(select(PushTargetClock)))
    retry = await d.release_items(
        [plan.item_id], interval_seconds=1, wait_for_completion=True
    )
    async with d.session() as db:
        attempts = list(
            await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        )
    assert attempts == ["rejected"] and not retry.accepted_ids and len(calls) == 1
    assert row.targets[0].status == "rejected" and audit.target_rejected == 1
