"""Queue decisions keep the earliest witnessed stop independently of receipts."""

import asyncio
from datetime import timedelta

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_collection import _online, _stage

from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushDeliveryRecord,
    PushDispatchJob,
    PushPlanTarget,
)
from shared.push import CHANNEL_ONEBOT, TargetSendResult, ensure_utc
from shared.push.settlement import record_stop
from shared.push.settlement_rules import STOP_REASONS


@pytest.mark.parametrize("first", ["channel_lost", "deadline", "aborted"])
async def test_slow_disconnect_and_late_success(platform_env, monkeypatch, first):
    d, handler, _ = await _online(platform_env)
    context = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(d, context, claim_request("10001"))
    bid = plan.batch_id
    entered, resume = asyncio.Event(), asyncio.Event()
    persist = d.channel_service._persist
    times = {}

    async def pause(state):
        entered.set()
        await resume.wait()
        return await persist(state)

    monkeypatch.setattr(d.channel_service, "_persist", pause)

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        if first == "aborted":
            await d.abort_batch(bid, wait_for_completion=False)
        if first == "deadline":
            times[first] = utcnow()
            async with d.session() as db, db.begin():
                (await db.get(PushDispatchJob, bid)).auto_deadline_at = times[first]
            d.tighten_deadlines({bid: times[first]})
        times["channel_lost"] = utcnow()
        loss = asyncio.create_task(
            d.channel_service.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False, at=times["channel_lost"]
            )
        )
        try:
            await entered.wait()
            await d.abort_batch(bid, wait_for_completion=False)
            async with d.session() as db:
                assert (await db.scalar(select(PushPlanTarget))).stop_reason == first
            await on_part_sent(1)
        finally:
            resume.set()
            await loss
        return TargetSendResult(True, part_progress=1, total_parts=1)

    handler.on_send = send
    await asyncio.wait_for(d.start_auto(plan), 5)
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    assert (await d.get_batch(bid)).abort_requested
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        assert member.stop_reason == first
        if first in times:
            assert ensure_utc(member.stopped_at) == times[first]
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"]
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        assert (audit.outcome, audit.reason) == ("success", STOP_REASONS[first])


@pytest.mark.parametrize("action", ["expire", "unsubscribe", "restart"])
async def test_revocation_compares_persisted_deadline_but_boot_does_not(
    platform_env, action
):
    d, _, _ = await _online(platform_env)
    context = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(d, context, claim_request("10001"))
    cutoff = utcnow() - timedelta(seconds=1)
    async with d.session() as db, db.begin():
        (await db.get(PushDispatchJob, plan.batch_id)).auto_deadline_at = cutoff
    if action == "expire":
        assert await d.store.expire_item(plan.item_id, reason="来源结束")
    if action == "unsubscribe":
        async with d.session() as db, db.begin():
            await d.store.revoke_removed(db, "dynamic_monitor", "100", set())
    await d.store.recover_interrupted_items()
    assert await d.store.recover_interrupted_items() == (0, 0)
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        if action == "restart":
            assert member.stop_reason == "interrupted"
        else:
            assert (member.stop_reason, ensure_utc(member.stopped_at)) == (
                "deadline",
                cutoff,
            )


async def test_out_of_order_writes_are_scoped_to_current_owner_and_epoch(platform_env):
    d, _, _ = await _online(platform_env)
    context = await d.begin_collection(
        "dynamic_monitor", "100", ["10001", "OPENID_B"], []
    )
    plan = await _stage(d, context, claim_request("10001", "OPENID_B"))
    epoch = d.channel_service.get_state(CHANNEL_ONEBOT).epoch
    at = utcnow()
    async with d.session() as db, db.begin():
        await record_stop(db, plan.batch_id, "aborted", now=at + timedelta(seconds=1))
        for generation in (epoch - 1, epoch):
            await record_stop(
                db,
                None,
                "channel_lost",
                disconnected=(CHANNEL_ONEBOT, generation),
                now=at - timedelta(seconds=epoch - generation),
            )
    await d.store.recover_interrupted_items()
    async with d.session() as db, db.begin():
        await record_stop(
            db, plan.batch_id, "interrupted", now=at - timedelta(seconds=2)
        )
        members = list(await db.scalars(select(PushPlanTarget)))
        assert sorted((p.stop_reason, ensure_utc(p.stopped_at)) for p in members) == [
            ("aborted", at + timedelta(seconds=1)),
            ("channel_lost", at),
        ]


@pytest.mark.parametrize("first", ["channel_lost", "aborted"])
async def test_policy_tightening_cannot_backdate_stop(platform_env, first):
    from dataclasses import replace

    from shared.push.policy import TIMEOUT_KEY

    d, handler, _ = await _online(platform_env, 10)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(
        d,
        c,
        replace(claim_request("10001"), event_time=utcnow() - timedelta(minutes=2)),
    )
    observed = []

    async def send(*args, can_send, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        if first == "aborted":
            await d.abort_batch(plan.batch_id, wait_for_completion=False)
        else:
            await d.channel_service.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
        async with d.session() as db:
            member = await db.scalar(select(PushPlanTarget))
            observed.append((member.stop_reason, member.stopped_at))
        await platform_env["cfg"].set_settings({TIMEOUT_KEY: "1"})
        await platform_env["cfg"].reload()
        await can_send.not_sent(attempted=True)
        return TargetSendResult(False, error="本段被拒绝")

    handler.on_send = send
    await asyncio.wait_for(d.start_auto(plan), 5)
    await d.reconcile()
    assert await d.store.recover_interrupted_items() == (0, 0)
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        job = await db.get(PushDispatchJob, plan.batch_id)
        assert member.stop_reason == first
        assert observed == [(first, member.stopped_at)]
        assert ensure_utc(job.auto_deadline_at) >= ensure_utc(member.stopped_at)
        assert list(await db.scalars(select(PushAttempt.status))) == ["rejected"]
