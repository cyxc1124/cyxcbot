"""A definitive source response belongs to its registration, event and execution."""

import asyncio
from dataclasses import replace

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_collection import _online, _stage

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDeliveryRecord, PushPlanTarget
from shared.push import (
    CHANNEL_ONEBOT,
    PlannedTarget,
    ReleaseValidationResult,
    TargetSendResult,
    ensure_utc,
)
from shared.push.after_commit import on_commit
from shared.push.outbox import retire_claim, take_for_recovery
from shared.push.permit import SubmissionPermit, pending_expiry


@pytest.mark.parametrize("check", [1, 2, 3])
@pytest.mark.parametrize("later", ["abort", "disconnect"])
async def test_expiry_time_precedes_sql_and_later_stops(
    platform_env, monkeypatch, check, later
):
    d, handler, _ = await _online(platform_env)
    context = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(d, context, claim_request("10001"))
    queued, resume = asyncio.Event(), asyncio.Event()
    expire = d.store.expire_item
    checks, times = [], {}

    async def validate(item):
        checks.append(item.id)
        if len(checks) == check:
            times["returned"] = utcnow()
            return ReleaseValidationResult("expired", "来源已结束")
        return ReleaseValidationResult("valid")

    async def delayed(*args, **kwargs):
        times["queued"] = utcnow()
        queued.set()
        await resume.wait()
        return await expire(*args, **kwargs)

    handler.validation_fn = validate
    monkeypatch.setattr(d.store, "expire_item", delayed)
    work = d.start_auto(plan)
    try:
        await asyncio.wait_for(queued.wait(), 5)
        if later == "abort":
            await d.abort_batch(plan.batch_id, wait_for_completion=False)
        else:
            await d.channel_service.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
    finally:
        resume.set()
        await asyncio.wait_for(work, 5)
    if later == "disconnect":
        await d.channel_service.record_channel_connected(CHANNEL_ONEBOT)
    await d.reconcile()
    for _ in range(2):
        assert await d.store.recover_interrupted_items() == (0, 0)
    assert (await d.store.get_item(plan.item_id)).status == "expired"
    assert not (await d.release_items([plan.item_id])).accepted_ids
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        assert member.stop_reason == "source_expired"
        assert times["returned"] <= ensure_utc(member.stopped_at) <= times["queued"]
        assert list(await db.scalars(select(PushAttempt.status))) == (
            ["not_sent"] if check == 3 else []
        )


async def _pin(d, group, number=1):
    request = replace(
        claim_request(group),
        event_type="pinned",
        pin_round=number,
        payload={"body": group},
        subscription_scope={"group:10001": "", "group:OPENID_B": ""},
    )
    return (await d.store.enqueue(request, reopen_terminal=True)).item_id


@pytest.mark.parametrize("handed_off", [False, True])
async def test_pin_expiry_fences_other_body_before_sql_but_keeps_receipt(
    platform_env, monkeypatch, handed_off
):
    d, handler, _ = await _online(platform_env)
    first, second = await _pin(d, "10001"), await _pin(d, "OPENID_B")
    assert first and second and first != second
    ready, queued, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checked, committed = asyncio.Event(), asyncio.Event()
    expire = d.store.expire_item
    permits = []

    async def validate(item):
        if item.id == first:
            await ready.wait()
            return ReleaseValidationResult("expired", "已取消置顶")
        return ReleaseValidationResult("valid")

    async def delayed(*args, **kwargs):
        queued.set()
        await resume.wait()
        on_commit(kwargs["session"], committed.set)
        return await expire(*args, **kwargs)

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        if handed_off:
            permits.append(can_send.take_permit())
        ready.set()
        await queued.wait()
        if not handed_off:
            permits.append(can_send.take_permit())
        checked.set()
        await committed.wait()
        if handed_off:
            await on_part_sent(1)
        return TargetSendResult(handed_off, actually_attempted=handed_off)

    handler.validation_fn = validate
    handler.on_send = send
    monkeypatch.setattr(d.store, "expire_item", delayed)
    batch = await d.release_items([first, second], interval_seconds=1)
    try:
        await asyncio.wait_for(checked.wait(), 5)
        await d.channel_service.record_channel_disconnected(
            CHANNEL_ONEBOT, still_connected=False
        )
    finally:
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(batch.batch_id), 5)
    assert committed.is_set() and permits == [handed_off]
    for item_id in (first, second):
        assert (await d.store.get_item(item_id)).status == "expired"
    async with d.session() as db:
        assert list(await db.scalars(select(PushPlanTarget.stop_reason))) == [
            "source_expired",
            "source_expired",
        ]
        assert list(await db.scalars(select(PushAttempt.status))) == [
            "confirmed" if handed_off else "not_sent"
        ]
    target = (await d.store.get_item(second)).targets[0]
    assert (target.status == "sent") == handed_off
    assert target.owner_batch_id is None and target.in_flight_part is None


@pytest.mark.parametrize("later", ["rollback", "replace", "takeover", "new_round"])
async def test_retired_observer_cannot_close_a_new_round_or_claim(
    platform_env, monkeypatch, later
):
    d, handler, _ = await _online(platform_env)
    item_id = await _pin(d, "10001")
    queued, resume = asyncio.Event(), asyncio.Event()
    expire = d.store.expire_item
    writes = []

    async def validate(item):
        return ReleaseValidationResult("expired", "旧处理器的结论")

    async def delayed(*args, **kwargs):
        queued.set()
        await resume.wait()
        result = await expire(*args, **kwargs)
        writes.append(result)
        if later == "rollback":
            raise RuntimeError("失效事务回滚")
        if later == "replace":
            d.unregister_handler("dynamic_monitor")
            d.register_handler("dynamic_monitor", handler)
        return result

    handler.validation_fn = validate
    monkeypatch.setattr(d.store, "expire_item", delayed)
    batch = await d.release_items([item_id])
    recovery = None
    try:
        await asyncio.wait_for(queued.wait(), 5)
        if later == "takeover":
            async with d.session() as db, db.begin():
                await retire_claim(db, d._active_batches[batch.batch_id].claim)
                recovery = await take_for_recovery(db, batch.batch_id, "other")
                assert recovery is not None
        if later == "new_round":
            assert await expire(item_id, reason="旧置顶已取消")
            fresh = await _pin(d, "10001", 2)
            assert fresh and fresh != item_id
            item_id = fresh
            row = await d.store.get_item(fresh)
            permit = SubmissionPermit(0, row, row.targets[0], 1, watch_policy=False)
            assert not permit.waiting
    finally:
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(batch.batch_id), 5)
    if recovery:
        await d.store.recover_interrupted_items(
            batch_id=batch.batch_id, claim_token=recovery.token
        )
    assert writes == [later in {"rollback", "replace"}]
    assert (await d.store.get_item(item_id)).status == "pending"
    async with d.session() as db:
        assert not await db.scalar(
            select(PushDeliveryRecord).where(
                PushDeliveryRecord.reason == "旧处理器的结论",
                PushDeliveryRecord.outcome == "expired",
            )
        )
    handler.validation_fn = None
    retry = await d.release_items([item_id], wait_for_completion=True)
    assert retry.batch_status == "completed"
    assert len(handler.sent_log) == 1


@pytest.mark.parametrize("lookup_error", [False, True])
async def test_roster_before_render_stops_only_confirmed_absences(
    platform_env, lookup_error
):
    d, handler, _ = await _online(platform_env)
    request = claim_request("10001", "OPENID_B")
    request.targets.append(PlannedTarget("user", "10001"))
    item_id = (await d.store.enqueue(request)).item_id
    original = handler.get_active_targets
    render = handler.prepare_message
    observed = []

    async def lookup(key):
        if not observed:
            observed.append(utcnow())
            if lookup_error:
                raise TimeoutError
            return {"OPENID_B"}, set()
        return await original(key)

    async def prepare(*args, **kwargs):
        async with d.session() as db:
            stops = list(
                await db.scalars(
                    select(PushPlanTarget).where(
                        PushPlanTarget.stop_reason == "unsubscribed"
                    )
                )
            )
        observed.append([ensure_utc(m.stopped_at) for m in stops])
        return await render(*args, **kwargs)

    handler.active_users["100"] = {"10001"}
    handler.get_active_targets = lookup
    handler.prepare_message = prepare
    await d.release_items([item_id], wait_for_completion=True)
    if lookup_error:
        assert len(observed) == 1 and not handler.sent_log
        row = await d.store.get_item(item_id)
        assert all(t.status != "unsubscribed" for t in row.targets)
        handler.prepare_message = render
        await d.release_items([item_id], wait_for_completion=True)
        assert len(handler.sent_log) == 3
    else:
        assert len(observed[1]) == 2 and len(set(observed[1])) == 1
        assert observed[1][0] >= observed[0]
        assert [m["target_id"] for m in handler.sent_log] == ["OPENID_B"]
        assert not (await d.release_items([item_id])).accepted_ids


@pytest.mark.parametrize("live", [False, True])
async def test_pending_expiry_uses_the_event_namespace(platform_env, live):
    d, _, _ = await _online(platform_env)
    row = await d.store.get_item(
        (await d.store.enqueue(claim_request("10001"))).item_id
    )
    if live:
        row.source_plugin, row.event_type, row.event_id = (
            "live_monitor",
            "live_start",
            "100:201",
        )
    sibling = replace(
        claim_request("10001"),
        source_plugin=row.source_plugin,
        source_key="0100" if live else row.source_key,
        event_type="live_start" if live else "video",
        event_id="00100:201" if live else "201",
    )
    permit = SubmissionPermit(1, row, row.targets[0], 1, watch_policy=False)
    await permit.begin()
    for other in (
        replace(sibling, event_id="202"),
        replace(sibling, event_type="live_end" if live else "pinned"),
    ):
        with pending_expiry(other):
            assert not permit.waiting and permit.valid(1)
    with pending_expiry(sibling):
        assert permit.waiting and not permit.valid(1)
    assert not permit.waiting and not permit.valid(1)
    await permit.begin()
    assert permit.take(1)


@pytest.mark.parametrize("stage", [2, 3, 4])
async def test_roster_return_cannot_be_discarded_by_disconnect(platform_env, stage):
    d, handler, _ = await _online(platform_env)
    item_id = (await d.store.enqueue(claim_request("10001"))).item_id
    checks, losses = [], []

    async def lookup(key):
        checks.append(utcnow())
        if len(checks) == stage:
            losses.append(
                asyncio.create_task(
                    d.channel_service.record_channel_disconnected(
                        CHANNEL_ONEBOT, still_connected=False
                    )
                )
            )
            return set(), set()
        return {"10001"}, set()

    handler.get_active_targets = lookup
    await d.release_items([item_id], wait_for_completion=True)
    await asyncio.gather(*losses)
    assert len(losses) == 1
    await d.channel_service.record_channel_connected(CHANNEL_ONEBOT)
    async with d.session() as db:
        member = await db.scalar(select(PushPlanTarget))
        assert member.stop_reason == "unsubscribed"
        assert list(await db.scalars(select(PushAttempt.status))) == (
            ["not_sent"] if stage == 4 else []
        )
    assert not (await d.release_items([item_id])).accepted_ids


@pytest.mark.parametrize("result", ["not_sent", "confirmed", "rejected"])
@pytest.mark.parametrize("separate", [False, True])
async def test_late_roster_covers_the_other_channel_and_preserves_receipts(
    platform_env, monkeypatch, result, separate
):
    d, handler, _ = await _online(platform_env)
    handoff = result != "not_sent"
    if separate:
        ids = [await _pin(d, "10001"), await _pin(d, "OPENID_B")]
    else:
        ids = [(await d.store.enqueue(claim_request("10001", "OPENID_B"))).item_id]
    reserved, writing, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    rejected = asyncio.Event()
    accepted, writes = [], []
    mark = d.store.mark_target_outcome

    async def lookup(key):
        if reserved.is_set() and not writing.is_set():
            return {"10001"}, set()
        return {"10001", "OPENID_B"}, set()

    async def persist(*args, **kwargs):
        if kwargs["status"] == "unsubscribed":
            writes.append(kwargs["observed_at"])
            writing.set()
            if result == "rejected":
                await rejected.wait()
            on_commit(kwargs["session"], done.set)
        await mark(*args, **kwargs)

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        if target.target_id == "OPENID_B":
            if handoff:
                accepted.append(can_send.take_permit())
            reserved.set()
            await writing.wait()
            if result == "rejected":
                can_send.remember_terminal_rejection("明确拒绝")
                await can_send.not_sent(attempted=True)
                rejected.set()
                return TargetSendResult(False, terminal_rejected=True)
            if not handoff:
                accepted.append(can_send.take_permit())
            await done.wait()
            if not handoff:
                return TargetSendResult(False, actually_attempted=False)
        else:
            assert can_send.take_permit()
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    monkeypatch.setattr(d.store, "mark_target_outcome", persist)
    handler.get_active_targets, handler.on_send = lookup, send
    async with d.rate_limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "10001", mode="manual", session=d.session
    ):
        batch = await d.release_items(ids, interval_seconds=1)
        await asyncio.wait_for(reserved.wait(), 5)
    await asyncio.wait_for(d.wait_for_batch(batch.batch_id), 5)
    assert accepted == [handoff]
    row = await d.store.get_item(ids[-1])
    target = next(t for t in row.targets if t.target_id == "OPENID_B")
    assert (
        target.status
        == {
            "confirmed": "sent",
            "rejected": "rejected",
            "not_sent": "unsubscribed",
        }[result]
    )
    assert target.in_flight_part is None and target.owner_batch_id is None
    async with d.session() as db:
        member = await db.get(PushPlanTarget, (batch.batch_id, target.id))
        assert member.stop_reason == "unsubscribed"
        assert writes == [ensure_utc(member.stopped_at)]
        assert sorted(await db.scalars(select(PushAttempt.status))) == [
            "confirmed",
            result,
        ]


async def test_one_roster_retires_each_missing_plan_member_once(
    platform_env, monkeypatch
):
    d, handler, _ = await _online(platform_env)
    ids = []
    for index in range(4):
        request = claim_request("OPENID_B" if index else "10001", event_id=str(index))
        ids.append((await d.store.enqueue(request)).item_id)
    writes = []
    persist = d.store.unsubscribe_members

    async def retire(db, batch_id, targets, *args):
        writes.append({t.item_id for t in targets})
        await persist(db, batch_id, targets, *args)

    async def lookup(key):
        return ({"10001", "OPENID_B"} if writes else {"10001"}), set()

    monkeypatch.setattr(d.store, "unsubscribe_members", retire)
    handler.get_active_targets = lookup
    await d.release_items(ids, interval_seconds=1, wait_for_completion=True)
    assert writes == [set(ids[1:])]
    assert [m["target_id"] for m in handler.sent_log] == ["10001"]
    for item_id in ids[1:]:
        assert (await d.store.get_item(item_id)).targets[0].status == "unsubscribed"
    # A later approval for another event retains its own eligibility.
    later = (await d.store.enqueue(claim_request("OPENID_B", event_id="205"))).item_id
    await d.release_items([later], wait_for_completion=True)
    assert [m["target_id"] for m in handler.sent_log] == ["10001", "OPENID_B"]


async def test_roster_change_during_settlement_recomputes_only_the_audit(
    platform_env, monkeypatch
):
    from shared.push import execution

    d, handler, _ = await _online(platform_env)
    first = (await d.store.enqueue(claim_request("OPENID_B"))).item_id
    other = (await d.store.enqueue(claim_request("10001", event_id="202"))).item_id
    ready, settling, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    settle = execution.settle_execution
    persist = d.store.unsubscribe_members

    async def validate(item):
        if item.id == first:
            await ready.wait()
            return ReleaseValidationResult("unverifiable", "暂时查不到")
        ready.set()
        await settling.wait()
        return ReleaseValidationResult("valid")

    async def pause(store, db, batch, item_id, *args, **kwargs):
        result = await settle(store, db, batch, item_id, *args, **kwargs)
        if item_id == first and not settling.is_set():
            settling.set()
            await observed.wait()
        return result

    async def lookup(key):
        return ({"10001"} if settling.is_set() else {"10001", "OPENID_B"}), set()

    async def retire(*args):
        observed.set()
        await persist(*args)

    monkeypatch.setattr(execution, "settle_execution", pause)
    monkeypatch.setattr(d.store, "unsubscribe_members", retire)
    handler.get_active_targets, handler.validation_fn = lookup, validate
    async with asyncio.timeout(6):
        await d.release_items(
            [first, other], interval_seconds=1, wait_for_completion=True
        )
    assert observed.is_set()
    assert [m["target_id"] for m in handler.sent_log] == ["10001"]
    target = (await d.store.get_item(first)).targets[0]
    assert target.status == "unsubscribed" and target.owner_batch_id is None
    assert not (await d.release_items([first])).accepted_ids
    async with d.session() as db:
        assert len(list(await db.scalars(select(PushDeliveryRecord)))) == 2
