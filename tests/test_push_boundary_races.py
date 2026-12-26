"""Reproduce cross-layer races on both SDK transports and the real queue."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import aiosqlite
import pytest
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message
from nonebot.adapters.onebot.v11.config import Config
from nonebot.drivers import HTTPClientMixin, Response
from push_platform_fixtures import claim_request
from push_platform_fixtures import isolated_push_db as isolated_push_db
from push_platform_fixtures import platform_env as platform_env
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_collection import _online, _stage
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.db.defaults import utcnow
from shared.db.models import (
    PushAttempt,
    PushTargetClock,
)
from shared.push import (
    PlannedTarget,
    TargetSendResult,
    build_request_from_legacy_dynamic_entry,
    build_request_from_legacy_x_pending,
)
from shared.push.subscriptions import update_subscriptions


async def change(d, source, keep, fresh=False):
    async with d.session() as db, db.begin():
        if fresh:
            await update_subscriptions(
                db, *source, {("group", i) for i in keep}, fresh=True
            )
        else:
            await d.store.revoke_removed(db, *source, {("group", i) for i in keep})


@pytest.mark.parametrize("kind", ["dynamic", "tweet"])
async def test_old_record_without_date_or_identity_does_not_inherit_new_subscription(
    platform_env, kind
):
    d, h, _ = await _online(platform_env, 0)
    plugin = "dynamic_monitor" if kind == "dynamic" else "x_monitor"
    d.register_handler(plugin, h)
    source = (plugin, "100")
    await change(d, source, ["10001"], fresh=True)
    old = await d.begin_collection(*source, ["10001"], [])
    if kind == "dynamic":
        req = build_request_from_legacy_dynamic_entry(
            "100",
            {
                "dynamic_id": "201",
                "groups": ["0010001"],
                "message": [{"type": "text", "data": {"text": "legacy"}}],
            },
        )
    else:
        req = build_request_from_legacy_x_pending(
            "100",
            tweet_id="201",
            fingerprint="body:201",
            group_entries=[("0010001", 0)],
            user_entries=[],
            tweet_payload={"text": "legacy"},
        )
    assert (
        req.subscription_scope is None
        and req.observed_at is None
        and not req.event_time_reliable
    )
    await change(d, source, [])
    await change(d, source, ["10001"])
    c = await d.begin_collection(*source, ["10001"], [])
    assert old.members != c.members
    async with d.session() as db:
        control = await d.store.enqueue(req, session=db)
        await db.rollback()
    assert control.action == "skipped"
    plan = await _stage(d, c, req)
    assert not plan.ticket
    if plan.item_id:
        row = await d.store.get_item(plan.item_id)
        assert row.targets[0].subscription_id == dict(c.members)["group:10001"]
        await d.release_items([row.id], wait_for_completion=True)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
    assert not h.sent_log and not attempts and not plan.item_id


@pytest.mark.parametrize("sent_first", [False, True])
async def test_normalized_recipients_keep_matching_receipt(platform_env, sent_first):
    d, h, _ = await _online(platform_env, 0)
    c = await d.begin_collection(
        "dynamic_monitor", "100", ["10001", "0010001", "10002"], []
    )
    req = claim_request("10001", "10002")
    req.payload = {"text": "exact body"}
    plans = [
        PlannedTarget("group", "0010001", plan_fingerprint="body:201"),
        PlannedTarget(
            "group",
            "10001",
            status="sent",
            part_progress=1,
            total_parts=1,
            plan_fingerprint="body:201",
            sent_at=utcnow(),
        ),
    ]
    req.targets = (plans[::-1] if sent_first else plans) + [
        PlannedTarget("group", "10002")
    ]
    async with d.session() as db, db.begin():
        plan = await d.stage_event(
            req, session=db, collection=c, auto_targets={("group", "10002")}
        )
    await d.start_auto(plan)
    await d.release_items([plan.item_id], wait_for_completion=True)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
    assert attempts == ["confirmed"]
    assert [x["target_id"] for x in h.sent_log] == ["10002"]


async def test_completed_dynamic_cannot_be_rotated_as_pin(platform_env):
    d, h, _ = await _online(platform_env, 0)
    req = build_request_from_legacy_dynamic_entry(
        "100",
        {
            "dynamic_id": "201",
            "groups": ["10001"],
            "message": [{"type": "text", "data": {"text": "legacy"}}],
        },
    )
    first = await d.store.enqueue(req)
    await d.release_items([first.item_id], interval_seconds=1, wait_for_completion=True)
    assert (await d.store.get_item(first.item_id)).status == "completed"
    duplicate = await d.store.enqueue(req)
    assert duplicate.action == "already_completed"
    again = await d.store.enqueue(req, reopen_terminal=True)
    await d.release_items([again.item_id], interval_seconds=1, wait_for_completion=True)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
    assert attempts == ["confirmed"]
    assert len(h.sent_log) == 1


@pytest.mark.parametrize("edge", ["before_reserve", "after_reserve", "control"])
async def test_policy_at_claim_read(platform_env, monkeypatch, qq, edge):
    d, h, _ = await _online(platform_env, 1)
    _, bots, auth, posts, _ = qq
    cfg = platform_env["cfg"]
    await cfg.set_settings(
        {"push_target_interval_seconds": "1", "push_auto_rate_limit_enabled": "true"}
    )
    await cfg.reload()
    ctx = await d.begin_collection("dynamic_monitor", "100", ["OPENID_B"], [])
    plan = await _stage(d, ctx, claim_request("OPENID_B"))
    assert plan.ticket
    armed, armed_after, held, resume = [asyncio.Event() for _ in range(4)]
    observed = []
    real = AsyncSession.execute

    async def execute(self, statement, *args, **kwargs):
        if armed.is_set() and not held.is_set() and statement.is_select:
            sql = str(statement)
            if (
                "shared_db_systemsetting" in sql
                and "shared_db_pushsubscriptionstate" in sql
            ):
                observed.append(
                    (cfg.push_observed_version, "in_flight_part IS NOT NULL" in sql)
                )
                if len(observed) == (1 if edge == "before_reserve" else 2):
                    held.set()
                    await resume.wait()
        return await real(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute)

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        await outbound.send_group(
            target.target_id,
            Message(item.event_id),
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    async with asyncio.timeout(6):
        armed.set()
        task = d.start_auto(plan)
        try:
            await asyncio.wait_for(held.wait(), 1.5)
            if edge != "control":
                await cfg.set_settings({"push_target_interval_seconds": "2"})
                await cfg.reload()
        finally:
            resume.set()
        await task
    item = await d.store.get_item(plan.item_id)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
        clocks = list(await db.scalars(select(PushTargetClock.last_sent_at)))
    assert len(posts) == 1 and item.status == "completed"
    assert attempts.count("confirmed") == 1 and len(clocks) == 1


@pytest.mark.parametrize("mode", ["commit", "rollback", "before"])
async def test_policy_save_with_queued_writer(platform_env, monkeypatch, mode):
    d, h, _ = await _online(platform_env, 1)
    cfg = platform_env["cfg"]
    await cfg.set_settings(
        {"push_target_interval_seconds": "1", "push_auto_rate_limit_enabled": "true"}
    )
    await cfg.reload()
    c = await d.begin_collection("dynamic_monitor", "100", ["10001"], [])
    plan = await _stage(d, c, claim_request("10001"))
    assert plan.ticket
    driver = Mock(spec=HTTPClientMixin)
    driver.request.return_value = Response(
        200, content=b'{"status":"ok","retcode":0,"data":{"message_id":123}}'
    )

    class Peer:
        _call_api = Adapter._call_api
        connections = {}
        config = SimpleNamespace(api_timeout=30)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})

    peer = Peer()
    peer.driver = driver
    bot = Bot(peer, "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    start, holding, release, blocked = [asyncio.Event() for _ in range(4)]
    commit = aiosqlite.Connection.commit
    armed = False

    async def intercept_commit(conn):
        nonlocal armed
        if armed:
            armed = False
            holding.set()
            await release.wait()
            if mode == "rollback":
                raise ValueError("fixture rollback")
        return await commit(conn)

    monkeypatch.setattr(aiosqlite.Connection, "commit", intercept_commit)
    async with d.session() as db:
        engine = db.get_bind()

    @event.listens_for(engine, "before_cursor_execute")
    def monitor(conn, cursor, sql, params, *args):
        if (
            holding.is_set()
            and sql.startswith("UPDATE ")
            and "in_flight_part=" in sql
            and "shared_db_systemsetting" in sql
        ):
            blocked.set()

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        start.set()
        await holding.wait()
        if mode == "before":
            await applied.wait()
        await outbound.send_group(
            target.target_id,
            Message(item.event_id),
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    applied = asyncio.Event()
    async with asyncio.timeout(8):
        task = d.start_auto(plan)
        await start.wait()
        armed = True
        save = asyncio.create_task(
            cfg.set_settings({"push_target_interval_seconds": "2"})
        )
        await holding.wait()
        try:
            if mode != "before":
                await asyncio.wait_for(blocked.wait(), 1)
                await asyncio.sleep(0.1)
                assert not task.done()
        finally:
            release.set()
        if mode == "rollback":
            with pytest.raises(ValueError, match="fixture rollback"):
                await save
        else:
            await save
        await cfg.reload()
        applied.set()
        await task
    item = await d.store.get_item(plan.item_id)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
        clocks = list(await db.scalars(select(PushTargetClock.last_sent_at)))
    assert driver.request.await_count == 1 and item.status == "completed"
    assert attempts == ["confirmed"] and len(clocks) == 1


@pytest.mark.parametrize("old,other", [("10001", "10002"), ("OPENID_B", "OPENID_C")])
@pytest.mark.parametrize("edge", ["normal", "route_only", "handler_field"])
async def test_approved_recipient(platform_env, monkeypatch, qq, old, other, edge):
    d, h, _ = await _online(platform_env, 1)
    _, bots, auth, posts, _ = qq
    h.active_groups["100"].add(other)
    ctx = await d.begin_collection("dynamic_monitor", "100", [old, other], [])
    plan = await _stage(d, ctx, claim_request(old))
    assert plan.ticket
    driver = Mock(spec=HTTPClientMixin)
    driver.request.return_value = Response(
        200, content=b'{"status":"ok","retcode":0,"data":{"message_id":123}}'
    )

    class Peer:
        _call_api = Adapter._call_api
        connections = {}
        config = SimpleNamespace(api_timeout=30)
        onebot_config = Config(onebot_api_roots={"1": "https://onebot.invalid/"})

    peer = Peer()
    peer.driver = driver
    bot = Bot(peer, "1")
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if edge == "handler_field":
            target.target_id = other
        address = other if edge == "route_only" else target.target_id
        await outbound.send_group(
            address,
            Message(item.event_id),
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=1, total_parts=1)

    h.on_send = send
    await d.start_auto(plan)
    dest = [
        str(json.loads(x.args[0].content)["group_id"])
        for x in driver.request.await_args_list
    ] + [path.split("/")[-2] for _, path in posts]
    item = await d.store.get_item(plan.item_id)
    async with d.session() as db:
        attempts = list(await db.scalars(select(PushAttempt.status)))
        clocks = list(await db.scalars(select(PushTargetClock.target_id)))
    assert dest == ([old] if edge == "normal" else [])
    assert item.status == ("completed" if edge == "normal" else "pending")
    assert attempts == (["confirmed"] if edge == "normal" else [])
    assert clocks == ([old] if edge == "normal" else [])
