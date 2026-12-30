"""Drive real live observations, queue actions and local adapter receipts."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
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

from shared.db.defaults import utcnow
from shared.db.models import LiveMonitorState
from shared.push.subscriptions import update_subscriptions
from utils.bilibili_api import RoomInfo, UserInfo, api_manager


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
    import json

    from nonebot.adapters.onebot.v11 import Message

    from shared.notify.delivery import PendingDelivery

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
