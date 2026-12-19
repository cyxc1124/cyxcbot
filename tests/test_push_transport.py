from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    REASON_OFFLINE_BACKLOG,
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


def req(**kw):
    return PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type="dynamic",
        source_key="100",
        event_id="400",
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        targets=[PlannedTarget("group", "OPENID_B", **kw)],
    )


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
    await d.wait_for_batch(res.batch_id)
    item = await store.get_item(out.item_id)
    t = item.targets[0]
    if mode == "late_expire":
        assert not sent
    elif mode == "onebot_timeout":
        assert sent == ["first"] and t.status == "uncertain"
    else:
        assert sent == ["first", "second"]


async def test_unknown_retry(dispatcher_env, monkeypatch):
    store, d, _, channels, vclock = dispatcher_env
    sent = []

    async def bot_send(**kwargs):
        sent.append(str(kwargs["message"]))
        if len(sent) == 1:
            raise TimeoutError(
                "response timeout calling /v2/groups/A40054010B/messages"
            )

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
    await d.release_items(
        [out.item_id], wait_for_completion=True, at_all=mode == "prefix"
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
