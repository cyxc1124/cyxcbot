"""Persisted automatic limits apply before handoff, initialization and transport."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_auto import _job_clock, _settings, _stage
from test_push_admin_contract import _api, _onebot, _selection

from shared.db.defaults import utcnow
from shared.db.models import PushDispatchJob
from shared.push import CHANNEL_ONEBOT, outbox
from shared.push.types import ensure_utc

api_env = _api_env


async def _online(env):
    channel = env["ch_svc"]
    await channel.record_channel_disconnected(
        CHANNEL_ONEBOT, still_connected=False, at=utcnow() - timedelta(minutes=10)
    )
    await channel.record_channel_connected(
        CHANNEL_ONEBOT, at=utcnow() - timedelta(minutes=9)
    )
    await _settings(env, 1, limited=False)


async def _pending(env, item_id):
    async with asyncio.timeout(3):
        while (await env["store"].get_item(item_id)).status != "pending":
            await asyncio.sleep(0.02)
    row = await _api(env, f"queue/{item_id}")
    assert row["enqueue_reason"] == "online_timeout"
    assert len(row["records"]) == 1
    assert "时限" in row["records"][0]["reason"]
    return row


async def test_ready_expires_without_waiting_for_predecessor_receipt(
    api_env, monkeypatch
):
    await _online(api_env)
    d = api_env["dispatcher"]
    submitted, resume = asyncio.Event(), asyncio.Event()
    sends = []

    async def send(*, group_id, message):
        sends.append(str(message))
        submitted.set()
        await resume.wait()
        return {"message_id": len(sends)}

    _onebot(api_env, monkeypatch, send)
    # Keep the one-second window intact until the predecessor has actually
    # entered transport and both plans are staged. Then let real timers run.
    now = utcnow()
    started = None

    def clock():
        return now if started is None else now + (utcnow() - started)

    _job_clock(monkeypatch, clock)
    post = replace(_claim_request("10001"), event_time=now - timedelta(seconds=59))
    first = await _stage(api_env, post)
    task = d.start_auto(first)
    try:
        await asyncio.wait_for(submitted.wait(), 5)
        second = await _stage(
            api_env, replace(post, event_type="video", event_id="202")
        )
        assert second.ticket
        started = utcnow()
        # No polling sweep: the READY plan must wake up by itself.
        row = await _pending(api_env, second.item_id)
        await d.reconcile()
        assert (await d.get_batch(first.batch_id)).status == "running"
        async with d.session() as db, db.begin():
            lease = await outbox.renew(db, d._active_batches[first.batch_id].claim)
            assert lease and not lease.permits_send()
            assert not await outbox.take_for_recovery(db, first.batch_id, "reaper")
        await d.start_auto(second)
        assert sends == ["201"]
    finally:
        resume.set()
        await task
    first_row = await _api(api_env, f"queue/{first.item_id}")
    assert first_row["status"] == "completed" and not first_row["enqueue_reason"]
    result = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await d.wait_for_batch(result["batch"]["id"])
    assert sends == ["201", "202"]


@pytest.mark.parametrize(
    ("step", "missed_wakeup"),
    [
        ("_read_plan", False),
        ("plan_epochs", False),
        ("get_item", False),
        ("plan_epochs", True),
    ],
)
async def test_claimed_initialization_does_not_hold_an_expired_plan(
    api_env, monkeypatch, step, missed_wakeup
):
    await _online(api_env)
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    entered, resume = asyncio.Event(), asyncio.Event()
    source = d if step == "_read_plan" else d.store
    read = getattr(source, step)

    async def blocked(*args, **kwargs):
        result = await read(*args, **kwargs)
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return result

    monkeypatch.setattr(source, step, blocked)
    req = _claim_request("10001")
    started = None
    if not missed_wakeup:
        # Start the real one-second deadline only when the claimed read is
        # actually blocked. Setup and claim may be slow on a busy test host.
        now = utcnow()

        def clock():
            return now if started is None else now + (utcnow() - started)

        _job_clock(monkeypatch, clock)

        async def delayed_reaper(*args, **kwargs):
            await resume.wait()

        monkeypatch.setattr(d, "_recover_due", delayed_reaper)
        req = replace(req, event_time=now - timedelta(seconds=59))
    plan = await _stage(api_env, req)
    assert plan.ticket
    task = d.start_auto(plan)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if not missed_wakeup:
            started = utcnow()
        if missed_wakeup:
            async with d.session() as db, db.begin():
                job = await db.get(PushDispatchJob, plan.batch_id)
                job.auto_deadline_at = utcnow()
            async with d.session() as db, db.begin():
                assert not await outbox.renew(
                    db, d._active_batches[plan.batch_id].claim
                )
            await d.reconcile()
        await _pending(api_env, plan.item_id)
        await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        resume.set()
        await task
    assert not handler.sent
    row = await _pending(api_env, plan.item_id)
    async with d.session() as db:
        assert (await db.get(PushDispatchJob, plan.batch_id)).phase == outbox.CLOSED
    result = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await d.wait_for_batch(result["batch"]["id"])
    assert handler.sent == [("201", "10001")]


async def test_real_deadline_before_claim_when_timer_is_missing(api_env):
    await _online(api_env)
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    req = replace(_claim_request("10001"), event_time=utcnow() - timedelta(seconds=59))
    plan = await _stage(api_env, req)
    assert plan.ticket
    d._cancel_deadline(plan.batch_id)
    await asyncio.sleep(
        (req.event_time + timedelta(minutes=1) - utcnow()).total_seconds() + 0.05
    )
    await asyncio.wait_for(d.start_auto(plan), 3)
    row = await _pending(api_env, plan.item_id)
    assert not handler.sent and not row["delivery_attempts"]
    async with d.session() as db:
        assert (await db.get(PushDispatchJob, plan.batch_id)).phase == outbox.CLOSED
    result = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await d.wait_for_batch(result["batch"]["id"])
    assert handler.sent == [("201", "10001")]


async def test_predecessor_can_only_extend_ready_until_utc_limit(api_env, monkeypatch):
    await _online(api_env)
    d = api_env["dispatcher"]
    now = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: now)
    first = await _stage(api_env, _claim_request("10001"))
    async with d.session() as db, db.begin():
        assert await outbox.take_job(
            db, first.batch_id, d._run_id, "worker", ticket=first.ticket
        )
    post = replace(
        _claim_request("10001"), event_id="202", event_time=now - timedelta(seconds=35)
    )
    second = await _stage(api_env, post)
    now += timedelta(seconds=16)
    await d.reconcile()
    async with d.session() as db:
        job = await db.get(PushDispatchJob, second.batch_id)
        assert job.phase == outbox.READY
        assert (
            ensure_utc(job.expires_at)
            == ensure_utc(job.auto_deadline_at)
            == post.event_time + timedelta(minutes=1)
        )
    now += timedelta(seconds=9)
    async with d.session() as db, db.begin():
        assert not await outbox.take_job(
            db, second.batch_id, d._run_id, "late", ticket=second.ticket
        )
    await d.reconcile()
    await _pending(api_env, second.item_id)


@pytest.mark.parametrize("reserved", [False, True])
async def test_unsubmitted_wait_is_cancellable_at_deadline(
    api_env, monkeypatch, reserved
):
    await _online(api_env)
    await _settings(api_env, 0, limited=False)
    d = api_env["dispatcher"]
    entered = asyncio.Event()
    release = asyncio.Event()
    original = d.store.get_claimed_target

    async def hold(item_id, batch_id, target_id, attempt_id=None):
        result = await original(item_id, batch_id, target_id, attempt_id)
        if bool(attempt_id) == reserved and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    calls = []

    async def submit(**kw):
        calls.append(kw["group_id"])
        return {"message_id": 1}

    _onebot(api_env, monkeypatch, submit)
    monkeypatch.setattr(d.store, "get_claimed_target", hold)
    request = replace(
        _claim_request("10001"), event_time=utcnow() - timedelta(minutes=2)
    )
    event = await _stage(api_env, request)
    task = d.start_auto(event)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await _settings(api_env, 1, limited=False)
        await _settings(api_env, 0, limited=False)
        row = await _pending(api_env, event.item_id)
        assert not calls and [a["status"] for a in row["delivery_attempts"]] == (
            ["not_sent"] if reserved else []
        )
        await asyncio.wait_for(asyncio.shield(task), 3)
        decision = await _api(api_env, "queue/release", {"items": [_selection(row)]})
        await asyncio.wait_for(d.wait_for_batch(decision["batch"]["id"]), 3)
        assert calls == [10001]
    finally:
        release.set()
        await task


async def test_last_read_carries_deadline_even_if_notification_lost(
    api_env, monkeypatch
):
    from shared.push import execution

    await _settings(api_env, 0, limited=False)
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    request = _claim_request("10001")
    event = await _stage(api_env, request)
    now = request.event_time
    deadline = now + timedelta(minutes=1)
    monkeypatch.setattr(execution, "utcnow", lambda: now)
    original = d.store.get_claimed_target
    touched = False

    async def delay(item_id, batch_id, target_id, attempt_id=None):
        nonlocal touched, now
        if not touched:
            touched = True
            with monkeypatch.context() as m:
                m.setattr(d, "tighten_deadlines", lambda deadlines: None)
                await _settings(api_env, 1, limited=False)
                await _settings(api_env, 0, limited=False)
        row = await original(item_id, batch_id, target_id, attempt_id)
        if attempt_id and row:
            assert ensure_utc(row.submission_deadline) == deadline
            now = deadline
        return row

    monkeypatch.setattr(d.store, "get_claimed_target", delay)
    await d.start_auto(event)
    assert touched and not handler.sent
    await _pending(api_env, event.item_id)
