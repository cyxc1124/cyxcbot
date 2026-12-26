"""真实 SDK，内存中的 ASGI 和 HTTP 对端，不依赖管理端或业务插件。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter
from nonebot.adapters.onebot.v11 import Bot as OneBot
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.config import Config
from nonebot.adapters.qq import Adapter as QQAdapter
from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq.exception import ActionFailed as QQActionFailed
from nonebot.drivers import HTTPClientMixin, Request, Response
from nonebot.drivers.fastapi import FastAPIWebSocket
from starlette.websockets import WebSocket
from yarl import URL

from shared.adapter import outbound
from shared.adapter.qq_errors import LoggedQQApiError, qq_api_code
from shared.notify.delivery import DeliveryCancelledError

pytestmark = pytest.mark.asyncio


class Guard:
    """只记录预留和交接，不引入调度器的重试、队列和数据库。"""

    def __init__(self):
        self.in_flight = False
        self.handoffs = 0
        self.rollbacks = []
        self.throttled_account = None
        self.denied_accounts = set()
        self.check = None

    def __call__(self):
        return True

    async def before_part(self):
        assert not self.in_flight
        self.in_flight = True
        if self.check:
            self.check()
        return True

    def take_permit(self):
        assert self.in_flight
        self.handoffs += 1
        return True

    async def not_sent(self, *, attempted=False, reauth=False):
        assert self.in_flight
        self.in_flight = False
        self.rollbacks.append((attempted, reauth))

    async def release_network(self):
        pass

    async def wait_for_role(self, call):
        assert not self.in_flight
        return await call()

    async def wait_for_calling_hook(self, call):
        return await call()

    async def wait_before_part(self, delay=0):
        return True

    def claim_reauth(self):
        return True

    def bind_throttled_account(self, account):
        self.throttled_account = account

    def can_retry(self):
        return True


@pytest.mark.parametrize(
    "arrival",
    [
        "duplicate",
        "role_timeout",
        "late",
        "cancel",
        "cancel_echo",
        "body_timeout",
        "reconnect",
    ],
)
async def test_native_ws_role_and_body_share_safe_echo(monkeypatch, arrival):
    store = ResultStore()
    monkeypatch.setattr(OneBotAdapter, "_result_store", store)
    received = asyncio.Queue()
    received.put_nowait({"type": "websocket.connect"})
    calls, hooks, late = [], [], []
    held, resume = asyncio.Event(), asyncio.Event()
    queried = asyncio.Event()

    class Peer:
        _call_api = OneBotAdapter._call_api
        _handle_ws = OneBotAdapter._handle_ws
        _check_access_token = OneBotAdapter._check_access_token
        json_to_event = OneBotAdapter.json_to_event
        _result_store = store
        config = SimpleNamespace(api_timeout=30.0)
        onebot_config = Config()
        connections = {}
        bots = {}

        def bot_connect(self, bot):
            self.bots[bot.self_id] = bot

        def bot_disconnect(self, bot):
            self.bots.pop(bot.self_id)

        def get_name(self):
            return "OneBot V11"

    peer = Peer()
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: list(peer.bots.values()))
    loop = asyncio.get_running_loop()
    if arrival in {"role_timeout", "body_timeout"}:
        # 使用真实 3s/15s 时限，在超时取消和 SDK 清理等待对象之间交付回显。
        duration = 3 if arrival == "role_timeout" else 15
        original_at = loop.call_at

        def coordinate(when, callback, *args, context=None):
            if (
                getattr(callback, "__qualname__", "") == "Timeout._on_timeout"
                and abs(when - loop.time() - duration) < 0.01
            ):

                def expire():
                    callback(*args)
                    received.put_nowait(late.pop())

                return original_at(when, expire, context=context)
            return original_at(when, callback, *args, context=context)

        monkeypatch.setattr(loop, "call_at", coordinate)
    elif arrival == "late":
        monkeypatch.setattr(outbound, "_ROLE_QUERY_TIMEOUT", 0.05)

    async def send(frame):
        if frame["type"] != "websocket.send":
            return
        request = json.loads(frame["text"])
        calls.append(request)
        role = request["action"] == "get_group_member_info"
        reply = {
            "type": "websocket.receive",
            "text": json.dumps(
                {
                    "status": "ok",
                    "retcode": 0,
                    "echo": request["echo"],
                    "data": {"role": "admin"} if role else {"message_id": 123},
                }
            ),
        }
        if role:
            queried.set()
            if arrival in {"role_timeout", "late", "cancel"}:
                late.append(reply)
                return
        elif arrival == "body_timeout" and request["params"]["group_id"] == 10001:
            late.append(reply)
            return
        # 在 send 返回前交付，并让真实监听循环处理连续两次相同回执。
        received.put_nowait(reply)
        received.put_nowait(reply)
        if role and arrival == "cancel_echo":
            asyncio.current_task().cancel()
        await asyncio.sleep(0)

    ws = FastAPIWebSocket(
        request=Request("GET", "ws://onebot.invalid/", headers={"x-self-id": "1"}),
        websocket=WebSocket({"type": "websocket"}, received.get, send),
    )
    listener = asyncio.create_task(peer._handle_ws(ws))
    await asyncio.sleep(0)
    bot = peer.bots["1"]

    async def before(sender, api, data):
        hooks.append(("before", sender, api))
        if data["group_id"] == 10002:
            held.set()
            await resume.wait()

    async def after(sender, exc, api, data, result):
        hooks.append(("after", sender, api))

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    monkeypatch.setattr(bot, "_called_api_hook", {after})
    primary, other = Guard(), Guard()
    if arrival == "reconnect":
        primary.check = lambda: peer.bots.update({"1": OneBot(peer, "1")})
    task = asyncio.create_task(
        outbound.send_group("10002", Message("independent"), can_send=other)
    )
    try:
        await asyncio.wait_for(held.wait(), 2)
        attempt = asyncio.create_task(
            outbound.send_group(
                "10001",
                Message("body"),
                at_all=True,
                at_all_fallback="alert",
                can_send=primary,
            )
        )
        await asyncio.wait_for(queried.wait(), 2)
        if arrival in {"cancel", "cancel_echo"}:
            if arrival == "cancel":
                attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        elif arrival == "reconnect":
            with pytest.raises(outbound.OneBotApiNotAvailable):
                await attempt
            peer.bots["1"] = bot
            assert primary.rollbacks == [(False, False)]
        elif arrival == "body_timeout":
            with pytest.raises(TimeoutError):
                await attempt
            assert primary.in_flight and not primary.rollbacks
        else:
            await attempt
        if arrival in {"late", "cancel"}:
            received.put_nowait(late.pop())
        assert not late
        assert not store._futures
        assert primary.handoffs == int(
            arrival not in {"cancel", "cancel_echo", "reconnect"}
        )
        assert calls[0]["action"] == "get_group_member_info"
        assert calls[0]["params"]["group_id"] == 10001
        if primary.handoffs:
            body = calls[1]["params"]["message"]
            if arrival in {"role_timeout", "late"}:
                assert "".join(p["data"]["text"] for p in body) == "alert body"
            else:
                assert body[0] == {"type": "at", "data": {"qq": "all"}}
        resume.set()
        await asyncio.wait_for(task, 2)
        assert other.handoffs == 1
        assert len(calls) == 2 + primary.handoffs
        assert calls[-1]["params"]["group_id"] == 10002
        assert not store._futures and peer.bots == {"1": bot} and not ws.closed
        assert all(sender is bot for _, sender, _ in hooks)
        role_hooks = [
            moment for moment, _, api in hooks if api == "get_group_member_info"
        ]
        assert role_hooks == (
            ["before", "after"]
            if arrival in {"duplicate", "body_timeout", "reconnect"}
            else ["before"]
        )
    finally:
        resume.set()
        received.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(listener, 2)
        assert not store._futures


@pytest.mark.parametrize("change", ["online", "driver", "replacement"])
async def test_onebot_http_rechecks_bot_and_driver_at_handoff(monkeypatch, change):
    driver = Mock(spec=HTTPClientMixin)
    other = Mock(spec=HTTPClientMixin)
    driver.request.return_value = Response(
        200, content=b'{"status":"ok","retcode":0,"data":{"message_id":123}}'
    )

    class Peer:
        _call_api = OneBotAdapter._call_api
        connections = {}
        config = SimpleNamespace(api_timeout=30)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})

    peer = Peer()
    peer.driver = driver
    bots = [OneBot(peer, "1")]
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: list(bots))
    guard = Guard()

    def last_check():
        if change == "replacement":
            bots[0] = OneBot(peer, "1")
        elif change == "driver":
            peer.driver = other

    guard.check = last_check
    send = outbound.send_user("10001", Message("hello"), can_send=guard)
    if change == "online":
        await send
        assert driver.request.await_args.args[0].url.path == "/send_private_msg"
        assert guard.handoffs == 1 and not guard.rollbacks
    else:
        with pytest.raises(outbound.OneBotApiNotAvailable):
            await send
        driver.request.assert_not_awaited()
        assert not guard.handoffs and guard.rollbacks == [(False, False)]
    other.request.assert_not_awaited()


@pytest.fixture
def qq(monkeypatch):
    auth, posts, replies = [], [], []

    class Peer:
        _call_api = QQAdapter._call_api

        def get_api_base(self):
            return URL("https://qq.invalid/")

        def get_auth_base(self):
            return URL("https://qq.invalid/ready")

        async def request(self, request):
            if request.url.path == "/ready":
                auth.append(request.json["appId"])
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            posts.append((request.headers["X-Union-Appid"], request.url.path))
            if replies:
                status, data = replies.pop(0)
                return Response(status, content=json.dumps(data).encode())
            return Response(200, content=b'{"id":"ok"}')

    bots = [QQBot(Peer(), i, SimpleNamespace(id=i, secret="")) for i in ("1", "2")]
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: list(bots))
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "_official_locks", {})
    return Guard(), bots, auth, posts, replies


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 429, 503])
@pytest.mark.parametrize("contradictory", [False, True])
async def test_qq_frequency_limit_precedes_http_fallback(qq, status, contradictory):
    guard, _, auth, posts, replies = qq
    data = {"code": "40034100"}
    if contradictory:
        data["id"] = "delivered"
    replies.append((status, data))
    with pytest.raises((QQActionFailed, LoggedQQApiError, RuntimeError)) as error:
        await outbound.send_group("OPENID_A", Message("hello"), can_send=guard)
    assert posts == [("1", "/v2/groups/OPENID_A/messages")]
    assert auth == ["1"] and guard.handoffs == 1
    assert not guard.denied_accounts
    if contradictory or status == 503:
        assert guard.in_flight and not guard.rollbacks
        assert guard.throttled_account is None
    else:
        assert qq_api_code(error.value) == 40034100
        assert not guard.in_flight and guard.rollbacks == [(True, False)]
        assert guard.throttled_account == "1"


@pytest.mark.parametrize(
    "change", ["online", "offline", "replacement", "adapter", "account", "session"]
)
@pytest.mark.parametrize("reauth", [False, True])
async def test_qq_each_post_rechecks_selected_connection(qq, change, reauth):
    guard, bots, auth, posts, replies = qq
    first, second = bots
    if reauth:
        replies.append((401, {"code": 401}))

    def last_check():
        if not posts and reauth:
            return
        if change == "offline":
            bots.remove(first)
        elif change == "replacement":
            bots[0] = QQBot(first.adapter, first.self_id, first.bot_info)
        elif change == "adapter":
            first.adapter = second.adapter
        elif change == "account":
            first.self_id = second.self_id
        elif change == "session":
            first._session_id = "new"

    guard.check = last_check
    send = outbound.send_user("OPENID_A", Message("hello"), can_send=guard)
    if change == "online":
        await send
    else:
        with pytest.raises(DeliveryCancelledError):
            await send
        assert not guard.in_flight
        assert guard.rollbacks[-1] == (False, False)
    attempts = int(reauth) + int(change == "online")
    assert guard.handoffs == attempts
    assert posts == [("1", "/v2/users/OPENID_A/messages")] * attempts
    assert auth == ["1"] * (1 + int(reauth))
    assert bool(outbound._official_last_sent) == bool(attempts)
    if reauth:
        assert guard.rollbacks[0] == (True, True)


@pytest.mark.parametrize("status", [200, 400, 401, 404, 405, 429])
async def test_legacy_qq_conflicting_receipt_never_switches_accounts(qq, status):
    _, _, auth, posts, replies = qq
    replies.append((status, {"id": "sent", "code": 40054010}))
    with pytest.raises(RuntimeError, match="待核实"):
        await outbound.send_group("OPENID_A", Message("hello https://example.invalid"))
    assert posts == [("1", "/v2/groups/OPENID_A/messages")]
    assert auth == ["1"]


@pytest.mark.parametrize("code", ["40034100", None])
async def test_custom_qq_body_only_throttle_and_ambiguous_error(qq, code):
    guard, bots, _, posts, _ = qq

    async def failed(**kwargs):
        posts.append("first")
        error = RuntimeError("failed for OPENID_40034100")
        error.body = {"code": code}
        raise error

    bots[0] = SimpleNamespace(self_id="1", send_to_group=failed)
    with pytest.raises((RuntimeError, LoggedQQApiError)):
        await outbound.send_group("OPENID_A", Message("hello"), can_send=guard)
    assert posts == ["first"]
    assert guard.in_flight == (code is None)
    assert guard.throttled_account == ("1" if code else None)
