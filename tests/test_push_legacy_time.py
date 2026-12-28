"""Restore actual plugin state without allowing a retry clock to identify a subscriber."""

import json
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message
from test_push_queue import isolated_push_db as isolated_push_db

from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, LiveMonitorState
from shared.notify.delivery import (
    PENDING_DELIVERY_MAX_AGE_SECONDS,
    PendingDelivery,
    pending_observed_at,
)
from shared.push import (
    PushQueueStore,
    build_request_from_legacy_dynamic_entry,
    build_request_from_legacy_live_entry,
)
from shared.push.subscriptions import capture_subscriptions, update_subscriptions
from shared.push.types import from_unix_timestamp


@pytest.fixture
def plugin():
    # Import the stores without executing the plugins' registration hooks.
    def load(name, module="state_store"):
        package = f"_legacy_time_{name}"
        if package not in sys.modules:
            root = Path(__file__).resolve().parents[1] / "plugins" / name
            sys.modules[package] = ModuleType(package)
            sys.modules[package].__path__ = [str(root)]
        return import_module(f"{package}.{module}")

    yield load
    for key in list(sys.modules):
        if key.startswith("_legacy_time_"):
            del sys.modules[key]


async def _restore_dynamic(module, factory, snapshot, pinned):
    data = dict(snapshot, dynamic_id=201, is_pinned=pinned)
    async with factory() as db, db.begin():
        db.add(DynamicMonitorState(uid="100", pending_deliveries=json.dumps([data])))
    store = module.DynamicMonitorStateStore()
    for _ in range(2):
        state = dict(
            last_dynamic_ids={},
            initialized_uids={},
            pinned_dynamic_ids={},
            pending_targets={},
        )
        await store.load(uids=["100"], **state)
        await store.persist("100", **state)
    async with factory() as db:
        row = await db.get(DynamicMonitorState, "100")
        (entry,) = json.loads(row.pending_deliveries)
    return build_request_from_legacy_dynamic_entry("100", entry)


async def _restore_live(module, factory, snapshot, status):
    prefix = f"pending_{status}"
    data = {
        prefix: True,
        f"{prefix}_delivery": snapshot,
        f"{prefix}_groups": snapshot["groups"],
    }
    async with factory() as db, db.begin():
        db.add(LiveMonitorState(room_id="100", pending_notifications=json.dumps(data)))
    store = module.LiveMonitorStateStore()
    for _ in range(2):
        state = module.LiveRoomState(room_id=100)
        await store.load({"100": state}, ["100"])
        await store.persist("100", state)
    async with factory() as db:
        row = await db.get(LiveMonitorState, "100")
        entry = json.loads(row.pending_notifications)[f"{prefix}_delivery"]
    return build_request_from_legacy_live_entry(
        "100", status, entry, session_id="100:201"
    )


@pytest.mark.parametrize("event", ["dynamic", "pinned", "start", "end"])
@pytest.mark.parametrize("origin", ["missing", "old_rewrite", "verified_old", "new"])
async def test_rejoining_after_capture(
    isolated_push_db, monkeypatch, plugin, event, origin
):
    factory, _ = isolated_push_db
    store = PushQueueStore()
    dynamic = event in ("dynamic", "pinned")
    source = ("dynamic_monitor" if dynamic else "live_monitor", "100")
    module = plugin(source[0])
    monkeypatch.setattr(module, "get_session", factory)
    recipients = {("group", "10001"), ("group", "10002")}
    async with factory() as db, db.begin():
        await update_subscriptions(db, *source, recipients, previous=recipients)
    for keep in ({("group", "10002")}, recipients):
        async with factory() as db, db.begin():
            await store.revoke_removed(db, *source, keep)
    scope = await capture_subscriptions(*source, ["10001", "10002"], [])
    assert scope["group:10001"] and scope["group:10002"] == ""

    snapshot = PendingDelivery(Message("body"), ["10001", "10002"], []).to_data()
    if origin in ("missing", "old_rewrite"):
        del snapshot["created_at_verified"]
    if origin == "missing":
        del snapshot["created_at"]
    if origin == "verified_old":
        snapshot["created_at"] = 1
    expected = snapshot["created_at"] if origin in ("new", "verified_old") else None
    assert pending_observed_at(snapshot) == expected
    if dynamic:
        request = await _restore_dynamic(module, factory, snapshot, event == "pinned")
    else:
        request = await _restore_live(module, factory, snapshot, event)
    assert not request.event_time_reliable and request.subscription_scope is None
    assert request.observed_at == from_unix_timestamp(expected)
    assert request.payload["snapshot_created_at"] == expected
    item = await store.get_item((await store.enqueue(request)).item_id)
    admitted = {f"group:{t.target_id}": t.subscription_id for t in item.targets}
    assert admitted == (scope if origin == "new" else {"group:10002": ""})


@pytest.mark.parametrize(
    "stamp, verified",
    [
        (None, True),
        (True, True),
        (0, True),
        (float("nan"), True),
        (1e30, True),
        (123, "true"),
        (123, 1),
        (123, False),
    ],
)
async def test_retry_clock_does_not_upgrade_missing_or_invalid_proof(
    isolated_push_db, stamp, verified
):
    data = PendingDelivery(Message("body"), ["10001"], []).to_data()
    data.update(created_at=stamp, created_at_verified=verified)
    assert pending_observed_at(data) is None
    loaded = PendingDelivery.from_data(data)
    restored = PendingDelivery.from_data(loaded.to_data())
    assert restored.created_at == loaded.created_at
    if stamp == 123:
        assert restored.created_at == stamp
    assert not restored.expired(
        now=restored.created_at + PENDING_DELIVERY_MAX_AGE_SECONDS
    )
    assert restored.expired(
        now=restored.created_at + PENDING_DELIVERY_MAX_AGE_SECONDS + 1
    )
    assert pending_observed_at(restored.to_data()) is None


@pytest.mark.parametrize("status", ["start", "end"])
@pytest.mark.parametrize("fresh", [False, True])
async def test_live_body_rebuilt_after_interruption(
    isolated_push_db, plugin, monkeypatch, status, fresh
):
    module = plugin("live_monitor", "notification_delivery")
    sender_module = plugin("live_monitor", "sender")
    sender = sender_module.LiveNotificationSender()
    monkeypatch.setattr(sender_module, "messaging_bots", lambda: [])
    monkeypatch.setattr(
        sender, "_generate_card_if_needed", AsyncMock(return_value=None)
    )
    delivery = module.LiveNotificationDelivery(
        sender,
        get_group_mapping=lambda: {"100": ["10001"]},
        get_user_mapping=dict,
        get_at_all=dict,
    )
    state = module.LiveRoomState(room_id=100)
    setattr(state, f"pending_{status}", True)
    send = getattr(delivery, f"deliver_{status}")
    assert not await send(
        "100",
        state,
        room_info=None,
        user_info=None,
        capture=delivery.capture("100") if fresh else None,
    )
    assert not await send("100", state, room_info=None, user_info=None)
    saved = getattr(state, f"pending_{status}_delivery").to_data()
    assert pending_observed_at(saved) == (saved["observed_at"] if fresh else None)


@pytest.mark.parametrize(
    "event, reliable",
    [
        ("dynamic", True),
        ("dynamic", "false"),
        ("dynamic", 1),
        ("start", True),
        ("start", False),
    ],
)
async def test_independent_publish_time_survives_missing_snapshot_time(
    isolated_push_db, plugin, monkeypatch, event, reliable
):
    factory, _ = isolated_push_db
    source = ("dynamic_monitor" if event == "dynamic" else "live_monitor", "100")
    async with factory() as db, db.begin():
        await update_subscriptions(db, *source, {("group", "10001")}, fresh=True)
    stamp = utcnow().timestamp()
    snapshot = PendingDelivery(
        Message("body"), ["10001"], [], created_at=stamp
    ).to_data()
    del snapshot["created_at_verified"]
    if event == "dynamic":
        snapshot.update(dynamic_id=201, event_time=stamp, event_time_reliable=reliable)
        direct = build_request_from_legacy_dynamic_entry("100", snapshot)
        assert direct.event_time_reliable is (reliable is True)
        module = plugin(source[0])
        monkeypatch.setattr(module, "get_session", factory)
        request = await _restore_dynamic(module, factory, snapshot, False)
    else:
        request = build_request_from_legacy_live_entry(
            "100",
            event,
            snapshot,
            session_id="100:201",
            start_time=stamp,
            room_info_dict={"live_start_time": stamp} if reliable else None,
        )
    assert request.event_time_reliable is (reliable is True)
    assert request.observed_at is None
    if reliable is True:
        assert request.event_time == from_unix_timestamp(stamp)
    assert bool((await PushQueueStore().enqueue(request)).item_id) is (reliable is True)
