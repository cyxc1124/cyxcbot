"""Managed sends own their receipt even when SDK extensions interfere."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter
from nonebot.adapters.onebot.v11 import Bot as OneBot
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.qq import Adapter as QQAdapter
from nonebot.adapters.qq import Bot as QQBot
from nonebot.drivers import HTTPClientMixin, Response
from nonebot.exception import MockApiException
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _onebot
from test_push_dispatcher import PlannedTarget
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_onebot_hooks import _socket_bot
from test_push_protocol_boundary import _connect
from test_push_transport import _dispatch_text, req
from yarl import URL

from shared.adapter import outbound


def _qq_bot(monkeypatch, posts, *, mode="ok"):
    class Transport:
        _call_api = QQAdapter._call_api

        def get_auth_base(self):
            return URL("https://qq.invalid/ready")

        def get_api_base(self):
            return URL("https://qq.invalid/")

        async def request(self, request):
            if request.url.path == "/ready":
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            posts.append(request.url.path)
            if mode == "timeout":
                raise TimeoutError
            if mode == "reject":
                return Response(403, content=b'{"code":40034101}')
            return Response(200, content=b'{"id":"confirmed"}')

    bot = QQBot(Transport(), "1", SimpleNamespace(id="1", secret=""))
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    return bot


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "mode,status",
    [
        ("retarget", "failed"),
        ("mock_before", "failed"),
        ("timeout", "uncertain"),
        ("reject", "failed"),
        ("erase", "sent"),
    ],
)
async def test_qq_target_and_receipt_survive_hooks(
    dispatcher_env, monkeypatch, scope, mode, status
):
    posts, calls = [], []
    bot = _qq_bot(monkeypatch, posts, mode=mode)
    adapter = bot.adapter

    async def before(sender, api, data):
        calls.append(("before", sender))
        if mode == "retarget":
            data["group_openid" if scope == "group" else "openid"] = "OPENID_OTHER"
        if mode == "mock_before":
            raise MockApiException({"id": "mocked"})

    async def after(sender, exc, api, data, result):
        calls.append(("after", sender))
        if mode == "erase":
            result.id = ""
            raise MockApiException({})
        raise MockApiException({"id": "mocked"})

    monkeypatch.setattr(BaseBot, "_calling_api_hook", {before})
    monkeypatch.setattr(BaseBot, "_called_api_hook", {after})
    target = await _dispatch_text(dispatcher_env, scope, "OPENID_ORIGINAL")
    path = "groups" if scope == "group" else "users"
    expected = (
        []
        if mode in {"retarget", "mock_before"}
        else [f"/v2/{path}/OPENID_ORIGINAL/messages"]
    )
    assert posts == expected
    assert (target.status, target.part_progress) == (status, int(status == "sent"))
    assert calls == [("before", bot), ("after", bot)]
    assert bot.adapter is adapter and bot._called_api_hook == {after}


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "mode", ["upload_target", "direct_post", "message_target", "mock_upload"]
)
async def test_qq_hooks_cannot_bypass_separate_upload(
    dispatcher_env, monkeypatch, scope, mode
):
    store, dispatcher, *_ = dispatcher_env
    posts = []

    def respond(request):
        posts.append(request.url.path)
        return Response(200, content=b'{"file_info":"photo","ttl":60}')

    bot, _ = _connect(
        dispatcher_env, monkeypatch, respond, Message(MessageSegment.image(b"photo"))
    )

    async def before(sender, api, data):
        upload = api.endswith("_files")
        if upload and mode == "direct_post":
            data["srv_send_msg"] = True
        elif upload and mode == "mock_upload":
            raise MockApiException(SimpleNamespace(file_info="fake"))
        elif upload == (mode == "upload_target"):
            data["group_openid" if scope == "group" else "openid"] = "OPENID_OTHER"

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    request = req()
    request.targets = [PlannedTarget(scope, "OPENID_B")]
    queued = await store.enqueue(request)
    await dispatcher.release_items([queued.item_id], wait_for_completion=True)
    row = (await store.get_item(queued.item_id)).targets[0]
    path = "groups" if scope == "group" else "users"
    assert posts == ([f"/v2/{path}/OPENID_B/files"] if mode == "message_target" else [])
    assert (
        row.status == "failed" and not row.part_progress and row.in_flight_part is None
    )


def _http_bot(monkeypatch, posts):
    class Transport:
        _call_api = OneBotAdapter._call_api
        connections = {}
        config = SimpleNamespace(api_timeout=1)
        onebot_config = SimpleNamespace(
            onebot_api_roots={"1": "https://onebot.invalid/"}, onebot_access_token=None
        )
        driver = Mock(spec=HTTPClientMixin)

    async def request(req):
        posts.append(req.url.path)
        return Response(
            200, content=b'{"status":"ok","retcode":0,"data":{"message_id":123}}'
        )

    Transport.driver.request.side_effect = request
    bot = OneBot(Transport(), "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    return bot


@pytest.mark.parametrize("channel", ["ws", "http", "official"])
@pytest.mark.parametrize("stop", ["abort", "shutdown", "timeout"])
async def test_called_hook_observes_durable_ack_without_network(
    api_env, monkeypatch, channel, stop
):
    dispatcher = api_env["dispatcher"]
    dispatcher._network = asyncio.Semaphore(1)
    _onebot(api_env, monkeypatch, None)
    address = "OPENID_TARGET" if channel == "official" else "10001"
    dispatcher.get_handler("dynamic_monitor").active_groups["100"].add(address)
    posts = []
    bot = {"ws": _socket_bot, "http": _http_bot, "official": _qq_bot}[channel](
        monkeypatch, posts
    )
    entered, done, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observers = []

    async def after(sender, exc, api, data, result):
        observers.append((sender, exc, dispatcher._network.locked()))
        entered.set()
        try:
            await resume.wait()
        finally:
            done.set()

    monkeypatch.setattr(BaseBot, "_called_api_hook", {after})
    if stop == "timeout":
        monkeypatch.setattr(outbound, "_CALLED_HOOK_TIMEOUT", 0.05)
    else:
        monkeypatch.setattr(outbound, "_CALLED_HOOK_TIMEOUT", 30)
    item = (await dispatcher.store.enqueue(_claim_request(address))).item_id
    bid = (await dispatcher.release_items([item])).batch_id
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert observers == [(bot, None, False)]
        row = await _api(api_env, f"queue/{item}")
        assert [a["status"] for a in row["delivery_attempts"]] == ["confirmed"]
        if stop == "abort":
            await _api(api_env, f"batches/{bid}/abort", {}, status=202)
        if stop == "shutdown":
            await asyncio.wait_for(dispatcher.shutdown(timeout=0.15), 3)
        await asyncio.wait_for(dispatcher.wait_for_batch(bid), 3)
        assert done.is_set()
    finally:
        resume.set()
        await asyncio.wait_for(dispatcher.wait_for_batch(bid), 3)
    row = await _api(api_env, f"queue/{item}")
    assert [a["status"] for a in row["delivery_attempts"]] == ["confirmed"]
    assert row["targets"][0]["status"] == "sent" and row["status"] == "completed"
    assert len(posts) == (3 if channel == "ws" else 1)
    assert dispatcher._network._value == 1


async def test_qq_called_hook_cannot_change_rate_limit(dispatcher_env, monkeypatch):
    store, dispatcher, _, _, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append(request.url.path)
        return Response(429, content=b'{"code":40034100}')

    bot, _ = _connect(
        dispatcher_env, monkeypatch, respond, Message("hello"), accounts=2
    )

    async def after(sender, exc, api, data, result):
        exc.response.status_code = 400
        exc.body["code"] = 0

    monkeypatch.setattr(bot, "_called_api_hook", {after})
    queued = await store.enqueue(req())
    await clock.drive_until(
        dispatcher.release_items([queued.item_id], wait_for_completion=True)
    )
    assert posts == ["/v2/groups/OPENID_B/messages"]
    assert (await store.get_item(queued.item_id)).targets[0].status == "failed"


async def test_qq_final_request_must_match_claim(dispatcher_env, monkeypatch):
    posts = []
    bot = _qq_bot(monkeypatch, posts)
    call = bot.adapter._call_api

    async def changed(sender, api, **data):
        data["group_openid"] = "OPENID_OTHER"
        return await call(sender, api, **data)

    monkeypatch.setattr(bot.adapter, "_call_api", changed)
    target = await _dispatch_text(dispatcher_env, "group", "OPENID_TARGET")
    assert not posts and target.status == "failed" and target.in_flight_part is None


async def test_qq_waiting_hook_is_local_and_aborts_before_submit(api_env, monkeypatch):
    dispatcher = api_env["dispatcher"]
    dispatcher._network = asyncio.Semaphore(1)
    _onebot(api_env, monkeypatch, None)
    dispatcher.get_handler("dynamic_monitor").active_groups["100"].add("OPENID_TARGET")
    posts = []
    bot = _qq_bot(monkeypatch, posts)
    adapter = bot.adapter
    entered, resume = asyncio.Event(), asyncio.Event()

    async def before(sender, api, data):
        if data["group_openid"] == "OPENID_TARGET":
            entered.set()
            await resume.wait()

    async def after(sender, exc, api, data, result):
        raise MockApiException({"id": "ordinary"})

    monkeypatch.setattr(BaseBot, "_calling_api_hook", {before})
    monkeypatch.setattr(BaseBot, "_called_api_hook", {after})
    item = (await dispatcher.store.enqueue(_claim_request("OPENID_TARGET"))).item_id
    bid = (await dispatcher.release_items([item])).batch_id
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert not dispatcher._network.locked()
        assert bot.adapter is adapter
        ordinary = await bot.post_group_messages(
            group_openid="OPENID_OTHER", msg_type=0, content="command"
        )
        assert ordinary == {"id": "ordinary"}
        await asyncio.wait_for(dispatcher.abort_batch(bid), 3)
    finally:
        resume.set()
        await asyncio.wait_for(dispatcher.wait_for_batch(bid), 3)
    assert posts == ["/v2/groups/OPENID_OTHER/messages"]
    assert not (await _api(api_env, f"queue/{item}"))["delivery_attempts"]
