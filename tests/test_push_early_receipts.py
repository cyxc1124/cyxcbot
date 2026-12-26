import asyncio
import json
from types import SimpleNamespace

import pytest
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter, Bot
from nonebot.adapters.onebot.v11.config import Config
from nonebot.drivers import Request, Response
from nonebot.drivers.fastapi import FastAPIWebSocket
from sqlalchemy import select
from starlette.websockets import WebSocket
from test_push_sdk_hooks import _http_bot
from test_push_transport import _dispatch_text
from test_push_transport import dispatcher_env as dispatcher_env

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushDispatchJob, PushTargetClock
from shared.push.permit import SubmissionPermit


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


@pytest.mark.parametrize(
    "arrival",
    ["during_send", "after_send", "send_failure", "send_cancel", "fetch_cancel"],
)
async def test_onebot_ws_immediate_echo(dispatcher_env, monkeypatch, arrival):
    dispatcher = dispatcher_env[1]
    store = ResultStore()
    receiver_started = asyncio.Event()
    receiver_finished = asyncio.Event()
    frames = asyncio.Queue()
    requests = []
    sender = None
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
        if arrival in {"send_failure", "send_cancel"}:
            # 唤醒发送协程排在 SDK 的 fetch 协程之前，回执已到达。
            receiver_finished.set()
        if arrival == "fetch_cancel":
            sender.cancel()
        Adapter.json_to_event(reply)
        receiver_finished.set()

    async def asgi_receive():
        return {"type": "websocket.connect"}

    async def asgi_send(frame):
        nonlocal sender
        if frame["type"] == "websocket.accept":
            return
        sender = asyncio.current_task()
        request = json.loads(frame["text"])
        requests.append(request)
        frames.put_nowait(request)
        if arrival in {"during_send", "send_failure", "send_cancel"}:
            # The same protocol frame is visible to the peer as the send yields.
            await receiver_finished.wait()
            if arrival == "send_failure":
                raise OSError("disconnected")
            if arrival == "send_cancel":
                raise asyncio.CancelledError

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


@pytest.mark.parametrize(
    "outcome", ["missing", "conflicting", "rejected", "timeout", "echo_at_timeout"]
)
async def test_onebot_ws_failure_requires_unambiguous_echo(
    dispatcher_env, monkeypatch, outcome
):
    store = ResultStore()
    monkeypatch.setattr(Adapter, "_result_store", store)
    requests, backup = [], []
    if outcome == "echo_at_timeout":
        fetch = store.fetch

        async def expire_on_wakeup(seq, wait):
            # 让 SDK 超时回调先于已收到 echo 的等待任务恢复，模拟同轮到达。
            async with asyncio.timeout(0):
                return await fetch(seq, wait)

        monkeypatch.setattr(store, "fetch", expire_on_wakeup)

    async def send(frame):
        echo = json.loads(frame)["echo"]
        requests.append(echo)
        if outcome == "timeout":
            return
        if outcome == "echo_at_timeout":
            Adapter.json_to_event(
                dict(echo=echo, status="ok", data={"message_id": 753})
            )
            return
        if outcome != "missing":
            reply = dict(echo=echo, status="failed", retcode=100)
            if outcome == "conflicting":
                reply["data"] = {"message_id": 753}
            Adapter.json_to_event(reply)
        raise OSError("disconnected")

    class Transport:
        _call_api = Adapter._call_api
        connections = {"1": SimpleNamespace(send=send)}
        config = SimpleNamespace(api_timeout=0.05)
        _result_store = store

    bots = [Bot(Transport(), "1"), _http_bot(monkeypatch, backup)]
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: bots)
    target = await _dispatch_text(dispatcher_env, "user", "10001")
    attempts, clocks, phases = await facts(dispatcher_env[1])
    assert len(requests) == 1 and not store._futures
    if outcome == "echo_at_timeout":
        assert not backup
        assert (target.status, target.part_progress) == ("sent", 1)
        assert attempts == [("body:0", "confirmed")]
    elif outcome == "rejected":
        assert backup == ["/send_private_msg"]
        assert (target.status, target.part_progress) == ("sent", 1)
        assert attempts == [("body:0", "rejected"), ("body:0", "confirmed")]
    else:
        assert not backup
        assert (target.status, target.part_progress) == ("uncertain", 0)
        assert attempts == [("body:0", "unknown")]
    assert len(clocks) == 1 and phases == ["closed"]


@pytest.mark.parametrize("route", ["removed", "closed", "invalid", "no_backup"])
async def test_onebot_no_route_does_not_consume_permit(
    dispatcher_env, monkeypatch, route
):
    first_posts, backup_posts, permits = [], [], []
    first = _http_bot(monkeypatch, first_posts)
    backup = _http_bot(monkeypatch, backup_posts)
    first.adapter._result_store = ResultStore()
    first.adapter.onebot_config = Config(
        onebot_api_roots={"1": "ftp://onebot.invalid/"} if route == "invalid" else {}
    )

    async def send(frame):
        first_posts.append(frame)

    socket = SimpleNamespace(send=send, closed=False)
    first.adapter.connections["1"] = socket

    async def disconnect(bot, api, data):
        if bot is first:
            if route == "closed":
                socket.closed = True
            else:
                first.adapter.connections.clear()

    take = SubmissionPermit.take

    def capture(permit, attempt):
        permits.append(attempt)
        return take(permit, attempt)

    monkeypatch.setattr(SubmissionPermit, "take", capture)
    monkeypatch.setattr(BaseBot, "_calling_api_hook", {disconnect})
    bots = [first] if route == "no_backup" else [first, backup]
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: bots)
    target = await _dispatch_text(dispatcher_env, "user", "10001")
    attempts, clocks, phases = await facts(dispatcher_env[1])
    assert not first_posts and phases == ["closed"]
    if route == "no_backup":
        assert not permits and not clocks
        assert attempts == [("body:0", "not_sent")]
        assert (target.status, target.part_progress) == ("failed", 0)
    else:
        assert backup_posts == ["/send_private_msg"]
        assert len(permits) == len(clocks) == 1
        assert attempts == [("body:0", "not_sent"), ("body:0", "confirmed")]
        assert (target.status, target.part_progress) == ("sent", 1)


@pytest.mark.parametrize("phase", ["send", "fetch", "duplicate"])
async def test_late_echo_does_not_disconnect_sdk_listener(
    dispatcher_env, monkeypatch, phase
):
    store = ResultStore()
    monkeypatch.setattr(Adapter, "_result_store", store)
    monkeypatch.setattr(outbound, "_PUSH_REQUEST_TIMEOUT", 0.05)
    received = asyncio.Queue()
    received.put_nowait({"type": "websocket.connect"})
    observed = []

    class Transport:
        _call_api = Adapter._call_api
        _handle_ws = Adapter._handle_ws
        _check_access_token = Adapter._check_access_token
        json_to_event = Adapter.json_to_event
        _result_store = store
        config = SimpleNamespace(api_timeout=3)
        onebot_config = Config()
        connections = {}
        bots = {}

        def bot_connect(self, bot):
            self.bots[bot.self_id] = bot

        def bot_disconnect(self, bot):
            self.bots.pop(bot.self_id)

        def get_name(self):
            return "OneBot V11"

    async def receive():
        frame = await received.get()
        if frame["type"] == "websocket.receive":
            seq = int(json.loads(frame["text"])["echo"])
            observed.append(store._futures[seq].done())
        return frame

    async def send(frame):
        if frame["type"] != "websocket.send":
            return
        echo = json.loads(frame["text"])["echo"]
        reply = {
            "type": "websocket.receive",
            "text": json.dumps(
                dict(echo=echo, status="ok", retcode=0, data={"message_id": 753})
            ),
        }
        if phase == "duplicate":
            received.put_nowait(reply)
            received.put_nowait(reply)
        elif phase == "send":
            try:
                await asyncio.Event().wait()
            finally:
                received.put_nowait(reply)
        else:
            task = asyncio.current_task()

            # 与超时相同的顺序。在 SDK fetch 收到取消、尚未移除等待对象时交付回显。
            def cancel_then_echo():
                task.cancel()
                received.put_nowait(reply)

            asyncio.get_running_loop().call_soon(cancel_then_echo)

    ws = FastAPIWebSocket(
        request=Request("GET", "ws://onebot.invalid/", headers={"x-self-id": "1"}),
        websocket=WebSocket({"type": "websocket"}, receive, send),
    )
    transport = Transport()
    listener = asyncio.create_task(transport._handle_ws(ws))
    monkeypatch.setattr(
        outbound, "iter_onebot_bots", lambda: list(transport.bots.values())
    )
    await asyncio.sleep(0)
    try:
        target = await _dispatch_text(dispatcher_env, "user", "10001")
        assert "1" in transport.bots and not ws.closed and not store._futures
        assert observed == ([False, True] if phase == "duplicate" else [True])
        assert target.status == ("sent" if phase == "duplicate" else "uncertain")
        attempts, clocks, _ = await facts(dispatcher_env[1])
        assert attempts == [
            ("body:0", "confirmed" if phase == "duplicate" else "unknown")
        ]
        assert len(clocks) == 1
    finally:
        received.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(listener, 2)
