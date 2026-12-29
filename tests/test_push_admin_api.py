"""Tests for PR 3 (#459): unified push management REST API, permissions, counts, and settings."""

from __future__ import annotations

import ast
import asyncio
import secrets
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path

import httpx
import pytest
from push_collection import stage_collected
from push_test_database import initialize_push_database
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from admin import deps as admin_deps  # noqa: E402
from admin.app import create_app  # noqa: E402
from admin.auth.jwt import create_access_token  # noqa: E402
from shared.config import service as config_service_mod  # noqa: E402
from shared.config.service import ConfigService  # noqa: E402
from shared.db.base import Model  # noqa: E402
from shared.db.models import User  # noqa: E402
from shared.push import (  # noqa: E402
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    QUEUE_STATUS_PENDING,
    REASON_OFFLINE_BACKLOG,
    ChannelAvailabilityService,
    DeliveryRecordInput,
    PlannedTarget,
    PreparedPushMessage,
    PushDispatcher,
    PushEnqueueRequest,
    PushQueueStore,
    ReleaseValidationResult,
    TargetRateLimiter,
    TargetSendResult,
    set_channel_availability_service,
    set_push_dispatcher,
    set_target_rate_limiter,
)
from shared.push import channel_state as channel_state_mod  # noqa: E402
from shared.push import dispatcher as dispatcher_mod  # noqa: E402
from shared.push import queue_store as queue_store_mod  # noqa: E402

_test_app = cache(create_app)


class _SimpleHandler:
    def __init__(self, active_groups: dict[str, set[str]], *, delay: float = 0.0):
        self.active_groups = active_groups
        self.delay = delay
        self.sent: list[tuple[str, str]] = []

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        return set(self.active_groups.get(source_key, set())), set()

    async def validate_before_release(self, item) -> ReleaseValidationResult:
        return ReleaseValidationResult(status="valid")

    async def prepare_message(self, item, *, at_all: bool) -> PreparedPushMessage:
        return PreparedPushMessage(
            payload={"event_id": item.event_id},
            total_parts_by_channel={CHANNEL_ONEBOT: 1, CHANNEL_OFFICIAL_QQ: 1},
        )

    async def send_to_target(
        self,
        item,
        prepared,
        target,
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent,
        can_send,
    ) -> TargetSendResult:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        total = prepared.total_parts_by_channel[target.channel] + int(
            at_all and target.channel in prepared.at_all_prefix_channels
        )
        for index in range(effective_start, total):
            if not await can_send.before_part() or not can_send.take_permit():
                return TargetSendResult(
                    success=False,
                    error="已中止",
                    actually_attempted=index > effective_start,
                )
            await on_part_sent(index + 1)
        self.sent.append((item.event_id, target.target_id))
        return TargetSendResult(success=True, part_progress=total, total_parts=total)


@pytest.fixture
async def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig):
    db_file = tmp_path / "push_api_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    await initialize_push_database(engine, db_file, Model.metadata, pytestconfig)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _get_session():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(admin_deps, "get_session", _get_session)
    monkeypatch.setattr(config_service_mod, "get_session", _get_session)
    monkeypatch.setattr(channel_state_mod, "get_session", _get_session)
    monkeypatch.setattr(queue_store_mod, "get_session", _get_session)
    monkeypatch.setattr(dispatcher_mod, "get_session", _get_session)

    cfg = ConfigService()
    await cfg.load()
    monkeypatch.setattr(ConfigService, "_instance", cfg)
    monkeypatch.setattr(config_service_mod, "get_config_service", lambda: cfg)

    ch_svc = ChannelAvailabilityService()
    await ch_svc.record_process_startup()
    await ch_svc.record_channel_connected(CHANNEL_ONEBOT)
    await ch_svc.record_channel_connected(CHANNEL_OFFICIAL_QQ)

    limiter = TargetRateLimiter()
    store = PushQueueStore()
    dispatcher = PushDispatcher(
        store=store, rate_limiter=limiter, channel_service=ch_svc
    )
    ch_svc.register_disconnect_callback(dispatcher.on_channel_disconnected)

    set_channel_availability_service(ch_svc)
    set_target_rate_limiter(limiter)
    set_push_dispatcher(dispatcher)

    # These accounts only exercise token binding, never password login.
    admin_hash = secrets.token_hex(32)
    user_hash = secrets.token_hex(32)
    async with _get_session() as session:
        async with session.begin():
            session.add(User(username="admin", password_hash=admin_hash, is_admin=True))
            session.add(
                User(username="viewer", password_hash=user_hash, is_admin=False)
            )

    admin_token = create_access_token("admin", password_hash=admin_hash)
    viewer_token = create_access_token("viewer", password_hash=user_hash)

    app = _test_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        yield {
            "client": client,
            "admin_headers": {"Authorization": f"Bearer {admin_token}"},
            "viewer_headers": {"Authorization": f"Bearer {viewer_token}"},
            "store": store,
            "dispatcher": dispatcher,
            "ch_svc": ch_svc,
            "cfg": cfg,
        }

    await dispatcher.shutdown()
    set_channel_availability_service(None)
    set_target_rate_limiter(None)
    set_push_dispatcher(None)
    await engine.dispose()


def test_admin_push_modules_respect_plugin_import_boundary() -> None:
    """admin/api/v1/push.py and admin/schemas/push.py must never directly import plugins.*."""
    root = Path(__file__).resolve().parents[1]
    for rel in ("admin/api/v1/push.py", "admin/schemas/push.py"):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("plugins")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("plugins")


async def test_permissions_and_forbid_custom_recipients(api_env) -> None:
    """Non-admin users receive 403; requests attempting to pass recipients are rejected."""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    viewer_headers = api_env["viewer_headers"]

    # Unauthenticated -> 401
    assert (await client.get("/api/v1/push/summary")).status_code == 401
    # Non-admin -> 403 across endpoints
    assert (
        await client.get("/api/v1/push/summary", headers=viewer_headers)
    ).status_code == 403
    assert (
        await client.get("/api/v1/push/queue", headers=viewer_headers)
    ).status_code == 403
    assert (
        await client.post(
            "/api/v1/push/queue/release",
            headers=viewer_headers,
            json={"items": [{"id": 1, "version": 1}]},
        )
    ).status_code == 403
    assert (
        await client.patch(
            "/api/v1/push/settings",
            headers=viewer_headers,
            json={"push_target_interval_seconds": 20},
        )
    ).status_code == 403

    # Attempting to override recipients is strictly rejected (422, extra='forbid').
    bad_release = await client.post(
        "/api/v1/push/queue/release",
        headers=admin_headers,
        json={
            "items": [{"id": 1, "version": 1}],
            "groups": ["99999"],
            "target_ids": ["99999"],
        },
    )
    assert bad_release.status_code == 422


async def test_summary_and_queue_count_consistency_release_ignore_abort(
    api_env,
) -> None:
    """1 dynamic (3 groups) + 1 tweet == 2; release 1 & ignore 1 == 0; abort returns to count."""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    store: PushQueueStore = api_env["store"]
    dispatcher: PushDispatcher = api_env["dispatcher"]
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    dyn_out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="1001",
            source_name="UP主甲",
            event_id="d1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            summary="动态一正文",
            source_url="https://t.bilibili.com/d1",
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="10002"),
                PlannedTarget(target_type="group", target_id="10003"),
            ],
        )
    )
    tw_out = await store.enqueue(
        PushEnqueueRequest(
            platform="x",
            source_plugin="x_monitor",
            event_type=EVENT_TYPE_TWEET,
            source_key="alice",
            source_name="Alice",
            event_id="t1",
            event_time=base + timedelta(minutes=10),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            summary="推文一正文",
            source_url="https://x.com/alice/status/t1",
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    # Summary pending_count == 2 and matches unfiltered queue total!
    summary = (await client.get("/api/v1/push/summary", headers=admin_headers)).json()
    assert summary["pending_count"] == 2
    assert summary["by_platform"] == {"bilibili": 1, "x": 1}

    queue_all = (await client.get("/api/v1/push/queue", headers=admin_headers)).json()
    assert queue_all["total"] == 2
    assert queue_all["pending_total"] == 2
    assert queue_all["items"][0]["target_counts"]["total"] == 3

    # Category & search filter counts match accurately.
    queue_bili = (
        await client.get(
            "/api/v1/push/queue",
            headers=admin_headers,
            params={"category": "bilibili_dynamic", "q": "UP主甲"},
        )
    ).json()
    assert queue_bili["total"] == 1
    assert queue_bili["pending_total"] == 2
    assert queue_bili["items"][0]["id"] == dyn_out.item_id

    # Detail endpoint returns full item & targets.
    detail = (
        await client.get(f"/api/v1/push/queue/{dyn_out.item_id}", headers=admin_headers)
    ).json()
    assert len(detail["targets"]) == 3

    # Register fast handler for dynamic & release dyn_out + ignore tw_out -> count becomes 0!
    handler = _SimpleHandler({"1001": {"10001", "10002", "10003"}})
    dispatcher.register_handler("dynamic_monitor", handler)

    rel_resp = (
        await client.post(
            "/api/v1/push/queue/release",
            headers=admin_headers,
            json={"items": [{"id": dyn_out.item_id, "version": 1}]},
        )
    ).json()
    assert rel_resp["accepted_ids"] == [dyn_out.item_id]
    assert rel_resp["at_all"] is False
    assert rel_resp["batch"] is not None
    await dispatcher.wait_for_batch(rel_resp["batch"]["id"])

    ign_resp = (
        await client.post(
            "/api/v1/push/queue/ignore",
            headers=admin_headers,
            json={
                "items": [{"id": tw_out.item_id, "version": 1}],
                "reason": "过时忽略",
            },
        )
    ).json()
    assert ign_resp["ignored_ids"] == [tw_out.item_id]
    assert ign_resp["results"][0]["current_status"] == "ignored"

    summary_after = (
        await client.get("/api/v1/push/summary", headers=admin_headers)
    ).json()
    assert summary_after["pending_count"] == 0

    # Records distinguish manual release vs ignore.
    records = (await client.get("/api/v1/push/records", headers=admin_headers)).json()
    assert records["total"] == 2
    outcomes = {r["outcome"] for r in records["items"]}
    assert outcomes == {"success", "ignored"}


async def test_concurrent_admin_actions_and_abort_plus_offline_channel(api_env) -> None:
    """Concurrent release/ignore commits once; abort returns items to pending; offline channel never fakes success."""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    store: PushQueueStore = api_env["store"]
    dispatcher: PushDispatcher = api_env["dispatcher"]
    ch_svc: ChannelAvailabilityService = api_env["ch_svc"]
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    # Concurrent ignore on same item -> only one succeeds!
    o1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="2001",
            event_id="c1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    resp_a, resp_b = await asyncio.gather(
        client.post(
            "/api/v1/push/queue/ignore",
            headers=admin_headers,
            json={"items": [{"id": o1.item_id, "version": 1}]},
        ),
        client.post(
            "/api/v1/push/queue/ignore",
            headers=admin_headers,
            json={"items": [{"id": o1.item_id, "version": 1}]},
        ),
    )
    ignored_counts = len(resp_a.json()["ignored_ids"]) + len(
        resp_b.json()["ignored_ids"]
    )
    assert ignored_counts == 1

    # Offline channel test: disconnect OneBot, release item -> must NOT report success!
    o2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="live_monitor",
            event_type=EVENT_TYPE_LIVE_START,
            source_key="900",
            event_id="900:100",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    dispatcher.register_handler("live_monitor", _SimpleHandler({"900": {"10001"}}))
    await ch_svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)

    rel_off = (
        await client.post(
            "/api/v1/push/queue/release",
            headers=admin_headers,
            json={"items": [{"id": o2.item_id, "version": 1}]},
        )
    ).json()
    assert rel_off["batch"] is None
    assert (
        rel_off["accepted_ids"] == [] and rel_off["results"][0]["status"] == "conflict"
    )

    # No attempt should be recorded when no eligible channel is online.
    summary = (await client.get("/api/v1/push/summary", headers=admin_headers)).json()
    assert summary["pending_count"] == 1
    assert summary["channels"]["onebot"]["available"] is False

    recs = (
        await client.get(
            "/api/v1/push/records",
            headers=admin_headers,
            params={"platform": "bilibili", "category": "bilibili_live"},
        )
    ).json()
    assert recs["total"] == 0

    # Reconnect OneBot, enqueue 2 items with 15s interval, start batch, abort via API!
    await ch_svc.record_channel_connected(CHANNEL_ONEBOT)
    o3 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="live_monitor",
            event_type=EVENT_TYPE_LIVE_START,
            source_key="900",
            event_id="900:200",
            event_time=base + timedelta(minutes=2),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    rel_abort = (
        await client.post(
            "/api/v1/push/queue/release",
            headers=admin_headers,
            json={
                "items": [
                    {
                        "id": o2.item_id,
                        "version": (await store.get_item(o2.item_id)).version,
                    },
                    {"id": o3.item_id, "version": 1},
                ]
            },
        )
    ).json()
    batch_id = rel_abort["batch"]["id"]
    async with asyncio.timeout(5):
        while (await dispatcher.get_batch(batch_id)).completed_items != 1:
            await asyncio.sleep(0.01)

    abort_url = f"/api/v1/push/batches/{batch_id}/abort"
    response = await client.post(abort_url, headers=admin_headers)
    assert response.status_code in (200, 202)
    if response.status_code == 202:
        assert response.json()["batch"]["execution_phase"] == "stopping"
    await asyncio.wait_for(dispatcher.wait_for_batch(batch_id), 5)
    final = await client.post(abort_url, headers=admin_headers)
    assert final.status_code == 200
    abort_resp = final.json()
    assert abort_resp["batch"]["status"] == "aborted"
    assert abort_resp["pending_count"] == 1  # o3 returned to pending!

    item3 = await store.get_item(o3.item_id)
    assert item3 is not None and item3.status == QUEUE_STATUS_PENDING


async def test_push_settings_round_trip_validation_and_no_auto_release(api_env) -> None:
    """Settings save/reload round-trip; invalid interval rejected; saving never releases queue."""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    store: PushQueueStore = api_env["store"]

    # Seed one pending item to verify saving settings does NOT touch queue!
    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="3001",
            event_id="s1",
            event_time=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    initial = (await client.get("/api/v1/push/settings", headers=admin_headers)).json()
    assert initial["push_version"] == initial["push_effective_version"] == 0
    assert initial["push_synced"]
    assert initial["push_effective"] == {
        "push_target_interval_seconds": 15,
        "push_auto_rate_limit_enabled": False,
        "dynamic_online_push_timeout_minutes": 0,
    }

    # Invalid interval 0 and negative timeout rejected.
    assert (
        await client.patch(
            "/api/v1/push/settings",
            headers=admin_headers,
            json={"push_target_interval_seconds": 0},
        )
    ).status_code == 422
    assert (
        await client.patch(
            "/api/v1/push/settings",
            headers=admin_headers,
            json={"dynamic_online_push_timeout_minutes": -1},
        )
    ).status_code == 422

    # Valid update persists, reloads, reads back identically, and keeps pending_count == 1!
    updated = (
        await client.patch(
            "/api/v1/push/settings",
            headers=admin_headers,
            json={
                "push_target_interval_seconds": 25,
                "push_auto_rate_limit_enabled": True,
                "dynamic_online_push_timeout_minutes": 240,
            },
        )
    ).json()
    assert updated["push_synced"] and updated["push_applied"]
    assert updated["push_effective"] == {
        "push_target_interval_seconds": 25,
        "push_auto_rate_limit_enabled": True,
        "dynamic_online_push_timeout_minutes": 240,
    }

    reread = (await client.get("/api/v1/push/settings", headers=admin_headers)).json()
    assert reread["push_applied"] is None
    assert reread["push_version"] == updated["command_version"] == 1
    assert reread == {**updated, "push_applied": None, "command_version": None}
    # Also visible in unified /api/v1/settings!
    all_settings = (await client.get("/api/v1/settings", headers=admin_headers)).json()
    assert all_settings["push_target_interval_seconds"] == 25
    assert all_settings["push_auto_rate_limit_enabled"] is True
    assert all_settings["dynamic_online_push_timeout_minutes"] == 240

    # Pending queue item untouched!
    assert await store.count_pending() == 1


async def test_queue_item_detail_filters_records_in_sql_for_busy_source(
    api_env,
) -> None:
    """Older queue item detail still returns its delivery records even after >20 newer source records."""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    store: PushQueueStore = api_env["store"]
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    target_item = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="busy_uid",
            event_id="older_dyn",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    await store.record_delivery(
        DeliveryRecordInput(
            trigger_mode="manual",
            action="release",
            outcome="failed",
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="busy_uid",
            event_id="older_dyn",
            event_time=base,
            queue_item_id=target_item.item_id,
            reason="首次尝试失败",
        )
    )
    # Write 25 newer records for the exact same source_key to exceed page_size=20.
    for idx in range(25):
        await store.record_delivery(
            DeliveryRecordInput(
                trigger_mode="auto",
                action="auto_push",
                outcome="success",
                platform="bilibili",
                source_plugin="dynamic_monitor",
                event_type=EVENT_TYPE_DYNAMIC,
                source_key="busy_uid",
                event_id=f"newer_dyn_{idx}",
                event_time=base + timedelta(minutes=idx + 1),
            )
        )

    detail_resp = await client.get(
        f"/api/v1/push/queue/{target_item.item_id}", headers=admin_headers
    )
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert len(detail["records"]) == 1
    assert detail["records"][0]["event_id"] == "older_dyn"
    assert detail["records"][0]["reason"] == "首次尝试失败"


async def test_push_api_input_validation_bounds_strict_ints_and_filter_intersection(
    api_env,
) -> None:
    """Validate event_type allowlist, category intersection, time range, int64 bounds, and StrictInt."""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    store: PushQueueStore = api_env["store"]
    base = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="live_monitor",
            event_type=EVENT_TYPE_LIVE_START,
            source_key="900",
            event_id="900:1",
            event_time=base,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )

    # Conflicting category vs event_type / platform must return empty, never bypass category!
    conflict_et = await client.get(
        "/api/v1/push/queue",
        headers=admin_headers,
        params={"category": "bilibili_dynamic", "event_type": "live_start"},
    )
    assert conflict_et.status_code == 200
    assert conflict_et.json()["total"] == 0

    conflict_pf = await client.get(
        "/api/v1/push/queue",
        headers=admin_headers,
        params={"category": "bilibili_live", "platform": "x"},
    )
    assert conflict_pf.status_code == 200
    assert conflict_pf.json()["total"] == 0

    # Unknown event_type rejected with 422.
    bad_et = await client.get(
        "/api/v1/push/queue",
        headers=admin_headers,
        params={"event_type": "bogus_type"},
    )
    assert bad_et.status_code == 422

    # Inverted start_time > end_time rejected with 400.
    for path in ("/api/v1/push/queue", "/api/v1/push/records"):
        inv = await client.get(
            path,
            headers=admin_headers,
            params={
                "start_time": "2026-12-18T12:00:00Z",
                "end_time": "2026-12-18T06:00:00Z",
            },
        )
        assert inv.status_code == 400

    # Int64 overflow and non-positive IDs rejected with 422 (never HTTP 500!).
    assert (
        await client.post(
            "/api/v1/push/queue/release",
            headers=admin_headers,
            json={"items": [{"id": 10**25, "version": 1}]},
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/v1/push/queue/ignore",
            headers=admin_headers,
            json={"items": [{"id": 0, "version": 1}, {"id": -1, "version": 1}]},
        )
    ).status_code == 422
    assert (
        await client.get(
            "/api/v1/push/queue",
            headers=admin_headers,
            params={"page": 10**25},
        )
    ).status_code == 422
    assert (
        await client.get(
            f"/api/v1/push/queue/{10**25}",
            headers=admin_headers,
        )
    ).status_code == 422

    # Boolean values must NOT coerce to 1/0 on integer settings!
    assert (
        await client.patch(
            "/api/v1/push/settings",
            headers=admin_headers,
            json={"push_target_interval_seconds": True},
        )
    ).status_code == 422
    assert (
        await client.patch(
            "/api/v1/settings",
            headers=admin_headers,
            json={"dynamic_online_push_timeout_minutes": False},
        )
    ).status_code == 422


@pytest.mark.asyncio
async def test_records_can_re_release_excludes_terminal_outcomes_after_reopen(
    api_env,
) -> None:
    """同一动态再次置顶后，上一轮的操作与历史记录不能指向新一轮。"""
    client: httpx.AsyncClient = api_env["client"]
    admin_headers = api_env["admin_headers"]
    store: PushQueueStore = api_env["store"]
    t = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
    o = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_PINNED,
            source_key="900",
            event_id="pin_reopen_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    seen = {"id": o.item_id, "version": (await store.get_item(o.item_id)).version}
    await store.expire_item(o.item_id, reason="已被新置顶替代")
    new_cycle = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_PINNED,
            source_key="900",
            event_id="pin_reopen_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        ),
        reopen_terminal=True,
    )
    resp = await client.get("/api/v1/push/records", headers=admin_headers)
    assert resp.status_code == 200
    items = resp.json()["items"]
    expired_rec = next(r for r in items if r["outcome"] == "expired")
    assert expired_rec["queue_item_status"] == "expired"
    assert expired_rec["can_re_release"] is False

    assert new_cycle.item_id != o.item_id
    detail = await client.get(
        f"/api/v1/push/queue/{new_cycle.item_id}", headers=admin_headers
    )
    assert detail.json()["records"] == []
    for action in ("release", "ignore"):
        path = f"/api/v1/push/queue/{action}"
        legacy = await client.post(
            path, headers=admin_headers, json={"item_ids": [o.item_id]}
        )
        assert legacy.status_code == 422
        stale = await client.post(path, headers=admin_headers, json={"items": [seen]})
        assert stale.json()["results"][0]["status"] in ("conflict", "expired")
        changed = await client.post(
            path,
            headers=admin_headers,
            json={"items": [{"id": new_cycle.item_id, "version": 2}]},
        )
        assert changed.json()["results"][0]["status"] == "conflict"
    assert (await store.get_item(new_cycle.item_id)).status == QUEUE_STATUS_PENDING

    mixed = await client.post(
        "/api/v1/push/queue/ignore",
        headers=admin_headers,
        json={
            "items": [
                seen,
                {"id": new_cycle.item_id, "version": detail.json()["version"]},
            ]
        },
    )
    assert mixed.json()["ignored_ids"] == [new_cycle.item_id]
    assert [r["status"] for r in mixed.json()["results"]] == ["conflict", "ignored"]


async def test_manual_confirmation_and_idempotent_replay(api_env):
    store = api_env["store"]
    client = api_env["client"]
    dispatcher = api_env["dispatcher"]
    headers = api_env["admin_headers"]
    handler = _SimpleHandler({"100": {"10001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="22",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "10001", status="uncertain")],
        )
    )
    endpoint = "/api/v1/push/queue/release"
    detail = (
        await client.get(f"/api/v1/push/queue/{out.item_id}", headers=headers)
    ).json()
    assert detail["target_counts"]["uncertain"] == 1
    body = {"items": [{"id": out.item_id, "version": detail["version"]}]}
    assert (await client.post(endpoint, headers=headers, json=body)).json()[
        "batch"
    ] is None
    assert not handler.sent
    body.update(command_id="confirm1", allow_uncertain=True)
    a, b = await asyncio.gather(
        *(client.post(endpoint, headers=headers, json=body) for _ in range(2))
    )
    batch_id = a.json()["batch"]["id"]
    assert b.json()["batch"]["id"] == batch_id
    await dispatcher.wait_for_batch(batch_id)
    assert handler.sent == [("22", "10001")]
    body["at_all"] = True
    assert (await client.post(endpoint, headers=headers, json=body)).status_code == 409


def _target_revision(target):
    return {k: target[k] for k in ("created_at", "updated_at")}


def _claim_request(*targets):
    return PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_DYNAMIC,
        source_key="100",
        event_id="201",
        event_time=datetime.now(timezone.utc),
        enqueue_reason="",
        targets=[PlannedTarget("group", gid) for gid in targets],
    )


async def test_release_requires_displayed_interval_and_replays_original_batch(api_env):
    store, d = api_env["store"], api_env["dispatcher"]
    c, headers = api_env["client"], api_env["admin_headers"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    out = await store.enqueue(_claim_request("10001"))
    endpoint = "/api/v1/push/queue/release"
    body = dict(
        command_id="first",
        expected_interval_seconds=15,
        items=[{"id": out.item_id, "version": 1}],
    )

    async def change_interval(seconds):
        res = await c.patch(
            "/api/v1/push/settings",
            headers=headers,
            json={"push_target_interval_seconds": seconds},
        )
        assert res.status_code == 200

    await change_interval(1)
    conflict = await c.post(endpoint, headers=headers, json=body)
    assert conflict.status_code == 409
    assert conflict.json() == {
        "code": "push_interval_conflict",
        "detail": "同一目标发送间隔已变更，请刷新后重新确认放行",
    }
    assert (
        await c.post(endpoint, headers=headers, json=body)
    ).json() == conflict.json()
    assert (await store.get_item(out.item_id)).version == 1
    assert not handler.sent
    for invalid in (0, 3601, True, "1"):
        response = await c.post(
            endpoint,
            headers=headers,
            json={**body, "expected_interval_seconds": invalid},
        )
        assert response.status_code == 422

    body.update(command_id="reconfirmed", expected_interval_seconds=1)
    batch = (await c.post(endpoint, headers=headers, json=body)).json()["batch"]
    await d.wait_for_batch(batch["id"])
    await change_interval(20)
    replay = (await c.post(endpoint, headers=headers, json=body)).json()
    assert replay["batch"]["id"] == batch["id"]
    assert replay["interval_seconds"] == batch["interval_seconds"] == 1
    body["expected_interval_seconds"] = 20
    assert (await c.post(endpoint, headers=headers, json=body)).status_code == 409
    assert handler.sent == [("201", "10001")]


@pytest.mark.parametrize("change", ["control", "second_channel", "reconnect"])
async def test_between_claim_and_load(api_env, monkeypatch, change):
    store, d, channels = api_env["store"], api_env["dispatcher"], api_env["ch_svc"]
    c, headers = api_env["client"], api_env["admin_headers"]
    out = await store.enqueue(_claim_request("10001"))
    h = _SimpleHandler({"100": {"10001", "OPENID_B"}})
    d.register_handler("dynamic_monitor", h)
    # Pause before the first queue read, after the release transaction commits.
    entered, resume = asyncio.Event(), asyncio.Event()
    read = store.get_item

    async def delayed(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await read(*args, **kwargs)

    shown = (await c.get("/api/v1/push/queue", headers=headers)).json()["items"][0]
    assert [t["target_id"] for t in shown["targets"]] == ["10001"]
    monkeypatch.setattr(store, "get_item", delayed)
    response = (
        await c.post(
            "/api/v1/push/queue/release",
            headers=headers,
            json={"items": [{"id": shown["id"], "version": shown["version"]}]},
        )
    ).json()
    assert response["accepted_ids"] == [out.item_id]
    await asyncio.wait_for(entered.wait(), 3)
    try:
        if change == "second_channel":
            await store.enqueue(_claim_request("OPENID_B"))
        elif change == "reconnect":
            await channels.record_channel_disconnected(
                CHANNEL_ONEBOT, still_connected=False
            )
            await channels.record_channel_connected(
                CHANNEL_ONEBOT, at=datetime(2026, 12, 19, 18, tzinfo=timezone.utc)
            )
    finally:
        resume.set()
    await d.wait_for_batch(response["batch"]["id"])
    sent = [target for event, target in h.sent]
    row = await read(out.item_id)
    if change == "second_channel":
        assert "OPENID_B" not in sent, (sent, row.status)
    elif change == "reconnect":
        assert not sent, (sent, row.status)
    else:
        assert sent == ["10001"] and row.status == "completed"
        return
    assert row.status == "pending"


async def test_removing_then_readding_same_id_does_not_revive_old_plan(api_env):
    store = api_env["store"]
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001", "10002"}})
    d.register_handler("dynamic_monitor", handler)
    out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="22",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "10001"), PlannedTarget("group", "10002")],
        )
    )
    async with d.session() as db, db.begin():
        await store.revoke_removed(db, "dynamic_monitor", "100", {("group", "10002")})
    row = await store.get_item(out.item_id)
    assert row.targets[0].status == "unsubscribed" and row.version > 1
    await d.release_items(
        [row.id], expected_versions={row.id: row.version}, wait_for_completion=True
    )
    assert handler.sent == [("22", "10002")]


@pytest.mark.parametrize("change", ["reconnect", "alter"])
async def test_offline_idempotence(api_env, change):
    c, headers, d, store, ch = [
        api_env[k] for k in ("client", "admin_headers", "dispatcher", "store", "ch_svc")
    ]
    h = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", h)
    out = await store.enqueue(_claim_request("10001"))
    await ch.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    body = dict(command_id="cmd1", items=[{"id": out.item_id, "version": 1}])
    endpoint = "/api/v1/push/queue/release"
    first = await c.post(endpoint, headers=headers, json=body)
    assert first.json()["accepted_ids"] == []
    await ch.record_channel_connected(CHANNEL_ONEBOT)
    if change == "alter":
        body["at_all"] = True
    second = await c.post(endpoint, headers=headers, json=body)
    if second.json().get("batch"):
        await d.wait_for_batch(second.json()["batch"]["id"])
    if change == "alter":
        assert second.status_code == 409
    else:
        assert first.json() == second.json()


@pytest.mark.parametrize("outcome", ["timeout", "ok", "restart"])
async def test_removal_in_flight(api_env, monkeypatch, outcome):
    from types import SimpleNamespace

    from nonebot.adapters.onebot.v11 import Message

    from admin.api.v1 import targets
    from shared.adapter import outbound
    from shared.db.models import DynamicTarget, DynamicTargetGroup

    c, headers, d, store = [
        api_env[k] for k in ("client", "admin_headers", "dispatcher", "store")
    ]
    monkeypatch.setattr(targets, "get_session", dispatcher_mod.get_session)
    async with d.session() as db, db.begin():
        target = DynamicTarget(
            uid="100",
            name="Test",
            enabled=True,
            groups=[DynamicTargetGroup(group_id="10001")],
        )
        db.add(target)
        await db.flush()
        tid = target.id
    h = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", h)
    out = await store.enqueue(_claim_request("10001"))
    sent = []
    enter, resume = asyncio.Event(), asyncio.Event()

    async def bot_send(**kw):
        sent.append(kw["group_id"])
        if len(sent) == 1:
            enter.set()
            await resume.wait()
            if outcome != "ok":
                raise TimeoutError()
        return {"message_id": 123}

    monkeypatch.setattr(
        outbound, "iter_onebot_bots", lambda: [SimpleNamespace(send_group_msg=bot_send)]
    )

    async def send(item, prepared, target, *, can_send, on_part_sent, **kw):
        try:
            await outbound.send_group(
                target.target_id,
                Message("hello"),
                can_send=can_send,
                on_part_sent=on_part_sent,
            )
        except TimeoutError:
            return TargetSendResult(False, error="timeout")
        return TargetSendResult(True, part_progress=1)

    h.send_to_target = send
    first = await d.release_items([out.item_id])
    await asyncio.wait_for(enter.wait(), 2)
    try:
        url = f"/api/v1/dynamic-targets/{tid}"
        target_data = (await c.get(url, headers=headers)).json()
        for enabled in [False, True]:
            res = await c.patch(
                url,
                params=_target_revision(target_data),
                json={"enabled": enabled},
                headers=headers,
            )
            assert res.status_code == 200, res.text
            target_data = res.json()
            if not enabled:
                t = (await store.get_item(out.item_id)).targets[0]
                assert t.status == "unsubscribed"
        if outcome == "restart":
            await store.recover_interrupted_items()
    finally:
        resume.set()
    await d.wait_for_batch(first.batch_id)
    d.rate_limiter.reset()
    current = await store.get_item(out.item_id)
    body = dict(
        items=[{"id": out.item_id, "version": current.version}], allow_uncertain=True
    )
    result = (
        await c.post("/api/v1/push/queue/release", headers=headers, json=body)
    ).json()
    if result.get("batch"):
        await d.wait_for_batch(result["batch"]["id"])
    assert len(sent) == 1


async def test_automatic_expiration_filter(api_env):
    d = api_env["dispatcher"]

    class Replaced(_SimpleHandler):
        async def validate_before_release(self, item):
            return ReleaseValidationResult("expired", reason="置顶已替换")

    h = Replaced({"900": {"10001"}})
    d.register_handler("dynamic_monitor", h)
    request = PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_PINNED,
        source_key="900",
        event_id="203",
        event_time=datetime.now(timezone.utc),
        enqueue_reason="",
        targets=[PlannedTarget("group", "10001")],
    )
    async with d.session() as db, db.begin():
        event = await stage_collected(
            d, request, session=db, auto_targets={("group", "10001")}
        )
    assert event.batch_id
    await d.start_auto(event)
    assert not h.sent

    async def records(mode):
        r = await api_env["client"].get(
            "/api/v1/push/records",
            headers=api_env["admin_headers"],
            params={"trigger_mode": mode},
        )
        assert r.status_code == 200
        return [(i["trigger_mode"], i["action"], i["actor"]) for i in r.json()["items"]]

    auto, manual = await records("auto"), await records("manual")
    assert auto == [("auto", "expire", "system")] and not manual


@pytest.mark.parametrize("replacement_uid", ["1000", "1001"])
async def test_old_edit_cannot_change_recreated_source(
    api_env, monkeypatch, replacement_uid
):
    from admin.api.v1 import targets

    monkeypatch.setattr(targets, "get_session", dispatcher_mod.get_session)
    client, headers = api_env["client"], api_env["admin_headers"]
    url = "/api/v1/dynamic-targets"

    async def create(uid, name, gid):
        response = await client.post(
            url, headers=headers, json={"uid": uid, "name": name, "group_ids": [gid]}
        )
        assert response.status_code == 201
        return response.json()

    original = await create("1000", "before", "20001")
    target_url = f"{url}/{original['id']}"
    params = _target_revision(original)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow_lookup(uid):
        entered.set()
        await finish.wait()
        return "old name"

    monkeypatch.setattr(targets, "resolve_up_name", slow_lookup)
    edit = asyncio.create_task(
        client.patch(
            target_url,
            headers=headers,
            params=params,
            json={"name": "", "group_ids": ["20002"]},
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (
            await client.delete(target_url, headers=headers, params=params)
        ).status_code == 204
        replacement = await create(replacement_uid, "replacement", "20003")
    finally:
        finish.set()
    assert (await edit).status_code in {404, 409}
    current = (await client.get(f"{url}/{replacement['id']}", headers=headers)).json()
    assert current["name"] == "replacement" and current["group_ids"] == ["20003"]


@pytest.mark.parametrize(
    ("kind", "field"), [("dynamic", "uid"), ("live", "room_id"), ("x", "username")]
)
async def test_subscription_writes_require_version_from_displayed_row(
    api_env, monkeypatch, kind, field
):
    from unittest.mock import AsyncMock

    from admin.api.v1 import targets

    monkeypatch.setattr(targets, "get_session", dispatcher_mod.get_session)
    monkeypatch.setattr(
        targets, "resolve_x_target_name", AsyncMock(return_value=("author", "123"))
    )
    client, headers = api_env["client"], api_env["admin_headers"]
    url = f"/api/v1/{kind}-targets"

    async def create(source):
        res = await client.post(
            url,
            headers=headers,
            json={
                field: source,
                "name": "author",
                "group_ids": ["010001", "10001"],
                "user_ids": ["0123", "123", "01openId"],
            },
        )
        assert res.status_code == 201, res.text
        assert res.json()["group_ids"] == ["10001"]
        assert set(res.json()["user_ids"]) == {"123", "01openId"}
        return res.json()

    original = await create("101")
    path = f"{url}/{original['id']}"
    first = _target_revision(original)
    deleted = await client.delete(path, headers=headers, params=first)
    assert deleted.status_code == 204
    replacement = await create("100")
    assert original["id"] == replacement["id"]  # SQLite reuses the last row ID.
    if kind == "dynamic":
        pending = await api_env["store"].enqueue(
            replace(_claim_request("10001"), event_time=datetime.now(timezone.utc))
        )
    for params in ({}, first):
        edited = await client.patch(
            path, headers=headers, params=params, json={"enabled": False}
        )
        assert edited.status_code == 409
        assert (
            await client.delete(path, headers=headers, params=params)
        ).status_code == 409
        if kind == "x":
            assert (
                await client.post(
                    f"{path}/refresh-profile", headers=headers, params=params
                )
            ).status_code == 409
    if kind == "dynamic":
        assert (await api_env["store"].get_item(pending.item_id)).status == "pending"

    current = (await client.get(path, headers=headers)).json()
    assert current[field] == "100" and current["enabled"]
    second = _target_revision(current)
    change = await client.patch(
        path, headers=headers, params=second, json={"group_ids": ["010002", "10002"]}
    )
    assert change.status_code == 200, change.text
    assert change.json()["group_ids"] == ["10002"]
    assert change.json()["updated_at"] != second["updated_at"]
    assert (
        await client.delete(path, headers=headers, params=second)
    ).status_code == 409
    assert (
        await client.delete(
            path, headers=headers, params=_target_revision(change.json())
        )
    ).status_code == 204


async def test_live_room_aliases_and_manual_check_of_user_only_room(
    api_env, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from admin.api.v1 import targets
    from admin.services import monitor_bridge

    monkeypatch.setattr(targets, "get_session", dispatcher_mod.get_session)
    client, headers = api_env["client"], api_env["admin_headers"]
    url = "/api/v1/live-targets"

    async def create(room):
        return await client.post(
            url,
            headers=headers,
            json={"room_id": room, "name": "author", "user_ids": ["0123"]},
        )

    assert (await create("00777")).status_code == 201
    assert (await create("777")).status_code == 409
    manual = AsyncMock(return_value={"checked": ["00777"], "failed": []})
    monitor = SimpleNamespace(is_running=True, run_manual_check=manual)
    monkeypatch.setattr(monitor_bridge, "get_live_monitor_instance", lambda: monitor)
    assert (await monitor_bridge.trigger_live_check())["success"]
    manual.assert_awaited_once_with(["00777"])
    another = (await create("888")).json()
    result = await client.patch(
        f"{url}/{another['id']}",
        headers=headers,
        params=_target_revision(another),
        json={"room_id": "0777"},
    )
    assert result.status_code == 409


async def test_concurrent_live_creation_cannot_split_one_room(api_env, monkeypatch):
    from admin.api.v1 import targets

    start = asyncio.Barrier(2)

    async def resolve(room, name):
        await asyncio.wait_for(start.wait(), 3)
        return name

    monkeypatch.setattr(targets, "get_session", dispatcher_mod.get_session)
    monkeypatch.setattr(targets, "resolve_live_target_name", resolve)
    responses = await asyncio.gather(
        *(
            api_env["client"].post(
                "/api/v1/live-targets",
                headers=api_env["admin_headers"],
                json={"room_id": room, "name": "author", "group_ids": ["10001"]},
            )
            for room in ("777", "00777")
        )
    )
    assert sorted(r.status_code for r in responses) == [201, 409]


async def test_active_batches_cursor_includes_oldest_after_newer_batch_stops(api_env):
    from shared.db.models import PushBatch

    c, headers, dispatcher = (
        api_env["client"],
        api_env["admin_headers"],
        api_env["dispatcher"],
    )
    async with dispatcher.session() as db, db.begin():
        batches = [PushBatch(created_by="admin") for _ in range(101)]
        db.add_all(batches)
        db.add(PushBatch(trigger_mode="auto"))
        await db.flush()
        ids = [b.id for b in batches]

    url = "/api/v1/push/batches"
    params = {"status": "running", "limit": 100}
    first = (await c.get(url, headers=headers, params=params)).json()
    assert [b["id"] for b in first["items"]] == ids[:0:-1]
    assert first["next_before_id"] == ids[1]

    async def abort(batch_id):
        result = await c.post(f"{url}/{batch_id}/abort", headers=headers)
        assert result.json()["batch"]["status"] == "aborted"

    await abort(ids[-1])
    params["before_id"] = first["next_before_id"]
    last = (await c.get(url, headers=headers, params=params)).json()
    assert last["next_before_id"] is None
    assert [b["id"] for b in last["items"]] == ids[:1]
    await abort(last["items"][0]["id"])


async def test_partial_release_and_ignore_report_actual_status(api_env):
    client, headers, dispatcher, store, channels = (
        api_env[k] for k in ("client", "admin_headers", "dispatcher", "store", "ch_svc")
    )
    entered, resume = asyncio.Event(), asyncio.Event()

    class Paused(_SimpleHandler):
        async def prepare_message(self, item, *, at_all):
            entered.set()
            await resume.wait()
            return await super().prepare_message(item, at_all=at_all)

    handler = Paused({"100": {"10001", "OPENID_B"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    await channels.record_channel_disconnected(
        CHANNEL_OFFICIAL_QQ, still_connected=False
    )
    out = await store.enqueue(_claim_request("10001", "OPENID_B"))
    url = "/api/v1/push/queue"

    async def act(action):
        item = await store.get_item(out.item_id)
        r = await client.post(
            f"{url}/{action}",
            headers=headers,
            json={"items": [{"id": item.id, "version": item.version}]},
        )
        assert r.status_code == 200, r.text
        return r.json()

    release = await act("release")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (
            release["results"][0]["current_status"]
            == (await store.get_item(out.item_id)).status
            == "pending"
        )
        ignored = await act("ignore")
        assert (
            ignored["results"][0]["current_status"]
            == (await store.get_item(out.item_id)).status
            == "sending"
        )
        records = (await client.get("/api/v1/push/records", headers=headers)).json()
        row = next(r for r in records["items"] if r["action"] == "ignore")
        assert row["outcome"] == "partial" and not row["can_re_release"]
        assert [t["target_id"] for t in row["targets"]] == ["OPENID_B"]
    finally:
        resume.set()
        await dispatcher.wait_for_batch(release["batch"]["id"])
    assert handler.sent == [("201", "10001")]
