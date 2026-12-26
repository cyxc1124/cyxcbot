"""旧监控不能把 SDK 钩子提供的替代结果记作协议回执。"""

import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebot.adapters.onebot.v11.config import Config
from nonebot.adapters.qq import Adapter as QQAdapter
from nonebot.adapters.qq import Bot as QQBot
from nonebot.drivers import HTTPClientMixin, Response
from nonebot.exception import MockApiException
from test_official_qq_adapter import _official_event
from yarl import URL

from shared.adapter import outbound
from shared.notify.delivery import DeliveryJournal, PendingDelivery, send_pending_target

pytestmark = pytest.mark.asyncio


def _qq(monkeypatch, calls, outcome):
    class Peer:
        _call_api = QQAdapter._call_api

        def get_api_base(self):
            return URL("https://qq.invalid/")

        def get_auth_base(self):
            return URL("https://qq.invalid/ready")

        async def request(self, request):
            if request.url.path == "/ready":
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            calls.append(request.url.path)
            if outcome == "sent":
                return Response(200, content=b'{"id":"confirmed"}')
            if outcome == "uncertain":
                return Response(503, content=b"{}")
            return Response(403, content=b'{"code":40054013}')

    bot = QQBot(Peer(), "1", SimpleNamespace(id="1", secret=""))
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_locks", {})
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    return bot


def _onebot(monkeypatch, calls, outcome, transport):
    class Peer:
        _call_api = Adapter._call_api
        _result_store = ResultStore()
        config = SimpleNamespace(api_timeout=2)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})
        driver = Mock(spec=HTTPClientMixin)
        connections = {}

    def reply(api):
        calls.append(api)
        if outcome == "sent":
            return {"status": "ok", "retcode": 0, "data": {"message_id": -13}}
        if outcome == "uncertain":
            return {"status": "async", "retcode": 1, "data": {"message_id": -13}}
        return {"status": "failed", "retcode": 100, "data": None}

    async def request(req):
        return Response(200, content=json.dumps(reply(req.url.path)).encode())

    async def send(frame):
        data = json.loads(frame)
        Peer._result_store.add_result(dict(reply(data["action"]), echo=data["echo"]))

    Peer.driver.request = request
    if transport == "ws":
        Peer.connections["1"] = SimpleNamespace(send=send, closed=False)
    bot = Bot(Peer(), "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    return bot


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("transport", ["qq", "http", "ws"])
@pytest.mark.parametrize("outcome", ["skipped", "sent", "rejected", "uncertain"])
async def test_active_receipt_ignores_hook_result(
    monkeypatch, scope, transport, outcome
):
    calls, hooks, saves = [], [], []
    if transport == "qq":
        bot = _qq(monkeypatch, calls, outcome)
        address = "OPENID"
    else:
        bot = _onebot(monkeypatch, calls, outcome, transport)
        address = "10001"
    mock = {"id": "local", "message_id": 8}

    async def before(owner, api, data):
        hooks.append(("before", owner))
        if outcome == "skipped":
            raise MockApiException(mock)

    async def after(owner, exc, api, data, result):
        hooks.append(("after", owner))
        if outcome == "sent":
            if transport == "qq":
                result.id = ""
            else:
                result.clear()
            raise MockApiException({})
        if outcome == "rejected":
            if transport == "qq":
                exc.body.clear()
            else:
                exc.info.clear()
        raise MockApiException(mock)

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    monkeypatch.setattr(bot, "_called_api_hook", {after})
    send = outbound.send_group if scope == "group" else outbound.send_user
    pending = PendingDelivery(Message("body"), [], [])
    getattr(pending, f"{scope}s").append(address)

    async def save():
        saves.append(pending.to_data())

    result = await send_pending_target(
        scope,
        address,
        partial(send, address, pending.message, can_send=outbound.RequireReceipt(None)),
        journal=DeliveryJournal(pending, save),
        on_part_sent=None,
    )
    assert hooks == [("before", bot), ("after", bot)]
    assert len(calls) == int(outcome != "skipped")
    assert result is not None and result.success == (outcome == "sent")
    restored = PendingDelivery.from_data(saves[-1])
    # OneBot 明确失败允许后续重试，QQ 用户拒收则终止。
    retry = outcome == "skipped" or (transport != "qq" and outcome == "rejected")
    assert restored.outcomes == ({} if retry else {f"{scope}:{address}": outcome})
    assert getattr(restored, f"{scope}s") == ([address] if retry else [])
    assert getattr(restored, f"{scope}_starts") == (
        {address: 1} if outcome == "sent" else {}
    )


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("when", ["before", "after"])
async def test_passive_reply_still_uses_native_hooks(monkeypatch, scope, when):
    calls = []
    bot = _qq(monkeypatch, calls, "rejected")
    event = _official_event(scope)
    remaining = outbound.official_reply_remaining(event)

    async def mock(*args):
        raise MockApiException({"id": "local"})

    name = "_calling_api_hook" if when == "before" else "_called_api_hook"
    monkeypatch.setattr(outbound._QQPostBot, name, {mock})
    await outbound.send_event_text(bot, event, "reply")
    assert len(calls) == int(when == "after")
    assert outbound.official_reply_remaining(event) == remaining - 1
