"""Transport admission, source freshness and scheduling with an isolated dispatcher."""

import asyncio
from dataclasses import replace
from time import monotonic

import pytest
from sqlalchemy import event, select, text
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    PlannedTarget,
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetRateLimiter,
    TargetSendResult,
    _FakeHandler,
    _part_request,
)
from test_push_dispatcher import dispatcher_env as dispatcher_env

from shared.db.models import PushAttempt, PushTargetClock
from shared.push import EVENT_TYPE_PINNED, execution


async def _wait_for(predicate):
    while not predicate():
        await asyncio.sleep(0.005)


@pytest.mark.parametrize("group", ["10001", "OPENID_10001"])
@pytest.mark.parametrize(
    "point,commit",
    [
        ("freeze_render", False),
        ("freeze_render", True),
        ("reserve_part", False),
        ("reserve_part", True),
        ("last_read", None),
        ("hook", None),
    ],
)
@pytest.mark.parametrize("expire", [False, True])
async def test_last_source_read_follows_local_wait(
    dispatcher_env, monkeypatch, group, point, commit, expire
):
    store, dispatcher, _, _, _ = dispatcher_env
    active = True
    entered, proceed, writing = (asyncio.Event() for _ in range(3))
    reads, posts = [], []

    async def source(_):
        reads.append((active, monotonic()))
        return ReleaseValidationResult("valid" if active else "expired")

    async def pause():
        entered.set()
        await proceed.wait()

    async def send(*args, can_send, on_part_sent, **kwargs):
        if point == "hook":
            await can_send.release_network()
            await can_send.wait_for_calling_hook(pause)
        if not await can_send.before_part() or not can_send.take_permit():
            return TargetSendResult(False, actually_attempted=False)
        posts.append(group)
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": {group}}, validation_fn=source, on_send=send
        ),
    )
    request = replace(_part_request("123", group), event_type=EVENT_TYPE_PINNED)
    item_id = (await store.enqueue(request)).item_id
    lock = point in ("freeze_render", "reserve_part")
    if lock:
        original = getattr(store, point)

        async def before_write(*args, **kwargs):
            await pause()
            return await original(*args, **kwargs)

        monkeypatch.setattr(store, point, before_write)
    elif point == "last_read":
        read = store.get_claimed_target

        async def after_read(item, batch, target, attempt_id=None):
            result = await read(item, batch, target, attempt_id)
            if attempt_id is not None:
                await pause()
            return result

        monkeypatch.setattr(store, "get_claimed_target", after_read)

    async with asyncio.timeout(10):
        batch = await dispatcher.release_items([item_id])
        await entered.wait()
        assert reads and not posts
        if lock:
            async with dispatcher.session() as db:
                engine = db.get_bind()
                postgres = engine.dialect.name == "postgresql"
                if postgres:
                    pid = await db.scalar(text("SELECT pg_backend_pid()"))
                    await db.execute(
                        text(
                            "SELECT id FROM shared_db_pushqueuetarget WHERE item_id=:item FOR UPDATE"
                        ),
                        {"item": item_id},
                    )
                else:
                    await db.execute(text("BEGIN IMMEDIATE"))

                def observe(conn, cursor, statement, *args):
                    if statement.upper().startswith("UPDATE"):
                        writing.set()

                event.listen(engine, "before_cursor_execute", observe)
                try:
                    proceed.set()
                    await writing.wait()
                    if postgres:
                        async with dispatcher.session() as observer:
                            while not await observer.scalar(
                                text(
                                    "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE :owner = ANY(pg_blocking_pids(pid)))"
                                ),
                                {"owner": pid},
                            ):
                                await asyncio.sleep(0.01)
                    active = not expire
                    await asyncio.sleep(2)
                    assert not posts
                finally:
                    event.remove(engine, "before_cursor_execute", observe)
                    released = monotonic()
                    if commit:
                        await db.commit()
                    else:
                        await db.rollback()
        else:
            active = not expire
            released = monotonic()
            proceed.set()
        await dispatcher.wait_for_batch(batch.batch_id)

    assert reads[-1][0] is active and reads[-1][1] >= released
    assert posts == ([] if expire else [group])
    row = await store.get_item(item_id)
    assert row.status == ("expired" if expire else "completed")
    assert row.targets[0].in_flight_part is None
    async with dispatcher.session() as session:
        attempts = (await session.scalars(select(PushAttempt.status))).all()
        clocks = (await session.scalars(select(PushTargetClock.target_id))).all()
    if expire:
        assert attempts in ([], ["not_sent"])
    else:
        assert attempts == ["confirmed"]
    assert clocks == posts
    assert dispatcher._network._value == 16


@pytest.mark.parametrize(
    "slow,peer", [("10001", "OPENID_10001"), ("OPENID_10001", "10001")]
)
async def test_dual_render_uses_the_same_batch_budget(dispatcher_env, slow, peer):
    store, dispatcher, _, _, _ = dispatcher_env
    stalled, posts = set(), []
    groups = {slow + str(i) for i in range(16)}
    other = peer + "16"

    async def render(item, **kwargs):
        if item.event_id != "999":
            stalled.add(item.id)
            try:
                await asyncio.Event().wait()
            finally:
                stalled.remove(item.id)
        return PreparedPushMessage(
            {}, total_parts_by_channel={CHANNEL_ONEBOT: 1, CHANNEL_OFFICIAL_QQ: 1}
        )

    async def submit(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        posts.append(target.target_id)
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": groups | {other, peer}},
            prepare_fn=render,
            on_send=submit,
        ),
    )
    ids = []
    for index, group in enumerate(sorted(groups)):
        request = _part_request(str(500 + index), group)
        if index == 15:
            request.targets.append(PlannedTarget("group", other))
        ids.append((await store.enqueue(request)).item_id)
    fast = await store.enqueue(_part_request("999", peer))
    async with asyncio.timeout(12):
        batch = await dispatcher.release_items(ids)
        try:
            await _wait_for(lambda: len(stalled) >= 15)
            await dispatcher.release_items([fast.item_id], wait_for_completion=True)
            assert len(stalled) == 15
            assert dispatcher._preparation_slots._value == 1
            assert posts == [peer]
        finally:
            await dispatcher.abort_batch(batch.batch_id)
    assert not stalled and dispatcher._preparation_slots._value == 16


@pytest.mark.parametrize("approved,delay,expected", [(1, 0, 1), (1, 3, 3), (6, 0, 6)])
async def test_live_interval_wakes_without_credit_for_old_deadline(
    approved, delay, expected
):
    now = 0
    gap = 30
    changed = asyncio.Event()
    waits = []

    async def sleep(seconds):
        nonlocal now, changed, gap
        waits.append(seconds)
        if len(waits) == 1:
            now = 0.25
            gap = 1
            previous, changed = changed, asyncio.Event()
            previous.set()
            await asyncio.Event().wait()
        now += seconds

    limiter = TargetRateLimiter(clock=lambda: now, sleep=sleep)
    async with (
        asyncio.timeout(1),
        limiter.acquire_slot(
            "onebot",
            "group",
            "10001",
            mode="auto",
            interval_seconds=approved,
            auto_rate_limit_enabled=True,
            live_interval=lambda: gap,
            interval_changed=lambda: changed,
        ) as lease,
    ):
        lease.mark_sent()
        await lease.wait(delay)
    assert waits == [30, expected - 0.25]
    assert now == expected


async def test_auto_priority_cannot_starve_existing_manual_waiters():
    order = []
    limiter = TargetRateLimiter()
    key = ("onebot", "group", "10001")

    async def run(label):
        async with limiter.acquire_slot(*key, mode=label.split("-")[0]):
            order.append(label)

    async with asyncio.timeout(2):
        async with limiter.acquire_slot(*key, mode="manual"):
            queued = [
                asyncio.create_task(run(name))
                for name in ("manual-1", "manual-2", "auto-1", "auto-2", "auto-3")
            ]
            await asyncio.sleep(0)
        await asyncio.gather(*queued)
    assert order == ["auto-1", "manual-1", "auto-2", "manual-2", "auto-3"]


@pytest.mark.parametrize("outcome", ["valid", "expired", "timeout", "abort"])
async def test_source_checked_again_only_after_losing_last_slot(
    dispatcher_env, monkeypatch, outcome
):
    store, dispatcher, _, _, _ = dispatcher_env
    network = dispatcher._network = asyncio.Semaphore(1)
    last_read, checking, resume = (asyncio.Event() for _ in range(3))
    source_slots, posts = [], []
    read = store.get_claimed_target

    async def observe(item, batch, target, attempt_id=None):
        result = await read(item, batch, target, attempt_id)
        if attempt_id is not None:
            last_read.set()
        return result

    async def source(_):
        if not last_read.is_set():
            return ReleaseValidationResult("valid")
        source_slots.append(
            (
                network.locked(),
                dispatcher._network_turn.locked(),
                dispatcher._validated_turn.locked(),
            )
        )
        if len(source_slots) == 1:
            checking.set()
            await resume.wait()
            return ReleaseValidationResult("valid")
        if outcome == "timeout":
            await asyncio.Event().wait()
        return ReleaseValidationResult(outcome)

    async def send(*args, can_send, on_part_sent, **kwargs):
        if not await can_send.before_part() or not can_send.take_permit():
            return TargetSendResult(False, actually_attempted=False)
        posts.append("10001")
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    monkeypatch.setattr(store, "get_claimed_target", observe)
    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": {"10001"}}, validation_fn=source, on_send=send
        ),
    )
    req = replace(_part_request("134"), event_type=EVENT_TYPE_PINNED)
    item_id = (await store.enqueue(req)).item_id
    async with asyncio.timeout(5):
        batch = await dispatcher.release_items([item_id])
        await checking.wait()
        assert source_slots == [(False, False, False)]
        async with network:
            resume.set()
            await _wait_for(dispatcher._validated_turn.locked)
            assert not posts
            if outcome == "abort":
                await dispatcher.abort_batch(batch.batch_id)
            if outcome == "timeout":
                monkeypatch.setattr(execution, "_SOURCE_CHECK_TIMEOUT", 0.05)
        await dispatcher.wait_for_batch(batch.batch_id)
    if outcome == "abort":
        assert len(source_slots) == 1
    else:
        assert source_slots == [(False, False, False), (True, False, False)]
    assert posts == (["10001"] if outcome == "valid" else [])
    row = await store.get_item(item_id)
    assert row.status == {"valid": "completed", "expired": "expired"}.get(
        outcome, "pending"
    )
    assert row.targets[0].in_flight_part is None
    async with dispatcher.session() as db:
        assert (await db.scalars(select(PushTargetClock.target_id))).all() == posts
        assert (await db.scalars(select(PushAttempt.status))).all() == [
            "confirmed" if posts else "not_sent"
        ]
    assert network._value == 1 and dispatcher._final_checks[CHANNEL_ONEBOT]._value == 2


async def test_failed_interval_watcher_surfaces_the_original_error():
    class FailedEvent(asyncio.Event):
        async def wait(self):
            raise RuntimeError("interval watcher failed")

    limiter = TargetRateLimiter()
    async with limiter.acquire_slot(
        "onebot",
        "group",
        "10001",
        mode="auto",
        interval_changed=FailedEvent,
    ) as lease:
        with pytest.raises(RuntimeError, match="interval watcher failed"):
            await lease.wait(30)
