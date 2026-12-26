"""A valid response must never trigger a second submission to recover a local write."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from push_collection import stage_collected
from sqlalchemy import event, select
from test_push_dispatcher import (
    CHANNEL_ONEBOT,
    PreparedPushMessage,
    TargetSendResult,
    _FakeHandler,
    _part_request,
)
from test_push_dispatcher import dispatcher_env as _fixture

from shared.adapter import outbound
from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDeliveryRecord, PushTargetClock
from shared.push import (
    CHANNEL_OFFICIAL_QQ,
    PlannedTarget,
    PushDispatcher,
    TargetRateLimiter,
    ensure_utc,
    execution,
)
from shared.push.execution import BatchExecution

dispatcher_env = _fixture


async def test_confirmed_retry_can_skip_a_different_missing_part(dispatcher_env):
    store, dispatcher, _, _, clock = dispatcher_env
    group = "OPENID_RETRY"
    sent = []

    async def send(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        if not sent:
            assert can_send.take_permit()
        if not sent:
            sent.append(0)
            return TargetSendResult(False, error="timeout")
        await can_send.not_sent()
        assert await can_send.before_part()
        assert can_send.take_permit()
        sent.append(0)
        await can_send.not_sent(attempted=True)
        assert await can_send.before_part()
        assert can_send.take_permit()
        sent.append(0)
        await on_part_sent(1)
        await on_part_sent(2)
        assert await can_send.before_part()
        assert can_send.take_permit()
        sent.append(2)
        await on_part_sent(3)
        return TargetSendResult(True, part_progress=3)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups={"100": {group}}, on_send=send, official_parts=3),
    )
    item = (await store.enqueue(_part_request("434", group))).item_id
    await clock.drive_until(dispatcher.release_items([item], wait_for_completion=True))
    assert (await store.get_item(item)).targets[0].status == "uncertain"
    await clock.drive_until(
        dispatcher.release_items([item], allow_uncertain=True, wait_for_completion=True)
    )
    assert sent == [0, 0, 0, 2]
    assert (await store.get_item(item)).targets[0].status == "sent"
    async with dispatcher.session() as db:
        rows = await db.execute(
            select(PushAttempt.part_key, PushAttempt.status).order_by(PushAttempt.id)
        )
        assert rows.all() == [
            ("body:0", "unknown"),
            ("body:0", "not_sent"),
            ("body:0", "rejected"),
            ("body:0", "confirmed"),
            ("body:1", "missing"),
            ("body:2", "confirmed"),
        ]


@pytest.mark.parametrize("first_missing", [False, True])
async def test_missing_retry_cannot_clear_unknown_tail(
    dispatcher_env, monkeypatch, first_missing
):
    store, dispatcher, limiter, _, clock = dispatcher_env
    group = "OPENID_TAIL"
    calls = []
    phase = "initial"

    async def post(**kwargs):
        calls.append((phase, kwargs["msg_seq"]))
        return {} if calls[-1] == ("initial", 3) else {"id": "confirmed"}

    bot = SimpleNamespace(send_to_group=post)
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "time", SimpleNamespace(monotonic=clock))

    async def prepare(*args, **kwargs):
        missing = MessageSegment(outbound.MISSING_PENDING_MEDIA, {})
        head = missing if first_missing else MessageSegment.text("head")
        tail = missing if phase == "missing" else MessageSegment.image(b"tail")
        return PreparedPushMessage(
            Message([head, tail]),
            total_parts_by_channel={CHANNEL_OFFICIAL_QQ: 2},
            fingerprint="original" if phase == "initial" else "compatible",
            compatible_fingerprints=frozenset({"original"}),
        )

    async def send(
        item, prepared, target, *, effective_start, at_all, can_send, on_part_sent
    ):
        await outbound.send_group(
            target.target_id,
            prepared.payload,
            at_all=at_all,
            start=effective_start,
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=2, total_parts=2)

    handler = _FakeHandler(
        active_groups={"100": {group}}, prepare_fn=prepare, on_send=send
    )
    dispatcher.register_handler("dynamic_monitor", handler)
    item = (await store.enqueue(_part_request("433", group))).item_id

    async def release(**kwargs):
        result = await clock.drive_until(
            dispatcher.release_items([item], wait_for_completion=True, **kwargs)
        )
        assert result.accepted_ids == [item]
        return (await store.get_item(item)).targets[0]

    initial = await release(at_all=True)
    assert initial.status == "uncertain" and initial.part_progress == 2
    submitted = limiter.last_sent_at(CHANNEL_OFFICIAL_QQ, "group", group)
    phase = "missing"
    waiting = await release(allow_uncertain=True)
    assert (waiting.status, waiting.part_progress, waiting.had_at_all_prefix) == (
        "uncertain",
        2,
        True,
    )
    assert limiter.last_sent_at(CHANNEL_OFFICIAL_QQ, "group", group) == submitted
    assert not (await dispatcher.release_items([item])).accepted_ids
    phase = "restored"
    final = await release(allow_uncertain=True)
    assert (final.status, final.part_progress, final.had_at_all_prefix) == (
        "sent",
        2,
        False,
    )
    assert final.plan_fingerprint == "compatible"
    assert calls == [
        ("initial", 1),
        *([] if first_missing else [("initial", 2)]),
        ("initial", 3),
        ("restored", 2),
    ]
    async with dispatcher.session() as db:
        rows = await db.execute(
            select(PushAttempt.part_key, PushAttempt.status).order_by(PushAttempt.id)
        )
        assert rows.all() == [
            ("prefix", "confirmed"),
            ("body:0", "missing" if first_missing else "confirmed"),
            ("body:1", "unknown"),
            ("body:1", "missing"),
            ("body:1", "confirmed"),
        ]


@pytest.mark.parametrize(
    "stage,failures,confirmed",
    [("clock", 1, True), ("settlement", 2, True), ("clock", 1, False)],
)
async def test_sqlite_busy_after_onebot_reply(
    dispatcher_env, monkeypatch, stage, failures, confirmed
):
    store, dispatcher, limiter, _, clock = dispatcher_env
    start = utcnow()
    limiter._wall_clock = lambda: start + timedelta(seconds=clock.now - 100)
    calls = []
    errors = []

    async def submit(**kwargs):
        calls.append(clock.now)
        return {"message_id": 456} if confirmed else {}

    monkeypatch.setattr(
        outbound, "iter_onebot_bots", lambda: [SimpleNamespace(send_group_msg=submit)]
    )

    async def send(*args, can_send, on_part_sent, **kw):
        await outbound.send_group(
            "10001", Message("hello"), can_send=can_send, on_part_sent=on_part_sent
        )
        return TargetSendResult(True, part_progress=1)

    dispatcher.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    )
    item = (await store.enqueue(_part_request("400"))).item_id
    async with dispatcher.session() as db:
        engine = db.get_bind()

    with closing(sqlite3.connect(engine.url.database, autocommit=True)) as blocker:

        @event.listens_for(engine, "checkout")
        def short_timeout(conn, *_):
            conn.execute("PRAGMA busy_timeout=5").close()

        @event.listens_for(engine, "before_cursor_execute")
        def block_transaction(conn, cursor, sql, *_):
            if (
                stage == "clock"
                and calls
                and len(errors) < failures
                and sql.startswith(f"INSERT INTO {PushTargetClock.__tablename__} ")
            ):
                blocker.execute("BEGIN IMMEDIATE")

        # The settlement transaction takes the job's write lock before
        # updating the queue row. Force contention before it acquires that lock.
        settle = BatchExecution._settle_item

        async def contend(*args):
            if stage == "settlement" and calls and len(errors) < failures:
                blocker.execute("BEGIN IMMEDIATE")
            return await settle(*args)

        monkeypatch.setattr(BatchExecution, "_settle_item", contend)

        @event.listens_for(engine, "handle_error")
        def release_lock(error):
            errors.append(error.original_exception.sqlite_errorcode)
            clock.now += 2
            blocker.execute("ROLLBACK")

        result = await clock.drive_until(
            dispatcher.release_items(
                [item], interval_seconds=15, wait_for_completion=True
            )
        )

    assert errors == [sqlite3.SQLITE_BUSY] * failures
    target = (await store.get_item(item)).targets[0]
    assert target.status == ("sent" if confirmed else "uncertain")
    assert target.part_progress == int(confirmed)
    assert target.in_flight_part is target.owner_batch_id is None
    assert calls == [100]
    assert limiter.last_sent_at(CHANNEL_ONEBOT, "group", "10001") == 100
    async with dispatcher.session() as db:
        timer = await db.scalar(select(PushTargetClock))
        audit = (await db.scalars(select(PushDeliveryRecord))).one()
        assert ensure_utc(timer.last_sent_at) == start
        assert ensure_utc(timer.manual_deadline) == start + timedelta(seconds=15)
        assert audit.batch_id == result.batch_id
        assert audit.target_succeeded == int(confirmed)
    batch = await dispatcher.get_batch(result.batch_id)
    assert batch.completed_items == int(confirmed)
    assert batch.failed_items == int(not confirmed)
    assert batch.aborted_items == 0
    assert await store.recover_interrupted_items() == (0, 0)
    assert not (
        await dispatcher.release_items([item], allow_uncertain=confirmed)
    ).accepted_ids


@pytest.mark.parametrize(
    "pause,collisions",
    [("write", 0), ("backoff", 1), ("write", 1), ("backoff", 2), ("write", 2)],
)
async def test_shutdown_during_unknown_receipt_preserves_clock(
    dispatcher_env, monkeypatch, pause, collisions
):
    store, dispatcher, _, channels, clock = dispatcher_env
    reached = asyncio.Event()
    attempts, errors = [], []

    async def submit(**kwargs):
        attempts.append(clock.now)
        return {} if len(attempts) == 1 else {"message_id": 42}

    monkeypatch.setattr(
        outbound, "iter_onebot_bots", lambda: [SimpleNamespace(send_group_msg=submit)]
    )

    async def send(*args, can_send, on_part_sent, **kw):
        await outbound.send_group(
            "10001", Message("hello"), can_send=can_send, on_part_sent=on_part_sent
        )
        return TargetSendResult(True, part_progress=1)

    handler = _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    dispatcher.register_handler("dynamic_monitor", handler)
    first, second = [
        (await store.enqueue(_part_request(n))).item_id for n in ("421", "422")
    ]
    async with dispatcher.session() as db:
        engine = db.get_bind()
    record = store.mark_target_outcome

    async def hold(stage):
        if pause == stage and len(errors) == collisions:
            reached.set()
            await asyncio.Event().wait()

    async def backoff(delay):
        await hold("backoff")
        await asyncio.sleep(delay)

    with closing(sqlite3.connect(engine.url.database, autocommit=True)) as blocker:

        @event.listens_for(engine, "checkout")
        def short_timeout(conn, *_):
            conn.execute("PRAGMA busy_timeout=5").close()

        @event.listens_for(engine, "handle_error")
        def release_lock(error):
            errors.append(error.original_exception.sqlite_errorcode)
            blocker.execute("ROLLBACK")

        async def save(*args, **kwargs):
            if kwargs["status"] == "uncertain":
                await hold("write")
                if len(errors) < collisions:
                    blocker.execute("BEGIN IMMEDIATE")
            await record(*args, **kwargs)

        with monkeypatch.context() as patch:
            local_asyncio = SimpleNamespace(**vars(asyncio))
            local_asyncio.sleep = backoff
            patch.setattr(execution, "asyncio", local_asyncio)
            patch.setattr(store, "mark_target_outcome", save)
            batch = await dispatcher.release_items([first], interval_seconds=15)
            await asyncio.wait_for(reached.wait(), 2)
            await dispatcher.shutdown(timeout=0.1)

    target = (await store.get_item(first)).targets[0]
    assert errors == [sqlite3.SQLITE_BUSY] * collisions
    assert target.status == "uncertain"
    assert target.in_flight_part is target.owner_batch_id is None
    async with dispatcher.session() as db:
        attempt = (await db.scalars(select(PushAttempt))).one()
        assert (attempt.batch_id, attempt.status) == (batch.batch_id, "unknown")
    await channels.record_process_startup()
    assert await store.recover_interrupted_items() == (0, 0)
    await channels.record_channel_connected(CHANNEL_ONEBOT)
    target = (await store.get_item(first)).targets[0]
    assert target.status == "uncertain"
    assert target.owner_batch_id is target.in_flight_part is None
    async with dispatcher.session() as db:
        timer = (await db.scalars(select(PushTargetClock))).one()
        assert timer.manual_deadline - timer.last_sent_at == timedelta(seconds=15)
    restarted = PushDispatcher(
        store=store,
        channel_service=channels,
        rate_limiter=TargetRateLimiter(
            clock=clock,
            sleep=clock.sleep,
            wall_clock=lambda: ensure_utc(timer.last_sent_at),
        ),
    )
    restarted.register_handler("dynamic_monitor", handler)
    assert not (await restarted.release_items([first])).accepted_ids
    await clock.drive_until(restarted.release_items([second], wait_for_completion=True))
    assert attempts == [100, 115]


@pytest.mark.parametrize("parts", [1, 2])
async def test_persistent_clock_error_keeps_receipt_and_reservation(
    dispatcher_env, monkeypatch, parts
):
    store, dispatcher, _, _, clock = dispatcher_env
    calls = []

    async def prepare(*args, **kwargs):
        return PreparedPushMessage({}, total_parts_by_channel={CHANNEL_ONEBOT: parts})

    async def send(*args, can_send, on_part_sent, effective_start, **kwargs):
        for offset in range(effective_start, parts):
            assert await can_send.before_part()
            assert can_send.take_permit()
            calls.append(offset)
            try:
                await on_part_sent(offset + 1)
            except Exception:
                # A plugin may translate a failed checkpoint into a retryable result.
                return TargetSendResult(False, error="checkpoint failed")
        return TargetSendResult(True, part_progress=parts)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": {"10001"}}, prepare_fn=prepare, on_send=send
        ),
    )
    async with dispatcher.session() as db:
        engine = db.get_bind()

    def reject_clock(conn, cursor, sql, *_):
        if sql.startswith(f"INSERT INTO {PushTargetClock.__tablename__} "):
            raise RuntimeError("clock unavailable")

    event.listen(engine, "before_cursor_execute", reject_clock)
    item = (await store.enqueue(_part_request("401"))).item_id
    result = await clock.drive_until(
        dispatcher.release_items([item], interval_seconds=15, wait_for_completion=True)
    )
    assert calls == [0]
    assert result.batch_status == "running"
    target = (await store.get_item(item)).targets[0]
    assert target.owner_batch_id == result.batch_id
    assert target.in_flight_part == 0 and target.part_progress == 1
    assert not (
        await dispatcher.release_items([item], allow_uncertain=True)
    ).accepted_ids

    event.remove(engine, "before_cursor_execute", reject_clock)
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    async with dispatcher.session() as db:
        timer = await db.scalar(select(PushTargetClock))
        assert timer.manual_deadline - timer.last_sent_at >= timedelta(seconds=15)
        audit = (await db.scalars(select(PushDeliveryRecord))).one()
        assert audit.target_succeeded == int(parts == 1)
    target = (await store.get_item(item)).targets[0]
    assert target.owner_batch_id is target.in_flight_part is None
    assert target.part_progress == 1
    if parts == 1:
        assert target.status == "sent"
        assert not (
            await dispatcher.release_items([item], allow_uncertain=True)
        ).accepted_ids
    else:
        assert target.status == "pending"
        await clock.drive_until(
            dispatcher.release_items([item], wait_for_completion=True)
        )
        assert calls == [0, 1]
        assert (await store.get_item(item)).status == "completed"


@pytest.mark.parametrize("recover", ["startup", "abort", "lost_commit_reply"])
async def test_audit_failure_never_discards_an_accepted_item(
    dispatcher_env, monkeypatch, recover
):
    store, dispatcher, _, _, clock = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    ids = [(await store.enqueue(_part_request(str(i)))).item_id for i in (402, 403)]
    record = store.record_delivery
    settle = BatchExecution._settle_item
    lost = False

    async def blocked(entry, **kwargs):
        if entry.queue_item_id == ids[0]:
            raise RuntimeError("audit unavailable")
        return await record(entry, **kwargs)

    async def disconnected(execution, item_id, aborted):
        nonlocal lost
        outcome = await settle(execution, item_id, aborted)
        if not lost:
            lost = True
            raise ConnectionError("commit acknowledgement lost")
        return outcome

    with monkeypatch.context() as patch:
        if recover == "lost_commit_reply":
            patch.setattr(BatchExecution, "_settle_item", disconnected)
        else:
            patch.setattr(store, "record_delivery", blocked)
        result = await clock.drive_until(
            dispatcher.release_items(ids, wait_for_completion=True)
        )
        batch = await dispatcher.get_batch(result.batch_id)
        if recover == "lost_commit_reply":
            assert lost and batch.status == "completed"
        else:
            assert batch.status == "running"
            assert batch.completed_items == 1 and batch.aborted_items == 0
            target = (await store.get_item(ids[0])).targets[0]
            assert target.status == "sent" and target.owner_batch_id == batch.id
            assert not (
                await dispatcher.release_items(ids, allow_uncertain=True)
            ).accepted_ids

    if recover == "abort":
        await asyncio.gather(
            dispatcher.abort_batch(batch.id), dispatcher.abort_batch(batch.id)
        )
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    records, total = await dispatcher.list_records()
    assert total == 2
    assert {rec.queue_item_id for rec, _ in records} == set(ids)
    assert all(
        rec.target_succeeded == 1 and rec.outcome == "success" for rec, _ in records
    )
    batch = await dispatcher.get_batch(result.batch_id)
    assert batch.status == "completed" and batch.completed_items == 2
    assert batch.failed_items == batch.aborted_items == 0
    assert len(handler.sent_log) == 2


async def test_abort_orphan_preserves_prior_failed_audit(dispatcher_env, monkeypatch):
    store, dispatcher, _, _, clock = dispatcher_env

    async def deliver(item, *args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        if item.event_id == "405":
            await on_part_sent(1)
            return TargetSendResult(True)
        await can_send.not_sent(attempted=True)
        return TargetSendResult(False)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups={"100": {"10001"}}, on_send=deliver),
    )
    ids = [(await store.enqueue(_part_request(str(i)))).item_id for i in (404, 405)]
    record = store.record_delivery

    async def blocked(entry, **kwargs):
        if entry.queue_item_id == ids[1]:
            raise RuntimeError("audit unavailable")
        return await record(entry, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "record_delivery", blocked)
        result = await clock.drive_until(
            dispatcher.release_items(ids, wait_for_completion=True)
        )
    batch = await dispatcher.abort_batch(result.batch_id)
    assert (batch.completed_items, batch.failed_items, batch.aborted_items) == (1, 1, 0)
    records, total = await dispatcher.list_records()
    assert total == 2
    assert {rec.outcome for rec, _ in records} == {"failed", "success"}


@pytest.mark.parametrize("when", ["before_start", "before_part"])
async def test_auto_never_replays_a_new_unknown_receipt(
    dispatcher_env, monkeypatch, when
):
    store, dispatcher, _, _, clock = dispatcher_env
    attempts = []

    async def unknown():
        await store.mark_target_outcome(
            staged.item_id,
            "group",
            "10001",
            batch_id=staged.batch_id,
            status="uncertain",
        )

    async def send(*args, can_send, **kwargs):
        if when == "before_part":
            await unknown()
        if await can_send.before_part() and can_send.take_permit():
            attempts.append(clock.now)
        return TargetSendResult(False, actually_attempted=False)

    handler = _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    dispatcher.register_handler("dynamic_monitor", handler)
    async with dispatcher.session() as db, db.begin():
        staged = await stage_collected(
            dispatcher,
            _part_request("413"),
            session=db,
            auto_targets={("group", "10001")},
        )
    if when == "before_start":
        # A managed outcome is accepted only in the worker's claim context.
        run = BatchExecution.run

        async def before_run(execution):
            await unknown()
            await run(execution)

        monkeypatch.setattr(BatchExecution, "run", before_run)
    await clock.drive_until(dispatcher.start_auto(staged))
    target = (await store.get_item(staged.item_id)).targets[0]
    assert not attempts and target.status == "uncertain"
    assert target.owner_batch_id is target.in_flight_part is None
    assert not (await dispatcher.release_items([staged.item_id])).accepted_ids


@pytest.mark.parametrize("aborted", [False, True])
async def test_partial_audit_preserves_original_batch_counts(
    dispatcher_env, monkeypatch, aborted
):
    store, dispatcher, *_ = dispatcher_env
    confirmed = asyncio.Event()

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if target.target_id == "10001":
            assert await can_send.before_part()
            assert can_send.take_permit()
            await on_part_sent(1)
            confirmed.set()
            return TargetSendResult(True, part_progress=1)
        await confirmed.wait()
        if aborted:
            can_send.execution.active.abort_event.set()
        return TargetSendResult(False, actually_attempted=False)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups={"100": {"10001", "10002"}}, on_send=send),
    )
    request = _part_request("412")
    request.targets.append(PlannedTarget("group", "10002"))
    item = await store.enqueue(request)

    async def interrupt(*args, **kwargs):
        raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        patch.setattr(BatchExecution, "_progress", interrupt)
        result = await dispatcher.release_items([item.item_id])
        await asyncio.wait_for(dispatcher.wait_for_batch(result.batch_id), 2)

    records, total = await dispatcher.list_records()
    assert total == 1 and records[0][0].outcome == "partial"
    assert records[0][0].counted_as_aborted is aborted
    await store.recover_interrupted_items()
    batch = await dispatcher.get_batch(result.batch_id)
    assert batch.failed_items == int(not aborted)
    assert batch.aborted_items == int(aborted)
    assert (await dispatcher.list_records())[1] == 1


async def test_auto_retry_backoff_stops_before_another_request(dispatcher_env):
    store, dispatcher, _, _, clock = dispatcher_env
    attempts = []

    async def reject(*args, can_send, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        attempts.append(clock.now)
        await can_send.not_sent(attempted=True)
        return TargetSendResult(False, error="rate limited")

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups={"100": {"10001"}}, on_send=reject),
    )
    async with dispatcher.session() as db, db.begin():
        queued = await stage_collected(
            dispatcher,
            _part_request("406"),
            session=db,
            auto_targets={("group", "10001")},
        )
    dispatcher.start_auto(queued)
    await clock.wait_for_sleepers(timeout=2)
    batch = await asyncio.wait_for(dispatcher.abort_batch(queued.batch_id), 1)
    assert attempts == [100]
    assert batch.status == "aborted"
    assert (await store.get_item(queued.item_id)).status == "pending"


@pytest.mark.parametrize("prefix_only", [True, False])
async def test_recovery_preserves_unknown_body_until_its_own_receipt(
    dispatcher_env, prefix_only
):
    store, d, _, _, clock = dispatcher_env
    target_id = "OPENID_RECOVERY"
    item = (await store.enqueue(_part_request("430", target_id))).item_id
    calls = []

    async def send(*args, can_send, at_all, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        calls.append("prefix" if at_all else "body")
        if len(calls) > 1:
            await on_part_sent(1)
        return TargetSendResult(False, error="response unavailable")

    d.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": {target_id}}, on_send=send, official_parts=3
        ),
    )
    await clock.drive_until(d.release_items([item], wait_for_completion=True))
    assert (await store.get_item(item)).targets[0].status == "uncertain"
    async with d.session() as db:
        engine = db.get_bind()

    def fail_clock(conn, cursor, sql, *_):
        if sql.startswith(f"UPDATE {PushTargetClock.__tablename__} "):
            raise RuntimeError("clock unavailable")

    event.listen(engine, "before_cursor_execute", fail_clock)
    try:
        await clock.drive_until(
            d.release_items(
                [item],
                allow_uncertain=True,
                at_all=prefix_only,
                wait_for_completion=True,
            )
        )
    finally:
        event.remove(engine, "before_cursor_execute", fail_clock)
    before = (await store.get_item(item)).targets[0]
    assert (before.part_progress, before.in_flight_part) == (1, 0)
    await store.recover_interrupted_items()
    after = (await store.get_item(item)).targets[0]
    assert after.part_progress == 1 and after.in_flight_part is None
    assert after.status == ("uncertain" if prefix_only else "pending")
    if prefix_only:
        assert not (await d.release_items([item])).accepted_ids
    assert calls == ["body", "prefix" if prefix_only else "body"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_local_recheck_failure_does_not_create_an_attempt(
    dispatcher_env, monkeypatch, cancel
):
    store, d, limiter, _, clock = dispatcher_env
    original = store.get_claimed_target
    checked = []

    async def check(*args):
        t = await original(*args)
        if t.in_flight_part is not None:
            checked.append(t.in_flight_part)
            if cancel:
                raise asyncio.CancelledError()
            raise TimeoutError("local recheck failed")
        return t

    async def send(*args, can_send, **kwargs):
        await can_send.before_part()
        pytest.fail("no request should have been submitted")

    d.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    )
    item = (await store.enqueue(_part_request("431"))).item_id
    with monkeypatch.context() as patch:
        patch.setattr(store, "get_claimed_target", check)
        result = await d.release_items([item])
        await clock.drive_until(d.wait_for_batch(result.batch_id))
    target = (await store.get_item(item)).targets[0]
    assert checked == [0]
    assert target.status != "uncertain"
    assert target.in_flight_part is target.owner_batch_id is None
    assert limiter.last_sent_at(CHANNEL_ONEBOT, "group", "10001") is None
    async with d.session() as db:
        assert await db.scalar(select(PushTargetClock)) is None


@pytest.mark.parametrize("recover", [False, True])
async def test_single_channel_loss_counts_as_aborted_in_mixed_item(
    dispatcher_env, monkeypatch, recover
):
    store, d, _, channels, clock = dispatcher_env
    confirmed = asyncio.Event()

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if target.channel == CHANNEL_ONEBOT:
            await confirmed.wait()
            await channels.record_channel_disconnected(CHANNEL_ONEBOT)
            await d.on_channel_disconnected(CHANNEL_ONEBOT)
            return TargetSendResult(False, actually_attempted=False)
        assert await can_send.before_part()
        assert can_send.take_permit()
        await on_part_sent(1)
        confirmed.set()
        return TargetSendResult(True, part_progress=1)

    async def interrupt(*args, **kwargs):
        raise asyncio.CancelledError()

    d.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups={"100": {"10001", "OPENID_MIXED"}}, on_send=send),
    )
    req = _part_request("432")
    req.targets.append(PlannedTarget("group", "OPENID_MIXED"))
    item = (await store.enqueue(req)).item_id
    if recover:
        monkeypatch.setattr(BatchExecution, "_progress", interrupt)
    result = await d.release_items([item])
    await clock.drive_until(d.wait_for_batch(result.batch_id))
    if recover:
        await store.recover_interrupted_items()
    batch = await d.get_batch(result.batch_id)
    assert (batch.status, batch.aborted_items, batch.failed_items) == ("aborted", 1, 0)
    records, total = await d.list_records()
    assert total == 1 and records[0][0].outcome == "partial"
