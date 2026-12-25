"""The last local permit and the transport receipt are different facts."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from nonebot.drivers import Response
from sqlalchemy import event, select, text
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_sdk_hooks import _http_bot
from test_push_transport import _dispatch_text

from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushTargetClock
from shared.push import outbox
from shared.push.permit import LocalReservation


@pytest.mark.parametrize("submitted", [False, True])
async def test_lease_lost_at_transport_boundary(dispatcher_env, monkeypatch, submitted):
    store, dispatcher, _, _, _ = dispatcher_env
    posts = []
    bot = _http_bot(monkeypatch, posts)
    read = store.get_claimed_target
    request = bot.adapter.driver.request.side_effect
    now = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: now)

    async def expire():
        nonlocal now
        now += outbox.LEASE
        await dispatcher.reconcile()

    async def check(*args):
        result = await read(*args)
        if len(args) == 4 and not submitted:
            await expire()
        return result

    async def post(req):
        result = await request(req)
        await expire()
        return result

    monkeypatch.setattr(store, "get_claimed_target", check)
    bot.adapter.driver.request.side_effect = post
    target = await _dispatch_text(dispatcher_env, "group", "10001")
    assert len(posts) == int(submitted)
    assert target.status == ("uncertain" if submitted else "pending")
    assert target.owner_batch_id is target.in_flight_part is None
    async with dispatcher.session() as db:
        attempt = (await db.scalars(select(PushAttempt))).one()
        assert attempt.status == ("unknown" if submitted else "not_sent")
        assert (await db.scalar(select(PushTargetClock)) is not None) == submitted
    assert await store.recover_interrupted_items() == (0, 0)


@pytest.mark.parametrize("mismatch", [None, "token", "attempt", "restart"])
async def test_cancelled_cleanup_requires_exact_local_evidence(
    dispatcher_env, monkeypatch, mismatch
):
    store, dispatcher, limiter, _, _ = dispatcher_env
    posts = []
    _http_bot(monkeypatch, posts)
    read = store.get_claimed_target

    async def check(*args):
        result = await read(*args)
        if len(args) == 4:
            raise asyncio.CancelledError
        return result

    async def cancelled(*args, **kwargs):
        assert kwargs["receipt"] == "not_sent"
        raise asyncio.CancelledError

    monkeypatch.setattr(store, "get_claimed_target", check)
    monkeypatch.setattr(store, "update_target_progress", cancelled)
    original = await _dispatch_text(dispatcher_env, "group", "10001")
    assert not posts
    assert limiter.last_sent_at("onebot", "group", "10001") is None

    async with dispatcher.session() as db, db.begin():
        attempt = (await db.scalars(select(PushAttempt))).one()
        assert attempt.status == "reserved"
        reservation = LocalReservation(
            attempt.batch_id, attempt.target_pk, attempt.claim_token, attempt.id
        )
        assert reservation.pending()
        if mismatch == "token":
            attempt.claim_token = "another-claim"
        elif mismatch == "attempt":
            attempt.id += 1
        elif mismatch == "restart":
            reservation.forget()

    # A failed sweep must not discard the only proof before the next try.
    async with dispatcher.session() as db:
        await store.recover_interrupted_items(session=db)
        await db.rollback()
        async with db.begin():
            assert await db.scalar(select(PushAttempt.status)) == "reserved"
        await db.execute(text("BEGIN IMMEDIATE"))
        async with db.begin_nested():
            await store.recover_interrupted_items(session=db)
        assert reservation.pending() == (mismatch != "restart")
        await db.rollback()
        assert await db.scalar(select(PushAttempt.status)) == "reserved"
    assert reservation.pending() == (mismatch != "restart")
    await store.recover_interrupted_items()
    assert not reservation.pending()
    assert await store.recover_interrupted_items() == (0, 0)
    target = (await store.get_item(original.item_id)).targets[0]
    assert target.status == ("uncertain" if mismatch else "pending")
    assert target.owner_batch_id is target.in_flight_part is None
    async with dispatcher.session() as db:
        attempt = (await db.scalars(select(PushAttempt))).one()
        assert attempt.status == ("unknown" if mismatch else "not_sent")
        assert (await db.scalar(select(PushTargetClock)) is not None) == bool(mismatch)


async def test_rejection_survives_clock_failure(dispatcher_env, monkeypatch):
    store, dispatcher, _, _, _ = dispatcher_env
    posts, failures = [], []
    bot = _http_bot(monkeypatch, posts)

    async def reject(req):
        posts.append(req.url.path)
        return Response(200, content=b'{"status":"failed","retcode":100,"data":null}')

    bot.adapter.driver.request.side_effect = reject
    async with dispatcher.session() as db:
        engine = db.get_bind()

    def fail_clock(conn, cursor, sql, *_):
        if sql.startswith(f"INSERT INTO {PushTargetClock.__tablename__} "):
            failures.append(sql)
            raise RuntimeError("clock unavailable")

    event.listen(engine, "before_cursor_execute", fail_clock)
    try:
        target = await _dispatch_text(dispatcher_env, "group", "10001")
    finally:
        event.remove(engine, "before_cursor_execute", fail_clock)
    assert len(failures) == 3
    assert target.part_progress == target.in_flight_part == 0
    async with dispatcher.session() as db:
        assert await db.scalar(select(PushAttempt.status)) == "rejected"
        assert await db.scalar(select(PushTargetClock)) is None
    await dispatcher.reconcile()
    assert await store.recover_interrupted_items() == (0, 0)
    target = (await store.get_item(target.item_id)).targets[0]
    assert target.status == "failed" and target.part_progress == 0
    assert target.owner_batch_id is target.in_flight_part is None
    async with dispatcher.session() as db:
        timer = (await db.scalars(select(PushTargetClock))).one()
        assert timer.manual_deadline - timer.last_sent_at == timedelta(seconds=15)
        assert (await db.scalars(select(PushAttempt.status))).all() == ["rejected"]
    assert posts == ["/send_group_msg"]


async def test_shutdown_cancels_queued_sqlite_cleanup(dispatcher_env, monkeypatch):
    store, dispatcher, limiter, channels, _ = dispatcher_env
    posts, entered = [], asyncio.Event()
    _http_bot(monkeypatch, posts)
    read = store.get_claimed_target

    async def check(*args):
        result = await read(*args)
        if len(args) == 4:
            entered.set()
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(store, "get_claimed_target", check)
    async with dispatcher.session() as db:
        database = db.get_bind().url.database
    sending = asyncio.create_task(_dispatch_text(dispatcher_env, "group", "10001"))
    await asyncio.wait_for(entered.wait(), 2)
    channels.begin_shutdown()
    with closing(sqlite3.connect(database, autocommit=True)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        stopping = asyncio.create_task(dispatcher.shutdown(timeout=0.1))
        try:
            await asyncio.sleep(0.3)
        finally:
            writer.execute("ROLLBACK")
    await asyncio.wait_for(stopping, 3)
    original = await sending
    target = (await store.get_item(original.item_id)).targets[0]
    assert not posts
    assert limiter.last_sent_at("onebot", "group", "10001") is None
    assert target.owner_batch_id is target.in_flight_part is None
    assert target.status != "uncertain"
    assert await store.recover_interrupted_items() == (0, 0)
    async with dispatcher.session() as db:
        assert (await db.scalars(select(PushAttempt.status))).all() == ["not_sent"]
        assert await db.scalar(select(PushTargetClock)) is None


@pytest.mark.parametrize(
    "envelope, expected",
    [
        (b'{"status":"ok","retcode":0,"data":{"message_id":19}}', "confirmed"),
        (b'{"status":"async","retcode":1,"data":{"message_id":19}}', "unknown"),
        (b'{"status":"ok","retcode":100,"data":{"message_id":19}}', "unknown"),
        (b'{"status":"failed","retcode":100,"data":{"message_id":19}}', "unknown"),
    ],
)
async def test_native_onebot_records_only_consistent_envelopes(
    dispatcher_env, monkeypatch, envelope, expected
):
    _, dispatcher, *_ = dispatcher_env
    calls = []
    bot = _http_bot(monkeypatch, calls)

    async def send(request):
        calls.append(request.url.path)
        return Response(200, content=envelope)

    bot.adapter.driver.request.side_effect = send
    target = await _dispatch_text(dispatcher_env, "group", "10001")
    assert calls == ["/send_group_msg"]
    assert target.status == ("sent" if expected == "confirmed" else "uncertain")
    async with dispatcher.session() as db:
        assert await db.scalar(select(PushAttempt.status)) == expected
        assert await db.scalar(select(PushTargetClock)) is not None
