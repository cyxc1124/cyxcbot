"""OneBot @all lookups must finish outside message submission capacity."""

import asyncio
import json
from dataclasses import replace

import pytest
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.onebot.v11 import Message
from nonebot.drivers import Response
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as api_env
from test_push_admin_contract import _api, _onebot
from test_push_onebot_hooks import _socket_bot
from test_push_sdk_hooks import _http_bot, _qq_bot

from shared.adapter import outbound
from shared.notify.at_all import DYNAMIC_AT_ALL_FALLBACK
from shared.push import CHANNEL_ONEBOT


@pytest.mark.parametrize("transport", ["http", "ws"])
@pytest.mark.parametrize("stop", ["abort", "disconnect", "shutdown"])
async def test_role_hooks_leave_capacity_and_stop_before_send(
    api_env, monkeypatch, transport, stop
):
    dispatcher = api_env["dispatcher"]
    _onebot(api_env, monkeypatch, None)
    posts, official = [], []
    (_http_bot if transport == "http" else _socket_bot)(monkeypatch, posts)
    _qq_bot(monkeypatch, official)
    entered, resume = asyncio.Event(), asyncio.Event()
    started, exited = set(), set()
    groups = [str(20001 + n) for n in range(17)]
    dispatcher.get_handler("dynamic_monitor").active_groups["100"].update(
        groups, {"OPENID_A"}
    )

    async def after(sender, exc, api, data, result):
        if api == "get_group_member_info":
            started.add(data["group_id"])
            if len(started) == 16:
                entered.set()
            try:
                await resume.wait()
            finally:
                exited.add(data["group_id"])

    monkeypatch.setattr(BaseBot, "_called_api_hook", {after})
    monkeypatch.setattr(outbound, "_ROLE_QUERY_TIMEOUT", 30)
    item = (await dispatcher.store.enqueue(_claim_request(*groups))).item_id
    bid = (await dispatcher.release_items([item], at_all=True)).batch_id
    try:
        async with asyncio.timeout(8):
            await entered.wait()
            assert dispatcher._role_queries.locked()
            assert dispatcher._network._value == dispatcher._uploads._value == 16
            assert not (await _api(api_env, f"queue/{item}"))["delivery_attempts"]

            other = await dispatcher.store.enqueue(
                replace(_claim_request("OPENID_A"), event_id="202")
            )
            await dispatcher.release_items([other.item_id], wait_for_completion=True)
            assert official == ["/v2/groups/OPENID_A/messages"]
            assert len(started) == 16 and not exited

            if stop == "abort":
                await _api(api_env, f"batches/{bid}/abort", {}, status=202)
            elif stop == "disconnect":
                await api_env["ch_svc"].record_channel_disconnected(
                    CHANNEL_ONEBOT, still_connected=False
                )
            else:
                await dispatcher.shutdown()
            await dispatcher.wait_for_batch(bid)
            assert started == exited and len(started) == 16
    finally:
        resume.set()
        await asyncio.wait_for(dispatcher.wait_for_batch(bid), 5)

    assert dispatcher._role_queries._value == dispatcher._network._value == 16
    assert not any(path.endswith("send_group_msg") for path in posts)
    row = await _api(api_env, f"queue/{item}")
    assert row["status"] == "pending" and not row["delivery_attempts"]


@pytest.mark.parametrize(
    "mode", ["admin", "member", "timeout", "unsubscribe", "expire"]
)
async def test_role_result_and_permission_recheck(api_env, monkeypatch, mode):
    dispatcher = api_env["dispatcher"]
    _onebot(api_env, monkeypatch, None)
    bot = _http_bot(monkeypatch, [])
    messages = []
    entered, resume, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def request(req):
        if req.url.path == "/get_group_member_info":
            data = {"role": "member" if mode == "member" else "admin"}
        else:
            messages.append(json.loads(req.content)["message"])
            data = {"message_id": 123}
        return Response(
            200,
            content=json.dumps({"status": "ok", "retcode": 0, "data": data}).encode(),
        )

    async def after(sender, exc, api, data, result):
        if api == "get_group_member_info":
            entered.set()
            try:
                await resume.wait()
            finally:
                exited.set()

    bot.adapter.driver.request.side_effect = request
    monkeypatch.setattr(BaseBot, "_called_api_hook", {after})
    if mode == "timeout":
        monkeypatch.setattr(outbound, "_ROLE_QUERY_TIMEOUT", 0.05)
    item = (await dispatcher.store.enqueue(_claim_request("10001"))).item_id
    bid = (await dispatcher.release_items([item], at_all=True)).batch_id
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            if mode == "unsubscribe":
                dispatcher.get_handler("dynamic_monitor").active_groups["100"].clear()
            elif mode == "expire":
                assert await dispatcher.store.expire_item(item, reason="事件失效")
            if mode != "timeout":
                resume.set()
            await dispatcher.wait_for_batch(bid)
            assert exited.is_set()
    finally:
        resume.set()
        await asyncio.wait_for(dispatcher.wait_for_batch(bid), 3)

    row = await _api(api_env, f"queue/{item}")
    if mode in {"unsubscribe", "expire"}:
        assert not messages and not row["delivery_attempts"]
        return
    assert [a["status"] for a in row["delivery_attempts"]] == ["confirmed"]
    assert len(messages) == 1
    message = messages[0]
    if mode == "admin":
        assert message[0] == {"type": "at", "data": {"qq": "all"}}
    else:
        assert all(part["type"] == "text" for part in message)
        assert (
            "".join(part["data"]["text"] for part in message)
            == f"{DYNAMIC_AT_ALL_FALLBACK} 201"
        )


async def test_switching_bot_releases_slot_before_next_role_query(api_env, monkeypatch):
    dispatcher = api_env["dispatcher"]
    _onebot(api_env, monkeypatch, None)
    bots = [_http_bot(monkeypatch, []) for _ in range(2)]
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: bots)
    calls = []

    async def request(req):
        calls.append((req.url.path, dispatcher._network._value))
        if req.url.path == "/get_group_member_info":
            return Response(200, content=b'{"status":"ok","data":{"role":"admin"}}')
        if len(calls) == 2:
            return Response(200, content=b'{"status":"failed","retcode":100}')
        return Response(200, content=b'{"status":"ok","data":{"message_id":123}}')

    for bot in bots:
        bot.adapter.driver.request.side_effect = request
    item = (await dispatcher.store.enqueue(_claim_request("10001"))).item_id
    await dispatcher.release_items(
        [item], at_all=True, interval_seconds=1, wait_for_completion=True
    )
    assert calls == [("/get_group_member_info", 16), ("/send_group_msg", 15)] * 2
    assert (await dispatcher.store.get_item(item)).status == "completed"


async def test_unmanaged_group_keeps_normal_role_lookup(monkeypatch):
    messages = []
    bot = _http_bot(monkeypatch, [])

    async def after(sender, exc, api, data, result):
        if api == "get_group_member_info":
            await asyncio.sleep(0)
            result["role"] = "owner"
        elif api == "send_group_msg":
            messages.append(data["message"])

    monkeypatch.setattr(outbound, "_ROLE_QUERY_TIMEOUT", 0)
    monkeypatch.setattr(bot, "_called_api_hook", {after})
    await outbound.send_group("10002", Message("command"), at_all=True)
    assert messages[0][0].type == "at" and messages[0][0].data["qq"] == "all"
