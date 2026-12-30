"""Drive real live observations, queue actions and local adapter receipts."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from sqlalchemy import select
from test_dynamic_push_queue import (
    api_env as api_env,
)
from test_dynamic_push_queue import (
    feed as feed,
)
from test_dynamic_push_queue import (
    plugin as plugin,
)
from test_dynamic_push_queue import (
    qq as qq,
)
from test_dynamic_push_queue import (
    release,
)
from test_push_admin_contract import _api
from test_push_target_identity import _live_target

from shared.db.defaults import utcnow
from shared.db.models import LiveMonitorState, PushDecision
from shared.notify.delivery import DeliveryJournal, PendingDelivery, send_pending_target
from shared.push.legacy_compat import build_request_from_legacy_live_entry
from shared.push.subscriptions import update_subscriptions
from shared.push.types import EnqueueOutcome
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo, api_manager


def info(start=0, *, live=None, key=100):
    return RoomInfo.from_api_data(
        {
            "uid": 42,
            "room_id": key,
            "title": "本地测试",
            "live_status": int(bool(start) if live is None else live),
            "live_start_time": start,
        }
    )


async def start_live(feed, plugin, monkeypatch, groups=("10001",), users=()):
    mod = plugin("live_monitor", "live_monitor")
    monkeypatch.setattr(plugin("live_monitor"), "get_session", feed.d.session)
    cfg = mod.Config(
        live_monitor_mapping={"100": list(groups)},
        live_monitor_user_mapping={"100": list(users)},
        use_websocket=False,
    )
    m = mod.LiveMonitor(cfg, dispatcher=feed.d)
    m.room_states["100"] = mod.LiveRoomState(100)
    m.initialized_rooms["100"] = False
    m._sender._generate_card_if_needed = AsyncMock(return_value=None)
    m.is_running = True
    await m._load_persisted_states()
    m._connect_queue()
    source = SimpleNamespace(room=info())

    async def fetch(key):
        return source.room, UserInfo(42, "本地主播", "")

    async def latest(key):
        return source.room

    monkeypatch.setattr(api_manager, "get_room_and_user_info", fetch)
    monkeypatch.setattr(api_manager, "get_room_info", latest)
    return m, source


async def check(m, source, room):
    source.room = room
    assert await m._check_room_status("100")
    await asyncio.wait_for(asyncio.gather(*m._sessions.deliveries), 6)


async def queue(feed):
    return (await _api(feed.env, "queue?category=bilibili_live"))["items"]


def start_at(age=120):
    return int(utcnow().timestamp()) - age


async def test_baseline_and_fully_missed_live_are_silent(feed, plugin, monkeypatch):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info(start_at()))
    await check(m, s, info())
    assert not feed.posts and not await queue(feed)
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    assert not feed.posts and not await queue(feed)


@pytest.mark.parametrize(
    "on_release", ["same", "ended", "new", "unavailable", "zero", "wrong"]
)
async def test_still_live_on_restart_requires_fresh_validation(
    feed, plugin, monkeypatch, on_release
):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    m, s = await start_live(feed, plugin, monkeypatch)
    stamp = start_at()
    await check(m, s, info(stamp))
    (entry,) = await queue(feed)
    assert not feed.posts and entry["enqueue_reason"] == "live_recovery"
    s.room = {
        "same": info(stamp),
        "ended": info(),
        "new": info(stamp + 10),
        "unavailable": None,
        "zero": info(live=True),
        "wrong": info(stamp, key=888),
    }[on_release]
    await release(feed, entry)
    row = await _api(feed.env, "queue/" + str(entry["id"]))
    assert row["status"] == (
        "completed"
        if on_release == "same"
        else "expired"
        if on_release in ("ended", "new")
        else "pending"
    )
    assert len(feed.posts) == int(on_release == "same")


async def test_online_ws_poll_and_manual_share_session(feed, plugin, monkeypatch):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected("onebot", at=now - timedelta(hours=1))
    await check(m, s, info())
    stamp = start_at()
    s.room = info(stamp)
    await asyncio.gather(
        m._handle_live_signal("100"),
        m._check_room_status("100"),
        m.check_room_now("100"),
    )
    await asyncio.gather(*m._sessions.deliveries)
    assert len(feed.posts) == 1
    await check(m, s, info())
    assert len(feed.posts) == 2 and not await queue(feed)
    await check(m, s, info())
    assert len(feed.posts) == 2


async def test_end_requires_same_session_receipt_and_subscription(
    feed, plugin, monkeypatch, qq
):
    groups = ["10001", "10002", "OPEN_A"]
    m, s = await start_live(feed, plugin, monkeypatch, groups)
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected("onebot", at=now - timedelta(hours=1))
    await check(m, s, info())
    await check(m, s, info(start_at()))
    assert len(feed.posts) == 2 and not qq[3]
    (old,) = await queue(feed)
    async with feed.d.session() as db, db.begin():
        previous = {("group", g) for g in groups}
        for ids in (["10001", "OPEN_A"], groups):
            next_members = {("group", g) for g in ids}
            await update_subscriptions(
                db, "live_monitor", "100", next_members, previous=previous
            )
            previous = next_members
    m, s = await start_live(feed, plugin, monkeypatch, groups)
    await check(m, s, info())
    assert len(feed.posts) == 2
    (ending,) = await queue(feed)
    assert ending["event_type"] == "live_end" and [
        t["target_id"] for t in ending["targets"]
    ] == ["10001"]
    assert not (await release(feed, old))["accepted_ids"]
    await release(feed, ending)
    await check(m, s, info())
    assert len(feed.posts) == 3 and not qq[3] and not await queue(feed)


async def test_rollback_and_switch_do_not_revive_first_session(
    feed, plugin, monkeypatch
):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    stamp = start_at()
    s.room = info(stamp)
    with monkeypatch.context() as patch:
        patch.setattr(
            feed.d, "stage_event", AsyncMock(side_effect=RuntimeError("rollback"))
        )
        assert not await m._check_room_status("100")
    async with feed.d.session() as db:
        assert (await db.get(LiveMonitorState, "100")).previous_status == "PREPARING"
    await check(m, s, info(stamp))
    (old,) = await queue(feed)
    await check(m, s, info(stamp + 30))
    (latest,) = await queue(feed)
    assert latest["event_id"] == f"100:{stamp + 30}"
    s.room = info(stamp)
    assert not await m._check_room_status("100")
    assert not (await release(feed, old))["accepted_ids"]
    await release(feed, latest)
    assert not feed.posts and len(await queue(feed)) == 1


async def test_late_confirmed_start_rebuilds_just_one_end(feed, plugin, monkeypatch):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    await check(m, s, info(start_at()))
    (old,) = await queue(feed)
    sending, go = asyncio.Event(), asyncio.Event()
    send = feed.bot.send_group_msg

    async def delayed(**kwargs):
        sending.set()
        await go.wait()
        return await send(**kwargs)

    feed.bot.send_group_msg = delayed
    task = asyncio.create_task(release(feed, old))
    try:
        await asyncio.wait_for(sending.wait(), 5)
        s.room = info()
        assert await asyncio.wait_for(m._check_room_status("100"), 4)
        assert not await queue(feed)
    finally:
        go.set()
        await asyncio.wait_for(task, 6)
    assert len(feed.posts) == 1
    await check(m, s, info())
    (end,) = await queue(feed)
    assert end["event_type"] == "live_end"
    from test_push_admin_contract import _selection

    await _api(feed.env, "queue/ignore", {"items": [_selection(end)]})
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    assert not await queue(feed) and len(feed.posts) == 1


async def test_invalid_late_room_answer_and_missed_switch(feed, plugin, monkeypatch):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    stamp = start_at()
    await check(m, s, info(stamp))
    (old,) = await queue(feed)
    started, resume = asyncio.Event(), asyncio.Event()

    async def fetch(key):
        if not started.is_set():
            started.set()
            await resume.wait()
            return info(), None
        return info(stamp + 10), None

    monkeypatch.setattr(api_manager, "get_room_and_user_info", fetch)
    prior = asyncio.create_task(m._handle_preparing_signal("100", None))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert await m._handle_live_signal("100")
    finally:
        resume.set()
        await prior
    (latest,) = await queue(feed)
    assert latest["event_id"] == f"100:{stamp + 10}"
    assert not (await release(feed, old))["accepted_ids"]
    s.room = info(stamp + 10)
    await release(feed, latest)
    assert len(feed.posts) == 1


async def test_unconfirmed_start_is_not_an_end_recipient(feed, plugin, monkeypatch):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    await check(m, s, info(start_at()))
    (old,) = await queue(feed)
    feed.bot.send_group_msg = AsyncMock(side_effect=TimeoutError())
    await release(feed, old)
    await check(m, s, info())
    assert not await queue(feed)
    assert feed.bot.send_group_msg.await_count == 1


async def test_recheck_after_render_stops_ended_room(feed, plugin, monkeypatch):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    await check(m, s, info(start_at()))
    (old,) = await queue(feed)

    async def render(*args):
        s.room = info()

    m._sender._generate_card_if_needed = render
    await release(feed, old)
    assert not feed.posts and not await queue(feed)
    assert (await _api(feed.env, f"queue/{old['id']}"))["status"] == "expired"


@pytest.mark.parametrize("after_reconnect", [True, False])
async def test_first_signal_after_channel_reconnect_uses_broadcast_start(
    feed, plugin, monkeypatch, after_reconnect
):
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info())
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected(
        "onebot", at=now - timedelta(minutes=5)
    )
    s.room = info(start_at(60 if after_reconnect else 600))
    assert await m._handle_live_signal("100")
    await asyncio.gather(*m._sessions.deliveries)
    assert len(feed.posts) == int(after_reconnect)
    assert len(await queue(feed)) == int(not after_reconnect)


@pytest.mark.parametrize("still_live", [True, False])
async def test_old_pending_snapshot_needs_current_session_and_manual_approval(
    feed, plugin, monkeypatch, still_live
):
    stamp = start_at()
    previous = info(stamp)
    old = PendingDelivery(Message("升级前的开播正文"), ["10001"], [])
    async with feed.d.session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="100",
                previous_status="LIVE",
                start_time=stamp,
                pending_notifications=json.dumps(
                    dict(
                        pending_start=True,
                        pending_start_groups=["10001"],
                        pending_start_delivery=old.to_data(),
                        last_live_room_info=previous.to_dict(),
                    )
                ),
            )
        )
    m, s = await start_live(feed, plugin, monkeypatch, groups=["10001", "10002"])
    await check(m, s, previous if still_live else info())
    assert not feed.posts
    rows = await queue(feed)
    if not still_live:
        assert rows == []
        return
    (row,) = rows
    assert [t["target_id"] for t in row["targets"]] == ["10001"]
    await release(feed, row)
    assert len(feed.posts) == 1 and "升级前的开播正文" in feed.posts[0][2]
    await check(m, s, previous)
    assert len(feed.posts) == 1 and not await queue(feed)


@pytest.mark.parametrize("stop", ["cursor", "in_flight", "rejected"])
async def test_legacy_start_veto_only_blocks_its_own_recipient(
    feed, plugin, monkeypatch, qq, stop
):
    stamp = start_at()
    groups = ["OPENID_A", "OPENID_B", "10001", "10002"]
    old = PendingDelivery(Message("旧开播"), groups, [])
    if stop == "cursor":
        old.group_starts["OPENID_A"] = 1
    elif stop == "in_flight":
        old.in_flight = "group:OPENID_A"
    else:
        old.outcomes = {"group:OPENID_A": stop}
    snapshot = json.dumps(
        dict(
            pending_start=True,
            pending_start_groups=groups,
            pending_start_delivery=old.to_data(),
            last_live_room_info=info(stamp).to_dict(),
        )
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="100",
                previous_status="LIVE",
                start_time=stamp,
                pending_notifications=snapshot,
            )
        )
        original = {("group", g) for g in groups}
        # 10002 left and rejoined after the broadcast. 10003 is new.
        for keep in (original - {("group", "10002")}, original | {("group", "10003")}):
            await update_subscriptions(
                db, "live_monitor", "100", keep, previous=original
            )
    await feed.channels.record_channel_connected("official_qq")
    current = groups + ["10003"]
    for _ in range(2):
        m, s = await start_live(feed, plugin, monkeypatch, current)
        await check(m, s, info(stamp))
        (row,) = await queue(feed)
        assert sorted(t["target_id"] for t in row["targets"]) == ["10001", "OPENID_B"]
        assert not feed.posts and not qq[3]
    async with feed.d.session() as db:
        assert await db.scalar(
            select(PushDecision.decision).where(
                PushDecision.target_key == "group:OPENID_A"
            )
        ) == ("rejected" if stop == "rejected" else "uncertain")
    await release(feed, row)
    m, s = await start_live(feed, plugin, monkeypatch, current)
    await check(m, s, info(stamp))
    assert not await queue(feed)
    assert feed.posts == [("group", "10001", "旧开播")]
    assert qq[3] == [("1", "/v2/groups/OPENID_B/messages")]


async def test_skipped_legacy_start_keeps_snapshot_for_retry(feed, plugin, monkeypatch):
    stamp = start_at()
    old = PendingDelivery(
        Message("旧开播"), ["10001", "10002"], [], group_starts={"10001": 1}
    )
    snapshot = json.dumps(
        dict(pending_start=True, pending_start_delivery=old.to_data())
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="100",
                previous_status="LIVE",
                start_time=stamp,
                pending_notifications=snapshot,
            )
        )
    m, s = await start_live(feed, plugin, monkeypatch, old.groups)
    s.room = info(stamp)
    with monkeypatch.context() as patch:
        patch.setattr(
            feed.d.store,
            "enqueue",
            AsyncMock(return_value=EnqueueOutcome("skipped", 0, "unused")),
        )
        assert not await m._check_room_status("100")
    async with feed.d.session() as db:
        assert (await db.get(LiveMonitorState, "100")).pending_notifications == snapshot
        assert not await db.scalar(select(PushDecision.id))
    await check(m, s, s.room)
    (row,) = await queue(feed)
    assert [t["target_id"] for t in row["targets"]] == ["10002"]
    assert not feed.posts


async def test_query_unmonitored_room_does_not_create_a_subscription(
    feed, plugin, monkeypatch
):
    m, source = await start_live(feed, plugin, monkeypatch)
    await check(m, source, info())
    fetch = AsyncMock(return_value=(info(start_at(), key=200), None))
    monkeypatch.setattr(api_manager, "get_room_and_user_info", fetch)
    result = await m.check_room_now("200")
    assert result["room_id"] == 200 and result["is_living"]
    fetch.assert_awaited_once_with(200)
    assert "200" not in m.room_states
    async with feed.d.session() as db:
        assert await db.get(LiveMonitorState, "200") is None
    assert not feed.posts and not await queue(feed)


async def test_first_reliable_broadcast_after_failed_restart_check(
    feed, plugin, monkeypatch, qq
):
    groups = ["10001", "OPEN_A"]
    m, s = await start_live(feed, plugin, monkeypatch, groups)
    await check(m, s, info())
    m, s = await start_live(feed, plugin, monkeypatch, groups)
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=1)
    )
    await feed.channels.record_channel_connected(
        "onebot", at=now - timedelta(minutes=5)
    )
    s.room = None
    assert not await m._initialize_room("100")
    s.room = info(start_at(60))
    assert await m._handle_live_signal("100")
    await asyncio.gather(*m._sessions.deliveries)
    await check(m, s, s.room)
    assert len(feed.posts) == 1 and not qq[3]
    (pending,) = await queue(feed)
    await release(feed, pending)
    assert len(feed.posts) == len(qq[3]) == 1


@pytest.mark.parametrize("source", ["alias", "queued"])
async def test_old_end_requires_individual_receipts_even_after_import(
    feed, plugin, monkeypatch, source
):
    groups = ["10001", "10002"]
    stamp = start_at()
    legacy = PendingDelivery(Message("旧下播"), groups, []).to_data()
    current = {"start_delivered_groups": ["10001"]}
    async with feed.d.session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="100",
                previous_status="PREPARING",
                start_time=stamp,
                pending_notifications=json.dumps(current),
            )
        )
        if source == "alias":
            db.add_all([_live_target("0100", *groups), _live_target("100", *groups)])
            db.add(
                LiveMonitorState(
                    room_id="0100",
                    previous_status="PREPARING",
                    start_time=stamp,
                    updated_at=utcnow() - timedelta(minutes=1),
                    pending_notifications=json.dumps(
                        dict(
                            pending_end=True,
                            pending_end_groups=groups,
                            pending_end_delivery=legacy,
                        )
                    ),
                )
            )
        else:
            request = build_request_from_legacy_live_entry(
                "100", "end", legacy, session_id=f"100:{stamp}", start_time=stamp
            )
            await feed.d.store.enqueue(request, session=db)
    m, s = await start_live(feed, plugin, monkeypatch, groups)
    await check(m, s, info())
    (end,) = await queue(feed)
    if source == "alias":
        assert [t["target_id"] for t in end["targets"]] == ["10001"]
    await release(feed, end)
    assert [post[1] for post in feed.posts] == ["10001"]


@pytest.mark.parametrize("outcome", ["in_flight", "rejected", "uncertain"])
async def test_cleanup_of_legacy_end_snapshot_keeps_stop_across_polls_and_restart(
    feed, plugin, monkeypatch, outcome
):
    stamp = start_at()
    old = PendingDelivery(Message("旧下播"), ["10001"], [])
    if outcome == "in_flight":
        old.in_flight = "group:10001"
    else:
        old.outcomes = {"group:10001": outcome}
    data = dict(
        start_delivered_groups=["10001"],
        pending_end=True,
        pending_end_groups=["10001"],
        pending_end_delivery=old.to_data(),
        last_live_room_info=info(stamp).to_dict(),
    )
    async with feed.d.session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="100",
                previous_status="PREPARING",
                start_time=stamp,
                pending_notifications=json.dumps(data),
            )
        )
    for _ in range(2):
        m, s = await start_live(feed, plugin, monkeypatch)
        await check(m, s, info())
        await check(m, s, info())
        assert not await queue(feed) and not feed.posts
    await check(m, s, info(stamp + 10))
    (latest,) = await queue(feed)
    await release(feed, latest)
    assert len(feed.posts) == 1


@pytest.mark.parametrize("conflict", [False, True])
async def test_unmarked_alias_receipt_restores_only_the_confirmed_group(
    feed, plugin, monkeypatch, conflict
):
    groups = ["10001", "10002"]
    stamp = start_at()
    async with feed.d.session() as db, db.begin():
        db.add_all([_live_target(key, *groups) for key in ("100", "0100")])
    monitor, _ = await start_live(feed, plugin, monkeypatch, groups)
    state = monitor.room_states["100"]
    state.start_time = stamp
    state.previous_status = LiveStatus.LIVE
    state.last_live_room_info = info(stamp)
    state.pending_start = True
    state.pending_start_groups = groups.copy()
    state.pending_start_delivery = PendingDelivery(Message("开播"), groups.copy(), [])

    async def save():
        await monitor._state_store.persist("0100", state)

    async def ack(*, on_part_sent):
        await on_part_sent(1)

    await send_pending_target(
        "group",
        groups[0],
        ack,
        journal=DeliveryJournal(state.pending_start_delivery, save),
        on_part_sent=None,
    )
    state.clear_pending_start()
    state.previous_status = LiveStatus.PREPARING
    state.pending_end = True
    state.pending_end_groups = groups.copy()
    state.pending_end_delivery = PendingDelivery(Message("旧下播"), groups.copy(), [])
    await save()
    async with feed.d.session() as db, db.begin():
        alias = await db.get(LiveMonitorState, "0100")
        data = json.loads(alias.pending_notifications)
        assert data["start_delivered_groups"] == ["10001"]
        assert "start_delivery_recorded" not in data
        if conflict:
            data["start_stopped"] = {"group:010001": "uncertain"}
            alias.pending_notifications = json.dumps(data)
        db.add(
            LiveMonitorState(
                room_id="100", start_time=stamp, previous_status="PREPARING"
            )
        )

    for _ in range(2):
        monitor, source = await start_live(feed, plugin, monkeypatch, groups)
        await check(monitor, source, info())
        for row in await queue(feed):
            assert row["event_type"] == "live_end"
            assert [t["target_id"] for t in row["targets"]] == ["10001"]
            await release(feed, row)
        await check(monitor, source, info())
    assert not await queue(feed)
    assert feed.posts == ([] if conflict else [("group", "10001", "旧下播")])


@pytest.mark.parametrize("next_live", [False, True])
@pytest.mark.parametrize("restart", [False, True])
async def test_release_detecting_successor_fences_both_old_directions(
    feed, plugin, monkeypatch, qq, next_live, restart
):
    groups = ["10001", "OPEN_A"]
    m, s = await start_live(feed, plugin, monkeypatch, groups)
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected("onebot", at=now - timedelta(hours=1))
    await check(m, s, info())
    await check(m, s, info(start_at(300)))
    assert len(feed.posts) == 1 and not qq[3]
    (old,) = await queue(feed)
    successor = start_at(60)
    s.room = info(successor)
    await release(feed, old)
    assert (await _api(feed.env, f"queue/{old['id']}"))["status"] == "expired"
    assert not await queue(feed) and len(feed.posts) == 1 and not qq[3]
    if restart:
        m, s = await start_live(feed, plugin, monkeypatch, groups)
    for _ in range(2):
        await check(m, s, info(successor if next_live else 0))
    if next_live:
        (new,) = await queue(feed)
        assert (
            new["event_id"] == f"100:{successor}" and new["event_type"] == "live_start"
        )
        assert len(feed.posts) == 2
    else:
        assert not await queue(feed) and len(feed.posts) == 1
    assert not qq[3]


async def test_recovery_selects_broadcast_by_start_not_last_poll(
    feed, plugin, monkeypatch
):
    newest = start_at(1800)
    async with feed.d.session() as db, db.begin():
        for key, stamp, group, age in (
            ("100", newest - 1200, "10001", 5),
            ("0100", newest, "10002", 10),
        ):
            db.add(_live_target(key, group))
            db.add(
                LiveMonitorState(
                    room_id=key,
                    start_time=stamp,
                    previous_status="PREPARING",
                    updated_at=utcnow() - timedelta(minutes=age),
                    pending_notifications=json.dumps(
                        dict(
                            start_delivered_groups=[group],
                            last_live_room_info=info(stamp).to_dict(),
                        )
                    ),
                )
            )
    cfg = await feed.env["cfg"].load()
    m, s = await start_live(feed, plugin, monkeypatch, cfg.live_monitor_mapping["100"])
    await check(m, s, info())
    (row,) = await queue(feed)
    assert row["event_id"] == f"100:{newest}"
    await release(feed, row)
    assert [p[1] for p in feed.posts] == ["10002"]


@pytest.mark.parametrize("corrupt", [False, True])
async def test_live_import_keeps_sibling_and_verifies_original_ref(
    feed, plugin, monkeypatch, tmp_path, corrupt
):
    import os

    from nonebot.adapters.onebot.v11 import MessageSegment

    from shared.notify import pending_media

    monkeypatch.setattr(pending_media, "PENDING_MEDIA_DIR", tmp_path / "legacy")
    stamp = start_at(14 * 3600)
    paths = []
    async with feed.d.session() as db, db.begin():
        for key, byte in [(100, b"A"), (101, b"B")]:
            delivery = PendingDelivery(
                Message(MessageSegment.image(byte * 5000)), ["10001"], []
            ).to_data()
            ref = delivery["message"][0]["data"]["file"]
            paths.append(pending_media.PENDING_MEDIA_DIR / ref.split("://")[1])
            db.add(
                LiveMonitorState(
                    room_id=str(key),
                    previous_status="LIVE",
                    start_time=stamp,
                    pending_notifications=json.dumps(
                        dict(
                            pending_start=True,
                            pending_start_groups=["10001"],
                            pending_start_delivery=delivery,
                            last_live_room_info=info(stamp, key=key).to_dict(),
                        )
                    ),
                )
            )
    for path in paths:
        os.utime(path, (stamp, stamp))
    if corrupt:
        paths[0].write_bytes(b"X" * 5000)
    monkeypatch.setattr(pending_media, "_last_prune", 0.0)
    m, s = await start_live(feed, plugin, monkeypatch)
    await check(m, s, info(stamp))
    assert paths[1].read_bytes() == b"B" * 5000
    (row,) = await queue(feed)
    assert row["media_status"] == ("missing" if corrupt else "available")
    if not corrupt:
        await release(feed, row)
        assert "CQ:image" in feed.posts[0][2]
