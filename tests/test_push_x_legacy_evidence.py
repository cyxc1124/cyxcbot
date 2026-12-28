"""Legacy X checkpoints keep a no-retry decision separate from a whole receipt."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message, MessageSegment
from nonebot.adapters.onebot.v11.config import Config
from nonebot.drivers import HTTPClientMixin, Response
from test_push_dispatcher import _FakeHandler
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_queue import isolated_push_db as isolated_push_db
from test_x_monitor_sender_batches import _load_sender

from shared.adapter import outbound
from shared.db.models import XMonitorState
from shared.notify.x_delivery import (
    COMPLETED_TARGET,
    CONFIRMED_TARGET,
    QUEUED_TARGET,
    REJECTED_TARGET,
    UNKNOWN_TARGET,
)
from shared.push import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    PreparedPushMessage,
    PushQueueStore,
    build_request_from_legacy_x_pending,
)


def _request(entries, *, fingerprint="roster:fp", at_all=False):
    return build_request_from_legacy_x_pending(
        "alice",
        tweet_id="123",
        fingerprint=fingerprint,
        group_entries=entries,
        user_entries=[],
        at_all_configured=at_all,
    )


def test_checkpoint_encoding_keeps_the_downgrade_stop_and_scopes_proof():
    _load_sender()
    from plugins.x_monitor.delivery_retry import (
        decode_pending_targets,
        encode_pending_targets,
    )

    entries = [
        ("old", COMPLETED_TARGET),
        ("sent", CONFIRMED_TARGET),
        ("rejected", REJECTED_TARGET),
        ("unknown", UNKNOWN_TARGET - 2),
        ("queued", QUEUED_TARGET),
        ("partial", 1),
    ]
    raw = encode_pending_targets(entries)
    assert decode_pending_targets(raw) == entries
    # The previous parser ignores empty target IDs and recognises only @done.
    assert [s for s in raw.split(",") if s.partition("@")[0]] == [
        "old@done",
        "sent@done",
        "rejected@done",
        "unknown@done",
        "queued@done",
        "partial@1",
    ]
    assert decode_pending_targets(
        "old@done,@confirmed:other,partial@1,@confirmed:partial"
    ) == [
        ("old", COMPLETED_TARGET),
        ("partial", 1),
    ]
    unknown = next(t for t in _request(entries).targets if t.target_id == "unknown")
    assert (unknown.status, unknown.part_progress) == ("uncertain", 2)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("fp", ["roster:", "roster:fp"])
@pytest.mark.parametrize(
    "offset,expected",
    [
        (COMPLETED_TARGET, "uncertain"),
        (UNKNOWN_TARGET, "uncertain"),
        (REJECTED_TARGET, "rejected"),
    ],
)
async def test_ambiguous_or_negative_evidence_never_grants_release(
    isolated_push_db, offset, expected, fp, late
):
    store = PushQueueStore()
    pending = _request([("1001", 0)], fingerprint=fp)
    stop = _request([("01001", offset), ("1001", 0)], fingerprint=fp)
    if late:
        await store.enqueue(pending)
    item = (await store.enqueue(stop)).item_id
    for _ in range(2):
        await store.enqueue(pending)
        await store.enqueue(stop)
        await store.recover_interrupted_items()
        row = await store.get_item(item)
        assert len(row.targets) == 1
        target = row.targets[0]
        assert target.status == expected and target.sent_at is None
        assert not (await store.claim_for_release([item], batch_id=99))[0]
    if fp == "roster:fp" and expected == "uncertain":
        await store.enqueue(_request([("1001", CONFIRMED_TARGET)]))
        assert (await store.get_item(item)).targets[0].status == "sent"


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (200, {"id": "ack"}, "sent"),
        (403, {"code": 40054013}, "rejected"),
        (200, {}, "uncertain"),
        (200, {"id": "ack", "code": 40054013}, "uncertain"),
        (401, {"id": "ack", "code": 40034105}, "uncertain"),
        (503, {"code": 40054013}, "uncertain"),
    ],
)
async def test_sdk_receipts_survive_partial_delivery_and_restart(
    dispatcher_env, monkeypatch, status, body, expected
):
    store, dispatcher, *_ = dispatcher_env
    calls = []

    def respond(request):
        target = request.url.path.split("/")[-2]
        calls.append(target)
        if target == "OPENID_B":
            return Response(400, content=b'{"code":50055001}')
        return Response(status, content=json.dumps(body).encode())

    bot, _ = _connect(dispatcher_env, monkeypatch, respond, Message("caption"))
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    sender = _load_sender()
    monkeypatch.setattr(sender, "messaging_bots", lambda: [bot])
    monkeypatch.setitem(sys.modules, "nonebot_plugin_apscheduler", Mock())
    from plugins.x_monitor import state_store, x_monitor

    monkeypatch.setattr(state_store, "get_session", dispatcher.session)
    config = x_monitor.Config(x_monitor_mapping={"alice": ["OPENID_A", "OPENID_B"]})
    tweet = SimpleNamespace(id="123", name="alice", media_items=[], media_urls=[])
    for restart in (False, True):
        monitor = x_monitor.XMonitor(config)
        monitor.sender = sender.XSender()
        monitor.sender.build_tweet_message = lambda _: Message("caption")
        if restart:
            await monitor._load_persisted_states()
        assert not await monitor._send_tweet_notification("alice", tweet)
        async with dispatcher.session() as db:
            value = (await db.get(XMonitorState, "alice")).pending_group_ids
            assert "OPENID_A@done" in value
        saved = {}
        await monitor._state_store.load(
            usernames=["alice"],
            last_tweet_ids={},
            initialized_usernames={},
            pending_tweet_delivery=saved,
        )
        _, fp, groups, _ = saved["alice"]
        plan = _request(groups, fingerprint=fp)
        item = await store.get_item((await store.enqueue(plan)).item_id)
        assert {t.target_id: t.status for t in item.targets} == {
            "OPENID_A": expected,
            "OPENID_B": "pending",
        }
    assert calls == ["OPENID_A", "OPENID_B", "OPENID_B"]


@pytest.mark.parametrize("transport", ["ws", "http"])
@pytest.mark.parametrize(
    "status,code,mid",
    [("ok", 0, -17), ("ok", 0, 0), ("async", 1, 17), ("failed", 100, 17)],
)
async def test_onebot_envelope_precedes_the_sdk_message_number(
    monkeypatch, transport, status, code, mid
):
    echo = ResultStore()
    frames = []
    response = {"status": status, "retcode": code, "data": {"message_id": mid}}

    class Peer:
        _call_api = Adapter._call_api
        _result_store = echo
        config = SimpleNamespace(api_timeout=2)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})
        driver = Mock(spec=HTTPClientMixin)
        connections = {}

    def answer(action):
        frames.append(action)
        if action == "get_group_member_info":
            return {"status": "ok", "retcode": 0, "data": {"role": "admin"}}
        return response

    async def request(req):
        return Response(
            200, content=json.dumps(answer(req.url.path.strip("/"))).encode()
        )

    async def send(frame):
        data = json.loads(frame)
        result = dict(answer(data["action"]), echo=data["echo"])
        echo.add_result(result)
        if data["action"] == "get_group_member_info":
            echo.add_result(result)

    peer = Peer()
    peer.driver.request = request
    if transport == "ws":
        peer.connections["1"] = SimpleNamespace(send=send, closed=False)
    bot = Bot(peer, "1")
    sender = _load_sender()
    monkeypatch.setattr(sender, "messaging_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot, bot])
    progress = []

    async def checkpoint(_, target, part):
        progress.append((target, part))

    result = await sender.XSender().send_to_groups(
        Message("caption"), ["1001"], at_all_enabled=True, on_progress=checkpoint
    )
    if status == "ok" and mid:
        assert result.all_succeeded
        assert progress == [("1001", 1), ("1001", CONFIRMED_TARGET)]
        assert frames == ["get_group_member_info", "send_group_msg", "send_group_msg"]
    else:
        assert not result.any_succeeded
        assert progress == [("1001", UNKNOWN_TARGET)]
        assert frames == ["get_group_member_info", "send_group_msg"]
    assert not echo._futures


@pytest.mark.parametrize("layout", ["text", "image", "video", "unavailable", "stale"])
async def test_legacy_official_reminder_requires_matching_projection(
    dispatcher_env, layout
):
    store, dispatcher, _, _, clock = dispatcher_env
    sender = _load_sender().XSender()
    text = MessageSegment.text("caption")
    image = MessageSegment.image(b"image")
    media = MessageSegment.video(b"video") if layout == "video" else image
    original = Message([text, image] if layout == "text" else [media, text])
    fp = sender.plan_fingerprint(original, at_all_enabled=True)
    plan = _request([("OPENID_A", 1)], fingerprint="roster:" + fp, at_all=True)
    item = (await store.enqueue(plan)).item_id

    async def prepare(_, *, at_all):
        assert not at_all
        payload = original
        if layout == "unavailable":
            payload = {}
        elif layout == "stale":
            payload = Message([text, image])
        return PreparedPushMessage(
            payload=payload,
            fingerprint=sender.plan_fingerprint(original),
            compatible_fingerprints=frozenset({fp}),
            total_parts_by_channel={CHANNEL_OFFICIAL_QQ: 2},
        )

    handler = _FakeHandler(active_groups={"alice": {"OPENID_A"}}, prepare_fn=prepare)
    dispatcher.register_handler("x_monitor", handler)
    await clock.drive_until(
        dispatcher.release_items(
            [item],
            actor="admin",
            at_all=False,
            wait_for_completion=True,
            expected_versions={item: (await store.get_item(item)).version},
        )
    )
    row = await store.get_item(item)
    if layout == "text":
        assert row.status == "completed"
        assert [e["effective_start"] for e in handler.sent_log] == [1]
    else:
        assert row.status == "pending"
        assert not handler.sent_log


async def test_empty_tweet_cannot_confirm_a_reminder_alone(monkeypatch):
    sender = _load_sender()
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()])

    async def forbidden(*args, **kwargs):
        pytest.fail("empty body must not reach a sender")

    monkeypatch.setattr(sender, "send_group", forbidden)
    monkeypatch.setattr(sender, "send_user", forbidden)
    result = await sender.XSender().send_message(
        Message(), ["OPENID_A", "1001"], ["USER_OPENID", "2002"], at_all_enabled=True
    )
    assert result.all_failed and len(result.targets) == 4


async def test_private_partial_unknown_stays_stopped_after_template_change(
    isolated_push_db, monkeypatch
):
    session, _ = isolated_push_db
    sender = _load_sender()
    monkeypatch.setitem(sys.modules, "nonebot_plugin_apscheduler", Mock())
    from plugins.x_monitor import state_store, x_monitor

    monkeypatch.setattr(state_store, "get_session", session)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_locks", {})
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    calls = []

    async def send(*, openid, message, msg_seq):
        calls.append((openid, msg_seq))
        if openid == "USER_B":
            from shared.adapter.qq_errors import LoggedQQApiError

            raise LoggedQQApiError(50055001, "retry")
        return {"id": "ack"} if msg_seq == 1 else None

    bot = SimpleNamespace(send_to_c2c=send)
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(sender, "messaging_bots", lambda: [bot])
    cfg = x_monitor.Config(
        x_monitor_mapping={"alice": []},
        x_monitor_user_mapping={"alice": ["USER_A", "USER_B"]},
    )
    tweet = SimpleNamespace(id="123", name="alice", media_items=[], media_urls=[])
    for restart in (False, True):
        monitor = x_monitor.XMonitor(cfg)
        monitor.sender = sender.XSender()
        message = Message("caption")
        if restart:
            await monitor._load_persisted_states()
        else:
            message.append(MessageSegment.image(b"photo"))
        monitor.sender.build_tweet_message = lambda _: message
        assert not await monitor._send_tweet_notification("alice", tweet)
        _, fp, groups, users = monitor._pending_tweet_delivery["alice"]
        planned = build_request_from_legacy_x_pending(
            "alice",
            tweet_id="123",
            fingerprint=fp,
            group_entries=groups,
            user_entries=users,
        )
        target = next(t for t in planned.targets if t.target_id == "USER_A")
        assert target.status == "uncertain"
        assert target.part_progress == (0 if restart else 1)
    assert calls == [("USER_A", 1), ("USER_A", 2), ("USER_B", 1), ("USER_B", 1)]


@pytest.mark.parametrize("actual", [False, True])
@pytest.mark.parametrize("configured", [False, True])
async def test_legacy_onebot_group_checks_the_recorded_reminder_policy(
    dispatcher_env, actual, configured
):
    store, dispatcher, _, _, clock = dispatcher_env
    sender = _load_sender().XSender()
    body = Message("caption") + MessageSegment.video(b"video")
    fp = sender.plan_fingerprint(body, at_all_enabled=actual)
    plan = _request([("1001", 1)], fingerprint="roster:" + fp, at_all=configured)
    item = (await store.enqueue(plan)).item_id

    async def prepare(_, *, at_all):
        return PreparedPushMessage(
            payload=body,
            fingerprint=sender.plan_fingerprint(body),
            compatible_fingerprints=frozenset({fp}),
            total_parts_by_channel={CHANNEL_ONEBOT: 2},
        )

    handler = _FakeHandler(active_groups={"alice": {"1001"}}, prepare_fn=prepare)
    dispatcher.register_handler("x_monitor", handler)
    await clock.drive_until(
        dispatcher.release_items(
            [item],
            actor="admin",
            at_all=False,
            wait_for_completion=True,
            expected_versions={item: (await store.get_item(item)).version},
        )
    )
    assert [e["effective_start"] for e in handler.sent_log] == (
        [int(not actual)] if actual == configured else []
    )
