"""Native OneBot hooks must finish before an irrevocable handoff to the driver."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebot.drivers import HTTPClientMixin, Response
from nonebot.exception import MockApiException
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as _api_env
from test_push_admin_auto import _settings, _stage
from test_push_admin_contract import _api, _onebot
from test_push_auto_deadlines import _online
from test_push_dispatcher import dispatcher_env as _dispatcher_env
from test_push_transport import _dispatch_text

from shared.adapter import outbound
from shared.db.defaults import utcnow
from shared.push.permit import SubmissionPermit

api_env = _api_env
dispatcher_env = _dispatcher_env


def _socket_bot(monkeypatch, calls, *, mode="ok"):
    class Socket:
        async def send(self, data):
            calls.append(json.loads(data)["action"])

    class Store:
        def get_seq(self):
            calls.append("seq")
            return 42

        async def fetch(self, seq, timeout):
            calls.append("fetch")
            if mode == "timeout":
                raise TimeoutError
            if mode == "retry" and calls.count("fetch") == 1:
                return {"status": "failed", "retcode": 100}
            return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    class Transport:
        _call_api = Adapter._call_api
        connections = {"1": Socket()}
        config = SimpleNamespace(api_timeout=3)
        _result_store = Store()

    bot = Bot(Transport(), "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot, bot])
    return bot


@pytest.mark.parametrize("change", ["expire", "unsubscribe", "abort", "deadline"])
async def test_waiting_hook_does_not_hold_slot_or_attempt(api_env, monkeypatch, change):
    d = api_env["dispatcher"]
    d._network = asyncio.Semaphore(1)
    _onebot(api_env, monkeypatch, None)
    calls = []
    bot = _socket_bot(monkeypatch, calls)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def hold(sender, api, data):
        if data["group_id"] == 10001:
            entered.set()
            await resume.wait()

    monkeypatch.setattr(bot, "_calling_api_hook", {hold})
    request = _claim_request("10001")
    if change == "deadline":
        await _online(api_env)
        await _settings(api_env, 0, limited=False)
        plan = await _stage(
            api_env, replace(request, event_time=utcnow() - timedelta(minutes=2))
        )
        item, bid = plan.item_id, plan.batch_id
        d.start_auto(plan)
    else:
        item = (await d.store.enqueue(request)).item_id
        bid = (await d.release_items([item])).batch_id
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert not d._network.locked()
        assert not (await _api(api_env, f"queue/{item}"))["delivery_attempts"]
        # Unmanaged sends on the same account retain their normal adapter and hook.
        await outbound.send_group("10002", Message("command"))
        assert calls == ["seq", "send_group_msg", "fetch"]
        if change == "expire":
            assert await d.store.expire_item(item, reason="事件失效")
        elif change == "unsubscribe":
            async with d.session() as db, db.begin():
                await d.store.revoke_removed(db, "dynamic_monitor", "100", set())
        elif change == "abort":
            await asyncio.wait_for(d.abort_batch(bid), 3)
        else:
            await _settings(api_env, 1, limited=False)
            await asyncio.wait_for(d.wait_for_batch(bid), 3)
    finally:
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(bid), 3)
    row = await _api(api_env, f"queue/{item}")
    assert not row["delivery_attempts"]
    assert calls == ["seq", "send_group_msg", "fetch"]
    if change == "deadline":
        assert row["enqueue_reason"] == "online_timeout"


async def test_abort_preserves_submitted_receipt(api_env, monkeypatch):
    d = api_env["dispatcher"]
    _onebot(api_env, monkeypatch, None)
    calls = []
    bot = _socket_bot(monkeypatch, calls)
    entered, resume = asyncio.Event(), asyncio.Event()
    fetch = bot.adapter._result_store.fetch

    async def observe(sender, api, data):
        calls.append("calling")

    async def hold(*args):
        entered.set()
        await resume.wait()
        return await fetch(*args)

    monkeypatch.setattr(bot, "_calling_api_hook", {observe})
    monkeypatch.setattr(bot.adapter._result_store, "fetch", hold)
    item = (await d.store.enqueue(_claim_request("10001"))).item_id
    bid = (await d.release_items([item])).batch_id
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await _api(api_env, f"batches/{bid}/abort", {}, status=202)
        assert calls == ["calling", "seq", "send_group_msg"]
    finally:
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(bid), 3)
    row = await _api(api_env, f"queue/{item}")
    assert [a["status"] for a in row["delivery_attempts"]] == ["confirmed"]
    assert calls == ["calling", "seq", "send_group_msg", "fetch"]


@pytest.mark.parametrize(
    "mode,status",
    [
        ("mock", "failed"),
        ("retarget", "failed"),
        ("timeout", "uncertain"),
        ("retry", "sent"),
        ("ok", "sent"),
    ],
)
async def test_sdk_hooks_and_real_receipt(dispatcher_env, monkeypatch, mode, status):
    calls = []
    bot = _socket_bot(monkeypatch, calls, mode=mode)
    original = SubmissionPermit.take

    def take(permit, attempt):
        calls.append("permit")
        return original(permit, attempt)

    async def before(sender, api, data):
        calls.append("calling" if sender is bot else "wrong bot")
        if mode == "mock":
            raise MockApiException({"message_id": 77})
        if mode == "retarget":
            data["user_id"] = 10002

    async def after(sender, exc, api, data, result):
        calls.append("called" if sender is bot else "wrong bot")
        raise MockApiException({"message_id": 77} if exc else {})

    monkeypatch.setattr(SubmissionPermit, "take", take)
    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    monkeypatch.setattr(bot, "_called_api_hook", {after})
    target = await _dispatch_text(dispatcher_env, "user", "10001")
    assert target.status == status
    transport = (
        []
        if mode in ("mock", "retarget")
        else ["seq", "permit", "send_private_msg", "fetch"]
    )
    assert calls == ["calling", *transport, "called"] * (2 if mode == "retry" else 1)


async def test_http_keeps_sdk_credentials_and_driver(dispatcher_env, monkeypatch):
    driver = Mock(spec=HTTPClientMixin)
    config = SimpleNamespace(
        onebot_api_roots={"1": "https://onebot.invalid/"},
        onebot_access_token=uuid4().hex,
    )

    class Transport:
        _call_api = Adapter._call_api
        connections = {}
        onebot_config = config

    adapter = Transport()
    adapter.config = SimpleNamespace(api_timeout=3)
    adapter.driver = driver
    driver.request.return_value = Response(
        200, content=b'{"status":"ok","retcode":0,"data":{"message_id":1}}'
    )
    bot = Bot(adapter, "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    target = await _dispatch_text(dispatcher_env, "group", "10001")
    assert target.status == "sent" and bot.adapter is adapter
    driver.request.assert_awaited_once()
    request = driver.request.await_args.args[0]
    assert request.headers["Authorization"] == f"Bearer {config.onebot_access_token}"
    assert request.url.path == "/send_group_msg"
