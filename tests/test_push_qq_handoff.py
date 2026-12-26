"""旧来源、直接调用和托管分段在真实 QQ SDK 交接前后的区别。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_transport_gateway import Guard
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.adapter.qq_errors import (
    LoggedQQApiError,
    QQDeliveryUncertainError,
    is_terminal_qq_error_text,
    qq_api_code,
)
from shared.notify.delivery import DeliveryCancelledError

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("send", [outbound.send_group, outbound.send_user])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "status,body",
    [
        (200, {}),
        (200, {"id": " "}),
        (200, {"id": "sent", "timestamp": ""}),
        (200, {"id": "sent", "code": "40034100"}),
        (400, {"id": "sent", "code": 40054005}),
        (401, {"code": 40054005}),
        (401, {"id": "sent", "code": 40054005}),
        (429, {"code": 40054005}),
        (503, {"code": "40054005"}),
        (503, {}),
    ],
)
async def test_unconfirmed_post_is_not_replayed(qq, send, legacy, status, body):
    _, _, auth, posts, replies = qq
    replies.append((status, body))
    checkpoint = AsyncMock()
    with pytest.raises((LoggedQQApiError, QQDeliveryUncertainError)) as caught:
        await send(
            "OPENID_A",
            Message("body"),
            can_send=(lambda: True) if legacy else None,
            on_part_sent=checkpoint,
        )
    assert is_terminal_qq_error_text(str(caught.value))
    if "code" in body:
        assert qq_api_code(caught.value) == int(body["code"])
    assert len(posts) == 1 and auth == ["1"]
    checkpoint.assert_not_awaited()


@pytest.mark.parametrize("failure", [{}, TimeoutError()])
async def test_custom_sender_does_not_replay_unconfirmed_message(monkeypatch, failure):
    first = AsyncMock(side_effect=[failure])
    second = AsyncMock()
    bots = [SimpleNamespace(send_to_group=send) for send in (first, second)]
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: bots)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    with pytest.raises(QQDeliveryUncertainError):
        await outbound.send_group("OPENID_A", Message("body"))
    first.assert_awaited_once()
    second.assert_not_awaited()


@pytest.mark.parametrize("stage", ["login", "denied", "timeout"])
async def test_direct_account_switch_requires_safe_failure(qq, monkeypatch, stage):
    _, bots, _, posts, replies = qq
    original = bots[0].adapter.request

    async def request(req):
        if stage == "login" and req.url.path == "/ready":
            raise TimeoutError()
        response = await original(req)
        if stage == "timeout" and req.url.path.endswith("/messages"):
            raise TimeoutError()
        return response

    monkeypatch.setattr(bots[0].adapter, "request", request)
    if stage == "denied":
        replies.append((403, {"code": 40034105}))
    call = outbound.send_group("OPENID_A", Message("body"))
    if stage == "timeout":
        with pytest.raises(QQDeliveryUncertainError):
            await call
    else:
        await call
    assert [bot for bot, _ in posts] == {
        "login": ["2"],
        "denied": ["1", "2"],
        "timeout": ["1"],
    }[stage]


@pytest.mark.parametrize("address", ["OPENID_A", "10001"])
@pytest.mark.parametrize("send", [outbound.send_group, outbound.send_user])
async def test_wrong_whole_message_size_stops_before_handoff(qq, address, send):
    guard, _, auth, posts, _ = qq
    guard.next_part, guard.total = 1, 2
    guard.prefix = guard.at_all = False
    with pytest.raises(DeliveryCancelledError, match="分段数"):
        await send(address, Message("body"), can_send=guard)
    assert not posts and not auth and guard.handoffs == 0


@pytest.mark.parametrize("scope", ["group", "user"])
async def test_official_cursor_overrides_missing_start(qq, scope):
    guard, _, _, posts, _ = qq
    guard.next_part, guard.total = 1, 2
    guard.prefix = scope == "group"
    message = Message("body")
    if scope == "user":
        message.insert(0, MessageSegment.image(b"already sent"))
    callback = AsyncMock()
    send = outbound.send_group if scope == "group" else outbound.send_user
    await send("OPENID_A", message, can_send=guard, on_part_sent=callback)
    assert posts == [("1", f"/v2/{scope}s/OPENID_A/messages")]
    callback.assert_awaited_once_with(2)


@pytest.mark.parametrize("batch", [True, False])
async def test_onebot_uses_approved_mention_and_respects_x_batch(monkeypatch, batch):
    guard = Guard()
    guard.next_part, guard.total = (1, 2) if batch else (0, 1)
    guard.item = SimpleNamespace(
        source_plugin="x_monitor" if batch else "dynamic_monitor"
    )
    guard.at_all = batch
    guard.confirm_onebot_segment = AsyncMock()
    send = AsyncMock(return_value={"message_id": 1})
    bot = SimpleNamespace(send_group_msg=send)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    await outbound.send_group("10001", Message("body"), at_all=True, can_send=guard)
    send.assert_awaited_once_with(group_id=10001, message=Message("body"))
    assert guard.confirm_onebot_segment.await_count == int(batch)


@pytest.mark.parametrize("code", [40054005, 40054013])
@pytest.mark.parametrize("status", [400, 401, 403, 404, 429])
async def test_terminal_qq_receipt_fences_scheduler(
    dispatcher_env, monkeypatch, status, code
):
    from nonebot.drivers import Response
    from push_collection import stage_collected
    from sqlalchemy import select
    from test_push_protocol_boundary import _connect
    from test_push_transport import req

    from shared.db.models import PushAttempt, PushDeliveryRecord

    store, d, _, _, clock = dispatcher_env
    wire = []

    def respond(request):
        wire.append(request.json["msg_seq"])
        return Response(status, content=json.dumps({"code": code}).encode())

    _connect(dispatcher_env, monkeypatch, respond, Message("body"), accounts=2)
    async with d.session() as db, db.begin():
        event = await stage_collected(
            d, req(), session=db, auto_targets={("group", "OPENID_B")}
        )
    await clock.drive_until(d.start_auto(event))
    assert not (await d.release_items([event.item_id])).accepted_ids
    assert wire == [1]
    async with d.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == ["rejected"]
        assert (await db.scalar(select(PushDeliveryRecord))).target_rejected == 1
