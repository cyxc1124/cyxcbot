"""Live short-room and real-room subscriptions share a broadcast, not approvals."""

import asyncio
import json
from collections import Counter
from datetime import timedelta

import pytest
from nonebot.adapters.onebot.v11 import Message
from sqlalchemy import Select
from test_live_push_queue import api_env as api_env
from test_live_push_queue import feed as feed
from test_live_push_queue import info, queue, release, start_at, start_live
from test_live_push_queue import plugin as plugin

from shared.db.defaults import utcnow
from shared.db.models import (
    LiveMonitorState,
    PushDecision,
    PushQueueItem,
    PushQueueTarget,
)
from shared.notify.delivery import PendingDelivery
from shared.push.decisions import _event_key
from shared.push.legacy_compat import build_request_from_legacy_live_entry
from shared.push.live_sources import live_target_conflicts
from shared.push.subscriptions import update_subscriptions

REAL, SHORT = "100", "03"
GROUPS = {REAL: ["10001", "10002"], SHORT: ["10002", "10003"]}
USERS = {REAL: ["10003", "10004"], SHORT: ["10004", "10005"]}


def broadcast(stamp=0, room_id=100):
    room = info(stamp, key=room_id)
    room.short_room_id = 3
    return room


def recipients(keys):
    return Counter(
        (kind, recipient)
        for kind, mapping in (("group", GROUPS), ("user", USERS))
        for recipient in {target for key in keys for target in mapping[key]}
    )


async def monitor_aliases(feed, plugin, monkeypatch, keys):
    m, source = await start_live(feed, plugin, monkeypatch)
    mod = plugin("live_monitor", "live_monitor")
    m.config.live_monitor_mapping = {key: GROUPS[key] for key in keys}
    m.config.live_monitor_user_mapping = {key: USERS[key] for key in keys}
    m.room_states = {key: mod.LiveRoomState(int(key)) for key in keys}
    await m._load_persisted_states()
    return m, source


async def observe(m, source, room, keys):
    source.room = room
    assert all(await asyncio.gather(*(m._check_room_status(key) for key in keys)))
    await asyncio.gather(*m._sessions.deliveries)


async def test_overlap_under_concurrent_poll_and_restart(feed, plugin, monkeypatch):
    keys = [SHORT, REAL]
    m, source = await monitor_aliases(feed, plugin, monkeypatch, keys)
    now = utcnow()
    await feed.channels.record_channel_disconnected(
        "onebot", still_connected=False, at=now - timedelta(hours=2)
    )
    await feed.channels.record_channel_connected("onebot", at=now - timedelta(hours=1))
    await observe(m, source, broadcast(), keys)
    stamp = start_at()
    await observe(m, source, broadcast(stamp), keys)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == recipients(keys)
    assert not await queue(feed)
    feed.posts.clear()
    await observe(m, source, broadcast(), keys[::-1])
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == recipients(keys)
    assert not await queue(feed)

    m, source = await monitor_aliases(feed, plugin, monkeypatch, keys)
    await observe(m, source, broadcast(), keys)
    assert not await queue(feed)


@pytest.mark.parametrize("first", [SHORT, REAL])
async def test_release_then_disable_first_owner_and_clean_history(
    feed, plugin, monkeypatch, first
):
    other = REAL if first == SHORT else SHORT
    keys = [first, other]
    m, source = await monitor_aliases(feed, plugin, monkeypatch, keys)
    await observe(m, source, broadcast(), keys)
    stamp = start_at()
    for key in keys:
        await observe(m, source, broadcast(stamp), [key])
    entries = await queue(feed)
    assert {row["event_id"] for row in entries} == {f"100:{stamp}"}
    assert {row["source_key"] for row in entries} == set(keys)
    assert Counter(
        (t["target_type"], t["target_id"]) for row in entries for t in row["targets"]
    ) == recipients(keys)
    await release(feed, *entries)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == recipients(keys)
    feed.posts.clear()
    async with feed.d.session() as db, db.begin():
        await update_subscriptions(db, "live_monitor", first, set())
        await db.delete(await db.get(LiveMonitorState, first))
    assert (
        await feed.d.store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    )[0] == 2

    m, source = await monitor_aliases(feed, plugin, monkeypatch, [other])
    if other == REAL:
        for _ in range(2):
            await observe(m, source, info(stamp), [other])
            assert not await queue(feed)
            assert not feed.posts
    await observe(m, source, broadcast(), [other])
    # 真实号已在重启后连续观测，短号则在重启首轮就发现下播。
    if other == SHORT:
        assert not feed.posts
        (end,) = await queue(feed)
        assert end["event_type"] == "live_end"
        await release(feed, end)
    assert not await queue(feed)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == recipients([other])


async def test_unconfirmed_alias_start_cannot_authorize_end(feed, plugin, monkeypatch):
    keys = [SHORT, REAL]
    m, source = await monitor_aliases(feed, plugin, monkeypatch, keys)
    await observe(m, source, broadcast(), keys)
    stamp = start_at()
    for key in keys:
        await observe(m, source, broadcast(stamp), [key])
    entries = await queue(feed)
    later = next(row for row in entries if row["source_key"] == REAL)
    await release(feed, later)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == (
        recipients(keys) - recipients([SHORT])
    )
    feed.posts.clear()
    await observe(m, source, broadcast(), keys)
    assert not await queue(feed)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == (
        recipients(keys) - recipients([SHORT])
    )


async def test_disable_before_release_only_restores_continuing_members_for_review(
    feed, plugin, monkeypatch
):
    keys = [SHORT, REAL]
    m, source = await monitor_aliases(feed, plugin, monkeypatch, keys)
    await observe(m, source, broadcast(), keys)
    stamp = start_at()
    for key in keys:
        await observe(m, source, broadcast(stamp), [key])
    async with feed.d.session() as db, db.begin():
        await feed.d.store.revoke_removed(
            db, "live_monitor", SHORT, set(), previous=set(recipients([SHORT]))
        )
        await db.delete(await db.get(LiveMonitorState, SHORT))
    m, source = await monitor_aliases(feed, plugin, monkeypatch, [REAL])
    await observe(m, source, broadcast(stamp), [REAL])
    assert not feed.posts
    pending = await queue(feed)
    assert Counter(
        (t["target_type"], t["target_id"]) for row in pending for t in row["targets"]
    ) == recipients([REAL])
    await release(feed, *pending)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == recipients([REAL])


@pytest.mark.parametrize("poll_first", [False, True])
async def test_reassigned_short_room_never_releases_previous_room(
    feed, plugin, monkeypatch, poll_first
):
    m, source = await monitor_aliases(feed, plugin, monkeypatch, [SHORT])
    await observe(m, source, broadcast(), [SHORT])
    stamp = start_at()
    await observe(m, source, broadcast(stamp), [SHORT])
    (entry,) = await queue(feed)
    source.room = broadcast(stamp, room_id=200)
    if poll_first:
        await observe(m, source, source.room, [SHORT])
    await release(feed, entry)
    assert not feed.posts
    assert not await queue(feed)


@pytest.mark.parametrize(
    "evidence",
    [
        {"start_delivered_groups": ["010002"]},
        {"start_stopped": {"group:10002": "rejected"}},
        {"pending_start_delivery": {"outcomes": {"group:10002": "uncertain"}}},
    ],
)
async def test_legacy_short_room_stop_only_blocks_the_same_recipient(
    feed, plugin, monkeypatch, evidence
):
    m, source = await monitor_aliases(feed, plugin, monkeypatch, [REAL])
    await observe(m, source, broadcast(), [REAL])
    stamp = start_at()
    async with feed.d.session() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id=SHORT,
                previous_status="LIVE",
                start_time=stamp,
                pending_notifications=json.dumps(
                    dict(
                        session_id=f"3:{stamp}",
                        last_live_room_info=broadcast(stamp).to_dict(),
                        **evidence,
                    )
                ),
            )
        )
    await observe(m, source, broadcast(stamp), [REAL])
    (entry,) = await queue(feed)
    expected = recipients([REAL]) - Counter({("group", "10002"): 1})
    assert (
        Counter((t["target_type"], t["target_id"]) for t in entry["targets"])
        == expected
    )
    await release(feed, entry)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == expected
    feed.posts.clear()
    await observe(m, source, broadcast(), [REAL])
    assert not await queue(feed)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == expected


@pytest.mark.parametrize(
    "metadata", ["both", "zero_short_id", "segments_only", "rejoined"]
)
@pytest.mark.parametrize("cleanup", [False, True])
async def test_existing_short_and_real_queue_keep_independent_bodies(
    feed, plugin, monkeypatch, metadata, cleanup
):
    stamp = start_at()
    room = broadcast(stamp)
    keys = [SHORT, REAL]
    async with feed.d.session() as db, db.begin():
        for key in keys:
            session_id = f"{int(key)}:{stamp}"
            saved = room.to_dict()
            if key == REAL:
                if metadata == "zero_short_id":
                    saved["short_room_id"] = 0
                elif metadata == "segments_only":
                    saved = None
            db.add(
                LiveMonitorState(
                    room_id=key,
                    previous_status="LIVE",
                    start_time=stamp,
                    pending_notifications=json.dumps(
                        dict(session_id=session_id, last_live_room_info=saved)
                    ),
                )
            )
            delivery = PendingDelivery(
                Message(f"来源 {key}"), GROUPS[key].copy(), USERS[key].copy()
            )
            request = build_request_from_legacy_live_entry(
                key,
                "start",
                delivery.to_data(),
                session_id=session_id,
                start_time=stamp,
                room_info_dict=saved,
            )
            await feed.d.store.enqueue(request, session=db)
    m, source = await monitor_aliases(feed, plugin, monkeypatch, keys)
    source.room = room
    entries = await queue(feed)
    assert len(entries) == 2
    if metadata in ("zero_short_id", "segments_only"):
        for key in keys:
            await release(
                feed, next(row for row in entries if row["source_key"] == key)
            )
    else:
        await release(feed, *entries)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == recipients(keys)
    for kind, tid, body in feed.posts:
        owner = SHORT if (kind, tid) in recipients([SHORT]) else REAL
        assert body == f"来源 {owner}"

    feed.posts.clear()
    expected = recipients([REAL])
    async with feed.d.session() as db, db.begin():
        await update_subscriptions(db, "live_monitor", SHORT, set())
        await db.delete(await db.get(LiveMonitorState, SHORT))
        if metadata == "rejoined":
            keep = set(expected)
            rejoined = ("group", "10002")
            await update_subscriptions(
                db, "live_monitor", REAL, keep - {rejoined}, previous=keep
            )
            await update_subscriptions(db, "live_monitor", REAL, keep)
            del expected[rejoined]
    if cleanup:
        await feed.d.store.cleanup_terminal_items(now=utcnow() + timedelta(days=31))
    m, source = await monitor_aliases(feed, plugin, monkeypatch, [REAL])
    await observe(m, source, broadcast(), [REAL])
    (end,) = await queue(feed)
    assert end["event_type"] == "live_end"
    if cleanup:
        deleted, _ = await feed.d.store.cleanup_terminal_items(
            now=utcnow() + timedelta(days=31)
        )
        assert deleted > 0
        m, source = await monitor_aliases(feed, plugin, monkeypatch, [REAL])
        source.room = broadcast()
    await release(feed, end)
    assert Counter((kind, tid) for kind, tid, _ in feed.posts) == expected


async def test_single_recipient_rechecks_only_its_own_rows(feed, monkeypatch):
    stamp = start_at()
    async with feed.d.session() as db, db.begin():
        for key in (SHORT, REAL):
            event = f"{int(key)}:{stamp}"
            room = broadcast(stamp).to_dict()
            item = PushQueueItem(
                platform="bilibili",
                source_plugin="live_monitor",
                event_type="live_start",
                source_key=key,
                event_id=event,
                enqueue_reason="live_recovery",
                dedupe_key=_event_key("bilibili", "live_start", key, event),
                payload_json=json.dumps({"room_info": room}),
            )
            db.add(item)
            for num in range(10000, 10200):
                raw = f"00{num}" if key == SHORT else str(num)
                item.targets.append(
                    PushQueueTarget(
                        channel="onebot", target_type="group", target_id=raw
                    )
                )
                if key == SHORT:
                    db.add(
                        PushDecision(
                            event_key=item.dedupe_key,
                            target_key=f"group:{raw}",
                            decision="sent",
                        )
                    )
            await db.flush()
        read = db.execute
        rows = Counter()

        async def counted(stmt, *args, **kwargs):
            result = await read(stmt, *args, **kwargs)
            if isinstance(stmt, Select):
                col = stmt.column_descriptions[0]["name"]
                if col in {"target_type", "target_key", "event_key"}:
                    frozen = result.freeze()
                    rows[col] += len(frozen.data)
                    return frozen()
            return result

        monkeypatch.setattr(db, "execute", counted)
        assert await live_target_conflicts(db, item, item.targets[0])
        assert +rows == {"target_type": 1, "target_key": 1}
        rows.clear()
        other = PushQueueTarget(target_type="user", target_id="10000")
        assert not await live_target_conflicts(db, item, other)
        assert not any(rows.values())
