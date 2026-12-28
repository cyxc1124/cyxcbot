"""托管发送的连接复核覆盖角色查询、上传与 401 刷新。"""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment
from test_push_legacy_hook_results import _onebot
from test_push_legacy_time import plugin as plugin
from test_push_transport_gateway import Guard
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.notify.at_all import X_AT_ALL_FALLBACK

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("send", [outbound.send_group, outbound.send_user])
@pytest.mark.parametrize("stage", ["upload", "refresh"])
async def test_disconnect_during_preparation_never_switches_account(qq, stage, send):
    guard, bots, auth, posts, replies = qq
    selected = bots[0]

    async def check_upload(*, revalidate):
        assert revalidate
        bots.remove(selected)

    async def wait_before_part(delay=0):
        if guard.rollbacks:
            bots.remove(selected)
        return True

    if stage == "refresh":
        message = Message("body")
        guard.wait_before_part = wait_before_part
        replies.append((401, {"code": 401}))
    else:
        message = Message(MessageSegment.image(b"photo"))
        guard.claim_upload = lambda: True
        guard.upload_slot = nullcontext
        guard.before_upload = check_upload

    with pytest.raises(outbound._OfficialAccountDisconnectedError):
        await send("OPENID_A", message, can_send=guard)
    assert len(bots) == 1 and auth == ["1"]
    assert not guard.in_flight
    assert guard.handoffs == len(posts) == int(stage == "refresh")
    assert guard.rollbacks == ([(True, True)] if stage == "refresh" else [])


@pytest.mark.parametrize("next_part", [0, 1])
async def test_managed_x_refuses_swapped_prefix_and_body(next_part):
    guard = Guard()
    guard.item = SimpleNamespace(source_plugin="x_monitor")
    guard.at_all = guard.prefix = True
    guard.next_part = next_part
    guard.confirm_onebot_segment = lambda: pytest.fail("错位分段不能确认")
    with pytest.raises(outbound.DeliveryCancelledError, match="群提醒"):
        await outbound.send_group(
            "10001",
            Message("caption"),
            reminder_only=bool(next_part),
            can_send=guard,
        )
    assert not guard.in_flight and not guard.handoffs


@pytest.mark.parametrize("case", ["admin", "timeout", "resume", "replacement"])
async def test_managed_x_queries_role_only_for_approved_reminder(
    monkeypatch, plugin, case
):
    bot = _onebot(monkeypatch, [], "sent", "ws")
    online = [bot]
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: online.copy())
    monkeypatch.setattr(outbound, "_ROLE_QUERY_TIMEOUT", 0.05)
    guard = Guard()
    guard.item = SimpleNamespace(source_plugin="x_monitor")
    guard.at_all = guard.prefix = True
    guard.total = 2
    guard.next_part = int(case == "resume")
    roles, posts = [], []
    store = bot.adapter._result_store

    async def confirm():
        assert guard.in_flight
        guard.in_flight = False
        guard.next_part += 1

    async def respond(frame):
        data = json.loads(frame)
        reply = {"status": "ok", "retcode": 0, "echo": data["echo"]}
        if data["action"] == "get_group_member_info":
            roles.append(data["params"]["user_id"])
            if case == "timeout":
                await asyncio.Event().wait()
            if case == "replacement":
                online[:] = [Bot(bot.adapter, bot.self_id)]
            reply["data"] = {"role": "admin"}
        else:
            posts.append(data["params"]["message"])
            reply["data"] = {"message_id": len(posts)}
        store.add_result(reply)
        store.add_result(reply)

    bot.adapter.connections[bot.self_id].send = respond
    guard.confirm_onebot_segment = confirm
    result = (
        await plugin("x_monitor", "sender")
        .XSender()
        ._send_group_batches(
            "10001",
            [Message("caption")],
            at_all_enabled=True,
            start=guard.next_part,
            can_send=guard,
        )
    )
    assert not store._futures
    assert roles == ([] if case == "resume" else [1])
    assert guard.handoffs == len(posts)
    if case == "replacement":
        assert not result.success and not posts
        assert guard.rollbacks == [(False, False)]
        return
    assert result.success and guard.next_part == 2
    assert posts[-1] == [{"type": "text", "data": {"text": "caption"}}]
    assert len(posts) == (1 if case == "resume" else 2)
    if case == "admin":
        assert posts[0][0] == {"type": "at", "data": {"qq": "all"}}
    if case == "timeout":
        assert posts[0][0]["data"]["text"].strip() == X_AT_ALL_FALLBACK
