"""A change in the middle of a poll or a render must not widen its audience."""

import json
import time
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from test_monitor_state_batch_load import _attach_select_counter
from test_push_legacy_time import plugin as plugin
from test_push_queue import isolated_push_db as isolated_push_db

from shared.db.models import LiveMonitorState
from shared.notify.delivery import (
    DeliveryResult,
    PendingDelivery,
    TargetDelivery,
    pending_observed_at,
)
from shared.push.subscriptions import update_subscriptions
from utils.bilibili_api import DynamicFetcher, LiveStatus, RoomInfo


@pytest.mark.parametrize("event", ["dynamic", "pinned", "start", "end"])
@pytest.mark.parametrize("change", ["fetch", "render"])
async def test_reload_during_capture(
    isolated_push_db, plugin, monkeypatch, event, change
):
    dynamic = event in ("dynamic", "pinned")
    prefix = "dynamic" if dynamic else "live"
    name = f"{prefix}_monitor"
    module = plugin(name, name)

    def config(targets):
        return module.Config(
            **{
                f"{name}_mapping": {"100": targets},
                f"{name}_user_mapping": {"100": targets},
                "image_mode": "card",
                "use_websocket": False,
            }
        )

    async def reload_targets():
        for targets in (["1002"], ["1001", "1002", "1003"]):
            monkeypatch.setattr(module.Config, "from_service", lambda: config(targets))
            await monitor.reload_config()

    async def render(*args, **kwargs):
        if change == "render":
            await reload_targets()

    async def fetch(*args, **kwargs):
        nonlocal started
        started = time.time()
        if change == "fetch":
            await reload_targets()
        if dynamic:
            return [post], post.id if pinned else None
        return info, None

    started = None
    initial = config(["1001", "1002"])
    if dynamic:
        pinned = event == "pinned"
        monitor = module.DynamicMonitor(initial)
        monitor.initialized_uids["100"] = True
        monitor.last_dynamic_ids["100"] = 901 if pinned else 800
        monitor.pinned_dynamic_ids["100"] = 800 if pinned else None
        monitor.fetcher = DynamicFetcher(None)
        post = await monitor.fetcher._parse_dynamic_item(
            {"id_str": "900", "pub_ts": "123"}, "100", is_pinned=pinned
        )
        monitor.fetcher.fetch_user_dynamics = fetch
        monitor.sender = module.DynamicSender()
        monitor.sender.send_message = AsyncMock(
            return_value=DeliveryResult(
                [
                    TargetDelivery(kind, address, False, "offline")
                    for kind in ("group", "user")
                    for address in ("1001", "1002")
                ]
            )
        )
        monitor._resolve_author_name = AsyncMock(return_value="author")
        monitor._fetch_dynamic_screenshot = render
        monitor._persist_state = AsyncMock()
        assert await monitor._check_user_dynamic("100")
        await monitor._drain_pending_deliveries()
        assert monitor.sender.send_message.await_args.args[1:3] == (["1002"], ["1002"])
        pending = monitor._pending_targets["100", 900, pinned]
        assert pending.verified_event_time == (None if pinned else 123)
    else:
        monitor = module.LiveMonitor(initial)
        monkeypatch.setattr(plugin(name, "sender"), "messaging_bots", lambda: [])
        state = module.LiveRoomState(room_id=100)
        if event == "end":
            state.previous_status = LiveStatus.LIVE
        info = RoomInfo.from_api_data(
            dict(room_id=100, live_status=int(event == "start"))
        )
        monitor.room_states["100"] = state
        monitor.initialized_rooms["100"] = True
        monitor._persist_state = AsyncMock()
        monitor._sender._generate_card_if_needed = render
        monkeypatch.setattr(module.api_manager, "init", AsyncMock())
        monkeypatch.setattr(module.api_manager, "get_room_and_user_info", fetch)
        monkeypatch.setattr(
            module, "prefetch_card_images", AsyncMock(return_value=None)
        )
        assert await monitor._check_room_status("100")
        pending = getattr(state, f"pending_{event}_delivery")
        assert getattr(state, f"pending_{event}_groups") == ["1002"]
        assert getattr(state, f"pending_{event}_users") == ["1002"]

    restored = PendingDelivery.from_data(pending.to_data())
    assert restored.groups == restored.users == ["1002"]
    assert pending_observed_at(restored.to_data()) <= started <= restored.created_at


@pytest.mark.parametrize("event", ["dynamic", "pinned", "start", "end"])
@pytest.mark.parametrize("continuous", [True, False, None])
async def test_restore_old_roster_after_rejoin(
    isolated_push_db, plugin, monkeypatch, event, continuous
):
    factory, _ = isolated_push_db
    dynamic = event in ("dynamic", "pinned")
    name = "dynamic_monitor" if dynamic else "live_monitor"
    module = plugin(name)
    monkeypatch.setattr(module, "get_session", factory)
    members = {("group", "1001"), ("user", "1002"), ("group", "1003")}
    async with factory() as db, db.begin():
        engine = db.bind
        if continuous is not None:
            await update_subscriptions(db, name, "100", members, fresh=True)

    # 1003 已完成，1002 只收到第一段。
    pending = PendingDelivery(
        Message("body"), ["1001"], ["1002"], user_starts={"1002": 1}
    )
    if dynamic:
        store = module.DynamicMonitorStateStore()
        key = ("100", 900, event == "pinned")
        args = dict(last_dynamic_ids={}, initialized_uids={}, pinned_dynamic_ids={})
        await store.persist("100", pending_targets={key: pending}, **args)
    else:
        store = module.LiveMonitorStateStore()
        state = module.LiveRoomState(room_id=100)
        prefix = f"pending_{event}"
        setattr(state, prefix, True)
        setattr(state, f"{prefix}_delivery", pending)
        await store.persist("100", state)

    # 配置提交后、监控下一次落盘前退出。读库必须独立排除已失效的原订阅。
    keep = {("group", "1003")}
    if continuous:
        keep.add(("user", "1002"))
    if continuous is not None:
        for scope in (keep, members):
            async with factory() as db, db.begin():
                await update_subscriptions(db, name, "100", scope)
    counter, cleanup = _attach_select_counter(engine)
    try:
        if dynamic:
            restored = {}
            await store.load(uids=["100"], pending_targets=restored, **args)
            saved = restored[key]
        else:
            state = module.LiveRoomState(room_id=100)
            await store.load({"100": state}, ["100"])
            saved = getattr(state, f"{prefix}_delivery")
    finally:
        cleanup()
    assert counter["select"] == 1
    assert saved.groups == (["1001"] if continuous is None else [])
    assert saved.users == ([] if continuous is False else ["1002"])
    assert saved.user_starts["1002"] == 1


@pytest.mark.parametrize("status", ["start", "end"])
async def test_live_persist_retains_latest_receipts_for_same_session_only(
    isolated_push_db, plugin, monkeypatch, status
):
    factory, _ = isolated_push_db
    module = plugin("live_monitor")
    monkeypatch.setattr(module, "get_session", factory)
    store = module.LiveMonitorStateStore()
    state = module.LiveRoomState(room_id=777, start_time=123)
    state.previous_status = (
        LiveStatus.LIVE if status == "start" else LiveStatus.PREPARING
    )
    await store.persist("777", state)
    await store.load({"777": state}, ["777"])

    # 同号房间在轮询读库后补入过回执，不能用旧内存副本覆盖。
    ledger = {
        "session_id": "0777:123",
        "session_observed_at": 124,
        "start_delivery_recorded": True,
        "start_subscriptions": {"group:1001": "original"},
        "start_delivered_groups": ["1001"],
    }
    if status == "end":
        ledger.update(end_delivered_groups=["1001"], end_observed_at=150)
    async with factory() as db, db.begin():
        row = await db.get(LiveMonitorState, "777")
        row.pending_notifications = json.dumps(ledger)
    prefix = f"pending_{status}"
    setattr(state, prefix, True)
    setattr(
        state,
        f"{prefix}_delivery",
        PendingDelivery(Message("text"), ["01001"], ["1001"]),
    )
    await store.persist("777", state)
    await store.load({"777": state}, ["777"])
    assert getattr(state, f"{prefix}_groups") == []
    assert getattr(state, f"{prefix}_users") == ["1001"]
    getattr(state, f"clear_{prefix}")()
    await store.persist("777", state)
    async with factory() as db:
        row = await db.get(LiveMonitorState, "777")
        assert json.loads(row.pending_notifications) == ledger

    newer = module.LiveRoomState(
        room_id=777, previous_status=LiveStatus.LIVE, start_time=200
    )
    await store.persist("777", newer)
    await store.persist("777", state)
    async with factory() as db:
        row = await db.get(LiveMonitorState, "777")
        assert row.start_time == 200
        assert json.loads(row.pending_notifications) == {}


@pytest.mark.parametrize("reported", [0, 123, 456])
async def test_live_restart_uses_last_known_session_when_api_omits_start(
    isolated_push_db, plugin, monkeypatch, reported
):
    factory, _ = isolated_push_db
    module = plugin("live_monitor", "live_monitor")
    monkeypatch.setattr(plugin("live_monitor"), "get_session", factory)
    ledger = {"session_id": "777:123", "start_delivered_users": ["1001"]}
    async with factory() as db, db.begin():
        db.add(
            LiveMonitorState(
                room_id="777",
                start_time=123,
                previous_status="LIVE",
                pending_notifications=json.dumps(ledger),
            )
        )
    monitor = module.LiveMonitor(module.Config(live_monitor_mapping={"777": ["1001"]}))
    monitor.room_states["777"] = module.LiveRoomState(room_id=777)
    await monitor._load_persisted_states()
    room = RoomInfo.from_api_data(
        dict(room_id=777, live_status=1, live_start_time=reported)
    )
    monkeypatch.setattr(
        module.api_manager,
        "get_room_and_user_info",
        AsyncMock(return_value=(room, None)),
    )
    assert await monitor._initialize_room("777")
    async with factory() as db:
        row = await db.get(LiveMonitorState, "777")
        assert row.start_time == (reported or 123)
        assert json.loads(row.pending_notifications) == (
            {} if reported == 456 else ledger
        )
