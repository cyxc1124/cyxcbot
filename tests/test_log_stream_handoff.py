"""Continuous publication must not trap a subscriber in the replay handoff."""

import asyncio

from test_logs_sse import api as api
from test_logs_sse import entry

from shared.logging.broadcast import MAX_HANDOFF_PASSES, MAX_HISTORY


async def test_handoff_reaches_live_loop_under_continuous_publication(api, monkeypatch):
    logs, hub = api
    subscribe = hub.subscribe
    live_reads = 0

    def subscribe_and_publish(**kwargs):
        queue = subscribe(**kwargs)
        get = queue.get

        async def live_get():
            nonlocal live_reads
            live_reads += 1
            return await get()

        monkeypatch.setattr(queue, "get", live_get)
        hub.publish(entry("first"))
        return queue

    monkeypatch.setattr(hub, "subscribe", subscribe_and_publish)
    stream = logs._stream_logs("INFO")
    try:
        async with asyncio.timeout(10):
            assert (await anext(stream))["entry_id"] == 1
            # The producer refills the queue before every resume, including
            # during handoff. The filtered records create gaps in the IDs.
            for index in range(1, 20_000):
                hub.publish(entry("hidden", "DEBUG"))
                hub.publish(entry(str(index)))
                await asyncio.sleep(0)
                assert (await anext(stream))["entry_id"] == 2 * index + 1
                if index == 2 * MAX_HANDOFF_PASSES:
                    assert live_reads > 0
        assert hub.history_size == 2 * MAX_HISTORY
    finally:
        await stream.aclose()
    assert not hub._subscribers
