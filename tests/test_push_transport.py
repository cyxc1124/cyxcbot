from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from push_collection import stage_collected
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    PlannedTarget,
    PushEnqueueRequest,
    ReleaseValidationResult,
    TargetSendResult,
    _FakeHandler,
)
from test_push_dispatcher import (
    dispatcher_env as _fixture,
)

from shared.adapter import outbound
from shared.notify.delivery import DeliveryCancelledError
from shared.push import PreparedPushMessage

dispatcher_env = _fixture


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "address,channel", [("010001", "official_qq"), ("OPENID_B", "onebot")]
)
async def test_conflicting_channel_never_reaches_transport(scope, address, channel):
    with pytest.raises(ValueError, match="通道"):
        PlannedTarget(scope, address, channel=channel)

    # Existing persisted rows must also agree with the actual wire destination.
    guard = SimpleNamespace(
        target=SimpleNamespace(
            target_type=scope, target_id=address.lstrip("0"), channel=channel
        )
    )
    send = outbound.send_group if scope == "group" else outbound.send_user
    with pytest.raises(DeliveryCancelledError, match="通道"):
        await send(address, Message("test"), can_send=guard)


def req(**kw):
    return PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type="dynamic",
        source_key="100",
        event_id="400",
        event_time=datetime.now(timezone.utc),
        enqueue_reason="",
        targets=[PlannedTarget("group", "OPENID_B", **kw)],
    )


async def _dispatch_text(env, scope, address, *, automatic=False):
    store, dispatcher, _, channels, clock = env
    active = {"100": {address}}

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        deliver = outbound.send_group if scope == "group" else outbound.send_user
        await deliver(
            address,
            Message("hello https://example.invalid/"),
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=1)

    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(active_groups=active, active_users=active, on_send=send),
    )
    request = req()
    request.targets = [PlannedTarget(scope, address)]
    if automatic:
        request.enqueue_reason = ""
        request.event_time = channels.get_state(CHANNEL_OFFICIAL_QQ).recovered_at
        async with dispatcher.session() as session, session.begin():
            event = await stage_collected(
                dispatcher, request, session=session, auto_targets={(scope, address)}
            )
        await clock.drive_until(dispatcher.start_auto(event))
    else:
        event = await store.enqueue(request)
        await clock.drive_until(
            dispatcher.release_items([event.item_id], wait_for_completion=True)
        )
    item = await store.get_item(event.item_id)
    if item.targets[0].status == "uncertain":
        assert item.status == "pending"
        assert not (await dispatcher.release_items([item.id])).accepted_ids
    return item.targets[0]


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "data, accepted",
    [
        (None, False),
        ({}, False),
        ({"message_id": 0}, False),
        ({"message_id": True}, False),
        ({"message_id": " "}, False),
        ({"message_id": -123}, True),
        ({"message_id": "456"}, True),
    ],
)
async def test_onebot_requires_message_id(
    dispatcher_env, monkeypatch, scope, data, accepted
):
    from nonebot.adapters.onebot.v11.utils import handle_api_result

    calls = []

    async def send(**kwargs):
        calls.append(scope)
        if data is None:
            return handle_api_result({"status": "async", "retcode": 1, "data": None})
        return handle_api_result({"status": "ok", "retcode": 0, "data": data})

    bot = SimpleNamespace(send_group_msg=send, send_private_msg=send)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot, bot])
    target = await _dispatch_text(dispatcher_env, scope, "10001")
    assert calls == [scope]
    assert target.status == ("sent" if accepted else "uncertain")
    assert target.part_progress == int(accepted)


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "status, body, expected",
    [
        (200, {"id": "sent"}, "sent"),
        (200, {"id": "sent", "timestamp": ""}, "uncertain"),
        (200, {"id": "sent", "timestamp": "0"}, "sent"),
        (200, {}, "uncertain"),
        (200, {"id": " "}, "uncertain"),
        (200, {"code": 40034101}, "uncertain"),
        (200, {"code": 40054010, "id": "conflicting"}, "uncertain"),
        (202, {"code": 40054010}, "uncertain"),
        (400, {"code": 40054010, "id": "conflicting"}, "uncertain"),
        (401, {"id": "conflicting"}, "uncertain"),
        (403, {"id": "conflicting"}, "uncertain"),
        (404, {"id": "conflicting"}, "uncertain"),
        (405, {"id": "conflicting"}, "uncertain"),
        (429, {"id": "conflicting"}, "uncertain"),
        (400, {"code": 40054010}, "sent"),
        (400, {"code": 40054010, "id": " "}, "sent"),
        (403, {"code": 40034101}, "sent"),
        (502, {"code": 502}, "uncertain"),
        (503, {"code": 40054010}, "uncertain"),
    ],
)
async def test_qq_message_receipt(
    dispatcher_env, monkeypatch, scope, status, body, expected
):
    import json

    from nonebot.adapters.qq import Adapter, Bot
    from nonebot.drivers import Response
    from yarl import URL

    calls, authorizations = [], []

    class Transport:
        _call_api = Adapter._call_api

        def get_api_base(self):
            return URL("https://qq.invalid/")

        def get_auth_base(self):
            return URL("https://qq.invalid/ready")

        async def request(self, request):
            if request.url.path == "/ready":
                authorizations.append(self)
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            assert request.url.path.endswith("/messages")
            calls.append((self, request.json["content"]))
            if len(calls) > 1:
                return Response(200, content=b'{"id":"second"}')
            return Response(status, content=json.dumps(body).encode())

    # 自动调度不能重试单一账号，人工放行不能切换到另一个账号继续尝试。
    automatic = status in {429, 502}
    bots = [
        Bot(Transport(), str(i), SimpleNamespace(id=str(i), secret=""))
        for i in range(1 if automatic else 2)
    ]
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: bots)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    target = await _dispatch_text(
        dispatcher_env, scope, "OPENID_B", automatic=automatic
    )
    if status == 400 and expected == "sent":
        assert calls == [
            (bots[0].adapter, "hello https://example.invalid/"),
            (bots[0].adapter, "hello"),
        ]
    elif status == 403 and expected == "sent":
        assert calls == [
            (bot.adapter, "hello https://example.invalid/") for bot in bots
        ]
    else:
        assert len(calls) == 1
        assert authorizations == [bots[0].adapter]
    assert target.status == expected
    assert target.part_progress == int(expected == "sent")


@pytest.mark.parametrize(
    "mode", ["url_reject", "media_wait", "expired_inflight", "offline", "shift"]
)
async def test_authorization_at_transport_boundary(dispatcher_env, monkeypatch, mode):
    store, d, _, channels, vclock = dispatcher_env
    sent = []
    checks = []
    expired = False

    async def validate(item):
        checks.append(expired)
        return ReleaseValidationResult("expired" if expired else "valid")

    async def bot_send(**kwargs):
        nonlocal expired
        sent.append((kwargs["message"][0].type, expired))
        if mode == "url_reject" and len(sent) == 1:
            expired = True
            raise RuntimeError("40054010")
        if mode == "expired_inflight":
            await store.expire_item(out.item_id, reason="superseded")
        return {"id": "sent"}

    orig = outbound._materialize_media

    async def materialize(value):
        nonlocal expired
        if mode == "media_wait":
            expired = True
        return await orig(value)

    monkeypatch.setattr(outbound, "_materialize_media", materialize)
    monkeypatch.setattr(
        outbound,
        "iter_official_bots",
        lambda: [SimpleNamespace(send_to_group=bot_send)],
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, **kwargs
    ):
        msg = Message("note https://a.invalid")
        if mode == "media_wait":
            msg = Message(MessageSegment.image(b"image"))
        if mode == "shift":
            msg = Message(MessageSegment.image(b"image")) + MessageSegment.text(
                "never sent"
            )
        try:
            await outbound.send_group(
                target.target_id,
                msg,
                can_send=can_send,
                on_part_sent=on_part_sent,
                start=effective_start,
            )
        except DeliveryCancelledError:
            return TargetSendResult(False, error="cancel")
        return TargetSendResult(
            True, part_progress=2 if mode == "shift" else 1, plan_fingerprint="new"
        )

    h = _FakeHandler(
        active_groups={"100": {"OPENID_B"}},
        clock=vclock,
        on_send=send,
        validation_fn=validate,
        official_parts=2 if mode == "shift" else 1,
    )
    d.register_handler("dynamic_monitor", h)
    if mode == "offline":
        await channels.record_channel_disconnected(
            CHANNEL_OFFICIAL_QQ, still_connected=False
        )
    out = await store.enqueue(
        req(
            **(
                {"part_progress": 1, "total_parts": 3, "plan_fingerprint": "old"}
                if mode == "shift"
                else {}
            )
        )
    )
    res = await d.release_items([out.item_id], wait_for_completion=True)
    item = await store.get_item(out.item_id)
    t = item.targets[0]
    if mode in {"url_reject", "media_wait"}:
        assert not any(e for _, e in sent)
    if mode == "expired_inflight":
        assert t.part_progress == 1 and t.in_flight_part is None
    if mode == "offline":
        assert not res.accepted_ids
    if mode == "shift":
        assert not sent


@pytest.mark.parametrize(
    "mode", ["late_expire", "onebot_reject", "official_reject", "onebot_timeout"]
)
async def test_expiration_and_bot_fallback(dispatcher_env, monkeypatch, mode):
    import asyncio

    from nonebot.adapters.onebot.v11.exception import ActionFailed

    store, d, _, channels, vclock = dispatcher_env
    sent = []
    gid = "10001" if mode.startswith("onebot") else "OPENID_B"

    async def first_bot(**kwargs):
        sent.append("first")
        if mode == "onebot_reject":
            raise ActionFailed(status="failed", retcode=100, message="本账号不是群成员")
        if mode == "onebot_timeout":
            raise TimeoutError()
        if mode == "official_reject":
            e = Exception("40034101 机器人不是群成员")
            e.code = 40034101
            raise e

    async def second_bot(**kwargs):
        sent.append("second")
        return {"message_id": 123} if mode.startswith("onebot") else {"id": "sent"}

    bots = [
        SimpleNamespace(send_to_group=fn, send_group_msg=fn)
        for fn in [first_bot, second_bot]
    ]
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: bots)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: bots)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, **kwargs
    ):
        try:
            await outbound.send_group(
                target.target_id,
                Message("hello"),
                can_send=can_send,
                on_part_sent=on_part_sent,
                start=effective_start,
            )
        except DeliveryCancelledError:
            return TargetSendResult(False, error="cancel")
        return TargetSendResult(True, part_progress=1)

    h = _FakeHandler(active_groups={"100": {gid}}, clock=vclock, on_send=send)
    d.register_handler("dynamic_monitor", h)
    request = req()
    request.targets = [PlannedTarget("group", gid)]
    out = await store.enqueue(request)
    entered = asyncio.Event()
    resume = asyncio.Event()
    if mode == "late_expire":
        orig = h.get_active_targets

        async def get_groups(source_key):
            obj = await store.get_item(out.item_id)
            if obj.targets[0].in_flight_part is not None:
                entered.set()
                await resume.wait()
            return await orig(source_key)

        monkeypatch.setattr(h, "get_active_targets", get_groups)
    res = await d.release_items([out.item_id])
    if mode == "late_expire":
        await asyncio.wait_for(entered.wait(), 2)
        await store.expire_item(out.item_id, reason="superseded")
        assert not sent
        resume.set()
    await vclock.drive_until(d.wait_for_batch(res.batch_id))
    item = await store.get_item(out.item_id)
    t = item.targets[0]
    if mode == "late_expire":
        assert not sent
    elif mode == "onebot_timeout":
        assert sent == ["first"] and t.status == "uncertain"
    else:
        assert sent == ["first", "second"]
        assert t.status == "sent" and t.part_progress == 1


async def test_unknown_retry(dispatcher_env, monkeypatch):
    store, d, _, channels, vclock = dispatcher_env
    sent = []

    async def bot_send(**kwargs):
        sent.append(str(kwargs["message"]))
        if len(sent) == 1:
            raise TimeoutError(
                "response timeout calling /v2/groups/A40054010B/messages"
            )
        return {"id": "sent"}

    monkeypatch.setattr(
        outbound,
        "iter_official_bots",
        lambda: [SimpleNamespace(send_to_group=bot_send)],
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, **kwargs
    ):
        await outbound.send_group(
            target.target_id,
            Message("hello https://example.invalid/"),
            can_send=can_send,
            on_part_sent=on_part_sent,
            start=effective_start,
        )
        return TargetSendResult(True, part_progress=1)

    gid = "A40054010B"
    h = _FakeHandler(active_groups={"100": {gid}}, clock=vclock, on_send=send)
    d.register_handler("dynamic_monitor", h)
    request = req()
    request.targets = [PlannedTarget("group", gid)]
    out = await store.enqueue(request)
    await d.release_items([out.item_id], wait_for_completion=True)
    item = await store.get_item(out.item_id)
    t = item.targets[0]
    assert len(sent) == 1 and t.status == "uncertain"

    async def local_failure(*args, **kwargs):
        return TargetSendResult(False, error="媒体读取失败", actually_attempted=False)

    h.on_send = local_failure
    retry = await vclock.drive_until(
        d.release_items([item.id], allow_uncertain=True, wait_for_completion=True)
    )
    assert retry.accepted_ids == [item.id]
    assert (await store.get_item(item.id)).targets[0].status == "uncertain"
    h.on_send = send
    assert not (await d.release_items([item.id])).accepted_ids
    assert len(sent) == 1


@pytest.mark.parametrize("mode", ["prefix", "missing_fingerprint", "actual_reject"])
async def test_actual_transport_prefix_and_unmapped_parts(
    dispatcher_env, monkeypatch, mode
):
    store, d, _, _, clock = dispatcher_env
    sent = []

    async def bot_send(**kwargs):
        sent.append(str(kwargs["message"]))
        if mode == "actual_reject" and len(sent) == 1:
            e = Exception("40054010")
            e.code = 40054010
            raise e
        return {"id": "sent"}

    monkeypatch.setattr(
        outbound,
        "iter_official_bots",
        lambda: [SimpleNamespace(send_to_group=bot_send)],
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)

    async def prepare(item, *, at_all):
        m = Message("hello https://example.invalid/")
        if mode == "missing_fingerprint":
            m = Message(MessageSegment.image(b"image")) + MessageSegment.text("tail")
        return PreparedPushMessage(
            payload=m,
            total_parts_by_channel={
                CHANNEL_OFFICIAL_QQ: len(outbound.convert_onebot_message(m))
            },
            compatible_fingerprints=frozenset({"new"}),
        )

    async def validate(item):
        return ReleaseValidationResult(
            "expired" if mode == "actual_reject" and sent else "valid"
        )

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, at_all
    ):
        try:
            await outbound.send_group(
                target.target_id,
                prepared.payload,
                can_send=can_send,
                on_part_sent=on_part_sent,
                start=effective_start,
                at_all=at_all,
            )
        except DeliveryCancelledError:
            return TargetSendResult(False, error="cancel")
        return TargetSendResult(True, plan_fingerprint="new")

    h = _FakeHandler(
        active_groups={"100": {"OPENID_B"}},
        clock=clock,
        on_send=send,
        prepare_fn=prepare,
        validation_fn=validate,
    )
    d.register_handler("dynamic_monitor", h)
    out = await store.enqueue(
        req(
            **(
                {"part_progress": 1, "total_parts": 3}
                if mode == "missing_fingerprint"
                else {}
            )
        )
    )
    await clock.drive_until(
        d.release_items(
            [out.item_id], wait_for_completion=True, at_all=mode == "prefix"
        )
    )
    item = await store.get_item(out.item_id)
    if mode == "prefix":
        assert len(sent) == 2
    if mode == "actual_reject":
        assert len(sent) == 1 and item.status == "expired"
    if mode == "missing_fingerprint":
        assert not sent


async def test_partial_fresh(dispatcher_env, monkeypatch):
    store, d, _, _, clock = dispatcher_env
    sent = []
    round_number = 1

    async def bot_send(**kwargs):
        sent.append((round_number, str(kwargs["message"])))
        return {"id": "sent"}

    monkeypatch.setattr(
        outbound,
        "iter_official_bots",
        lambda: [SimpleNamespace(send_to_group=bot_send)],
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    original = outbound._materialize_media

    async def materialize(value):
        if round_number == 1:
            raise OSError("file unavailable")
        return await original(value)

    monkeypatch.setattr(outbound, "_materialize_media", materialize)

    async def prepare(item, *, at_all):
        m = Message(MessageSegment.image(b"img")) + MessageSegment.text("tail")
        if round_number == 1:
            m = Message("lead") + m
        return PreparedPushMessage(
            payload=m,
            total_parts_by_channel={
                CHANNEL_OFFICIAL_QQ: len(outbound.convert_onebot_message(m))
            },
            compatible_fingerprints=frozenset({"old" if round_number == 1 else "new"}),
        )

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, at_all
    ):
        await outbound.send_group(
            target.target_id,
            prepared.payload,
            can_send=can_send,
            on_part_sent=on_part_sent,
            start=effective_start,
            at_all=at_all,
        )
        return TargetSendResult(
            True, plan_fingerprint="old" if round_number == 1 else "new"
        )

    h = _FakeHandler(
        active_groups={"100": {"OPENID_B"}},
        clock=clock,
        on_send=send,
        prepare_fn=prepare,
    )
    d.register_handler("dynamic_monitor", h)
    out = await store.enqueue(req())
    for round_number in [1, 2]:
        await clock.drive_until(
            d.release_items([out.item_id], wait_for_completion=True)
        )
        item = await store.get_item(out.item_id)
        assert item is not None
    assert len(sent) == 1


@pytest.mark.parametrize("transport", ["http", "ws", "qq"])
@pytest.mark.parametrize("change", ["expire", "unsubscribe", "rollback"])
async def test_revocation_at_last_hook(dispatcher_env, monkeypatch, transport, change):
    from test_push_legacy_hook_results import _onebot, _qq

    store, dispatcher, _, _, clock = dispatcher_env
    calls, events = [], []
    bot = (
        _qq(monkeypatch, calls, "sent")
        if transport == "qq"
        else _onebot(monkeypatch, calls, "sent", transport)
    )
    address = "OPENID_B" if transport == "qq" else "10001"

    async def revoke(owner, api, data):
        if events:
            return
        if change == "expire":
            assert await store.expire_item(item, reason="closed by hook")
        else:
            async with dispatcher.session() as db, db.begin() as tx:
                await store.revoke_removed(db, "dynamic_monitor", "100", set())
                if change == "rollback":
                    await tx.rollback()
        events.append(len(calls))

    monkeypatch.setattr(bot, "_calling_api_hook", {revoke})

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        await outbound.send_group(
            address, Message("hello"), can_send=can_send, on_part_sent=on_part_sent
        )
        return TargetSendResult(True, part_progress=1)

    dispatcher.register_handler(
        "dynamic_monitor", _FakeHandler(active_groups={"100": {address}}, on_send=send)
    )
    request = req()
    request.targets = [PlannedTarget("group", address)]
    item = (await store.enqueue(request)).item_id
    await clock.drive_until(dispatcher.release_items([item], wait_for_completion=True))
    assert events == [0]
    assert len(calls) == int(change == "rollback")
    (target,) = (await store.get_item(item)).targets
    assert (target.status == "sent") == bool(calls)


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("automatic", [False, True])
async def test_onebot_temporary_rejection_does_not_switch_accounts(
    dispatcher_env, monkeypatch, scope, automatic
):
    from nonebot.adapters.onebot.v11.exception import ActionFailed

    calls = []
    bots = []

    async def first(**kwargs):
        calls.append("first")
        if len(calls) == 1:
            bots.reverse()
            raise ActionFailed(status="failed", retcode=100, message="暂时拒绝")
        return {"message_id": 123}

    async def second(**kwargs):
        calls.append("second")
        return {"message_id": 456}

    bots.extend(
        SimpleNamespace(self_id=str(index), send_group_msg=send, send_private_msg=send)
        for index, send in enumerate((first, second), start=1)
    )
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: list(bots))
    target = await _dispatch_text(dispatcher_env, scope, "10001", automatic=automatic)
    assert calls == (["first", "first"] if automatic else ["first"])
    assert target.status == ("sent" if automatic else "failed")
    assert target.part_progress == int(automatic)
