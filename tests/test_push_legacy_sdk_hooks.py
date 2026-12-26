"""SDK 已返回结果后再取消调用，保留实际回执和分段进度。"""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebot.adapters.onebot.v11.config import Config
from nonebot.drivers import HTTPClientMixin, Response
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect

from shared.adapter import outbound
from shared.notify.delivery import DeliveryJournal, PendingDelivery, send_pending_target


async def _cancel_after_response(target, entered, outcome):
    pending = PendingDelivery(Message("body"), [target], [])
    saved = []

    async def save():
        saved.append(pending.to_data())

    task = asyncio.create_task(
        send_pending_target(
            "group",
            target,
            partial(
                outbound.send_group, target, pending.message, can_send=lambda: True
            ),
            journal=DeliveryJournal(pending, save),
            on_part_sent=None,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    restored = PendingDelivery.from_data(saved[-1])
    assert restored.outcomes == {f"group:{target}": outcome}
    assert restored.group_starts == ({target: 1} if outcome == "sent" else {})
    assert not restored.groups


@pytest.mark.parametrize("transport", ["http", "ws"])
@pytest.mark.parametrize(
    "status,code,mid,outcome",
    [
        ("ok", 0, -17, "sent"),
        ("ok", 0, None, "uncertain"),
        ("ok", 9, 17, "uncertain"),
        ("async", 1, 17, "uncertain"),
    ],
)
async def test_onebot_called_hook_cancelled(
    monkeypatch, transport, status, code, mid, outcome
):
    entered = asyncio.Event()
    echo = ResultStore()
    calls = []
    envelope = {"status": status, "retcode": code, "data": {"message_id": mid}}

    class Peer:
        _call_api = Adapter._call_api
        _result_store = echo
        config = SimpleNamespace(api_timeout=2)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})
        driver = Mock(spec=HTTPClientMixin)
        connections = {}

    async def request(req):
        calls.append(req.url.path)
        return Response(200, content=json.dumps(envelope).encode())

    async def send(frame):
        data = json.loads(frame)
        calls.append(data["action"])
        echo.add_result(dict(envelope, echo=data["echo"]))

    async def wait_after_call(*args):
        entered.set()
        await asyncio.Event().wait()

    peer = Peer()
    peer.driver.request = request
    if transport == "ws":
        peer.connections["1"] = SimpleNamespace(send=send, closed=False)
    bot = Bot(peer, "1")
    monkeypatch.setattr(bot, "_called_api_hook", {wait_after_call})
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot, bot])
    await _cancel_after_response("1001", entered, outcome)
    assert len(calls) == 1 and not echo._futures


@pytest.mark.parametrize("point", ["hook", "clock"])
@pytest.mark.parametrize(
    "status,body,outcome",
    [
        (200, b'{"id":"confirmed"}', "sent"),
        (200, b'{"id":"ack","code":40054013}', "uncertain"),
        (403, b'{"code":40054013}', "rejected"),
        (503, b'{"code":40054013}', "uncertain"),
    ],
)
async def test_official_cancelled_after_http_response(
    dispatcher_env, monkeypatch, point, status, body, outcome
):
    entered = asyncio.Event()
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return Response(status, content=body)

    async def wait_after_call(*args):
        entered.set()
        await asyncio.Event().wait()

    _connect(dispatcher_env, monkeypatch, respond, Message("body"), accounts=2)
    monkeypatch.setattr(outbound, "_OFFICIAL_STARTED_AT", 0)
    if point == "hook":
        monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
        monkeypatch.setattr(outbound._QQPostBot, "_called_api_hook", {wait_after_call})
    else:
        monkeypatch.setattr(dispatcher_env[2], "record_official_reply", wait_after_call)
    await _cancel_after_response("OPENID", entered, outcome)
    assert len(calls) == 1
