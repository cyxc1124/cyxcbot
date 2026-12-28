"""Cancellation at the boundaries between recipient turns and network slots."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from push_collection import stage_collected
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


class _Network(asyncio.BoundedSemaphore):
    def __init__(self):
        super().__init__(1)
        self.waiting = asyncio.Event()

    async def acquire(self):
        if self.locked():
            self.waiting.set()
        return await super().acquire()


async def test_completed_wait_handles_fixed_clock_and_new_deadline():
    waits = []

    async def sleep(delay):
        waits.append(delay)
        assert len(waits) <= 3
        if len(waits) == 1:
            lease.state.manual_intervals.append(120)

    limiter = TargetRateLimiter(clock=lambda: 0.0, sleep=sleep)
    key = CHANNEL_OFFICIAL_QQ, "group", "OPENID_B"
    async with limiter.acquire_slot(*key, mode="auto") as lease:
        lease.mark_sent()
        await lease.wait()
        assert lease.remaining_wait() == 0
        lease.state.manual_intervals.clear()
        lease.mark_sent()
        await lease.wait()
    assert waits == [3, 117, 3]


@pytest.mark.parametrize("stage", ["prepare", "part"])
@pytest.mark.parametrize("stop", ["abort", "disconnect"])
async def test_full_network_observes_stop(dispatcher_env, stage, stop):
    store, dispatcher, _, channels, clock = dispatcher_env
    network = dispatcher._network = _Network()
    posts = []

    async def send(*args, can_send, **kwargs):
        if await can_send.wait_before_part(delay=3):
            posts.append(clock.now)
        return TargetSendResult(False, actually_attempted=False)

    dispatcher.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {"10001"}}, on_send=send)
    )
    item = await store.enqueue(_part_request("451"))
    if stage == "prepare":
        await network.acquire()
    batch = await dispatcher.release_items([item.item_id])
    if stage == "part":
        await clock.wait_for_sleepers()
        await asyncio.wait_for(network.acquire(), 1)
        await clock.advance_to_next()

    try:
        await asyncio.wait_for(network.waiting.wait(), 2)
        if stop == "abort":
            await asyncio.wait_for(dispatcher.abort_batch(batch.batch_id), 1)
        else:
            await channels.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
        await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 1)
        assert not posts and network.locked()
    finally:
        network.release()
    target = (await store.get_item(item.item_id)).targets[0]
    assert target.owner_batch_id is target.in_flight_part is None
    assert target.status != "sent" and not network.locked()


async def test_shared_preparation_survives_one_disconnected_channel(dispatcher_env):
    store, dispatcher, _, channels, _ = dispatcher_env
    network = dispatcher._network = _Network()
    handler = _FakeHandler(active_groups={"100": {"10001", "OPENID_B"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    request = _part_request("452")
    request.targets.append(PlannedTarget("group", "OPENID_B"))
    item = await store.enqueue(request)
    async with network:
        batch = await dispatcher.release_items([item.item_id])
        await asyncio.wait_for(network.waiting.wait(), 2)
        await channels.record_channel_disconnected(
            CHANNEL_OFFICIAL_QQ, still_connected=False
        )
    await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 2)
    assert [entry["target_id"] for entry in handler.sent_log] == ["10001"]
    assert not network.locked()


async def test_receipt_backoff_releases_network_before_next_part(
    dispatcher_env, monkeypatch
):
    store, dispatcher, _, _, clock = dispatcher_env
    network = dispatcher._network = _Network()
    checkpoints, posts = [], []
    save = store.update_target_progress

    async def transient_failure(*args, **kwargs):
        checkpoints.append(network.locked())
        if len(checkpoints) == 1:
            raise RuntimeError("checkpoint busy")
        await save(*args, **kwargs)

    async def prepare(*args, **kwargs):
        return PreparedPushMessage({}, total_parts_by_channel={CHANNEL_ONEBOT: 2})

    async def send(*args, can_send, on_part_sent, **kwargs):
        for part in (1, 2):
            if await can_send.before_part() and can_send.take_permit():
                posts.append((part, network.locked()))
                await on_part_sent(part)
        return TargetSendResult(True, part_progress=2)

    monkeypatch.setattr(store, "update_target_progress", transient_failure)
    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": {"10001"}}, on_send=send, prepare_fn=prepare
        ),
    )
    async with dispatcher.session() as db, db.begin():
        event = await stage_collected(
            dispatcher,
            _part_request("453"),
            session=db,
            auto_targets={("group", "10001")},
        )
    await clock.drive_until(dispatcher.start_auto(event))
    assert posts == [(1, True), (2, True)]
    assert checkpoints == [True, False, True]
    assert not network.locked()


async def test_cancel_during_turn_handoff_releases_recipient():
    limiter = TargetRateLimiter()
    key = CHANNEL_ONEBOT, "group", "10001"
    waiting, cleanup = asyncio.Event(), asyncio.Event()

    class Signal(asyncio.Event):
        async def wait(self):
            waiting.set()
            try:
                await super().wait()
            finally:
                cleanup.set()
                await asyncio.Event().wait()

    async def receive():
        async with limiter.acquire_slot(*key, mode="manual", abort_events=(Signal(),)):
            pytest.fail("Cancelled waiter used the recipient")

    async with limiter.acquire_slot(*key, mode="manual"):
        waiter = asyncio.create_task(receive())
        await asyncio.wait_for(waiting.wait(), 1)
    await asyncio.wait_for(cleanup.wait(), 1)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    async with asyncio.timeout(1):
        async with limiter.acquire_slot(*key, mode="manual"):
            pass


@pytest.mark.parametrize("disconnect", [False, True])
async def test_sixteen_waiters_share_one_check_without_holding_network(
    dispatcher_env, monkeypatch, disconnect
):
    await _check_waiters(dispatcher_env, monkeypatch, disconnect=disconnect, late=0)


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.parametrize("late", [1, 4, 8])
async def test_late_waiters_share_a_new_check(
    dispatcher_env, monkeypatch, disconnect, late
):
    await _check_waiters(dispatcher_env, monkeypatch, disconnect=disconnect, late=late)


async def _check_waiters(dispatcher_env, monkeypatch, *, disconnect, late):
    store, dispatcher, limiter, channels, _ = dispatcher_env
    groups = [f"OPENID_{i}" for i in range(16)]
    slow = _part_request("460", groups[0])
    slow.targets.extend(PlannedTarget("group", group) for group in groups[1:])
    slow_id = (await store.enqueue(slow)).item_id
    fast_id = (await store.enqueue(_part_request("461"))).item_id
    expected_waiters = sorted([late, len(groups) - late]) if late else [len(groups)]
    ready = asyncio.Barrier(len(groups))
    started = [asyncio.Event() for _ in expected_waiters]
    resume = asyncio.Event()
    checks = exited = 0
    acquire = limiter.acquire_slot

    @asynccontextmanager
    async def synchronized_slot(channel, *args, **kwargs):
        async with acquire(channel, *args, **kwargs) as lease:
            if channel == CHANNEL_OFFICIAL_QQ:
                # Clock reads can span the coalescing window. Synchronize only
                # after real acquisition, before eligibility is timestamped.
                position = await ready.wait()
                if position < late:
                    await started[0].wait()
            yield lease

    monkeypatch.setattr(limiter, "acquire_slot", synchronized_slot)

    async def validate(item):
        nonlocal checks, exited
        if item.id == slow_id:
            checks += 1
            # The first call prepares the message. Hold each subsequent wave
            # until the test releases it or the channel disconnects.
            if 2 <= checks <= 1 + len(started):
                started[checks - 2].set()
                try:
                    await resume.wait()
                finally:
                    exited += 1
        return ReleaseValidationResult("valid")

    handler = _FakeHandler(
        active_groups={"100": {"10001", *groups}}, validation_fn=validate
    )
    dispatcher.register_handler("dynamic_monitor", handler)
    batch = await dispatcher.release_items([slow_id])
    try:
        async with asyncio.timeout(5):
            await started[-1].wait()
            while sum(dispatcher._check_waiters.values()) < len(groups):
                await asyncio.sleep(0.005)
            assert sorted(dispatcher._check_waiters.values()) == expected_waiters
            assert checks == 1 + len(expected_waiters) and len(dispatcher._checks) == 1
            assert dispatcher._network._value == 16
            if disconnect:
                await channels.record_channel_disconnected(
                    CHANNEL_OFFICIAL_QQ, still_connected=False
                )
                await dispatcher.wait_for_batch(batch.batch_id)
                assert exited == len(expected_waiters)
                assert not dispatcher._check_waiters and not dispatcher._checks
                await channels.record_channel_connected(CHANNEL_OFFICIAL_QQ)
            fast = await dispatcher.release_items([fast_id], wait_for_completion=True)
            assert fast.batch_status == "completed"
            assert [s["target_id"] for s in handler.sent_log] == ["10001"]
    finally:
        resume.set()
        started[0].set()
        await ready.abort()
        await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 10)
    assert exited == len(expected_waiters) and dispatcher._network._value == 16
    sent = sorted(s["target_id"] for s in handler.sent_log)
    assert sent == (["10001"] if disconnect else sorted(["10001", *groups]))
    item = await store.get_item(slow_id)
    assert item.status == ("pending" if disconnect else "completed")
    assert (await dispatcher.get_batch(batch.batch_id)).aborted_items == int(disconnect)
    assert all(t.owner_batch_id is None for t in item.targets)
    assert not dispatcher._checks and not dispatcher._check_waiters


@pytest.mark.parametrize("stage", ["validate", "prepare", "recheck"])
@pytest.mark.parametrize("survivor", [False, True])
async def test_disconnect_interrupts_only_departing_waiters(
    dispatcher_env, stage, survivor
):
    store, dispatcher, _, channels, _ = dispatcher_env
    blocked, resume, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checks = 0

    async def pause():
        blocked.set()
        try:
            await resume.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def validate(item):
        nonlocal checks
        checks += 1
        if (checks == 1 and stage == "validate") or (
            checks == 2 and stage == "recheck"
        ):
            await pause()
        return ReleaseValidationResult("valid")

    async def prepare(item, **kwargs):
        if stage == "prepare":
            await pause()
        return PreparedPushMessage({}, total_parts_by_channel={CHANNEL_ONEBOT: 1})

    handler = _FakeHandler(
        active_groups={"100": {"10001", "OPENID_B"}},
        validation_fn=validate,
        prepare_fn=prepare,
    )
    dispatcher.register_handler("dynamic_monitor", handler)
    request = _part_request("462", "OPENID_B")
    if survivor:
        request.targets.append(PlannedTarget("group", "10001"))
    item_id = (await store.enqueue(request)).item_id
    batch = await dispatcher.release_items([item_id])
    try:
        async with asyncio.timeout(4):
            await blocked.wait()
            if stage == "recheck" and survivor:
                while 2 not in dispatcher._check_waiters.values():
                    await asyncio.sleep(0.005)
            await channels.record_channel_disconnected(
                CHANNEL_OFFICIAL_QQ, still_connected=False
            )
            if survivor:
                resume.set()
            await dispatcher.wait_for_batch(batch.batch_id)
    finally:
        resume.set()
    assert cancelled.is_set() is not survivor
    assert not dispatcher._checks and not dispatcher._check_waiters
    assert [s["target_id"] for s in handler.sent_log] == (["10001"] if survivor else [])
    batch = await dispatcher.get_batch(batch.batch_id)
    assert (batch.status, batch.aborted_items, batch.abort_requested) == (
        "aborted",
        1,
        False,
    )
    records, count = await dispatcher.list_records()
    assert count == 1 and records[0][0].counted_as_aborted
    assert records[0][0].outcome == ("partial" if survivor else "aborted")


@pytest.mark.parametrize("pause_at", ["audit", "counts", "close"])
async def test_lost_claim_cannot_overwrite_recovery(
    dispatcher_env, monkeypatch, pause_at
):
    from shared.db.models import PushDispatchJob
    from shared.push import outbox
    from shared.push.execution import BatchExecution

    store, dispatcher, *_ = dispatcher_env
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    item_id = (await store.enqueue(_part_request("463"))).item_id
    settled = BatchExecution._settle_item
    progress = BatchExecution._progress
    recovery = None

    async def transfer(execution):
        nonlocal recovery
        async with dispatcher.session() as db, db.begin():
            await outbox.retire_claim(db, execution.active.claim)
            recovery = await outbox.take_for_recovery(db, execution.batch_id, "other")
            assert recovery is not None

    async def audit(execution, *args):
        if pause_at == "audit":
            await transfer(execution)
        return await settled(execution, *args)

    async def count(execution, status=None):
        if (pause_at == "counts" and status is None) or (
            pause_at == "close" and status is not None
        ):
            await transfer(execution)
        await progress(execution, status)

    monkeypatch.setattr(BatchExecution, "_settle_item", audit)
    monkeypatch.setattr(BatchExecution, "_progress", count)
    result = await dispatcher.release_items([item_id], wait_for_completion=True)
    batch = await dispatcher.get_batch(result.batch_id)
    assert batch.status == "running" and batch.completed_items == int(
        pause_at == "close"
    )
    async with dispatcher.session() as db:
        assert (await db.get(PushDispatchJob, batch.id)).phase == "settling"
    assert (await dispatcher.list_records())[1] == int(pause_at != "audit")
    assert ((await store.get_item(item_id)).targets[0].owner_batch_id is not None) == (
        pause_at == "audit"
    )
    await store.recover_interrupted_items(batch_id=batch.id, claim_token=recovery.token)
    assert (await dispatcher.get_batch(batch.id)).status == "completed"
    assert (await dispatcher.list_records())[1] == len(handler.sent_log) == 1
    async with dispatcher.session() as db:
        assert (await db.get(PushDispatchJob, batch.id)).phase == "closed"


async def test_disconnect_joins_preparation_write_before_audit(
    dispatcher_env, monkeypatch
):
    from shared.push.execution import BatchExecution

    store, dispatcher, *_ = dispatcher_env
    written, release, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    committed = False
    mark = store.mark_sending
    cleanup = BatchExecution._release_prepared

    async def pause_commit(item_id, *, batch_id):
        nonlocal committed
        async with dispatcher.session() as db, db.begin():
            assert await mark(item_id, batch_id=batch_id, session=db)
            written.set()
            await release.wait()
        committed = True
        return True

    async def observe_stop(execution, item_id):
        stopping.set()
        await cleanup(execution, item_id)

    monkeypatch.setattr(store, "mark_sending", pause_commit)
    monkeypatch.setattr(BatchExecution, "_release_prepared", observe_stop)
    handler = _FakeHandler(active_groups={"100": {"10001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    item_id = (await store.enqueue(_part_request("464"))).item_id
    batch = await dispatcher.release_items([item_id])
    try:
        await asyncio.wait_for(written.wait(), 2)
        await dispatcher.on_channel_disconnected(CHANNEL_ONEBOT)
        await asyncio.wait_for(stopping.wait(), 2)
    finally:
        release.set()
    await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 2)
    assert committed and not handler.sent_log
    assert (await dispatcher.get_batch(batch.batch_id)).aborted_items == 1
    assert (await store.get_item(item_id)).targets[0].owner_batch_id is None


@pytest.mark.parametrize(
    "stage",
    [
        "slot",
        "validate1",
        "validate2",
        "targets2",
        "targets3",
        "targets4",
        "reenter",
        "expire_write",
        "unsubscribe_write",
    ],
)
async def test_old_registration_cannot_expire_or_unsubscribe(
    dispatcher_env, stage, monkeypatch
):
    store, dispatcher, limiter, _, clock = dispatcher_env
    plugin = "dynamic_monitor"
    active = {"100": {"10001"}}
    replacement = _FakeHandler(active_groups=active)

    class Retired(_FakeHandler):
        checks = reads = 0

        def replace(self):
            dispatcher.unregister_handler(plugin)
            dispatcher.register_handler(
                plugin, self if stage == "reenter" else replacement
            )

        async def validate_before_release(self, item):
            self.checks += 1
            if stage == "expire_write":
                return ReleaseValidationResult("expired", "old registration")
            if stage == f"validate{self.checks}" or (
                stage == "reenter" and self.checks == 2
            ):
                self.replace()
                return ReleaseValidationResult("expired", "old registration")
            return ReleaseValidationResult("valid")

        async def get_active_targets(self, source_key):
            self.reads += 1
            if stage == "unsubscribe_write":
                return set(), set()
            if stage == f"targets{self.reads}":
                self.replace()
                return set(), set()
            return await super().get_active_targets(source_key)

    old = Retired(active_groups=active)
    dispatcher.register_handler(plugin, old)
    if stage.endswith("_write"):
        method = "expire_item" if stage == "expire_write" else "mark_target_outcome"
        write = getattr(store, method)

        async def change_before_commit(*args, **kwargs):
            result = await write(*args, **kwargs)
            if dispatcher.get_handler(plugin) is old:
                old.replace()
            return result

        monkeypatch.setattr(store, method, change_before_commit)
    item_id = (await store.enqueue(_part_request("481"))).item_id
    async with limiter.acquire_slot(
        CHANNEL_ONEBOT, "group", "10001", mode="manual"
    ) as slot:
        batch = await dispatcher.release_items([item_id])
        if stage == "slot":
            async with asyncio.timeout(5):
                while not slot.state.waiters:
                    await asyncio.sleep(0.001)
            old.replace()
            old.active_groups = {}
    await dispatcher.wait_for_batch(batch.batch_id)
    item = await store.get_item(item_id)
    (target,) = item.targets
    assert item.status == "pending" and "处理器" in item.status_reason
    assert target.status == "failed" and target.in_flight_part is None
    assert not old.sent_log and not replacement.sent_log
    if stage == "slot":
        assert old.checks == old.reads == 1
    retry = await clock.drive_until(
        dispatcher.release_items([item_id], wait_for_completion=True)
    )
    assert retry.batch_status == "completed"
    assert len(dispatcher.get_handler(plugin).sent_log) == 1


@pytest.mark.parametrize("confirmed", [False, True])
async def test_handler_retired_after_submission_keeps_receipt(
    dispatcher_env, confirmed
):
    store, dispatcher, _, _, _ = dispatcher_env
    active = {"100": {"10001"}}
    replacement = _FakeHandler(active_groups=active)

    async def submit(*args, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part()
        assert can_send.take_permit()
        dispatcher.register_handler("dynamic_monitor", replacement)
        if confirmed:
            await on_part_sent(1)
        return TargetSendResult(success=confirmed)

    old = _FakeHandler(active_groups=active, on_send=submit)
    dispatcher.register_handler("dynamic_monitor", old)
    item_id = (await store.enqueue(_part_request("482"))).item_id
    await dispatcher.release_items([item_id], wait_for_completion=True)
    item = await store.get_item(item_id)
    (target,) = item.targets
    assert item.status == ("completed" if confirmed else "pending")
    assert target.status == ("sent" if confirmed else "uncertain")
    assert target.part_progress == int(confirmed)
    assert target.in_flight_part is None and not replacement.sent_log
    assert not (await dispatcher.release_items([item_id])).accepted_ids
