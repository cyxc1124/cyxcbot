"""核对旧监控的发送目标、连接与实际获得回执的正文。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment
from nonebot.drivers import HTTPClientMixin, Response
from test_official_qq_adapter import _official_event
from test_push_legacy_hook_results import _onebot, _qq

from shared.adapter import outbound
from shared.adapter.qq_errors import LoggedQQApiError

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("transport", ["qq", "http", "ws"])
async def test_hook_cannot_redirect_message(monkeypatch, scope, transport):
    calls = []
    official = transport == "qq"
    bot = (
        _qq(monkeypatch, calls, "sent")
        if official
        else _onebot(monkeypatch, calls, "sent", transport)
    )

    async def redirect(owner, api, data):
        if official:
            data["group_openid" if scope == "group" else "openid"] = "OPENID_B"
        else:
            data[f"{scope}_id"] = 20002

    monkeypatch.setattr(bot, "_calling_api_hook", {redirect})
    send = outbound.send_group if scope == "group" else outbound.send_user
    with pytest.raises(outbound._ApiCallSkippedError):
        await send(
            "OPENID_A" if official else "10001",
            Message("body"),
            can_send=outbound.RequireReceipt(None),
        )
    assert not calls


@pytest.mark.parametrize(
    "field,value",
    [("srv_send_msg", True), ("presigned_url", "https://other.invalid/upload")],
)
async def test_hook_cannot_turn_upload_into_send_or_redirect(monkeypatch, field, value):
    calls = []
    bot = _qq(monkeypatch, calls, "sent")

    async def change_upload(owner, api, data):
        data[field] = value

    monkeypatch.setattr(bot, "_calling_api_hook", {change_upload})
    with pytest.raises(outbound._ApiCallSkippedError):
        await outbound.send_group(
            "OPENID_A",
            Message(MessageSegment.image(b"photo")),
            can_send=outbound.RequireReceipt(None),
        )
    assert not calls


@pytest.mark.parametrize("transport", ["ws", "http"])
@pytest.mark.parametrize("changed", ["bot", "connection"])
async def test_role_cannot_transfer_to_replacement(monkeypatch, transport, changed):
    calls = []
    bot = _onebot(monkeypatch, calls, "sent", transport)
    peer = bot.adapter
    online = [bot]
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: online.copy())

    async def replace(owner, exc, api, data, result):
        if api != "get_group_member_info":
            return
        if changed == "bot":
            online[:] = [Bot(peer, bot.self_id)]
        elif transport == "ws":
            peer.connections[bot.self_id] = SimpleNamespace(
                closed=False, send=peer.connections[bot.self_id].send
            )
        else:
            replacement = Mock(spec=HTTPClientMixin)
            replacement.request = peer.driver.request
            peer.driver = replacement

    monkeypatch.setattr(bot, "_called_api_hook", {replace})
    with pytest.raises(outbound.OneBotApiNotAvailable):
        await outbound.send_group("10001", Message("body"), at_all=True)
    assert [name.strip("/") for name in calls] == ["get_group_member_info"]
    assert not peer._result_store._futures


@pytest.mark.parametrize("timeout", [False, True])
async def test_role_echo_and_fallback(monkeypatch, timeout):
    bot = _onebot(monkeypatch, [], "sent", "ws")
    store = bot.adapter._result_store
    messages = []
    echoes = []

    async def send(frame):
        data = json.loads(frame)
        reply = {"status": "ok", "retcode": 0, "echo": data["echo"]}
        if data["action"] == "get_group_member_info":
            reply["data"] = {"role": "admin"}
            echoes.append(reply)
            if timeout:
                await asyncio.Event().wait()
            store.add_result(reply)
        else:
            messages.append(data["params"]["message"])
            reply["data"] = {"message_id": 42}
        store.add_result(reply)

    monkeypatch.setattr(outbound, "_ROLE_QUERY_TIMEOUT", 0.05)
    bot.adapter.connections[bot.self_id].send = send
    await outbound.send_group(
        "10001", Message("body"), at_all=True, at_all_fallback="notice"
    )
    assert len(echoes) == len(messages) == 1
    assert not store._futures
    store.add_result(echoes[0])
    message = messages[0]
    assert message[0]["type"] == ("text" if timeout else "at")
    if timeout:
        assert message[0]["data"]["text"].startswith("notice")
    else:
        assert message[0]["data"]["qq"] == "all"
    assert message[-1]["data"]["text"].endswith("body")


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("passive", [True, False])
@pytest.mark.parametrize("caption", ["", "hello "])
async def test_url_rejection_preserves_only_real_push_content(
    monkeypatch, scope, passive, caption
):
    bot = _qq(monkeypatch, [], "sent")
    original = bot.adapter.request
    posted = []

    async def respond(request):
        if request.url.path.endswith("/messages"):
            posted.append(request.json["content"])
            if "https://" in posted[-1]:
                return Response(400, content=b'{"code":40054010}')
        return await original(request)

    monkeypatch.setattr(bot.adapter, "request", respond)
    text = caption + "https://example.invalid/post"
    if passive:
        await outbound.send_event_message(bot, _official_event(scope), Message(text))
        assert posted == [text, caption.strip() or "（链接已省略）"]
        return

    confirmed = []

    async def checkpoint(index):
        confirmed.append(index)

    send = outbound.send_group if scope == "group" else outbound.send_user
    attempt = send(
        "OPENID",
        Message(text),
        can_send=outbound.RequireReceipt(None),
        on_part_sent=checkpoint,
    )
    if caption:
        await attempt
        assert posted == [text, caption.strip()]
        assert confirmed == [1]
    else:
        with pytest.raises(LoggedQQApiError) as rejected:
            await attempt
        assert rejected.value.code == 40054010
        assert posted == [text]
        assert not confirmed


@pytest.mark.parametrize("stage", ["before", "after", "redirect"])
@pytest.mark.parametrize("transport", ["http", "ws"])
async def test_hook_body_change_belongs_to_one_target(monkeypatch, stage, transport):
    calls = []
    bot = _onebot(monkeypatch, calls, "sent", transport)
    message = Message("shared")

    async def before(owner, api, data):
        if data["group_id"] == 10001 and stage != "after":
            data["message"][0].data["text"] = "custom"
            if stage == "redirect":
                data["group_id"] = 20002

    async def after(owner, exc, api, data, result):
        if data["group_id"] == 10001 and stage == "after":
            data["message"][0].data["text"] = "custom"

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    monkeypatch.setattr(bot, "_called_api_hook", {after})

    async def send(target):
        await outbound.send_group(
            target, message, can_send=outbound.RequireReceipt(None)
        )

    if stage == "redirect":
        with pytest.raises(outbound._ApiCallSkippedError):
            await send("10001")
    else:
        await send("10001")
    await send("10002")
    assert str(message) == "shared"
    assert len(calls) == (1 if stage == "redirect" else 2)
