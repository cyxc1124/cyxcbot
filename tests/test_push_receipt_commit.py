"""COMMIT acknowledgement loss never authorizes another transport request."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_collection import _online
from test_push_dispatcher import _FakeHandler
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_maintenance import request
from test_push_receipts import GROUP, start
from test_push_transport_gateway import qq as qq

from shared.db.models import PushAttempt, PushDeliveryRecord, PushTargetClock
from shared.push import PushQueueStore, TargetSendResult, execution
from shared.push.outbox import executing
from shared.push.receipts import recorded_receipt


@pytest.mark.parametrize("after", [False, True], ids=["rolled_back", "committed"])
@pytest.mark.parametrize(
    "result", ["confirmed", "rejected", "unknown", "not_sent", "missing"]
)
async def test_reconcile_receipt_transaction(platform_env, monkeypatch, result, after):
    dispatcher, handler, _ = await _online(platform_env)
    store = dispatcher.store
    transaction = store.worker_transaction
    failures = []
    posts = []

    @asynccontextmanager
    async def fail_once(db):
        async with transaction(db):
            yield
            if not failures and not after:
                failures.append("before")
                raise ConnectionError("rolled back")
        if not failures and after:
            failures.append("after")
            raise ConnectionError("lost acknowledgement")

    async def send(item, prepared, target, *, on_part_sent, can_send, **kwargs):
        if result != "missing":
            assert await can_send.before_part()
            if result != "not_sent":
                assert can_send.take_permit()
                posts.append(item.id)
        monkeypatch.setattr(store, "worker_transaction", fail_once)
        if result in ("missing", "confirmed"):
            await on_part_sent(1)
        elif result == "rejected":
            can_send.remember_rejection("永久拒绝")
            await can_send.not_sent(attempted=True)
            return TargetSendResult(False, terminal_rejected=True, error="永久拒绝")
        elif result == "not_sent":
            await can_send.not_sent()
        return TargetSendResult(result == "confirmed", actually_attempted=bool(posts))

    handler.on_send = send
    item = (await store.enqueue(claim_request("10001"))).item_id
    batch = await dispatcher.release_items(
        [item], interval_seconds=1, wait_for_completion=True
    )
    assert failures == (["after"] if after else ["before"])
    assert batch.batch_status != "running"
    await dispatcher.reconcile()
    assert await store.recover_interrupted_items() == (0, 0)
    row = await store.get_item(item)
    async with dispatcher.session() as db:
        [attempt] = list(await db.scalars(select(PushAttempt)))
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        clock = await db.scalar(select(PushTargetClock))
    assert attempt.status == result
    assert posts == ([item] if result in ("confirmed", "rejected", "unknown") else [])
    assert bool(clock) == bool(posts)
    assert audit.target_succeeded == int(result == "confirmed")
    assert audit.target_rejected == int(result == "rejected")
    if posts:
        assert (
            row.targets[0].status
            == {"confirmed": "sent", "rejected": "rejected", "unknown": "uncertain"}[
                result
            ]
        )
        assert not (
            await dispatcher.release_items([item], wait_for_completion=True)
        ).accepted_ids


async def test_receipt_proof_requires_same_current_attempt(isolated_push_db):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item = (await store.enqueue(request("proof", GROUP))).item_id
    worker, tid, epoch = await start(session, store, item)
    batch = worker.batch_id
    with executing(worker):
        attempt = await store.reserve_part(batch, tid, 0, epoch, part_key="body:0")
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=batch,
            attempt_id=attempt,
            part_progress=0,
            receipt="rejected",
        )
        async with session() as db:
            assert await recorded_receipt(db, batch, tid, attempt, "body:0", "rejected")
            assert not await recorded_receipt(
                db, batch, tid, attempt, "body:1", "rejected"
            )
            assert not await recorded_receipt(
                db, batch, tid, attempt, "body:0", "confirmed"
            )
        next_attempt = await store.reserve_part(batch, tid, 0, epoch, part_key="body:0")
        assert next_attempt and next_attempt != attempt
        await store.update_target_progress(
            item,
            "group",
            GROUP,
            batch_id=batch,
            attempt_id=next_attempt,
            part_progress=0,
            receipt="rejected",
        )
        async with session() as db:
            assert not await recorded_receipt(
                db, batch, tid, attempt, "body:0", "rejected"
            )
            assert await recorded_receipt(
                db, batch, tid, next_attempt, "body:0", "rejected"
            )
    async with session() as db:
        assert not await recorded_receipt(
            db, batch, tid, next_attempt, "body:0", "rejected"
        )


@pytest.mark.parametrize(
    "pause,rollbacks",
    [("write", 0), ("backoff", 1), ("write", 1), ("backoff", 2), ("write", 2)],
)
async def test_shutdown_while_recording_unknown(
    dispatcher_env, monkeypatch, pause, rollbacks
):
    """Exercise shutdown during a write or its retry delay on both databases."""
    store, dispatcher, _, channels, _ = dispatcher_env
    reached = asyncio.Event()
    posts = []
    failed = []

    async def submit(item, prepared, target, *, can_send, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        posts.append(item.id)
        return TargetSendResult(False, error="未收到回执")

    handler = _FakeHandler(active_groups={"100": {"10001"}}, on_send=submit)
    dispatcher.register_handler("dynamic_monitor", handler)
    item = (await store.enqueue(claim_request("10001"))).item_id

    async def stall(stage):
        if stage == pause and len(failed) == rollbacks:
            reached.set()
            await asyncio.Event().wait()

    async def backoff(delay):
        await stall("backoff")
        await asyncio.sleep(delay)

    record = store.mark_target_outcome

    async def save(*args, **kwargs):
        await record(*args, **kwargs)
        if kwargs["status"] == "uncertain":
            await stall("write")
            if len(failed) < rollbacks:
                failed.append(kwargs["attempt_id"])
                raise ConnectionError("force rollback while saving an unknown outcome")

    with monkeypatch.context() as patch:
        timers = SimpleNamespace(**vars(asyncio))
        timers.sleep = backoff
        patch.setattr(execution, "asyncio", timers)
        patch.setattr(store, "mark_target_outcome", save)
        batch = await dispatcher.release_items([item], interval_seconds=15)
        await asyncio.wait_for(reached.wait(), 3)
        await dispatcher.shutdown(timeout=0.1)

    await channels.record_process_startup()
    assert await store.recover_interrupted_items() == (0, 0)
    target = (await store.get_item(item)).targets[0]
    assert target.status == "uncertain"
    assert target.owner_batch_id is target.in_flight_part is None
    async with dispatcher.session() as db:
        [attempt] = list(await db.scalars(select(PushAttempt)))
        [clock] = list(await db.scalars(select(PushTargetClock)))
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        assert (attempt.batch_id, attempt.status) == (batch.batch_id, "unknown")
        assert posts == [item] and failed == [attempt.id] * rollbacks
        assert clock.manual_deadline - clock.last_sent_at >= timedelta(seconds=15)
        assert audit.batch_id == batch.batch_id and not audit.target_succeeded


@pytest.mark.parametrize("lose_reply", [True, False])
async def test_shutdown_after_terminal_qq_commit(
    platform_env, qq, monkeypatch, lose_reply
):
    from nonebot.adapters.onebot.v11 import Message

    from shared.adapter import outbound
    from shared.push import CHANNEL_OFFICIAL_QQ, CHANNEL_ONEBOT, PushDispatcher

    d, handler, _ = await _online(platform_env)
    _, bots, _, posts, replies = qq
    bots.pop()
    replies.append((400, {"code": 40054013, "message": "用户拒收消息"}))
    transaction = d.store.worker_transaction
    committed = asyncio.Event()
    resume = asyncio.Event()

    @asynccontextmanager
    async def delayed_commit(db):
        async with transaction(db):
            yield
        if not committed.is_set() and posts:
            committed.set()
            await resume.wait()
            if lose_reply:
                raise ConnectionError("lost committed transaction reply")

    monkeypatch.setattr(d.store, "worker_transaction", delayed_commit)

    async def send(item, prepared, target, *, on_part_sent, can_send, **kwargs):
        await outbound.send_group(
            target.target_id,
            Message(item.event_id),
            on_part_sent=on_part_sent,
            can_send=can_send,
        )
        return TargetSendResult(True)

    handler.on_send = send
    item = (await d.store.enqueue(claim_request("OPENID_B"))).item_id
    await d.release_items([item], interval_seconds=1)
    await asyncio.wait_for(committed.wait(), 5)
    try:
        assert (await d.store.get_item(item)).targets[0].status == "rejected"
    finally:
        asyncio.get_running_loop().call_later(0.25, resume.set)
        await d.shutdown(timeout=0.1)
    channels = d.channel_service
    await channels.record_process_startup()
    for ch in (CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ):
        await channels.record_channel_connected(ch)
    restarted = PushDispatcher(store=d.store, channel_service=channels)
    restarted.register_handler("dynamic_monitor", handler)
    try:
        await restarted.reconcile()
        await d.store.recover_interrupted_items()
        assert await d.store.recover_interrupted_items() == (0, 0)
        assert not (await restarted.release_items([item])).accepted_ids
        async with d.session() as db:
            assert list(await db.scalars(select(PushAttempt.status))) == ["rejected"]
            [audit] = list(await db.scalars(select(PushDeliveryRecord)))
            assert audit.target_rejected == 1 and not audit.target_failed
            assert await db.scalar(select(PushTargetClock.last_sent_at))
        assert len(posts) == 1
    finally:
        await restarted.shutdown()
