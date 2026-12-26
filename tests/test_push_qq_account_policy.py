"""QQ 消息的业务错误、HTTP 频控与选定账号的连续性。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.qq.exception import ActionFailed, ApiNotAvailable
from nonebot.drivers import Response
from push_collection import stage_collected
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.adapter.qq_errors import (
    LoggedQQApiError,
    is_qq_throttled,
    is_terminal_qq_error_text,
    qq_api_code,
)
from shared.push import CHANNEL_OFFICIAL_QQ, channel_state

pytestmark = pytest.mark.asyncio


async def _stage(dispatcher):
    async with dispatcher.session() as db, db.begin():
        return await stage_collected(
            dispatcher,
            req(),
            session=db,
            auto_targets={("group", "OPENID_B")},
            interval_seconds=15,
            auto_rate_limit_enabled=True,
        )


@pytest.mark.parametrize(
    "status,code",
    [
        (429, 40054010),
        (429, 40034006),
        (429, 40034105),
        (429, None),
        (400, 50055001),
        (400, 304080),
        (400, None),
    ],
)
@pytest.mark.parametrize("offline", [False, True])
async def test_temporary_rejection_binds_auto_retry_to_selected_account(
    dispatcher_env, monkeypatch, status, code, offline
):
    store, dispatcher, _, channels, clock = dispatcher_env
    text = "hello https://example.invalid/"
    wire = []

    def respond(request):
        wire.append(
            (request.headers["X-Union-Appid"], request.json["content"], clock.now)
        )
        if len(wire) == 1:
            return Response(status, content=json.dumps({"code": code}).encode())
        return Response(200, content=b'{"id":"ack"}')

    _connect(dispatcher_env, monkeypatch, respond, Message(text), accounts=2)
    bots = outbound.iter_official_bots()
    monkeypatch.setattr(channel_state, "iter_official_bots", lambda: list(bots))
    await channels.record_channel_connected(CHANNEL_OFFICIAL_QQ, verify_connected=True)
    queued = await _stage(dispatcher)
    task = dispatcher.start_auto(queued)
    await clock.wait_for_sleepers()
    if offline:
        bots.pop(0)
        await channels.record_channel_disconnected(CHANNEL_OFFICIAL_QQ)
    else:
        bots.reverse()
    await clock.drive_until(task)
    item = await store.get_item(queued.item_id)
    assert wire == [("0", text, 100)] + ([] if offline else [("0", text, 115)])
    assert item.status == ("pending" if offline else "completed")
    assert item.targets[0].part_progress == int(not offline)
    assert item.targets[0].in_flight_part is None


@pytest.mark.parametrize(
    "status,code,accounts",
    [
        (400, 50055001, "00"),
        (429, 40034100, "00"),
        (403, 40034105, "01"),
        (401, 401, "001"),
    ],
)
async def test_next_part_can_use_accounts_skipped_or_denied_in_previous_part(
    dispatcher_env, monkeypatch, status, code, accounts
):
    store, dispatcher, _, _, clock = dispatcher_env
    wire = []

    def respond(request):
        if request.url.path.endswith("/files"):
            return Response(200, content=b'{"file_info":"photo","ttl":90}')
        seq = request.json["msg_seq"]
        account = request.headers["X-Union-Appid"]
        wire.append((seq, account))
        if seq == 1 and len(wire) < len(accounts):
            return Response(status, content=json.dumps({"code": code}).encode())
        if seq == 2 and account == accounts[-1]:
            return Response(403, content=b'{"code":40034105}')
        return Response(200, content=b'{"id":"ack"}')

    message = Message("hello") + MessageSegment.image(b"photo")
    _connect(dispatcher_env, monkeypatch, respond, message, accounts=2)
    bots = outbound.iter_official_bots()
    queued = await _stage(dispatcher)
    task = dispatcher.start_auto(queued)
    await clock.wait_for_sleepers()
    bots.reverse()
    await clock.drive_until(task)
    target = (await store.get_item(queued.item_id)).targets[0]
    assert (target.status, target.part_progress) == ("sent", 2)
    assert wire == [(1, account) for account in accounts] + [
        (2, accounts[-1]),
        (2, "1" if accounts[-1] == "0" else "0"),
    ]


@pytest.mark.parametrize("code", [40034105, 40054010, 40034006, None])
@pytest.mark.parametrize("require_receipt", [False, True])
async def test_legacy_429_stays_retryable_on_original_bot(
    qq, monkeypatch, code, require_receipt
):
    _, _, _, posts, replies = qq
    replies.extend([(429, {"code": code})] * 3)
    monkeypatch.setattr(
        outbound,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(), Lock=outbound.asyncio.Lock),
    )
    checkpoint = AsyncMock()
    with pytest.raises(LoggedQQApiError) as failure:
        await outbound.send_user(
            "OPENID_A",
            Message("hello https://example.invalid/"),
            can_send=outbound.RequireReceipt(None) if require_receipt else lambda: True,
            on_part_sent=checkpoint,
        )
    assert is_qq_throttled(failure.value)
    assert qq_api_code(failure.value) == code
    assert not is_terminal_qq_error_text(str(failure.value))
    assert [account for account, _ in posts] == ["1"] * (1 if require_receipt else 3)
    checkpoint.assert_not_awaited()


async def test_legacy_429_stops_if_selected_bot_disappears(qq, monkeypatch):
    _, bots, _, posts, replies = qq
    replies.append((429, {"code": 40034105}))

    async def drop(_):
        bots.pop(0)

    monkeypatch.setattr(
        outbound, "asyncio", SimpleNamespace(sleep=drop, Lock=outbound.asyncio.Lock)
    )
    with pytest.raises(LoggedQQApiError) as failure:
        await outbound.send_group("OPENID_A", Message("hello"), can_send=lambda: True)
    assert is_qq_throttled(failure.value)
    assert not is_terminal_qq_error_text(str(failure.value))
    assert [account for account, _ in posts] == ["1"]


@pytest.mark.parametrize(
    "status,code", [(400, 50055001), (400, 304080), (400, None), (404, None)]
)
@pytest.mark.parametrize("legacy", [False, True])
async def test_non_account_rejection_does_not_switch(qq, status, code, legacy):
    guard, _, _, posts, replies = qq
    replies.append((status, {"code": code}))
    with pytest.raises((ActionFailed, ApiNotAvailable, LoggedQQApiError)):
        await outbound.send_group(
            "OPENID_A", Message("hello"), can_send=(lambda: True) if legacy else guard
        )
    assert [account for account, _ in posts] == ["1"]
    assert guard.rollbacks == ([] if legacy else [(True, False)])


@pytest.mark.parametrize(
    "status,mid", [(503, None), (403, "conflicting"), (None, "conflicting")]
)
@pytest.mark.parametrize("require_receipt", [False, True])
async def test_custom_account_error_needs_an_unambiguous_rejection(
    qq, status, mid, require_receipt
):
    _, bots, _, posts, _ = qq
    error = RuntimeError("ambiguous reply")
    error.body = {"id": mid, "code": 40034105}
    error.status_code = status
    first = AsyncMock(side_effect=error)
    bots[0] = SimpleNamespace(send_to_group=first)
    with pytest.raises(outbound.QQDeliveryUncertainError):
        await outbound.send_group(
            "OPENID_A",
            Message("hello"),
            can_send=outbound.RequireReceipt(None) if require_receipt else lambda: True,
        )
    first.assert_awaited_once()
    assert not posts


@pytest.mark.parametrize("error", ["temporary failure", "40034100"])
async def test_legacy_plain_errors_cannot_switch_accounts(qq, monkeypatch, error):
    _, bots, _, posts, _ = qq
    send = AsyncMock(side_effect=RuntimeError(error))
    bots[0] = SimpleNamespace(send_to_group=send)
    monkeypatch.setattr(
        outbound,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(), Lock=outbound.asyncio.Lock),
    )
    with pytest.raises(RuntimeError, match=error):
        await outbound.send_group("OPENID_A", Message("hello"), can_send=lambda: True)
    assert send.await_count == (3 if error == "40034100" else 1)
    assert not posts


@pytest.mark.parametrize(
    "status,code,require_receipt",
    [(429, 40034105, False), (400, 40034100, False), (400, 40034100, True)],
)
async def test_legacy_throttle_then_permission_error_cannot_change_account(
    qq, monkeypatch, status, code, require_receipt
):
    _, _, _, posts, replies = qq
    replies.extend([(status, {"code": code}), (403, {"code": 40034105})])
    monkeypatch.setattr(
        outbound,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(), Lock=outbound.asyncio.Lock),
    )
    with pytest.raises(LoggedQQApiError, match="40034105"):
        await outbound.send_group(
            "OPENID_A",
            Message("hello"),
            can_send=outbound.RequireReceipt(None) if require_receipt else lambda: True,
        )
    assert [account for account, _ in posts] == ["1", "1"]


@pytest.mark.parametrize("require_receipt", [False, True])
@pytest.mark.parametrize("stage", ["reauth", "media", "strip_url"])
async def test_legacy_rechecks_selected_bot_before_each_post(
    qq, require_receipt, stage
):
    _, bots, _, posts, replies = qq
    selected = bots[0]
    original = selected.adapter.request
    replies.append(
        {
            "reauth": (401, {"code": 401}),
            "media": (200, {"file_info": "photo", "ttl": 60}),
            "strip_url": (400, {"code": 40054010}),
        }[stage]
    )

    async def drop(request):
        response = await original(request)
        if len(posts) == 1 and selected in bots:
            bots.remove(selected)
        return response

    selected.adapter.request = drop
    checkpoint = AsyncMock()
    message = (
        Message(MessageSegment.image(b"test"))
        if stage == "media"
        else Message("hello https://example.invalid/")
    )
    with pytest.raises(outbound._OfficialAccountDisconnectedError):
        await outbound.send_user(
            "OPENID_A",
            message,
            can_send=outbound.RequireReceipt(None) if require_receipt else lambda: True,
            on_part_sent=checkpoint,
        )
    assert [account for account, _ in posts] == ["1"]
    checkpoint.assert_not_awaited()


async def test_multipart_stops_when_only_selected_account_disconnects(
    dispatcher_env, monkeypatch
):
    store, dispatcher, _, channels, clock = dispatcher_env
    message = Message(MessageSegment.video(bytes(10 * 1024 * 1024 + 1)))
    selected, _ = _connect(dispatcher_env, monkeypatch, None, message, accounts=2)
    bots = outbound.iter_official_bots()
    monkeypatch.setattr(channel_state, "iter_official_bots", lambda: list(bots))
    await channels.record_channel_connected(CHANNEL_OFFICIAL_QQ, verify_connected=True)
    wire = []

    async def respond(request):
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "ready":
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        wire.append(name)
        if name == "upload_prepare":
            plan = {
                "upload_id": "video",
                "block_size": 6 * 1024 * 1024,
                "parts": [
                    {"index": i, "presigned_url": f"https://qq.invalid/part{i}"}
                    for i in (1, 2)
                ],
                "upload_config": {
                    "concurrency": 1,
                    "retry_timeout": 2,
                    "retry_delay": 1,
                },
            }
            return Response(200, content=json.dumps(plan).encode())
        if name == "part1":
            bots.remove(selected)
            await channels.record_channel_disconnected(CHANNEL_OFFICIAL_QQ)
        return Response(200, content=b"{}")

    for bot in bots:
        bot.adapter.request = respond
    queued = await store.enqueue(req())
    await clock.drive_until(
        dispatcher.release_items([queued.item_id], wait_for_completion=True)
    )
    assert wire == ["upload_prepare", "part1"]
    target = (await store.get_item(queued.item_id)).targets[0]
    assert target.status == "pending" and target.in_flight_part is None
