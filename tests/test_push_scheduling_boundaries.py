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
