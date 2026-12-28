import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.drivers import Response
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import select
from test_push_collection import _DispatchClock, _online, _stage
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req
from test_push_transport_gateway import (
    Config,
    Guard,
    HTTPClientMixin,
    Mock,
    OneBot,
    OneBotAdapter,
    SimpleNamespace,
)

from shared.adapter import outbound
from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDispatchJob, PushTargetClock
from shared.push import (
    TargetSendResult,
    build_request_from_legacy_dynamic_entry,
    ensure_utc,
)


@pytest.mark.parametrize("stale", [False, True])
async def test_rolledback_ticket(platform_env, stale):
    d, h, _ = await _online(platform_env, 0)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    async with d.session() as db, db.begin() as tx:
        bad = await d.stage_event(
            claim_request("10001"),
            session=db,
            collection=c,
            auto_targets={("group", "10001")},
        )
        await tx.rollback()
    good = await _stage(d, c, claim_request("10001", event_id="202"))
    async with d.session() as db:
        if db.get_bind().dialect.name == "sqlite":
            assert bad.batch_id == good.batch_id
    assert bad.ticket != good.ticket and good.ticket
    if stale:
        d.start_auto(bad)
    await d.start_auto(good)
    async with d.session() as db:
        job = await db.get(PushDispatchJob, good.batch_id)
        assert job is not None
    assert [row["event_id"] for row in h.sent_log] == ["202"]


@pytest.mark.parametrize("during", [False, True])
async def test_reload(platform_env, during):
    d, h, _ = await _online(platform_env, 1)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    cfg = platform_env["cfg"]
    entered, resume = asyncio.Event(), asyncio.Event()

    async def slow_success(_):
        entered.set()
        await resume.wait()

    cfg.register_reload_callback(slow_success)
    plan = await _stage(d, c, claim_request("10001"))
    await cfg.set_settings({"push_target_interval_seconds": "2"})
    reload = asyncio.create_task(cfg.reload())
    await entered.wait()
    if during:
        task = d.start_auto(plan)
        await asyncio.sleep(0.25)
    resume.set()
    await reload
    await (task if during else d.start_auto(plan))
    assert [row["event_id"] for row in h.sent_log] == ["201"]


@pytest.mark.parametrize("duration", [0, 1.8])
async def test_clock(platform_env, monkeypatch, duration):
    d, h, _ = await _online(platform_env, 1)
    clock = _DispatchClock(d, monkeypatch)
    cfg = platform_env["cfg"]
    await cfg.set_settings(
        {"push_target_interval_seconds": "2", "push_auto_rate_limit_enabled": "true"}
    )
    await cfg.reload()
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    sent = []

    async def send(item, prepared, target, *, on_part_sent, can_send, **kw):
        assert await can_send.before_part() and can_send.take_permit()
        sent.append(utcnow())
        if len(sent) == 1:
            clock.now += duration
            await asyncio.sleep(0)
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    base = utcnow()
    one, two = [
        await _stage(
            d,
            c,
            replace(
                claim_request("10001", event_id=str(201 + x)),
                event_time=base - timedelta(seconds=57.1 - x * 0.1),
            ),
        )
        for x in range(2)
    ]
    await d.start_auto(one)
    async with d.session() as db:
        first = await db.scalar(select(PushTargetClock))
        assert abs((ensure_utc(first.last_sent_at) - sent[0]).total_seconds()) < 0.3
    await clock.drive_until(d.start_auto(two))
    assert len(sent) == 2
    assert sent[1] - sent[0] == timedelta(seconds=2)
    assert sent[1] < base + timedelta(seconds=3)


@pytest.mark.parametrize("case", ["normal", "legacy", "unused"])
async def test_admission(platform_env, case):
    d, h, _ = await _online(platform_env, 0)
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    req = claim_request("10001")
    if case == "legacy":
        req = build_request_from_legacy_dynamic_entry(
            "100",
            {
                "dynamic_id": "201",
                "event_time": int((utcnow() - timedelta(seconds=10)).timestamp()),
                "event_time_reliable": True,
                "groups": ["10001"],
                "message": [{"type": "text", "data": {"text": "prior pending"}}],
            },
        )
    calls = []

    async def send(item, prepared, target, *, on_part_sent, can_send, **kw):
        assert await can_send.before_part()
        if case != "unused":
            assert can_send.take_permit()
            calls.append(item.id)
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    plan = await _stage(d, c, req)
    if plan.ticket:
        await d.start_auto(plan)
    item = await d.store.get_item(plan.item_id)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
        clk = await db.scalar(select(PushTargetClock))
    if case == "legacy":
        assert not calls
    elif case == "unused":
        assert item.status == "pending" and "confirmed" not in attempts and clk is None
    else:
        assert len(calls) == 1 and item.status == "completed"


@pytest.mark.parametrize("status", [200, 400, 404, 405, 429])
async def test_slow_ack(dispatcher_env, monkeypatch, status):
    store, d, lim, _, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append(clock.now)
        clock.now += 9.5
        return Response(
            status,
            content=b'{"code":40034100}'
            if status == 429
            else b'{"code":40034101}'
            if status != 200
            else b'{"id":"sent"}',
        )

    _connect(dispatcher_env, monkeypatch, respond, Message("test"))
    ids = []
    for i in ("500", "501"):
        r = req()
        r.event_id = i
        ids.append((await store.enqueue(r)).item_id)
    await clock.drive_until(
        d.release_items(ids, interval_seconds=15, wait_for_completion=True)
    )
    row = (await store.get_item(ids[0])).targets[0]
    async with d.session() as db:
        attempts = (await db.scalars(select(PushAttempt.status))).all()
    assert len(attempts) >= 2
    if status == 200:
        assert posts == [100, 115]
    else:
        assert str(40034100 if status == 429 else 40034101) in str(row.last_error)


@pytest.mark.parametrize(
    "state", ["offline", "auth", "drop_handler", "other_setup", "first"]
)
async def test_evidence(dispatcher_env, monkeypatch, state):
    store, d, lim, _, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append(clock.now)
        if state == "drop_handler":
            d.unregister_handler("dynamic_monitor")
        return Response(403, content=b'{"code":40034101}')

    _connect(
        dispatcher_env,
        monkeypatch,
        respond,
        Message("test"),
        accounts=2 if state == "other_setup" else 1,
    )
    bots = outbound.iter_official_bots()
    if state == "offline":
        bots.clear()
    if state in {"auth", "other_setup"}:

        async def offline_auth(request):
            assert request.url.path == "/ready"
            raise TimeoutError("setup timeout")

        bots[-1].adapter.request = offline_auth
    q = await store.enqueue(req())
    await clock.drive_until(
        d.release_items([q.item_id], interval_seconds=15, wait_for_completion=True)
    )
    row = (await store.get_item(q.item_id)).targets[0]
    async with d.session() as db:
        attempts = (await db.scalars(select(PushAttempt.status))).all()
    audit = (await d.list_records(queue_item_id=q.item_id))[0][0][0]
    if state in {"offline", "auth"}:
        assert not audit.target_failed and not posts
        assert "confirmed" not in attempts and row.status != "sent"
    else:
        assert "40034101" in audit.targets_json


@pytest.mark.parametrize(
    "state", ["wrong_group", "wrong_bot", "async", "member", "admin"]
)
async def test_role(monkeypatch, state):
    driver = Mock(spec=HTTPClientMixin)

    class Peer:
        _call_api = OneBotAdapter._call_api
        connections = {}
        config = SimpleNamespace(api_timeout=30)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})

    peer = Peer()
    peer.driver = driver
    bot = OneBot(peer, "1")
    calls = []

    async def req(request):
        item = json.loads(request.content)
        calls.append((request.url.path, item))
        if "group_member" in request.url.path:
            elevated = (
                item.get("group_id") != 10001
                or item.get("user_id") != 1
                or state in {"async", "admin"}
            )
            result = {
                "status": "async" if state == "async" else "ok",
                "retcode": int(state == "async"),
                "data": {"role": "admin" if elevated else "member"},
            }
        else:
            result = {"status": "ok", "retcode": 0, "data": {"message_id": 123}}
        return Response(200, content=json.dumps(result).encode())

    driver.request.side_effect = req

    async def hook(bot, api, data):
        if api == "get_group_member_info":
            if state == "wrong_group":
                data["group_id"] = 10002
            if state == "wrong_bot":
                data["user_id"] = 2

    monkeypatch.setattr(bot, "_calling_api_hook", {hook})
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    await outbound.send_group(
        "10001", Message("body"), at_all=True, at_all_fallback="alert", can_send=Guard()
    )
    assert (calls[-1][1]["message"][0]["type"] == "at") == (state == "admin")
