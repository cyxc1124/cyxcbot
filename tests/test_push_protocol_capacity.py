"""Saturating one channel must leave the other free to render."""

import asyncio

import pytest
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
    _FakeHandler,
    _part_request,
)
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_gateway import _wait_for


@pytest.mark.parametrize("slow,peer", [("10000", "QQ_FAST"), ("QQ_SLOW", "10000")])
@pytest.mark.parametrize("waiting", [14, 15])
async def test_prepare_admission(dispatcher_env, slow, peer, waiting):
    store, d, *_ = dispatcher_env
    names = [slow + str(i) for i in range(15 + waiting)]
    rendered = set()
    submitted = []
    entered = asyncio.Event()
    ready = asyncio.Event()
    validated = asyncio.Event()
    transmitted = asyncio.Event()

    async def validate(item):
        if item.event_id == "999":
            entered.set()
            await ready.wait()
            validated.set()
        return ReleaseValidationResult("valid")

    async def render(item, **kwargs):
        if item.event_id != "999":
            rendered.add(item.id)
            try:
                await asyncio.Event().wait()
            finally:
                rendered.remove(item.id)
        return PreparedPushMessage(
            {}, total_parts_by_channel={CHANNEL_ONEBOT: 1, CHANNEL_OFFICIAL_QQ: 1}
        )

    async def submit(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        assert await can_send.before_part() and can_send.take_permit()
        submitted.append(target.target_id)
        transmitted.set()
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    d.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups={"100": set(names) | {peer}},
            validation_fn=validate,
            prepare_fn=render,
            on_send=submit,
        ),
    )
    ids = [
        (await store.enqueue(_part_request(str(500 + i), name))).item_id
        for i, name in enumerate(names)
    ]
    fast = await store.enqueue(_part_request("999", peer))

    async with asyncio.timeout(12):
        batch1 = await d.release_items(ids[:15])
        try:
            await _wait_for(lambda: len(rendered) == 15)
            batch2 = await d.release_items([*ids[15:], fast.item_id])
            try:
                await entered.wait()
                await _wait_for(lambda: len(d._preparation_changed._waiters) == waiting)
                ready.set()
                await validated.wait()
                await asyncio.wait_for(transmitted.wait(), timeout=1.0)
                assert submitted == [peer]
            finally:
                await d.abort_batch(batch2.batch_id)
        finally:
            await d.abort_batch(batch1.batch_id)
    assert not rendered and d._preparation_slots._value == 16
