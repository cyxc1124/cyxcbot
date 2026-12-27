"""旧直播直发在恢复和交接时核对同号房间止发记录。"""

import json
from datetime import timedelta

import pytest
from nonebot.adapters.onebot.v11 import Message
from test_push_legacy_hook_results import _onebot, _qq
from test_push_legacy_time import plugin as plugin
from test_push_queue import isolated_push_db as isolated_push_db
from test_push_target_identity import _live_target, _revision
from test_push_target_identity import target_api as target_api

from shared.db.defaults import utcnow
from shared.db.models import LiveMonitorState, PushBatch
from shared.notify.delivery import PendingDelivery
from shared.push import PlannedTarget, PushEnqueueRequest, PushQueueStore
from shared.push.live_sources import preserve_live_stops
from shared.push.permit import invalidate
from shared.push.subscriptions import update_subscriptions
from utils.bilibili_api import LiveStatus


def _monitor(plugin, monkeypatch, factory, target, direction, *, at_all=False):
    module = plugin("live_monitor", "live_monitor")
    monkeypatch.setattr(plugin("live_monitor"), "get_session", factory)
    sender = plugin("live_monitor", "sender")
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()])
    monitor = module.LiveMonitor(
        module.Config(
            live_monitor_mapping={"777": [target]},
            live_monitor_user_mapping={"777": [target]},
            use_websocket=False,
        )
    )
    state = module.LiveRoomState(room_id=777, start_time=123)
    state.previous_status = (
        LiveStatus.LIVE if direction == "start" else LiveStatus.PREPARING
    )
    setattr(state, f"pending_{direction}", True)
    setattr(
        state,
        f"pending_{direction}_delivery",
        PendingDelivery(Message("当前正文"), [target], [target], at_all=at_all),
    )
    monitor.room_states["777"] = state
    return monitor, state


def _alias(direction, target, stamp=123):
    return LiveMonitorState(
        room_id="0777",
        start_time=stamp,
        updated_at=utcnow() - timedelta(minutes=1),
        pending_notifications=json.dumps(
            {
                "session_id": f"000777:{stamp}",
                f"{direction}_stopped": {f"group:{target}": "rejected"},
            }
        ),
    )


@pytest.mark.parametrize("direction", ["start", "end"])
@pytest.mark.parametrize("operation", ["delete", "disable"])
@pytest.mark.parametrize("evidence", ["rejected", "end_cursor"])
async def test_removed_live_alias_does_not_restore_recipient(
    target_api, plugin, monkeypatch, direction, operation, evidence
):
    client, factory, cfg = target_api
    monitor, state = _monitor(plugin, monkeypatch, factory, "1001", direction)
    async with factory() as db, db.begin():
        db.add_all([_live_target(k, "1001", users=["1001"]) for k in ("0777", "777")])
        old = _alias(direction, "001001")
        if evidence == "end_cursor":
            old.pending_notifications = json.dumps(
                {
                    f"pending_{direction}": True,
                    f"pending_{direction}_delivery": PendingDelivery(
                        Message("旧正文"), ["1001"], [], group_starts={"001001": 1}
                    ).to_data(),
                }
            )
        db.add(old)
    await monitor._state_store.persist("777", state)
    row = next(
        t for t in (await client.get("/live-targets")).json() if t["room_id"] == "0777"
    )
    url = f"/live-targets/{row['id']}"
    if operation == "disable":
        response = await client.patch(
            url, params=_revision(row), json={"enabled": False}
        )
        assert response.status_code == 200
    else:
        response = await client.delete(url, params=_revision(row))
        assert response.status_code == 204
    assert cfg.get_snapshot().live_monitor_mapping == {"777": ["1001"]}
    async with factory() as db:
        assert await db.get(LiveMonitorState, "0777") is None
    await monitor._load_persisted_states()
    pending = getattr(state, f"pending_{direction}_delivery")
    assert pending.groups == [] and pending.users == ["1001"]
    assert not pending.outcomes
    assert str(pending.message) == "当前正文"


@pytest.mark.parametrize("transport", ["http", "ws", "qq"])
@pytest.mark.parametrize(
    "change", ["committed", "rollback", "new_session", "opposite", "rejoined"]
)
async def test_live_receipt_while_sdk_prepares_target(
    isolated_push_db, plugin, monkeypatch, transport, change
):
    factory, _ = isolated_push_db
    calls = []
    official = transport == "qq"
    target = "OPENID_A" if official else "1001"
    bot = (
        _qq(monkeypatch, calls, "sent")
        if official
        else _onebot(monkeypatch, calls, "sent", transport)
    )
    monitor, state = _monitor(
        plugin, monkeypatch, factory, target, "start", at_all=official
    )
    # 官方群先确认提醒段，等待正文时切换；私聊从头发送。
    entered = False

    async def before(owner, api, data):
        nonlocal entered
        if entered or (official and not calls):
            return
        entered = True
        if change == "rejoined":
            members = {("user", target), ("group", target)}
            for keep in ({("user", target)}, members):
                async with factory() as db, db.begin():
                    await update_subscriptions(
                        db, "live_monitor", "777", keep, previous=members
                    )
            return
        old = _alias(
            "end" if change == "opposite" else "start",
            target if official else "001001",
            stamp=124 if change == "new_session" else 123,
        )
        async with factory() as db, db.begin() as tx:
            invalidate(db, live_room=old.room_id)
            await preserve_live_stops(db, old)
            if change == "rollback":
                await tx.rollback()

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    await monitor._delivery.retry_prepared("777", state)
    assert entered and not state.pending_start
    sent = change not in ("committed", "rejoined")
    if official:
        assert sum("/groups/" in path for path in calls) == 1 + int(sent)
        assert sum("/users/" in path for path in calls) == 1
    else:
        assert sum(path.endswith("send_group_msg") for path in calls) == int(sent)
        assert sum(path.endswith("send_private_msg") for path in calls) == 1
    async with factory() as db:
        data = json.loads((await db.get(LiveMonitorState, "777")).pending_notifications)
    assert data.get("start_delivered_groups", []) == ([target] if sent else [])
    assert data["start_delivered_users"] == [target]
    assert not data.get("start_subscriptions")
    assert not data.get("start_stopped")


@pytest.mark.parametrize("change", ["ignore", "expire", "rollback", "receipt", "claim"])
async def test_live_queue_change_during_send(
    isolated_push_db, plugin, monkeypatch, change
):
    factory, _ = isolated_push_db
    target = "OPENID_A"
    calls = []
    bot = _qq(monkeypatch, calls, "sent")
    monitor, state = _monitor(plugin, monkeypatch, factory, target, "start")
    store = PushQueueStore()
    req = PushEnqueueRequest(
        "bilibili",
        "live_monitor",
        "live_start",
        "0777",
        "777:123",
        "live_recovery",
        [PlannedTarget("group", target)],
    )
    item_id = (await store.enqueue(req)).item_id
    entered = []

    async def before(owner, api, data):
        if entered:
            return
        if change == "ignore":
            row = await store.get_item(item_id)
            ids, _ = await store.ignore_items(
                [item_id], expected_versions={item_id: row.version}
            )
            assert ids == [item_id]
        elif change == "receipt":
            await store.mark_target_outcome(
                item_id, "group", target, status="rejected", standalone=True
            )
        elif change == "claim":
            async with factory() as db, db.begin():
                db.add(PushBatch(id=101, total_items=1))
            assert (
                await store.claim_for_release(
                    [item_id], batch_id=101, epochs={"official_qq": 1}
                )
            )[0]
        else:
            async with factory() as db, db.begin() as tx:
                assert await store.expire_item(item_id, reason="停止", session=db)
                if change == "rollback":
                    await tx.rollback()
        entered.append(len(calls))

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    await monitor._delivery.retry_prepared("777", state)
    assert entered == [0]
    recipients = ["group" if "/groups/" in path else "user" for path in calls]
    assert recipients == {"expire": [], "rollback": ["group", "user"]}.get(
        change, ["user"]
    )


@pytest.mark.parametrize(
    "status",
    ["sent", "rejected", "uncertain", "pending", "claimed", "expired", "ignored"],
)
async def test_direct_checks_queue_before_cleanup(
    isolated_push_db, plugin, monkeypatch, status
):
    factory, _ = isolated_push_db
    monitor, state = _monitor(plugin, monkeypatch, factory, "1001", "start")
    calls = []
    bot = _onebot(monkeypatch, calls, "sent", "ws")
    store = PushQueueStore()
    request = PushEnqueueRequest(
        "bilibili",
        "live_monitor",
        "live_start",
        "0777",
        "00777:123",
        "live_recovery",
        [PlannedTarget("group", "001001")],
    )
    item_id = (await store.enqueue(request)).item_id
    assert item_id
    entered = False

    async def before(owner, api, data):
        nonlocal entered
        if entered:
            return
        if status == "claimed":
            async with factory() as db, db.begin():
                db.add(PushBatch(id=11, total_items=1))
            assert (await store.claim_for_release([item_id], batch_id=11))[0]
        elif status == "expired":
            assert await store.expire_item(item_id, reason="场次结束")
        elif status == "ignored":
            assert (await store.ignore_items([item_id]))[0] == [item_id]
        elif status != "pending":
            await store.mark_target_outcome(item_id, "group", "1001", status=status)
            assert (await store.get_item(item_id)).targets[0].status == status
        entered = True

    monkeypatch.setattr(bot, "_calling_api_hook", {before})
    await monitor._delivery.retry_prepared("777", state)
    assert entered
    if status == "expired":
        assert not calls
    elif status == "pending":
        assert calls == ["send_group_msg", "send_private_msg"]
    else:
        assert calls == ["send_private_msg"]
