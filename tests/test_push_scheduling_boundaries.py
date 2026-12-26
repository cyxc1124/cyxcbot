import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace

import pytest
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_pressure import Batch
from test_push_pressure import traffic as traffic
from test_push_source_recheck import until

from shared.push.contracts import ReleaseValidationResult
from shared.push.types import EVENT_TYPE_PINNED


async def dual(traffic, groups):
    traffic.handler.active_groups["100"].update(groups)
    req = replace(
        _claim_request(*groups),
        event_type=EVENT_TYPE_PINNED,
        event_id=str(len(traffic.batches)),
    )
    item_id = (await traffic.dispatcher.store.enqueue(req)).item_id
    pin = Batch(set(groups), False, 0, item_id)
    traffic.by_group.update(dict.fromkeys(groups, pin))
    traffic.batches.append(pin)
    return pin


@pytest.mark.parametrize("channel", ["onebot", "qq"])
async def test_ready_recipient_skips_32_busy_leases(traffic, channel):
    d = traffic.dispatcher
    ch = "onebot" if channel == "onebot" else "official_qq"
    probe = await traffic.enqueue(channel, 33)
    groups = sorted(probe.groups)
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        for group in groups[:32]:
            await stack.enter_async_context(
                d.rate_limiter.acquire_slot(ch, "group", group, mode="manual")
            )
        probe.batch_id = (await d.release_items([probe.item_id])).batch_id
        await until(
            lambda: (
                sum(bool(st.waiters) for st in d.rate_limiter._targets.values()) == 32
            )
        )
        other = await traffic.submit("onebot" if channel == "qq" else "qq", 1)
        await traffic.wait(other)
        peer = await traffic.submit(channel, 1)
        await traffic.wait(peer)
        await until(lambda: probe.receipts == [groups[32]])
        assert (
            probe.posts == probe.receipts == [groups[32]]
            and d._network._value == 16
            and groups[32] in traffic.eligible
        )
        await d.abort_batch(probe.batch_id)
        assert all(not st.waiters for st in d.rate_limiter._targets.values())
        assert (await d.get_batch(probe.batch_id)).status == "aborted"


@pytest.mark.parametrize("channel", ["onebot", "qq"])
async def test_recheck_starts_after_network_wait(traffic, channel):
    d = traffic.dispatcher
    async with asyncio.timeout(12):
        a = await traffic.submit("qq", 8, hold=8)
        b = await traffic.submit("onebot", 7, hold=7)
        c = await traffic.submit("onebot", 1, hold=1)
        await asyncio.gather(a.full.wait(), b.full.wait(), c.full.wait())
        assert d._network.locked()
        groups = (
            ["30001", "30002"]
            if channel == "onebot"
            else ["OPENID_30001", "OPENID_30002"]
        )
        pin = await dual(traffic, groups)
        valid = traffic.handler.validate_before_release
        seen = []
        pinned = True
        trigger = asyncio.Event()
        ready = asyncio.Event()
        resume = asyncio.Event()

        async def capture(item):
            if item.id != pin.item_id:
                return await valid(item)
            snapshot = pinned
            seen.append(snapshot)
            if trigger.is_set() and snapshot:
                ready.set()
                await resume.wait()
            if not snapshot:
                return ReleaseValidationResult("expired", "已取消置顶")
            return await valid(item)

        traffic.handler.validate_before_release = capture
        pin.batch_id = (await d.release_items([pin.item_id])).batch_id
        await until(
            lambda: (
                all(g in traffic.eligible for g in groups) and d._network_turn.locked()
            )
        )
        assert not pin.posts and not d._checks and d._network.locked()
        trigger.set()
        b.resume.set()
        await ready.wait()
        assert d._network_turn.locked() and list(d._check_waiters.values()) == [1]
        pinned = False
        await until(lambda: 2 in d._check_waiters.values() or False in seen)
        resume.set()
        await traffic.wait(pin)
        a.resume.set()
        c.resume.set()
        await traffic.wait(a, b, c)
        row = await d.store.get_item(pin.item_id)
        assert False in seen and len(pin.posts) < 2 and row.status == "expired"


async def test_onebot_after_real_interval(traffic):
    from time import monotonic

    d = traffic.dispatcher
    groups = ["31001", "31002"]
    pin = await dual(traffic, groups)
    valid = traffic.handler.validate_before_release
    seen = []
    pinned = True
    ready = asyncio.Event()
    resume = asyncio.Event()

    async def capture(item):
        snapshot = pinned
        seen.append((snapshot, round(monotonic() - t, 3)))
        if len(seen) == 2:
            ready.set()
            await resume.wait()
        if not snapshot:
            return ReleaseValidationResult("expired", "已取消置顶")
        return await valid(item)

    traffic.handler.validate_before_release = capture
    async with asyncio.timeout(5):
        async with d.rate_limiter.acquire_slot(
            "onebot", "group", "31002", mode="manual", interval_seconds=1
        ) as lease:
            lease.mark_sent()
            t = monotonic()
        pin.batch_id = (
            await d.release_items([pin.item_id], interval_seconds=1)
        ).batch_id
        await ready.wait()
        assert monotonic() - t < 0.8
        assert list(d._check_waiters.values()) == [1]
        pinned = False
        await until(
            lambda: 2 in d._check_waiters.values() or any(not v for v, _ in seen)
        )
        resume.set()
        await traffic.wait(pin)
        row = await d.store.get_item(pin.item_id)
        assert (
            "31002" not in pin.posts
            and any(not v for v, _ in seen)
            and row.status == "expired"
        )


async def test_delayed_auto(api_env, monkeypatch):
    from time import monotonic

    from test_push_admin_auto import _stage
    from test_push_admin_contract import _onebot
    from test_push_policy import GENERAL, INTERVAL, PUSH, RATE, _patch

    env = api_env
    cfg, d = env["cfg"], env["dispatcher"]
    calls = []

    async def fake_onebot(*, group_id, message):
        calls.append((str(message), monotonic()))
        return {"message_id": len(calls)}

    _onebot(env, monkeypatch, fake_onebot)
    await _patch(env, {RATE: False, INTERVAL: 1}, GENERAL)

    async def fail():
        raise RuntimeError("induced")

    with monkeypatch.context() as m:
        m.setattr(cfg, "load", fail)
        await _patch(env, {RATE: True, INTERVAL: 12}, PUSH, status=503)
        await _patch(env, {RATE: False, INTERVAL: 2}, GENERAL, status=503)
        stages = [
            await _stage(env, replace(_claim_request("10001"), event_id=str(984 + i)))
            for i in range(2)
        ]
    saved = await _patch(env, {RATE: True, INTERVAL: 12}, PUSH)
    for stage in stages:
        d.start_auto(stage)
        await asyncio.wait_for(d.wait_for_batch(stage.batch_id), 18)
    assert (
        saved["push_synced"] and len(calls) == 2 and calls[1][1] - calls[0][1] >= 11.99
    )


@pytest.mark.parametrize("channel", ["onebot", "qq"])
async def test_ready_recipient_skips_32_restored_clocks(traffic, channel):
    from shared.db.defaults import utcnow
    from shared.db.models import PushTargetClock

    d = traffic.dispatcher
    probe = await traffic.enqueue(channel, 33)
    groups = sorted(probe.groups)
    async with d.session() as db, db.begin():
        for g in groups[:32]:
            db.add(
                PushTargetClock(
                    channel="onebot" if channel == "onebot" else "official_qq",
                    target_type="group",
                    target_id=g,
                    last_sent_at=utcnow(),
                )
            )
    async with asyncio.timeout(8):
        probe.batch_id = (
            await d.release_items([probe.item_id], interval_seconds=15)
        ).batch_id
        try:
            await until(lambda: probe.receipts == [groups[32]])
        finally:
            await d.abort_batch(probe.batch_id)
        assert probe.posts == [groups[32]]
        assert (await d.get_batch(probe.batch_id)).status == "aborted"
        assert d._network._value == 16


@pytest.mark.parametrize("channel", ["onebot", "qq"])
async def test_cold_clock_restore_cannot_share_pre_lease_source(
    traffic, monkeypatch, channel
):
    from shared.push.rate_limiter import SlotLease

    d = traffic.dispatcher
    prefix = "" if channel == "onebot" else "OPENID_"
    first, second = [prefix + gid for gid in ("38001", "38002")]
    pin = await dual(traffic, [first, second])
    restore = SlotLease._read_clocks
    reading, ready, release = (asyncio.Event() for _ in range(3))
    checked = []
    active = True

    async def read(lease, session):
        if lease.key[2] == second:
            reading.set()
            await ready.wait()
        await restore(lease, session)

    async def capture(item):
        snapshot = active
        checked.append(snapshot)
        if len(checked) == 2:
            await release.wait()
        return ReleaseValidationResult("valid" if snapshot else "expired")

    monkeypatch.setattr(SlotLease, "_read_clocks", read)
    traffic.handler.validate_before_release = capture
    async with asyncio.timeout(6):
        pin.batch_id = (await d.release_items([pin.item_id])).batch_id
        await reading.wait()
        await until(lambda: len(checked) == 2)
        active = False
        ready.set()
        await until(lambda: False in checked or 2 in d._check_waiters.values())
        release.set()
        await traffic.wait(pin)
        assert False in checked and second not in pin.posts
        assert (await d.store.get_item(pin.item_id)).status == "expired"


@pytest.mark.parametrize(
    ("owner", "delay", "expected"),
    [
        ("auto", 0, [15]),
        ("auto", 3, [15, 2]),
        ("manual", 0, [15, 4]),
    ],
)
async def test_manual_waiter_removed_preserves_real_deadlines(owner, delay, expected):
    from shared.push.rate_limiter import DispatchAbortedError, TargetRateLimiter

    stop = asyncio.Event()
    waiting = asyncio.Event()
    now = 0
    waits = []

    async def sleep(seconds):
        nonlocal now
        waits.append(seconds)
        if len(waits) == 1:
            now = 1
            stop.set()
            await asyncio.Event().wait()
        now += seconds

    limiter = TargetRateLimiter(clock=lambda: now, sleep=sleep)
    key = ("onebot", "group", "10001")

    async def queue_manual():
        waiting.set()
        with pytest.raises(DispatchAbortedError):
            async with limiter.acquire_slot(*key, mode="manual", abort_events=(stop,)):
                pytest.fail("cancelled manual recipient acquired a turn")

    async with asyncio.timeout(2):
        async with limiter.acquire_slot(*key, mode=owner, interval_seconds=5) as lease:
            lease.mark_sent()
            manual = asyncio.create_task(queue_manual())
            await waiting.wait()
            assert lease.state.waiters
            await lease.wait(delay)
            await manual
            assert waits == expected
            assert lease.remaining_wait() == 0
        assert not lease.state.waiters and not lease.state.manual_intervals
        assert not lease.state.busy and lease.state.interval_removed is None


@pytest.mark.parametrize(
    ("slow", "peer"), [("onebot", "qq"), ("qq", "onebot"), ("mixed", "onebot")]
)
async def test_render_isolation_preserves_global_cap(traffic, slow, peer):
    d = traffic.dispatcher
    batches = [
        await dual(traffic, [str(40000 + i), f"OPENID_{40000 + i}"])
        if slow == "mixed"
        else await traffic.enqueue(slow, 1)
        for i in range(16)
    ]
    ids = [b.item_id for b in batches]
    prepare = traffic.handler.prepare_message
    renders = set()

    async def blocked(item, **kwargs):
        if item.id in ids:
            renders.add(item.id)
            await asyncio.Event().wait()
        return await prepare(item, **kwargs)

    traffic.handler.prepare_message = blocked
    async with asyncio.timeout(12):
        result = await d.release_items(ids)
        await until(lambda: len(renders) == 15)
        fast = await traffic.submit(peer, 1)
        await traffic.wait(fast)
        assert len(fast.receipts) == 1 and not any(b.posts for b in batches)
        assert len(renders) == 15 and d._preparation_slots._value == 1
        await d.abort_batch(result.batch_id)
        assert d._preparation_slots._value == 16
        assert all(s._value == 15 for s in d._channel_preparation.values())


@pytest.mark.parametrize("channel", ["onebot", "qq"])
async def test_delayed_channel_check_cannot_block_other_batches(traffic, channel):
    d = traffic.dispatcher
    protocol = "onebot" if channel == "onebot" else "official_qq"
    validate = traffic.handler.validate_before_release
    released = False
    active = 0

    async def blocked(item):
        nonlocal active
        if released and item.id == slow.item_id:
            active += 1
            try:
                await asyncio.Event().wait()
            finally:
                active -= 1
        return await validate(item)

    async with asyncio.timeout(12):
        full = await traffic.submit(channel, 15, hold=15)
        await full.full.wait()
        slow = await traffic.enqueue(channel, 15)
        traffic.handler.validate_before_release = blocked
        slow.batch_id = (await d.release_items([slow.item_id])).batch_id
        await until(lambda: slow.groups <= traffic.eligible.keys())
        prior = await traffic.submit(channel, 1)
        await prior.waiting.wait()
        released = True
        full.resume.set()
        await traffic.wait(full, prior)
        await until(lambda: active == 2)
        later = await traffic.submit(channel, 1)
        await traffic.wait(later)
        assert len(prior.receipts) == len(later.receipts) == 1
        assert not slow.posts and active == 2
        assert d._network._value == 16 and d._channel_network[protocol]._value == 15
        await d.abort_batch(slow.batch_id)
        assert not active and d._validation_slots[protocol]._value == 16
