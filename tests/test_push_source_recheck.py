"""Pinned source recheck around the second scheduler wait."""

import asyncio
from dataclasses import replace

import pytest
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api
from test_push_pressure import Batch
from test_push_pressure import traffic as traffic

from shared.push.contracts import ReleaseValidationResult
from shared.push.types import EVENT_TYPE_PINNED


async def until(condition):
    while not condition():
        await asyncio.sleep(0.005)


async def enqueue_pin(traffic, channel):
    prefix = "OPENID_" if channel == "qq" else ""
    group = f"{prefix}{20001 + len(traffic.by_group)}"
    traffic.handler.active_groups["100"].add(group)
    request = replace(
        _claim_request(group),
        event_type=EVENT_TYPE_PINNED,
        event_id=str(len(traffic.batches)),
    )
    item_id = (await traffic.dispatcher.store.enqueue(request)).item_id
    probe = Batch({group}, False, 0, item_id)
    traffic.by_group[group] = probe
    traffic.batches.append(probe)
    return probe


@pytest.mark.parametrize(("channel", "peer"), [("onebot", "qq"), ("qq", "onebot")])
@pytest.mark.parametrize("unpin", ["before_recheck_result", "in_validated_queue"])
async def test_remote_unpin_after_check_before_final_slot(
    traffic, channel, peer, unpin
):
    run = traffic.dispatcher
    validate = traffic.handler.validate_before_release
    checking = asyncio.Event()
    finish_check = asyncio.Event()
    remote_pinned = True
    observations = []

    async with asyncio.timeout(12):
        steady = await traffic.submit("qq", 8, hold=8)
        extra = await traffic.submit("onebot", 7, hold=7)
        await extra.full.wait()
        await steady.full.wait()
        gate = await traffic.submit(peer, 1, hold=1)
        await gate.full.wait()
        probe = await enqueue_pin(traffic, channel)

        async def source_status(item):
            if item.id == probe.item_id:
                assert item.event_type == EVENT_TYPE_PINNED
                if probe.waiting.is_set():
                    checking.set()
                    await finish_check.wait()
                observations.append(remote_pinned)
                if not remote_pinned:
                    return ReleaseValidationResult("expired", "动态已取消置顶")
            return await validate(item)

        traffic.handler.validate_before_release = source_status
        probe.batch_id = (await run.release_items([probe.item_id])).batch_id
        await probe.waiting.wait()
        await until(run._network_turn.locked)
        overtaker = await traffic.submit(peer, 1, hold=1)
        await overtaker.waiting.wait()
        gate.resume.set()
        await checking.wait()
        await overtaker.full.wait()
        assert run._network._value == 0

        if unpin == "before_recheck_result":
            remote_pinned = False
            finish_check.set()
            await traffic.wait(probe)
            assert not probe.posts and observations[-1] is False
        else:
            finish_check.set()
            await until(run._validated_turn.locked)
            assert not probe.posts and observations[-1] is True
            # Only the mocked remote source changed. The queue has received no
            # poll result or persisted revocation. Subscription still exists.
            remote_pinned = False
            await asyncio.sleep(0.05)
            assert not probe.posts and observations[-1] is True

        overtaker.resume.set()
        await traffic.wait(probe, gate, overtaker)
        steady.resume.set()
        extra.resume.set()
        await traffic.wait(steady, extra)

    row = await run.store.get_item(probe.item_id)
    assert row.event_type == EVENT_TYPE_PINNED
    assert run._network._value == 16
    assert observations[-1] is False
    assert row.status == "expired" and not probe.posts
    traffic.batches.remove(probe)
    await traffic.verify()


async def test_slow_qq_validations_leave_onebot_capacity(traffic):
    """OneBot can post while all QQ source validation slots are occupied."""
    run = traffic.dispatcher
    validate = traffic.handler.validate_before_release
    blocked = set()
    all_checking = asyncio.Event()
    unblock = asyncio.Event()
    slow = []
    async with asyncio.timeout(12):
        for _ in range(16):
            slow.append(await traffic.enqueue("qq", 1))
        slow_ids = {batch.item_id for batch in slow}

        async def source_status(item):
            if item.id in slow_ids:
                blocked.add(item.id)
                if blocked == slow_ids:
                    all_checking.set()
                await unblock.wait()
            return await validate(item)

        traffic.handler.validate_before_release = source_status
        batch_id = (await run.release_items([batch.item_id for batch in slow])).batch_id
        for batch in slow:
            batch.batch_id = batch_id
        await all_checking.wait()
        assert (
            run._validation_slots["official_qq"]._value == 0
            and run._network._value == 16
        )
        probe = await traffic.submit("onebot", 1)

        await traffic.wait(probe)
        assert len(probe.posts) == len(probe.receipts) == 1
        assert run._validation_slots["official_qq"]._value == 0
        assert not unblock.is_set() and run._network._value == 16

        response = await _api(traffic.env, f"batches/{batch_id}/abort", {}, status=202)
        await traffic.wait(probe, slow[0])
        assert response["batch"]["execution_phase"] == "stopping"
        assert len(probe.posts) == len(probe.receipts) == 1
        assert (await run.get_batch(batch_id)).status == "aborted"
        assert all(not batch.posts for batch in slow)
        assert run._network._value == run._validation_slots["official_qq"]._value == 16
        assert not run._checks and not run._check_waiters and not run._active_batches
        assert not any(s.busy or s.waiters for s in run.rate_limiter._targets.values())
        for batch in slow:
            row = await run.store.get_item(batch.item_id)
            assert row.status == "pending"
            assert all(
                t.owner_batch_id is None and t.in_flight_part is None
                for t in row.targets
            )
