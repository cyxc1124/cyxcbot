"""A protocol response available at the shutdown deadline can still settle."""

import asyncio

import pytest
from sqlalchemy import select
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _onebot
from test_push_onebot_hooks import _socket_bot
from test_push_sdk_hooks import _http_bot, _qq_bot

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushDispatchJob, PushTargetClock
from shared.push import permit
from shared.push.execution import _PartGuard


@pytest.mark.parametrize("channel", ["native-http", "native-ws", "native-qq"])
@pytest.mark.parametrize("with_hook", [False, True])
async def test_shutdown_deadline_with_valid_sdk_response(
    api_env, monkeypatch, channel, with_hook
):
    dispatcher = api_env["dispatcher"]
    _onebot(api_env, monkeypatch, None)
    calls, trace = [], []
    post_started, wire_ready = asyncio.Event(), asyncio.Event()
    bot = {"native-http": _http_bot, "native-ws": _socket_bot, "native-qq": _qq_bot}[
        channel
    ](monkeypatch, calls)
    recipient = "OPENID_TARGET" if channel == "native-qq" else "10001"
    dispatcher.get_handler("dynamic_monitor").active_groups["100"].add(recipient)
    loop = asyncio.get_running_loop()

    async def hook(sender, exc, api, data, result):
        trace.append(("extension", api))

    monkeypatch.setattr(bot, "_called_api_hook", {hook} if with_hook else set())
    finish = _PartGuard.finish_part

    async def observe_finish(self, *args, **kwargs):
        trace.append(("callback", kwargs["receipt"]))
        return await finish(self, *args, **kwargs)

    monkeypatch.setattr(_PartGuard, "finish_part", observe_finish)
    envelope = outbound._validate_onebot_envelope
    qq_receipt = outbound._check_qq_receipt

    def observe_envelope(result):
        envelope(result)
        trace.append(("parsed", result["data"]["message_id"]))

    def observe_qq(result):
        qq_receipt(result)
        trace.append(
            ("parsed", result["id"] if isinstance(result, dict) else result.id)
        )

    monkeypatch.setattr(outbound, "_validate_onebot_envelope", observe_envelope)
    monkeypatch.setattr(outbound, "_check_qq_receipt", observe_qq)

    async def on_wire(response):
        post_started.set()
        await wire_ready.wait()
        return response

    if channel == "native-http":
        original = bot.adapter.driver.request.side_effect

        async def respond(req):
            return await on_wire(await original(req))

        bot.adapter.driver.request.side_effect = respond
    elif channel == "native-ws":
        original = bot.adapter._result_store.fetch

        async def respond(*args):
            return await on_wire(await original(*args))

        monkeypatch.setattr(bot.adapter._result_store, "fetch", respond)
    else:
        original = bot.adapter.request

        async def respond(req):
            response = await original(req)
            return (
                await on_wire(response)
                if req.url.path.endswith("/messages")
                else response
            )

        bot.adapter.request = respond

    # Wrap just the ordinary asyncio.wait timer used in shutdown. The timeout
    # still fires and propagates naturally. This fixes event ordering at that
    # instant so the kernel response and timer are both ready in the same tick.
    call_later = loop.call_later

    def coordinate(delay, callback, *args, context=None):
        if (
            asyncio.current_task()
            and asyncio.current_task().get_name() == "real-dispatcher-shutdown"
            and callback.__name__ == "_release_waiter"
        ):

            def expire_then_wire():
                trace.append(("deadline",))
                callback(*args)
                wire_ready.set()

            return call_later(delay, expire_then_wire, context=context)
        return call_later(delay, callback, *args, context=context)

    item = (await dispatcher.store.enqueue(_claim_request(recipient))).item_id
    bid = (await dispatcher.release_items([item])).batch_id
    async with asyncio.timeout(8):
        await post_started.wait()
        monkeypatch.setattr(loop, "call_later", coordinate)
        await asyncio.create_task(
            dispatcher.shutdown(timeout=0.1), name="real-dispatcher-shutdown"
        )

    result = await _api(api_env, f"queue/{item}")
    batch = await dispatcher.get_batch(bid)
    async with dispatcher.session() as db:
        saved = [(a.status, a.part_key) for a in await db.scalars(select(PushAttempt))]
        clocks = [
            (c.channel, c.target_id) for c in await db.scalars(select(PushTargetClock))
        ]
        job_status = await db.scalar(
            select(PushDispatchJob.phase).where(PushDispatchJob.batch_id == bid)
        )
    t = result["targets"][0]
    assert trace[0] == ("deadline",)
    assert any(k == "parsed" for k, *_ in trace)
    assert len(clocks) == 1 and job_status == "closed"
    assert not permit._unsubmitted and dispatcher._network._value == 16
    assert saved == [("confirmed", "body:0")]
    assert (t["status"], t["part_progress"], result["status"], batch.status) == (
        "sent",
        1,
        "completed",
        "completed",
    )
