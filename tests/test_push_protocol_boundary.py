"""队列推送使用真实 QQ SDK，替换网络与时钟。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.qq import Adapter, Bot
from nonebot.drivers import Response
from push_collection import stage_collected
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    PlannedTarget,
    ReleaseValidationResult,
    TargetSendResult,
    _FakeHandler,
)
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_transport import req
from yarl import URL

from shared.adapter import outbound
from shared.push import rate_limiter

_TARGET = "OPENID_B"


def _connect(env, monkeypatch, respond, message, *, validate=None, accounts=1):
    _, dispatcher, _, _, clock = env
    replies = []

    class Transport:
        _call_api = Adapter._call_api

        def get_api_base(self):
            return URL("https://qq.invalid/")

        def get_auth_base(self):
            return URL("https://qq.invalid/ready")

        async def request(self, request):
            if request.url.path == "/ready":
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            return respond(request)

    class ReplyBot(Bot):
        async def send(self, event, message):
            replies.append(clock.now)

    bots = [
        ReplyBot(Transport(), str(i), SimpleNamespace(id=str(i), secret=""))
        for i in range(accounts)
    ]
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: bots)
    monkeypatch.setattr(outbound, "_official_locks", {})
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(outbound, "_OFFICIAL_STARTED_AT", clock.now)
    monkeypatch.setattr(rate_limiter, "_limiter_instance", dispatcher.rate_limiter)
    monkeypatch.setattr(
        outbound, "asyncio", SimpleNamespace(sleep=clock.sleep, Lock=asyncio.Lock)
    )

    count = len(outbound.convert_onebot_message(message))

    async def send(
        item, prepared, target, *, can_send, on_part_sent, effective_start, **kwargs
    ):
        deliver = (
            outbound.send_group if target.target_type == "group" else outbound.send_user
        )
        await deliver(
            target.target_id,
            message,
            start=effective_start,
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=count, total_parts=count)

    active = {"100": {_TARGET}}
    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups=active,
            active_users=active,
            on_send=send,
            validation_fn=validate,
            official_parts=count,
        ),
    )
    return bots[0], replies


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("reauth", [False, True])
async def test_replies_during_interval_and_fresh_upload(
    dispatcher_env, monkeypatch, scope, reauth
):
    store, dispatcher, _, _, clock = dispatcher_env
    uploads, posts = [], []

    def respond(request):
        if request.url.path.endswith("/files"):
            uploads.append(clock.now)
            assert not request.json["srv_send_msg"]
            return Response(
                200,
                content=json.dumps(
                    {"file_info": f"ref{len(uploads)}", "ttl": 60}
                ).encode(),
            )
        posts.append(
            (
                clock.now,
                request.json["msg_seq"],
                request.json.get("media", {}).get("file_info"),
            )
        )
        if reauth and len(posts) == 2:
            return Response(401, content=b'{"code":401}')
        return Response(200, content=b'{"id":"confirmed"}')

    message = (
        Message("caption")
        + MessageSegment.image(b"photo")
        + MessageSegment.text("tail")
    )
    bot, replies = _connect(dispatcher_env, monkeypatch, respond, message)
    request = req()
    request.targets = [PlannedTarget(scope, _TARGET)]
    queued = await store.enqueue(request)
    batch = await dispatcher.release_items([queued.item_id], interval_seconds=120)
    await clock.wait_for_sleepers()
    event = (
        SimpleNamespace(id="event", group_openid=_TARGET)
        if scope == "group"
        else SimpleNamespace(id="event", author=SimpleNamespace(user_openid=_TARGET))
    )
    reply = asyncio.create_task(outbound.send_event_text(bot, event, "reply"))
    await clock.wait_for_sleepers(2)
    await clock.advance_to_next()
    await asyncio.wait_for(reply, 1)
    assert replies == [103] and uploads == []
    await clock.drive_until(dispatcher.wait_for_batch(batch.batch_id))
    expected = [(100, 1, None), (220, 2, "ref1")]
    if reauth:
        expected.append((340, 2, "ref2"))
    assert posts == [*expected, (460 if reauth else 340, 3, None)]
    assert uploads == ([220, 340] if reauth else [220])
    target = (await store.get_item(queued.item_id)).targets[0]
    assert target.status == "sent" and target.part_progress == 3


@pytest.mark.parametrize("always_expired", [False, True])
async def test_upload_expires_during_final_check(
    dispatcher_env, monkeypatch, always_expired
):
    store, dispatcher, _, _, clock = dispatcher_env
    uploads, posts = [], []

    def respond(request):
        if request.url.path.endswith("/files"):
            uploads.append(clock.now)
            return Response(
                200,
                content=json.dumps(
                    {"file_info": f"ref{len(uploads)}", "ttl": 1}
                ).encode(),
            )
        posts.append(request.json["media"]["file_info"])
        return Response(200, content=b'{"id":"confirmed"}')

    async def validate(item):
        if uploads and (always_expired or len(uploads) == 1):
            clock.now += 2
        return ReleaseValidationResult("valid")

    _connect(
        dispatcher_env,
        monkeypatch,
        respond,
        Message(MessageSegment.image(b"photo")),
        validate=validate,
    )
    queued = await store.enqueue(req())
    await clock.drive_until(
        dispatcher.release_items([queued.item_id], wait_for_completion=True)
    )
    target = (await store.get_item(queued.item_id)).targets[0]
    assert len(uploads) == 2 and target.in_flight_part is None
    assert posts == ([] if always_expired else ["ref2"])
    assert target.status == ("pending" if always_expired else "sent")
    if always_expired:
        # An expired upload is not a submitted message.
        audit = (await dispatcher.list_records(queue_item_id=queued.item_id))[0][0][0]
        assert audit.target_failed == 0 and target.part_progress == 0
        assert (
            dispatcher_env[2].last_sent_at(CHANNEL_OFFICIAL_QQ, "group", _TARGET)
            is None
        )


@pytest.mark.parametrize("stop", ["abort", "disconnect"])
async def test_protocol_wait_interrupted_before_post(dispatcher_env, monkeypatch, stop):
    store, dispatcher, _, channels, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append(request.json)
        return Response(200, content=b'{"id":"unexpected"}')

    _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    outbound._official_last_sent[_TARGET] = clock.now
    queued = await store.enqueue(req())
    batch = await dispatcher.release_items([queued.item_id])
    await clock.wait_for_sleepers()
    if stop == "abort":
        await asyncio.wait_for(dispatcher.abort_batch(batch.batch_id), 1)
    else:
        await channels.record_channel_disconnected(
            CHANNEL_OFFICIAL_QQ, still_connected=False
        )
    await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 1)
    assert clock.now == 100 and not posts
    target = (await store.get_item(queued.item_id)).targets[0]
    assert target.in_flight_part is None and not target.part_progress


async def test_abort_while_passive_reply_owns_lock(dispatcher_env, monkeypatch):
    store, dispatcher, _, _, _ = dispatcher_env
    posts = []
    waiting = asyncio.Event()

    def respond(request):
        posts.append(request.json)
        return Response(200, content=b'{"id":"unexpected"}')

    class HeldLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    dispatcher._network = asyncio.Semaphore(1)
    lock = outbound._official_locks[_TARGET] = HeldLock()
    async with lock:
        queued = await store.enqueue(req())
        batch = await dispatcher.release_items([queued.item_id])
        await asyncio.wait_for(waiting.wait(), 1)
        assert not dispatcher._network.locked()
        await asyncio.wait_for(dispatcher.abort_batch(batch.batch_id), 1)
        await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 1)
        assert lock.locked() and not posts


async def test_reply_during_reservation_rechecks_deadline(dispatcher_env, monkeypatch):
    store, dispatcher, _, _, clock = dispatcher_env
    posts, reservations = [], []
    reserved, resume = asyncio.Event(), asyncio.Event()
    reserve = store.reserve_part

    async def slow_reserve(*args, **kwargs):
        result = await reserve(*args, **kwargs)
        reservations.append(clock.now)
        reserved.set()
        await resume.wait()
        return result

    def respond(request):
        posts.append(clock.now)
        return Response(200, content=b'{"id":"ok"}')

    bot, replies = _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    monkeypatch.setattr(store, "reserve_part", slow_reserve)
    queued = await store.enqueue(req())
    batch = await dispatcher.release_items([queued.item_id])
    await asyncio.wait_for(reserved.wait(), 1)
    event = SimpleNamespace(id="event", group_openid=_TARGET)
    try:
        await asyncio.wait_for(outbound.send_event_text(bot, event, "reply"), 1)
    finally:
        resume.set()
    await clock.drive_until(dispatcher.wait_for_batch(batch.batch_id))
    assert replies == [100] and posts == [103]
    assert reservations == [100, 103]
    target = (await store.get_item(queued.item_id)).targets[0]
    assert target.status == "sent" and target.in_flight_part is None


async def test_late_manual_interval_does_not_hold_lock(dispatcher_env, monkeypatch):
    store, dispatcher, limiter, _, clock = dispatcher_env
    posts = []

    def respond(request):
        if request.url.path.endswith("/files"):
            return Response(200, content=b'{"file_info":"photo","ttl":600}')
        posts.append(clock.now)
        return Response(200, content=b'{"id":"ok"}')

    message = Message(MessageSegment.image(b"photo")) + MessageSegment.text("tail")
    bot, replies = _connect(dispatcher_env, monkeypatch, respond, message)
    manual = req()
    manual.event_id = "501"
    queued = await store.enqueue(manual)
    async with dispatcher.session() as db, db.begin():
        auto = await stage_collected(
            dispatcher,
            req(),
            session=db,
            auto_targets={("group", _TARGET)},
            auto_rate_limit_enabled=False,
        )
    task = dispatcher.start_auto(auto)
    await clock.wait_for_sleepers()
    batch = await dispatcher.release_items([queued.item_id], interval_seconds=120)
    async with asyncio.timeout(2):
        state = limiter._targets[CHANNEL_OFFICIAL_QQ, "group", _TARGET]
        while not state.manual_intervals:
            await asyncio.sleep(0.002)
    await clock.advance_to_next()
    await clock.wait_for_sleepers()
    event = SimpleNamespace(id="event", group_openid=_TARGET)
    await asyncio.wait_for(outbound.send_event_text(bot, event, "reply"), 1)
    await clock.drive_until(
        asyncio.gather(task, dispatcher.wait_for_batch(batch.batch_id))
    )
    assert replies == [103] and posts == [100, 220, 340, 460]


async def test_protocol_interval_after_restart(dispatcher_env, monkeypatch):
    store, dispatcher, limiter, _, clock = dispatcher_env
    posts = []
    start = datetime(2026, 12, 18, tzinfo=timezone.utc)
    limiter._wall_clock = lambda: start + timedelta(seconds=clock.now)

    def respond(request):
        posts.append(clock.now)
        return Response(200, content=b'{"id":"ok"}')

    _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    for event_id in ("400", "401"):
        request = req()
        request.event_id = event_id
        queued = await store.enqueue(request)
        await clock.drive_until(
            dispatcher.release_items(
                [queued.item_id], interval_seconds=1, wait_for_completion=True
            )
        )
        outbound._official_last_sent.clear()
        limiter.reset()
    assert posts == [100, 103]


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("interval", [1, 120])
async def test_first_command_after_restart_respects_only_protocol_gap(
    dispatcher_env, monkeypatch, scope, interval
):
    store, dispatcher, limiter, _, clock = dispatcher_env
    start = datetime(2026, 12, 18, tzinfo=timezone.utc)
    limiter._wall_clock = lambda: start + timedelta(seconds=clock.now)
    posts = []

    def respond(request):
        posts.append(clock.now)
        return Response(200, content=b'{"id":"ok"}')

    async def release(event_id):
        request = req()
        request.targets = [PlannedTarget(scope, _TARGET)]
        request.event_id = event_id
        queued = await store.enqueue(request)
        await clock.drive_until(
            dispatcher.release_items(
                [queued.item_id], interval_seconds=interval, wait_for_completion=True
            )
        )

    _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    await release("400")
    clock.now += 0.75
    limiter.reset()
    bot, replies = _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    event = (
        SimpleNamespace(id="event", group_openid=_TARGET)
        if scope == "group"
        else SimpleNamespace(id="event", author=SimpleNamespace(user_openid=_TARGET))
    )
    await clock.drive_until(outbound.send_event_text(bot, event, "reply"))
    assert replies == [103]
    # A second restart must recover both clocks, even if the first slot is aborted.
    limiter.reset()
    _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    cancelled = req()
    cancelled.targets = [PlannedTarget(scope, _TARGET)]
    cancelled.event_id = "402"
    queued = await store.enqueue(cancelled)
    batch = await dispatcher.release_items([queued.item_id], interval_seconds=1)
    await clock.wait_for_sleepers()
    await dispatcher.abort_batch(batch.batch_id)
    await dispatcher.wait_for_batch(batch.batch_id)
    await release("401")
    assert posts == [100, max(106, 100 + interval)]


async def test_first_command_when_clock_unavailable(dispatcher_env, monkeypatch):
    *_, clock = dispatcher_env
    bot, replies = _connect(dispatcher_env, monkeypatch, None, Message("text"))
    unavailable = Mock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(rate_limiter, "get_session", unavailable)
    clock.now += 1
    for group in (_TARGET, "OPENID_C"):
        event = SimpleNamespace(id="event", group_openid=group)
        await clock.drive_until(outbound.send_event_text(bot, event, "reply"))
    assert replies == [103, 103]
    unavailable.assert_called_once()


@pytest.mark.parametrize("first", [40034100, 40054010, 40034101, 401, 429])
async def test_auto_retry_budget_across_bot_and_protocol(
    dispatcher_env, monkeypatch, first
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append((clock.now, request.json["content"]))
        code = first if len(posts) == 1 else 40034100
        status = code if code in {401, 429} else 400
        return Response(status, content=json.dumps({"code": code}).encode())

    text = "hello https://example.invalid/"
    _connect(dispatcher_env, monkeypatch, respond, Message(text), accounts=3)
    select_bots = Mock(wraps=outbound.iter_official_bots)
    monkeypatch.setattr(outbound, "iter_official_bots", select_bots)
    dispatch = Mock(wraps=outbound._send_official_to_target)
    monkeypatch.setattr(outbound, "_send_official_to_target", dispatch)
    async with dispatcher.session() as db, db.begin():
        event = await stage_collected(
            dispatcher,
            req(),
            session=db,
            auto_targets={("group", _TARGET)},
            interval_seconds=15,
            auto_rate_limit_enabled=True,
        )
    await clock.drive_until(dispatcher.start_auto(event))
    expected = [(100, text), (115, "hello" if first == 40054010 else text)]
    if first == 401:
        expected.append((130, text))
    assert posts == expected
    # 去链接或换账号发生在单次调用内；频控必须回到执行器再调度。
    assert dispatch.call_count == (1 if first in {40054010, 40034101} else 2)
    # 首次登录、换号登录或 401 刷新也要在鉴权前核对原实例。
    auth_requests = 1 + int(first in {40034101, 401})
    assert select_bots.call_count == dispatch.call_count + len(posts) + auth_requests
    target = (await store.get_item(event.item_id)).targets[0]
    assert target.status == "failed" and not target.part_progress


@pytest.mark.parametrize("code", [429, 40034100])
@pytest.mark.parametrize(
    "change", ["reorder", "offline", "late_offline", "first_setup_failed"]
)
async def test_throttling_binds_retry_to_original_account(
    dispatcher_env, monkeypatch, code, change
):
    store, dispatcher, _, _, clock = dispatcher_env
    _connect(dispatcher_env, monkeypatch, None, Message("text"), accounts=2)
    bots = outbound.iter_official_bots()
    posts = []
    active = list(bots)
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: list(active))

    for bot in bots:

        async def respond(request, account=bot.self_id):
            if request.url.path == "/ready":
                if change == "first_setup_failed" and not posts and account == "0":
                    raise TimeoutError
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            posts.append((account, clock.now))
            if len(posts) == 1:
                return Response(
                    429 if code == 429 else 400,
                    content=json.dumps({"code": code}).encode(),
                )
            return Response(200, content=b'{"id":"confirmed"}')

        bot.adapter.request = respond

    async def drop_before_post(sender, api, data):
        if change == "late_offline" and posts:
            active.clear()
            active.append(bots[1])

    monkeypatch.setattr(bots[0], "_calling_api_hook", {drop_before_post})
    async with dispatcher.session() as db, db.begin():
        queued = await stage_collected(
            dispatcher,
            req(),
            session=db,
            auto_targets={("group", _TARGET)},
            interval_seconds=15,
            auto_rate_limit_enabled=True,
        )
    task = dispatcher.start_auto(queued)
    await clock.wait_for_sleepers()
    if change == "offline":
        active.remove(bots[0])
    elif change == "reorder":
        active.reverse()
    await clock.drive_until(task)
    item = await store.get_item(queued.item_id)
    if change in {"offline", "late_offline"}:
        assert posts == [("0", 100)]
        assert item.status == "pending"
        assert item.targets[0].in_flight_part is None
    else:
        original = "1" if change == "first_setup_failed" else "0"
        assert posts == [(original, 100), (original, 115)]
        assert item.targets[0].status == "sent"


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("ttl,accounts", [(0, 1), (0, 3), (10, 3), (600, 3)])
async def test_repeated_401_shares_one_refresh_across_bots(
    dispatcher_env, monkeypatch, automatic, ttl, accounts
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts, uploads = [], []

    def respond(request):
        if request.url.path.endswith("/files"):
            uploads.append(clock.now)
            return Response(
                200, content=json.dumps({"file_info": "photo", "ttl": ttl}).encode()
            )
        posts.append(clock.now)
        return Response(401, content=b'{"code":401}')

    message = Message(MessageSegment.image(b"photo")) if ttl else Message("text")
    _connect(dispatcher_env, monkeypatch, respond, message, accounts=accounts)
    bots = outbound.iter_official_bots()
    for bot in bots:
        bot.adapter.request = Mock(wraps=bot.adapter.request)
    if automatic:
        async with dispatcher.session() as db, db.begin():
            queued = await stage_collected(
                dispatcher,
                req(),
                session=db,
                auto_targets={("group", _TARGET)},
                interval_seconds=15,
                auto_rate_limit_enabled=True,
            )
        await clock.drive_until(dispatcher.start_auto(queued))
    else:
        queued = await store.enqueue(req())
        await clock.drive_until(
            dispatcher.release_items([queued.item_id], wait_for_completion=True)
        )
    # 短 TTL 在 SDK 重试前耗尽，两次可用上传都在首账号上使用。
    switched = ttl != 10 and accounts > 1
    assert posts == ([100, 115, 130] if switched else [100, 115])
    assert uploads == {0: [], 10: [100, 115], 600: [100, 130]}[ttl]
    authorizations = [
        sum(
            call.args[0].url.path == "/ready"
            for call in bot.adapter.request.call_args_list
        )
        for bot in bots
    ]
    assert authorizations == [2, int(switched), 0][:accounts]
    target = (await store.get_item(queued.item_id)).targets[0]
    assert target.status == "failed" and target.in_flight_part is None


async def test_upload_and_reauth_budget_per_segment(dispatcher_env, monkeypatch):
    store, dispatcher, _, _, clock = dispatcher_env
    posts, uploads = [], []

    def respond(request):
        if request.url.path.endswith("/files"):
            uploads.append(clock.now)
            return Response(200, content=b'{"file_info":"photo","ttl":10}')
        seq = request.json["msg_seq"]
        posts.append((seq, clock.now))
        if len(posts) % 2:
            return Response(401, content=b'{"code":401}')
        return Response(200, content=b'{"id":"ok"}')

    message = Message([MessageSegment.image(b"first"), MessageSegment.image(b"second")])
    _connect(dispatcher_env, monkeypatch, respond, message)
    queued = await store.enqueue(req())
    await clock.drive_until(
        dispatcher.release_items([queued.item_id], wait_for_completion=True)
    )
    assert posts == [(1, 100), (1, 115), (2, 130), (2, 145)]
    assert uploads == [100, 115, 130, 145]
    target = (await store.get_item(queued.item_id)).targets[0]
    assert target.status == "sent" and target.part_progress == 2


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("code", [40034100, 40054010])
async def test_rate_limit_stops_without_account_fallback(
    dispatcher_env, monkeypatch, automatic, code
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append(clock.now)
        return Response(429, content=json.dumps({"code": code}).encode())

    _connect(
        dispatcher_env,
        monkeypatch,
        respond,
        Message("hello https://example.invalid/"),
        accounts=2,
    )
    if automatic:
        async with dispatcher.session() as db, db.begin():
            queued = await stage_collected(
                dispatcher, req(), session=db, auto_targets={("group", _TARGET)}
            )
        dispatcher.start_auto(queued)
        await clock.wait_for_sleepers()
        await asyncio.wait_for(dispatcher.abort_batch(queued.batch_id), 1)
    else:
        queued = await store.enqueue(req())
        await clock.drive_until(
            dispatcher.release_items([queued.item_id], wait_for_completion=True)
        )
    assert posts == [100]
    assert clock.now == 100
    assert (await store.get_item(queued.item_id)).status == "pending"


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "restart,timeout", [(True, False), (False, True), (True, True)]
)
async def test_push_after_reply_observes_only_protocol_gap(
    dispatcher_env, monkeypatch, scope, restart, timeout
):
    store, dispatcher, limiter, _, clock = dispatcher_env
    start = datetime(2026, 12, 18, tzinfo=timezone.utc)
    limiter._wall_clock = lambda: start + timedelta(seconds=clock.now)
    posts = []

    def respond(request):
        posts.append(clock.now)
        return Response(200, content=b'{"id":"confirmed"}')

    bot, replies = _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    event = (
        SimpleNamespace(id="event", group_openid=_TARGET)
        if scope == "group"
        else SimpleNamespace(id="event", author=SimpleNamespace(user_openid=_TARGET))
    )
    if timeout:

        async def lost_receipt(event, message):
            replies.append(clock.now)
            raise TimeoutError

        monkeypatch.setattr(bot, "send", lost_receipt)
        with pytest.raises(TimeoutError):
            await clock.drive_until(outbound.send_event_text(bot, event, "reply"))
    else:
        await clock.drive_until(outbound.send_event_text(bot, event, "reply"))
    assert replies == [100]
    assert limiter.last_sent_at(CHANNEL_OFFICIAL_QQ, scope, _TARGET) is None
    clock.now += 0.75
    if restart:
        limiter.reset()
        _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    request = req()
    request.targets = [PlannedTarget(scope, _TARGET)]
    queued = await store.enqueue(request)
    await clock.drive_until(
        dispatcher.release_items(
            [queued.item_id], interval_seconds=120, wait_for_completion=True
        )
    )
    assert posts == [103]


async def test_reply_before_recovery_observes_unsettled_reservation(
    dispatcher_env, monkeypatch
):
    from test_push_maintenance import claim, reserve

    store, dispatcher, limiter, _, clock = dispatcher_env
    queued = await store.enqueue(req())
    bid, _ = await claim(
        dispatcher.session, store, [queued.item_id], interval_seconds=60
    )
    target = (await store.get_item(queued.item_id)).targets[0]
    await reserve(store, bid, target)
    limiter.reset()
    bot, replies = _connect(dispatcher_env, monkeypatch, None, Message("text"))
    event = SimpleNamespace(id="event", group_openid=_TARGET)
    clock.now += 0.75
    await clock.drive_until(outbound.send_event_text(bot, event, "reply"))
    assert replies == [103]
    await store.recover_interrupted_items()
    assert (await store.get_item(queued.item_id)).targets[0].status == "uncertain"


@pytest.mark.parametrize("text", ["监控列表", "直播状态", "status"])
async def test_official_matcher_uses_shared_reply_clock(
    dispatcher_env, monkeypatch, text
):
    from unittest.mock import AsyncMock

    from nonebot.exception import FinishedException

    from plugins.live_monitor import handle_list_monitor, handle_live_status
    from plugins.status_check import status_checker

    store, dispatcher, limiter, _, clock = dispatcher_env
    start = datetime(2026, 12, 18, tzinfo=timezone.utc)
    limiter._wall_clock = lambda: start + timedelta(seconds=clock.now)

    def respond(request):
        return Response(200, content=b'{"id":"ok"}')

    _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    queued = await store.enqueue(req())
    await clock.drive_until(
        dispatcher.release_items(
            [queued.item_id], interval_seconds=120, wait_for_completion=True
        )
    )
    clock.now += 0.75
    limiter.reset()
    bot, replies = _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    event = SimpleNamespace(
        id="event", group_openid=_TARGET, get_plaintext=lambda: text
    )
    monkeypatch.setattr(
        status_checker, "check_status_permission", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        status_checker, "get_bot_status", AsyncMock(return_value="状态")
    )
    handler = {
        "监控列表": handle_list_monitor,
        "直播状态": handle_live_status,
        "status": status_checker.handle_status_command,
    }[text]
    with pytest.raises(FinishedException):
        await clock.drive_until(handler(bot, event))
    assert replies == [103]


@pytest.mark.parametrize("scope", ["group", "user"])
async def test_native_reply_reauth_posts_share_protocol_clock(
    dispatcher_env, monkeypatch, scope
):
    from test_official_qq_adapter import _official_event

    *_, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append((clock.now, request.json["msg_seq"]))
        if len(posts) == 1:
            return Response(401, content=b'{"code":401}')
        return Response(200, content=b'{"id":"ok"}')

    stub, _ = _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    bot = Bot(stub.adapter, "test", SimpleNamespace(id="test", secret=""))
    event = _official_event(scope)
    await clock.drive_until(outbound.send_event_text(bot, event, "reply"))
    assert posts == [(100, 1), (103, 1)]
    assert event._reply_seq == 1


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "status,code,includes_id",
    [
        (400, 40054010, True),
        (429, 40034100, True),
        (401, 40054010, True),
        (503, 40054010, True),
        (503, 40054010, False),
        (200, 40054010, True),
        (400, 40054010, False),
        (429, 40034100, False),
    ],
)
async def test_passive_retry_requires_unambiguous_rejection(
    dispatcher_env, monkeypatch, scope, status, code, includes_id
):
    from nonebot.adapters.qq.exception import QQAdapterException
    from test_official_qq_adapter import _official_event

    *_, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append((clock.now, request.json["msg_seq"]))
        if len(posts) == 1:
            body = {"code": code}
            if includes_id:
                body["id"] = "conflicting"
            return Response(status, content=json.dumps(body).encode())
        return Response(200, content=b'{"id":"accepted"}')

    stub, _ = _connect(dispatcher_env, monkeypatch, respond, Message("text"))
    bot = Bot(stub.adapter, "test", SimpleNamespace(id="test", secret=""))
    event = _official_event(scope)
    left = outbound.official_reply_remaining(event)
    reply = outbound.send_event_text(bot, event, "caption https://example.invalid/")
    if not includes_id and status in (400, 429):
        await clock.drive_until(reply)
        assert posts == [(100, 1), (103, 2)]
    else:
        with pytest.raises((QQAdapterException, RuntimeError)):
            await clock.drive_until(reply)
        assert posts == [(100, 1)]
    assert outbound.official_reply_remaining(event) == left - 1
