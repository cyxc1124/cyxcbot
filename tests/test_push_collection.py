"""Real queue, transaction boundaries, runtime policy and a local test source."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_dispatcher import _FakeHandler, _VirtualClock

from shared.db import defaults
from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDispatchJob, PushTargetClock
from shared.push import CHANNEL_ONEBOT
from shared.push.after_commit import on_commit
from shared.push.policy import TIMEOUT_KEY


class _DispatchClock(_VirtualClock):
    """Drive UTC, rate limits and the registered cutoff without timing DB work."""

    def __init__(self, dispatcher, monkeypatch):
        super().__init__()
        self.start = utcnow()
        self.dispatcher = dispatcher
        self.timers = {}

        def now(tz):
            return self.start.astimezone(tz) + timedelta(seconds=self.now)

        monkeypatch.setattr(defaults, "datetime", SimpleNamespace(now=now))
        monkeypatch.setattr(dispatcher.rate_limiter, "_clock", self)
        monkeypatch.setattr(dispatcher.rate_limiter, "_sleep", self.sleep)
        loop = asyncio.get_running_loop()
        call_later = loop.call_later

        def schedule(delay, callback, *args, **kwargs):
            # Keep all watchdogs and non-dispatch timers on the real loop.
            if callback != dispatcher._deadline_due:
                return call_later(delay, callback, *args, **kwargs)

            def fire(timer):
                if not timer.cancelled():
                    callback(*args)

            timer = loop.create_future()
            timer.add_done_callback(fire)
            self.timers[args[0]] = self.now + delay, timer
            return timer

        monkeypatch.setattr(loop, "call_later", schedule)

    def expire(self, batch_id):
        due, timer = self.timers[batch_id]
        active = self.dispatcher._active_batches[batch_id]
        assert not active.deadline_reached.is_set()
        assert utcnow() < active.auto_deadline_at
        self.now = due
        assert utcnow() == active.auto_deadline_at
        timer.set_result(None)


async def _online(env, minutes=1):
    now = utcnow()
    ch = env["ch_svc"]
    await ch.record_channel_disconnected(
        CHANNEL_ONEBOT, still_connected=False, at=now - timedelta(hours=5)
    )
    await ch.record_channel_connected(CHANNEL_ONEBOT, at=now - timedelta(minutes=10))
    cfg = env["cfg"]
    await cfg.set_settings({TIMEOUT_KEY: str(minutes)})
    await cfg.reload()
    handler = _FakeHandler(active_groups={"100": {"10001", "10002", "OPENID_B"}})
    d = env["dispatcher"]
    d.register_handler("dynamic_monitor", handler)
    return d, handler, now


async def _stage(d, context, req):
    async with d.session() as db, db.begin():
        return await d.stage_event(
            req,
            session=db,
            collection=context,
            auto_targets={(t.target_type, t.target_id) for t in req.targets},
        )


@pytest.mark.parametrize("minutes", [0, 240])
async def test_recovery_pages_and_offline_boundary(platform_env, minutes):
    d, h, now = await _online(platform_env, minutes)
    context = await d.begin_collection("dynamic_monitor", "100", ["0010001"], [])
    for event_id, age in [("1400", 250), ("1750", 20), ("1801", 9)]:
        req = replace(
            claim_request("10001", "10002", event_id=event_id),
            event_time=now - timedelta(minutes=age),
        )
        plan = await _stage(d, context, req)
        row = await d.store.get_item(plan.item_id)
        assert [t.target_id for t in row.targets] == ["10001"]
        if event_id != "1801":
            assert not plan.ticket and row.status == "pending"
        else:
            await d.start_auto(plan)
        assert not (await _stage(d, context, req)).ticket
    assert [(p["event_id"], p["target_id"]) for p in h.sent_log] == [("1801", "10001")]


async def test_old_poll_cannot_borrow_new_connection_or_add_new_member(platform_env):
    d, h, _ = await _online(platform_env)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001", "OPENID_B"], [])
    ch = d.channel_service
    await ch.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    await ch.record_channel_connected(CHANNEL_ONEBOT)
    req = replace(
        claim_request("10001", "10002", "OPENID_B"),
        event_time=utcnow() + timedelta(seconds=1),
    )
    plan = await _stage(d, c, req)
    await d.start_auto(plan)
    assert [(p["target_id"], p["success"]) for p in h.sent_log] == [("OPENID_B", True)]
    row = await d.store.get_item(plan.item_id)
    assert sorted((t.target_id, t.status) for t in row.targets) == [
        ("10001", "pending"),
        ("OPENID_B", "sent"),
    ]
    for context in (None, replace(c, run_id="previous")):
        assert not (
            await _stage(d, context, replace(req, event_id=str(context is None)))
        ).ticket
    with pytest.raises(ValueError):
        await _stage(d, c, replace(req, source_key="200"))


@pytest.mark.parametrize("nested", [False, True])
async def test_rolled_back_ticket_never_arms_new_deadline(platform_env, nested):
    d, h, now = await _online(platform_env)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    req = replace(claim_request("10001"), event_time=now - timedelta(seconds=48))
    async with d.session() as db:
        async with db.begin() as outer:
            tx = await db.begin_nested() if nested else outer
            discarded = await d.stage_event(
                req, session=db, collection=c, auto_targets={("group", "10001")}
            )
            assert discarded.ticket and not d._deadlines
            await tx.rollback()
    assert not d._deadlines and not await d.get_batch(discarded.batch_id)
    req = replace(req, event_time=now - timedelta(seconds=32), event_id="202")
    current = await _stage(d, c, req)
    assert current.ticket and current.ticket != discarded.ticket
    assert d._deadlines[current.batch_id][0] == req.event_time + timedelta(minutes=1)
    if current.batch_id == discarded.batch_id:
        assert d.start_auto(discarded) is None
        d._deadline_due(discarded.batch_id, discarded.ticket)
        assert current.batch_id in d._deadlines
    await d.start_auto(current)
    assert [r["event_id"] for r in h.sent_log] == ["202"]
    assert not d._deadlines


async def test_commit_callbacks_cancelled_savepoints_and_session_reuse(
    isolated_push_db,
):
    session, _ = isolated_push_db
    calls = []
    async with session() as db:
        async with db.begin() as tx:
            async with db.begin_nested():
                on_commit(db, lambda: calls.append("outer rollback"))
            await tx.rollback()
        async with db.begin():
            on_commit(db, lambda: calls.append("one"))
            async with db.begin_nested() as nested:
                on_commit(db, lambda: calls.append("nested rollback"))
                await nested.rollback()
            async with db.begin_nested():
                on_commit(db, lambda: calls.append("two"))
            assert not calls
        assert calls == ["one", "two"]


async def test_lost_timer_reconciles_pending_reservation_without_sending(
    platform_env, monkeypatch
):
    d, h, _ = await _online(platform_env)
    clock = _DispatchClock(d, monkeypatch)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    entered, hold = asyncio.Event(), asyncio.Event()
    read = d.store.get_claimed_target

    async def blocked(item_id, batch_id, target_id, attempt_id=None):
        if attempt_id:
            entered.set()
            await hold.wait()
        return await read(item_id, batch_id, target_id, attempt_id)

    monkeypatch.setattr(d.store, "get_claimed_target", blocked)
    req = replace(claim_request("10001"), event_time=utcnow() - timedelta(seconds=57))
    plan = await _stage(d, c, req)
    work = d.start_auto(plan)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert d._deadlines[plan.batch_id][0] == req.event_time + timedelta(minutes=1)
        old_timer = d._deadlines[plan.batch_id][1]
        d._cancel_deadline(plan.batch_id)
        assert old_timer.cancelled()
        clock.now += 1
        await d.reconcile()
        assert plan.batch_id in d._deadlines
        clock.expire(plan.batch_id)
        await asyncio.wait_for(asyncio.shield(work), 5)
    finally:
        hold.set()
    async with d.session() as db:
        assert (await db.get(PushDispatchJob, plan.batch_id)).phase == "closed"
        assert not await db.scalar(select(PushTargetClock))
        assert set(await db.scalars(select(PushAttempt.status))) <= {"not_sent"}
    item = await d.store.get_item(plan.item_id)
    assert item.status == "pending" and item.enqueue_reason == "online_timeout"
    assert not any(r["success"] for r in h.sent_log)


async def test_stop_delivery_cannot_be_undone_by_new_connection(platform_env):
    d, h, _ = await _online(platform_env)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(d, c, claim_request("10001"))
    d.stop_delivery()
    await d.channel_service.record_channel_connected(CHANNEL_ONEBOT)
    task = d.start_auto(plan)
    if task:
        await task
    await d.shutdown()
    assert not h.sent_log and not d._deadlines
    assert (await d.store.get_item(plan.item_id)).status == "pending"


@pytest.mark.parametrize("reservation", [True, False])
async def test_busy_before_transport_rechecks_without_reposting(
    platform_env, monkeypatch, reservation
):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    d, handler, _ = await _online(platform_env)
    store = d.store
    original = store._read_claimed_target
    calls = []

    async def read(item, batch, target, attempt):
        if bool(attempt) == reservation:
            calls.append(attempt)
            if len(calls) < 3:
                busy = sqlite3.OperationalError("busy")
                busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError("fixture", (), busy)
        return await original(item, batch, target, attempt)

    monkeypatch.setattr(store, "_read_claimed_target", read)
    out = await store.enqueue(claim_request("10001"))
    result = await d.release_items([out.item_id], wait_for_completion=True)
    assert result.batch_status == "completed"
    assert len(calls) == 3 and len(set(calls)) == 1
    assert len(handler.sent_log) == 1
    async with d.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == ["confirmed"]


@pytest.mark.parametrize("receipt", ["confirmed", "rejected", "unknown"])
@pytest.mark.parametrize("recover", [True, False])
async def test_auto_late_receipt_keeps_first_stop(
    platform_env, monkeypatch, receipt, recover
):
    from shared.db.models import PushDeliveryRecord, PushPlanTarget
    from shared.push import TargetSendResult

    d, handler, _ = await _online(platform_env)
    clock = _DispatchClock(d, monkeypatch)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    calls = []

    async def post(item, prepared, target, *, on_part_sent, can_send, **_):
        assert await can_send.before_part()
        assert can_send.take_permit()
        calls.append(target.target_id)
        clock.expire(plan.batch_id)
        await d._active_batches[plan.batch_id].deadline_reached.wait()
        if receipt == "confirmed":
            await on_part_sent(1)
            return TargetSendResult(True, part_progress=1, total_parts=1)
        if receipt == "rejected":
            await can_send.not_sent(attempted=True)
        return TargetSendResult(
            False, error="拒绝" if receipt == "rejected" else "待核实"
        )

    handler.on_send = post
    req = replace(claim_request("10001"), event_time=utcnow() - timedelta(seconds=58))
    plan = await _stage(d, c, req)
    writes = []

    async def blocked(entry, **_):
        writes.append(entry.queue_item_id)
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as m:
        if recover:
            m.setattr(d.store, "record_delivery", blocked)
        await asyncio.wait_for(d.start_auto(plan), 7)
    assert writes == ([plan.item_id] * 3 if recover else [])
    await d.reconcile()
    await d.store.recover_interrupted_items()
    assert await d.store.recover_interrupted_items() == (0, 0)
    async with d.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == [receipt]
        [member] = list(await db.scalars(select(PushPlanTarget)))
        assert member.stop_reason == "deadline" and member.stopped_at
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        assert audit.target_succeeded == int(receipt == "confirmed")
    assert calls == ["10001"]
    row = await d.store.get_item(plan.item_id)
    assert (
        row.targets[0].status
        == {"confirmed": "sent", "rejected": "failed", "unknown": "uncertain"}[receipt]
    )
    if receipt != "confirmed":
        assert row.status == "pending" and row.enqueue_reason == "online_timeout"


async def test_automatic_wait_reacts_to_runtime_relaxation_on_both_channels(
    platform_env,
):
    from time import monotonic

    from shared.push import TargetSendResult
    from shared.push.policy import FIELDS

    d, handler, _ = await _online(platform_env)
    cfg = platform_env["cfg"]

    async def limit(seconds):
        await cfg.set_settings({FIELDS[0]: str(seconds), FIELDS[1]: "true"})
        await cfg.reload()

    await limit(1)
    context = await d.begin_collection(
        "dynamic_monitor", "100", ["10001", "OPENID_B"], []
    )
    submitted = []

    async def post(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if not await can_send.before_part() or not can_send.take_permit():
            return TargetSendResult(False, actually_attempted=False)
        submitted.append((target.target_id, monotonic()))
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    handler.on_send = post
    first, second = [
        await _stage(d, context, claim_request("10001", "OPENID_B", event_id=key))
        for key in ("401", "402")
    ]
    assert first.interval_seconds == second.interval_seconds == 1
    await d.start_auto(first)
    assert len(submitted) == 2
    await limit(90)
    waiting = d.start_auto(second)
    await asyncio.sleep(1.1)
    assert len(submitted) == 2 and not waiting.done()
    await limit(1)
    await asyncio.wait_for(waiting, 5)
    for target in ("10001", "OPENID_B"):
        a, b = [stamp for name, stamp in submitted if name == target]
        assert b - a >= 1
    assert (await d.get_batch(second.batch_id)).status == "completed"
