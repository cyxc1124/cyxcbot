"""Target identity and subscription changes through the standalone Admin router."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_queue import isolated_push_db as _isolated_push_db

from admin import deps
from admin.api.v1 import targets
from admin.services import target_metadata
from shared.config import service
from shared.db.models import (
    DynamicMonitorState,
    DynamicTarget,
    LiveMonitorState,
    LiveTarget,
    LiveTargetGroup,
    LiveTargetUser,
    PushQueueItem,
    PushQueueTarget,
    PushSubscriptionState,
    XTarget,
)
from shared.push import PlannedTarget, PushEnqueueRequest, PushQueueStore
from shared.push.live_sources import (
    live_state_scope,
    merge_live_states,
    route_live_item,
)
from shared.push.pin_origins import pin_origins_with_receipts
from shared.push.subscriptions import capture_subscriptions
from utils.x_api import XUser

isolated_push_db = _isolated_push_db


@pytest.fixture
async def target_api(isolated_push_db, monkeypatch):
    session, _ = isolated_push_db
    cfg = service.ConfigService()
    monkeypatch.setattr(service, "get_session", session)
    monkeypatch.setattr(service, "apply_nonebot_superusers", lambda _: None)
    monkeypatch.setattr(targets, "get_session", session)
    monkeypatch.setattr(targets, "get_config_service", lambda: cfg)
    app = FastAPI()
    app.include_router(targets.router)
    app.dependency_overrides[deps.get_admin_user] = lambda: object()
    app.dependency_overrides[deps.require_setup_complete] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, session, cfg


def _revision(row):
    return {k: row[k] for k in ("created_at", "updated_at")}


@pytest.fixture
def x_profile_jobs(target_api, monkeypatch):
    _, session, _ = target_api
    monkeypatch.setattr("nonebot_plugin_orm.get_session", session)
    monkeypatch.setattr(target_metadata, "_x_profile_attempts", {})
    monkeypatch.setattr(target_metadata, "_x_proxy_and_bearer", lambda: (None, "test"))
    pending = []
    monkeypatch.setattr(
        targets, "spawn_background_task", lambda _, coro: pending.append(coro)
    )
    return pending


@pytest.mark.parametrize("change", ["rename", "edit", "replace", "unchanged"])
async def test_x_list_profile_fill_only_updates_original_revision(
    target_api, x_profile_jobs, monkeypatch, change
):
    client, session, cfg = target_api
    lookup = AsyncMock(return_value=XUser("42", "alice", "Alice"))
    monkeypatch.setattr(target_metadata, "resolve_x_user", lookup)

    async with session() as db, db.begin():
        db.add(XTarget(username="alice", name="Manual"))
    (original,) = (await client.get("/x-targets")).json()
    assert original["x_user_id"] is None
    url = f"/x-targets/{original['id']}"

    if change == "rename":
        monkeypatch.setattr(
            targets, "resolve_x_target_name", AsyncMock(return_value=("Bob", "77"))
        )
        result = await client.patch(
            url, params=_revision(original), json={"username": "bob", "name": "Bob"}
        )
        assert result.status_code == 200
    elif change == "edit":
        async with session() as db, db.begin():
            target = await db.get(XTarget, original["id"])
            target.at_all = True
    elif change == "replace":
        # 同一主键和用户名被复用，保留相同更新时间以单独验证创建时间。
        async with session() as db, db.begin():
            target = await db.get(XTarget, original["id"])
            await db.delete(target)
            await db.flush()
            db.add(
                XTarget(
                    id=target.id,
                    username=target.username,
                    name=target.name,
                    created_at=target.created_at + timedelta(seconds=1),
                    updated_at=target.updated_at,
                )
            )

    before = (await client.get(url)).json()
    await x_profile_jobs.pop()
    lookup.assert_awaited_once_with("alice")
    after = (await client.get(url)).json()
    if change == "unchanged":
        assert (after["name"], after["x_user_id"]) == ("Manual", "42")
        assert after["updated_at"] != original["updated_at"]
    else:
        assert after == before
    if change == "rename":
        assert (after["username"], after["name"], after["x_user_id"]) == (
            "bob",
            "Bob",
            "77",
        )
        assert (await cfg.load()).x_user_ids == {"bob": "77"}


async def test_x_list_profile_fill_checks_account_before_filling_missing_name(
    target_api, x_profile_jobs, monkeypatch
):
    client, session, _ = target_api
    profiles = {
        "alice": XUser("42", "Alice", "Alice Smith"),
        "bob": XUser("77", "other", "Other account"),
        "eve": XUser("99", "eve", "New holder"),
    }
    monkeypatch.setattr(
        target_metadata, "resolve_x_user", AsyncMock(side_effect=profiles.get)
    )
    async with session() as db, db.begin():
        db.add_all(
            [
                XTarget(username="alice", user_id="42"),
                XTarget(username="bob", user_id="77"),
                XTarget(username="eve", user_id="88"),
            ]
        )
    await client.get("/x-targets")
    await x_profile_jobs.pop()
    async with session() as db:
        rows = await db.scalars(select(XTarget))
        assert {row.username: (row.name, row.user_id) for row in rows} == {
            "alice": ("Alice Smith", "42"),
            "bob": (None, "77"),
            "eve": (None, "88"),
        }


async def _pending(store, room, *groups):
    result = await store.enqueue(
        PushEnqueueRequest(
            "bilibili",
            "live_monitor",
            "live_start",
            room,
            "start",
            "live_recovery",
            [PlannedTarget("group", group) for group in groups],
        )
    )
    return result.item_id


async def _subscription(session, key):
    async with session() as db:
        return await db.get(PushSubscriptionState, ("live_monitor", key))


async def test_room_validation_and_conflicts_precede_metadata(target_api, monkeypatch):
    client, _, cfg = target_api
    url = "/live-targets"
    for key in ("00777", "888"):
        response = await client.post(
            url, json={"room_id": key, "name": "room", "group_ids": ["1"]}
        )
        assert response.status_code == 201
    row = response.json()
    lookup = AsyncMock(
        side_effect=AssertionError("invalid input reached metadata lookup")
    )
    monkeypatch.setattr(targets, "resolve_live_target_name", lookup)
    monkeypatch.setattr(targets, "resolve_live_streamer_name", lookup)
    for key, expected in [
        ("７７７", 400),
        ("+777", 400),
        ("7_77", 400),
        ("777.0", 400),
        ("000", 400),
        ("-777", 400),
        ("7 77", 400),
        (777.9, 422),
        ("777", 409),
        ("777".zfill(32), 409),
    ]:
        body = {"room_id": key, "name": "", "group_ids": ["1"]}
        assert (await client.post(url, json=body)).status_code == expected
        patch = await client.patch(
            f"{url}/{row['id']}", params=_revision(row), json=body
        )
        assert patch.status_code == expected
    assert cfg.get_snapshot().live_monitor_mapping == {"00777": ["1"], "888": ["1"]}


async def test_zero_padding_preserves_queue_and_identity_until_real_rename(target_api):
    client, session, _ = target_api
    row = (
        await client.post(
            "/live-targets",
            json={
                "room_id": "00777",
                "name": "room",
                "group_ids": ["01001"],
            },
        )
    ).json()
    url = f"/live-targets/{row['id']}"
    store = PushQueueStore()
    item = await _pending(store, "00777", "1001")
    old = await _subscription(session, "00777")
    for body in ({"room_id": "777"}, {"room_id": "0777", "group_ids": ["1001"]}):
        response = await client.patch(url, params=_revision(row), json=body)
        assert response.status_code == 200
        row = response.json()
        assert row["room_id"] == "00777"
        assert (await store.get_item(item)).status == "pending"
        state = await _subscription(session, "00777")
        assert (state.members, state.joined_at) == (old.members, old.joined_at)
        assert await _subscription(session, body["room_id"]) is None

    response = await client.patch(url, params=_revision(row), json={"room_id": "778"})
    assert response.status_code == 200
    assert (await store.get_item(item)).status == "expired"
    assert (await _subscription(session, "00777")).members == {}
    assert (await _subscription(session, "778")).members != old.members


def _live_target(key, *groups, users=(), enabled=True, at_all=True):
    return LiveTarget(
        room_id=key,
        name="room",
        enabled=enabled,
        at_all=at_all,
        groups=[LiveTargetGroup(group_id=g) for g in groups],
        users=[LiveTargetUser(user_id=u) for u in users],
    )


async def test_legacy_room_snapshot_unions_only_valid_enabled_aliases(target_api):
    _, session, cfg = target_api
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("0777", "999", enabled=False),
                _live_target("00777", "01001", users=["02001"]),
                _live_target(
                    "777", "1001", "1002", users=["2001", "openid-A"], at_all=False
                ),
                _live_target("888", users=["2003"], at_all=False),
                _live_target("0888", "1003"),
                _live_target("７７７", "1004"),
                _live_target("7_77", "1005"),
                _live_target("000", "1006"),
            ]
        )
        db.add_all(
            LiveMonitorState(room_id=key) for key in ("00777", "777", "7_77", "0777")
        )
    snapshot = await cfg.load()
    assert snapshot.live_monitor_mapping == {"00777": ["1001", "1002"], "888": ["1003"]}
    assert snapshot.live_monitor_user_mapping == {
        "00777": ["2001", "openid-A"],
        "888": ["2003"],
    }
    assert snapshot.live_at_all == {"00777": False, "888": True}
    async with session() as db:
        assert set(await db.scalars(select(LiveMonitorState.room_id))) == {
            "00777",
            "777",
            "7_77",
        }


async def test_alias_activation_and_edit_keep_distinct_subscription_histories(
    target_api,
):
    client, session, cfg = target_api
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("00777", "1001", enabled=False),
                _live_target("777", "1001", "1002"),
                _live_target("0777", "1004", enabled=False),
            ]
        )
    store = PushQueueStore()
    item = await _pending(store, "777", "1001", "1002")
    rows = {r["room_id"]: r for r in (await client.get("/live-targets")).json()}
    for key, change in (
        ("00777", {"enabled": True, "room_id": "777"}),
        ("777", {"group_ids": ["1003"], "user_ids": ["00400"]}),
    ):
        row = rows[key]
        result = await client.patch(
            f"/live-targets/{row['id']}", params=_revision(row), json=change
        )
        assert result.status_code == 200
    snapshot = cfg.get_snapshot()
    assert snapshot.live_monitor_mapping == {"00777": ["1001", "1003"]}
    assert snapshot.live_monitor_user_mapping == {"00777": ["400"]}
    assert await _subscription(session, "0777") is None
    for key in ("00777", "777"):
        state = await _subscription(session, key)
        assert set(state.members) == {"group:1001", "group:1003", "user:400"}
        assert bool(state.members["group:1001"]) == (key == "00777")
        assert state.members["group:1003"] and state.members["user:400"]
    assert {t.target_id: t.status for t in (await store.get_item(item)).targets} == {
        "1001": "pending",
        "1002": "unsubscribed",
    }


@pytest.mark.parametrize("action", ["delete", "disable", "rename"])
async def test_alias_retirement_respects_other_active_subscriptions(target_api, action):
    client, session, cfg = target_api
    async with session() as db, db.begin():
        db.add_all(
            [_live_target("00777", "1001", "1002"), _live_target("777", "1001", "1003")]
        )
        for key in ("00777", "777"):
            db.add(
                PushSubscriptionState(
                    source_plugin="live_monitor",
                    source_key=key,
                    members={
                        f"group:{g}": f"{key}-{g}" for g in ("1001", "1002", "1003")
                    },
                )
            )
    store = PushQueueStore()
    plans = {
        key: await _pending(store, key, "1001", "1002", "1003")
        for key in ("00777", "777")
    }
    rows = {r["room_id"]: r for r in (await client.get("/live-targets")).json()}
    first, peer = rows["00777"], rows["777"]
    url = f"/live-targets/{first['id']}"
    if action == "delete":
        assert (await client.delete(url, params=_revision(first))).status_code == 204
    else:
        change = {"enabled": False} if action == "disable" else {"room_id": "778"}
        assert (
            await client.patch(url, params=_revision(first), json=change)
        ).status_code == 200
    assert cfg.get_snapshot().live_monitor_mapping["777"] == ["1001", "1003"]
    for key, item in plans.items():
        assert (await _subscription(session, key)).members == {
            "group:1001": f"{key}-1001",
            "group:1003": f"{key}-1003",
        }
        assert {
            t.target_id: t.status for t in (await store.get_item(item)).targets
        } == {
            "1001": "pending",
            "1002": "unsubscribed",
            "1003": "pending",
        }

    url = f"/live-targets/{peer['id']}"
    for groups in (["1003"], ["1001", "1003"]):
        response = await client.patch(
            url, params=_revision(peer), json={"group_ids": groups}
        )
        assert response.status_code == 200
        peer = response.json()
    assert (await _subscription(session, "00777")).members == {
        "group:1003": "00777-1003"
    }
    active = await _subscription(session, "777")
    assert active.members["group:1001"] != "777-1001"
    assert "group:1001" in active.joined_at
    for item in plans.values():
        assert {
            t.target_id
            for t in (await store.get_item(item)).targets
            if t.status == "pending"
        } == {"1003"}


@pytest.mark.parametrize(
    "kind,field,model", [("dynamic", "uid", DynamicTarget), ("x", "username", XTarget)]
)
async def test_create_concurrent_unique_violation_is_conflict(
    target_api, monkeypatch, kind, field, model
):
    client, session, _ = target_api
    url = f"/{kind}-targets"
    resolve = AsyncMock(return_value=("name", "42") if kind == "x" else "name")
    monkeypatch.setattr(targets, f"resolve_{kind}_target_name", resolve)
    flush = AsyncSession.flush
    ready = asyncio.Barrier(2)

    async def race_insert(db, *args, **kwargs):
        # 两个事务都完成了最后一次查重后再 INSERT，强制覆盖唯一约束竞争。
        if any(isinstance(obj, model) for obj in db.new):
            await asyncio.wait_for(ready.wait(), 3)
        return await flush(db, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "flush", race_insert)
    responses = await asyncio.gather(
        *(
            client.post(url, json={field: "101", "group_ids": [group]})
            for group in ("1001", "1002")
        )
    )
    winner, conflict = sorted(responses, key=lambda r: r.status_code)
    assert (winner.status_code, conflict.status_code) == (201, 409)
    again = await client.post(url, json={field: "101", "group_ids": ["1003"]})
    assert again.status_code == 409 and again.json() == conflict.json()
    async with session() as db:
        state = await db.get(PushSubscriptionState, (f"{kind}_monitor", "101"))
        assert list(state.members) == ["group:" + winner.json()["group_ids"][0]]


async def test_unrelated_integrity_error_rolls_back_creation(target_api, monkeypatch):
    client, session, _ = target_api
    failure = IntegrityError("subscription", {}, ValueError())
    monkeypatch.setattr(targets, "update_subscriptions", AsyncMock(side_effect=failure))
    with pytest.raises(IntegrityError):
        await client.post(
            "/dynamic-targets", json={"uid": "1", "name": "name", "group_ids": ["1"]}
        )
    async with session() as db:
        assert await db.scalar(select(DynamicTarget.id)) is None


@pytest.mark.parametrize("running", [False, True])
async def test_reactivated_alias_inherits_only_continuous_starts(target_api, running):
    client, session, cfg = target_api
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    joined = (start - timedelta(minutes=1)).isoformat()
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("0777", "1001", enabled=False),
                _live_target("777", "1002", users=["1002"]),
                PushSubscriptionState(
                    source_plugin="live_monitor", source_key="0777", members={}
                ),
                PushSubscriptionState(
                    source_plugin="live_monitor",
                    source_key="777",
                    members={"group:1002": "", "user:1002": "existing"},
                    joined_at={"user:1002": joined},
                ),
            ]
        )
        if running:
            db.add(
                LiveMonitorState(
                    room_id="777",
                    previous_status="LIVE",
                    start_time=int(start.timestamp()),
                )
            )
    row = next(
        r for r in (await client.get("/live-targets")).json() if r["room_id"] == "0777"
    )
    result = await client.patch(
        f"/live-targets/{row['id']}", params=_revision(row), json={"enabled": True}
    )
    assert result.status_code == 200
    active = "777" if running else "0777"
    assert cfg.get_snapshot().live_monitor_mapping == {active: ["1001", "1002"]}
    for key in ("0777", "777"):
        state = await _subscription(session, key)
        assert state.joined_at["user:1002"] == joined
        assert "group:1002" not in state.joined_at
        assert "group:1001" in state.joined_at
        scope = await capture_subscriptions(
            "live_monitor", key, ["1001", "1002"], ["1002"], event_time=start
        )
        assert set(scope) == {"group:1002", "user:1002"}
    assert (await _subscription(session, "777")).members["user:1002"] == "existing"


async def test_retired_polling_key_only_survives_while_room_remains_enabled(target_api):
    client, session, cfg = target_api
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("0777", "1001"),
                _live_target("777", "1002"),
                LiveMonitorState(room_id="777", previous_status="LIVE", start_time=123),
            ]
        )
    assert (await cfg.load()).live_monitor_mapping == {"777": ["1001", "1002"]}
    rows = {r["room_id"]: r for r in (await client.get("/live-targets")).json()}

    async def remove(row):
        assert (
            await client.delete(f"/live-targets/{row['id']}", params=_revision(row))
        ).status_code == 204

    await remove(rows["777"])
    assert cfg.get_snapshot().live_monitor_mapping == {"777": ["1001"]}
    row = rows["0777"]
    added = await client.patch(
        f"/live-targets/{row['id']}",
        params=_revision(row),
        json={"group_ids": ["1003"]},
    )
    assert added.status_code == 200
    assert cfg.get_snapshot().live_monitor_mapping == {"777": ["1003"]}
    assert set((await _subscription(session, "777")).members) == {"group:1003"}
    await remove(added.json())
    assert cfg.get_snapshot().live_monitor_mapping == {}
    async with session() as db:
        assert await db.get(LiveMonitorState, "777") is None
    assert (await _subscription(session, "777")).members == {}


@pytest.mark.parametrize("overlap", [False, True])
async def test_alias_manual_release_preserves_per_source_receipts(
    isolated_push_db, overlap
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        for key, group in (("00777", "1001"), ("777", "1002")):
            db.add(_live_target(key, group))
            db.add(
                PushSubscriptionState(
                    source_plugin="live_monitor",
                    source_key=key,
                    members={f"group:{g}": f"{key}-{g}" for g in ("1001", "1002")},
                )
            )
    first = await _pending(store, "777", "1002")
    second = await _pending(store, "00777", "1002" if overlap else "1001")
    accepted, _ = await store.claim_for_release([first, second], batch_id=11)
    assert set(accepted) == {first, second}
    for item_id in accepted:
        item = await store.get_item(item_id)
        async with session() as db:
            assert await route_live_item(db, item) is not overlap
        if not overlap:
            assert item.source_key == "00777"
            await store.mark_target_outcome(
                item_id, "group", item.targets[0].target_id, status="sent", batch_id=11
            )
        await store.finalize_item_after_attempt(item_id, batch_id=11)
    old = await store.get_item(first)
    assert old.source_key == "777" and old.targets[0].subscription_id == "777-1002"
    if overlap:
        assert old.status == "pending" and old.targets[0].status == "pending"
        assert (await store.get_item(second)).status == "pending"
        return
    assert old.status == "completed"
    dedupe = "bilibili:live_start:00777:start"
    async with session() as db, db.begin():
        merged = await store.get_by_dedupe_key(dedupe, session=db)
        assert {
            t.target_id: t.subscription_id for t in merged.targets if t.status == "sent"
        } == {
            "1001": "00777-1001",
            "1002": "00777-1002",
        }
        assert not db.dirty and not db.new
        # 原来源退订后再加入，历史回执不能归到新订阅。
        scope = await db.get(PushSubscriptionState, ("live_monitor", "777"))
        scope.members = {"group:1002": "rejoined"}
    merged = await store.get_by_dedupe_key(dedupe)
    assert [t.target_id for t in merged.targets] == ["1001"]
    assert (await store.get_item(first)).targets[0].subscription_id == "777-1002"


async def test_alias_plan_conflict_only_holds_the_duplicate_recipient(target_api):
    _, session, _ = target_api
    async with session() as db, db.begin():
        db.add_all([_live_target("00777", "1001"), _live_target("777", "1001", "1002")])
    store = PushQueueStore()
    first = await _pending(store, "00777", "1001")
    await store.mark_target_outcome(first, "group", "1001", status="sent")
    second = await _pending(store, "777", "1001", "1002")
    await store.claim_for_release([second], batch_id=11)
    projected = await store.get_item(second)
    async with session() as db:
        assert await route_live_item(db, projected)
    assert [t.target_id for t in projected.targets] == ["1002"]
    assert {t.target_id for t in (await store.get_item(second)).targets} == {
        "1001",
        "1002",
    }


async def test_unknown_legacy_receipt_cannot_prove_a_new_alias_subscription(target_api):
    _, session, _ = target_api
    async with session() as db, db.begin():
        db.add(_live_target("777", "1001"))
        db.add(
            PushSubscriptionState(
                source_plugin="live_monitor",
                source_key="777",
                members={"group:1001": "new"},
            )
        )
    store = PushQueueStore()
    original = await _pending(store, "0777", "1001")
    await store.mark_target_outcome(original, "group", "1001", status="sent")
    projected = await store.get_by_dedupe_key("bilibili:live_start:777:start")
    assert not projected.targets
    assert (await store.get_item(original)).targets[0].status == "sent"


@pytest.mark.parametrize("legacy_time", [123, 124])
async def test_live_load_preserves_same_session_alias_approvals_once(
    isolated_push_db, legacy_time
):
    session, _ = isolated_push_db
    async with session() as db, db.begin():
        db.add_all(
            [
                _live_target("0777", "1001", "1002"),
                _live_target("777", "1002", "1003", "1004"),
                _live_target("0888", "999"),
                LiveMonitorState(room_id="0888", pending_notifications="invalid"),
                LiveMonitorState(
                    room_id="0777",
                    start_time=legacy_time,
                    pending_notifications=json.dumps(
                        {
                            "session_id": f"0777:{legacy_time}",
                            "start_delivery_recorded": True,
                            "start_delivered_groups": ["01002"],
                            "pending_start": True,
                            "pending_start_groups": ["01001"],
                        }
                    ),
                ),
                LiveMonitorState(
                    room_id="777",
                    start_time=123,
                    pending_notifications=json.dumps(
                        {
                            "pending_start": True,
                            "pending_start_groups": ["1002", "1003"],
                        }
                    ),
                ),
            ]
        )
    for attempt in range(2):
        async with session() as db, db.begin():
            rows = {
                r.room_id: r
                for r in await db.scalars(
                    select(LiveMonitorState).where(live_state_scope(["777"]))
                )
            }
            await merge_live_states(db, rows, ["777"])
            data = json.loads(rows["777"].pending_notifications)
            if attempt:
                assert not data.get("pending_start")
            else:
                assert set(data["pending_start_groups"]) == (
                    {"1001", "1003"} if legacy_time == 123 else {"1002", "1003"}
                )
                data.pop("pending_start")
                data.pop("pending_start_groups")
                rows["777"].pending_notifications = json.dumps(data)


@pytest.mark.parametrize("clean_first", [True, False])
async def test_alias_blocks_duplicate_through_cleanup_until_resolved(
    isolated_push_db, clean_first
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    async with session() as db, db.begin():
        db.add_all([_live_target("777", "1001"), _live_target("0777", "1001")])

    async def plan(room):
        return (
            await store.enqueue(
                PushEnqueueRequest(
                    "bilibili",
                    "live_monitor",
                    "live_end",
                    room,
                    f"{room}:123",
                    "live_recovery",
                    [PlannedTarget("group", "1001")],
                )
            )
        ).item_id

    first = await plan("777")
    await store.mark_target_outcome(first, "group", "1001", status="sent")
    await store.finalize_item_after_attempt(first)
    now = datetime.now(timezone.utc) + timedelta(days=31)
    assert (await store.cleanup_terminal_items(now=now - timedelta(days=2)))[0] == 0
    if clean_first:
        assert (await store.cleanup_terminal_items(now=now))[0] == 1
        # No session snapshot remains to prove delivery. The compact receipt
        # alone must prevent re-entry under a different spelling.
        assert not await plan("0777")
        assert not await store.count_pending()
        return
    other = await plan("0777")
    assert (await store.cleanup_terminal_items(now=now))[0] == 0
    await store.claim_for_release([other], batch_id=11)
    async with session() as db:
        assert not await route_live_item(db, await store.get_item(other))
    await store.finalize_item_after_attempt(other, batch_id=11)
    await store.ignore_items([other])
    assert (await store.cleanup_terminal_items(now=now))[0] == 2


@pytest.mark.parametrize("key", ["01001", "1001"])
def test_payload_pin_preserves_origin_after_recipient_normalization(key):
    state = DynamicMonitorState(uid="88", pinned_dynamic_id=5, pinned_queue_item_id=7)
    item = PushQueueItem(
        id=7,
        event_type="pinned",
        source_plugin="dynamic_monitor",
        source_key="88",
        event_id="5",
        payload_json=json.dumps(
            {
                "previous_pinned_id": 4,
                "pin_origins": {f"group:{key}": 3},
            }
        ),
        targets=[
            PushQueueTarget(
                target_type="group",
                target_id="1001",
                subscription_id="",
                status="skipped",
                part_progress=0,
            )
        ],
    )
    assert pin_origins_with_receipts(state, item) == {"group:1001": ["", 3]}
