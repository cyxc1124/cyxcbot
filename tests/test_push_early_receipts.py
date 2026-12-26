import asyncio
import json
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter, Bot
from nonebot.drivers import Request, Response
from nonebot.drivers.fastapi import FastAPIWebSocket
from sqlalchemy import select
from starlette.websockets import WebSocket
from test_push_sdk_hooks import _http_bot
from test_push_transport import _dispatch_text
from test_push_transport import dispatcher_env as dispatcher_env

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushDispatchJob, PushTargetClock


async def facts(dispatcher):
    async with dispatcher.session() as db:
        attempts = [
            (attempt.part_key, attempt.status)
            for attempt in await db.scalars(
                select(PushAttempt).order_by(PushAttempt.id)
            )
        ]
        clocks = [
            (clock.channel, clock.target_type, clock.target_id)
            for clock in await db.scalars(select(PushTargetClock))
        ]
        phases = list(await db.scalars(select(PushDispatchJob.phase)))
        return attempts, clocks, phases


@pytest.mark.parametrize(
    ("envelope", "observed"),
    [
        ({"status": "failed"}, "uncertain"),
        ({"status": "failed", "retcode": None}, "uncertain"),
        ({"status": "failed", "retcode": True}, "uncertain"),
        ({"status": "failed", "retcode": []}, "uncertain"),
        ({"status": "failed", "retcode": 1}, "uncertain"),
        ({"status": "failed", "retcode": 100}, "sent"),
        ({"status": "async", "retcode": 1}, "uncertain"),
        ({"status": "ok", "data": {"message_id": 489}}, "sent"),
        ({"status": "ok", "retcode": 0, "data": {"message_id": 489}}, "sent"),
    ],
)
async def test_onebot_http_response_facts(
    dispatcher_env, monkeypatch, envelope, observed
):
    dispatcher = dispatcher_env[1]
    submissions, deliveries = [], []
    first = _http_bot(monkeypatch, [])
    second = _http_bot(monkeypatch, [])

    async def unexpected(request):
        submissions.append((1, request.url.path))
        if not (type(envelope.get("retcode")) is int and envelope["retcode"] == 100):
            # The simulated peer delivered the message before responding.
            deliveries.append(1)
        return Response(200, content=json.dumps(envelope).encode())

    async def confirm(request):
        submissions.append((2, request.url.path))
        deliveries.append(2)
        return Response(
            200, content=b'{"status":"ok","retcode":0,"data":{"message_id":760}}'
        )

    first.adapter.driver.request.side_effect = unexpected
    second.adapter.driver.request.side_effect = confirm
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [first, second])

    target = await _dispatch_text(dispatcher_env, "user", "10001")
    attempts, clocks, phases = await facts(dispatcher)
    print(
        "HTTP",
        envelope,
        "posts",
        submissions,
        "deliveries",
        deliveries,
        "receipt",
        attempts,
        "target",
        target.status,
        target.part_progress,
        "clocks",
        clocks,
        "jobs",
        phases,
        flush=True,
    )
    assert (target.status, target.part_progress) == (observed, int(observed == "sent"))
    if envelope.get("retcode") == 100:
        assert [n for n, _ in submissions] == [1, 2]
        assert deliveries == [2]
        assert attempts == [("body:0", "rejected"), ("body:0", "confirmed")]
    else:
        assert [n for n, _ in submissions] == [1]
        assert attempts == [
            ("body:0", "unknown" if observed == "uncertain" else "confirmed")
        ]
    assert len(clocks) == 1 and phases == ["closed"]


@pytest.mark.parametrize("arrival", ["during_send", "after_send"])
async def test_onebot_ws_immediate_echo(dispatcher_env, monkeypatch, arrival):
    dispatcher = dispatcher_env[1]
    store = ResultStore()
    receiver_started = asyncio.Event()
    receiver_finished = asyncio.Event()
    frames = asyncio.Queue()
    requests = []
    echo_order = []
    monkeypatch.setattr(Adapter, "_result_store", store)

    async def simulate_server():
        receiver_started.set()
        data = await frames.get()
        if arrival == "after_send":
            async with asyncio.timeout(1):
                while not store._futures:
                    await asyncio.sleep(0)
        reply = dict(
            echo=data["echo"], status="ok", retcode=0, data={"message_id": 753}
        )
        echo_order.append(
            (int(data["echo"]) in store._futures, reply["data"]["message_id"])
        )
        # The OneBot SDK uses this entry point when its receive loop sees a frame.
        Adapter.json_to_event(reply)
        receiver_finished.set()

    async def asgi_receive():
        return {"type": "websocket.connect"}

    async def asgi_send(frame):
        if frame["type"] == "websocket.accept":
            return
        request = json.loads(frame["text"])
        requests.append(request)
        frames.put_nowait(request)
        if arrival == "during_send":
            # The same protocol frame is visible to the peer as the send yields.
            await receiver_finished.wait()

    websocket = FastAPIWebSocket(
        request=Request("GET", "ws://onebot.invalid/"),
        websocket=WebSocket({"type": "websocket"}, asgi_receive, asgi_send),
    )
    await websocket.accept()

    class Transport:
        _call_api = Adapter._call_api
        connections = {"1": websocket}
        config = SimpleNamespace(api_timeout=0.10)
        _result_store = store

    server = asyncio.create_task(simulate_server())
    await receiver_started.wait()
    bot = Bot(Transport(), "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    try:
        target = await _dispatch_text(dispatcher_env, "user", "10001")
        attempts, clocks, phases = await facts(dispatcher)
        print(
            "WS",
            arrival,
            "echo waiter/message id",
            echo_order,
            "requests",
            len(requests),
            "receipt",
            attempts,
            "target",
            target.status,
            target.part_progress,
            "clocks",
            clocks,
            "jobs",
            phases,
            flush=True,
        )
        assert len(requests) == 1 and not store._futures
        assert echo_order == [(True, 753)]
        assert attempts == [("body:0", "confirmed")]
        assert (target.status, target.part_progress) == (("sent", 1))
        assert len(clocks) == 1 and phases == ["closed"]
    finally:
        await asyncio.wait_for(server, 1)
