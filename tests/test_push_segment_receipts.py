"""The declared part count and the wire receipt determine completion."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebot.adapters.onebot.v11.config import Config
from nonebot.drivers import HTTPClientMixin, Response
from sqlalchemy import select
from test_push_dispatcher import _FakeHandler, _part_request
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_legacy_time import plugin as plugin
from test_push_protocol_boundary import _connect

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushDeliveryRecord
from shared.notify.x_delivery import CONFIRMED_TARGET
from shared.push import PlannedTarget, PreparedPushMessage, TargetSendResult


@pytest.mark.parametrize("count", [None, 0, -1, True, 1.5])
@pytest.mark.parametrize("group", ["10001", "OPENID_B"])
async def test_count_required_before_handoff(dispatcher_env, count, group):
    store, dispatch, _, _, clock = dispatcher_env
    calls = []

    async def prepare(*args, **kwargs):
        return PreparedPushMessage(
            Message("body"),
            total_parts_by_channel={}
            if count is None
            else {"onebot": count, "official_qq": count},
        )

    async def send(*args, **kwargs):
        calls.append(group)
        return TargetSendResult(True)

    handler = _FakeHandler(
        active_groups={"100": {group}}, prepare_fn=prepare, on_send=send
    )
    dispatch.register_handler("dynamic_monitor", handler)
    item_id = (await store.enqueue(_part_request("400", group))).item_id
    await clock.drive_until(
        dispatch.release_items([item_id], at_all=True, wait_for_completion=True)
    )
    assert calls == []
    async with dispatch.session() as db:
        assert await db.scalar(select(PushAttempt)) is None
    target = (await store.get_item(item_id)).targets[0]
    assert not target.part_progress and target.status == "pending"


@pytest.mark.parametrize("scope", ["user", "group"])
@pytest.mark.parametrize("resume", [True, False])
async def test_x_wire_cursor_precedes_called_hook(
    dispatcher_env, monkeypatch, scope, resume
):
    store, dispatch, _, _, clock = dispatcher_env
    tid = "10001"
    seen = []

    class Peer:
        _call_api = Adapter._call_api
        config = SimpleNamespace(api_timeout=2)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})
        connections = {}
        driver = Mock(spec=HTTPClientMixin)

    Peer.driver.request.return_value = Response(
        200, content=b'{"status":"ok","retcode":0,"data":{"message_id":121}}'
    )
    bot = Bot(Peer(), "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])

    async def observe(*args):
        async with dispatch.session() as db:
            seen.append(
                list(
                    (
                        await db.execute(
                            select(PushAttempt.part_key, PushAttempt.status).order_by(
                                PushAttempt.id
                            )
                        )
                    ).all()
                )
            )

    monkeypatch.setattr(bot, "_called_api_hook", {observe})

    async def prepare(*args, **kwargs):
        return PreparedPushMessage(
            Message("text"), fingerprint="parts:2", total_parts_by_channel={"onebot": 2}
        )

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, **kwargs
    ):
        deliver = outbound.send_group if scope == "group" else outbound.send_user
        for i in range(effective_start, 2):
            await deliver(tid, Message(str(i)), can_send=can_send)
            await on_part_sent(i + 1)
        return TargetSendResult(True, part_progress=2, total_parts=2)

    active = {"100": {tid}}
    dispatch.register_handler(
        "x_monitor",
        _FakeHandler(
            active_groups=active, active_users=active, prepare_fn=prepare, on_send=send
        ),
    )
    target = PlannedTarget(scope, tid)
    if resume:
        target = replace(
            target, part_progress=1, total_parts=2, plan_fingerprint="parts:2"
        )
    req = replace(
        _part_request("400"),
        platform="x",
        event_type="tweet",
        source_plugin="x_monitor",
        targets=[target],
    )
    item_id = (await store.enqueue(req)).item_id
    await clock.drive_until(
        dispatch.release_items([item_id], at_all=False, wait_for_completion=True)
    )
    expected = [(f"body:{i}", "confirmed") for i in range(int(resume), 2)]
    assert seen == [expected[: n + 1] for n in range(len(expected))]
    assert Peer.driver.request.await_count == len(expected)
    await store.recover_interrupted_items()
    row = await store.get_item(item_id)
    assert row.status == "completed" and row.targets[0].part_progress == 2
    async with dispatch.session() as db:
        [record] = list(await db.scalars(select(PushDeliveryRecord)))
        assert record.target_succeeded == 1 and record.target_failed == 0


@pytest.mark.parametrize("group", ["10001", "OPENID_B"])
@pytest.mark.parametrize("layout", ["correct", "too_many", "no_prefix"])
async def test_x_reminder_is_not_the_body(
    dispatcher_env, plugin, monkeypatch, group, layout
):
    store, dispatch, _, _, clock = dispatcher_env
    sender = plugin("x_monitor", "sender")
    msg = Message("caption")
    posts = []

    async def onebot(**params):
        posts.append(str(params["message"]))
        return {"message_id": len(posts)}

    def official(req):
        posts.append(req.json["content"])
        return Response(200, content=b'{"id":"confirmed"}')

    _connect(dispatcher_env, monkeypatch, official, msg)
    monkeypatch.setattr(sender, "iter_onebot_bots", lambda: [])
    monkeypatch.setattr(
        outbound, "iter_onebot_bots", lambda: [SimpleNamespace(send_group_msg=onebot)]
    )

    async def prepare(*args, **kwargs):
        count = 2 if layout == "too_many" else 1
        return PreparedPushMessage(
            msg,
            total_parts_by_channel={"onebot": count, "official_qq": count},
            at_all_prefix_channels=frozenset()
            if layout == "no_prefix"
            else frozenset({"onebot", "official_qq"}),
        )

    async def send(
        item, prepared, target, *, can_send, on_part_sent, at_all, effective_start
    ):
        async def progress(kind, address, index):
            await on_part_sent(2 if index == CONFIRMED_TARGET else index)

        answer = await sender.XSender()._send_group_batches(
            group,
            [msg],
            start=effective_start,
            at_all_enabled=at_all,
            on_progress=progress,
            can_send=can_send,
        )
        return TargetSendResult(answer.success, error=answer.error)

    dispatch.register_handler(
        "x_monitor",
        _FakeHandler(
            active_groups={"100": {group}},
            prepare_fn=prepare,
            on_send=send,
        ),
    )
    req = replace(
        _part_request("400", group),
        platform="x",
        event_type="tweet",
        source_plugin="x_monitor",
    )
    item_id = (await store.enqueue(req)).item_id
    await clock.drive_until(
        dispatch.release_items([item_id], at_all=True, wait_for_completion=True)
    )
    async with dispatch.session() as db:
        attempts = list(
            await db.scalars(select(PushAttempt.part_key).order_by(PushAttempt.id))
        )
    row = await store.get_item(item_id)
    if layout == "correct":
        assert len(posts) == 2 and posts[-1] == "caption"
        assert attempts == ["prefix", "body:0"] and row.targets[0].status == "sent"
    else:
        assert not posts and not attempts and row.targets[0].status != "sent"
