"""Tests for PR 1 (#457): unified push queue, channel recovery, media, and legacy compat."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from push_test_database import initialize_push_database
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_config_service_load_perf import _ensure_real_db_modules

_ensure_real_db_modules()

from shared.db.base import Model  # noqa: E402
from shared.db.models import (  # noqa: E402
    DynamicMonitorState,
    PushBatch,
)
from shared.notify import pending_media  # noqa: E402
from shared.notify.delivery import PendingDelivery  # noqa: E402
from shared.notify.x_delivery import CONFIRMED_TARGET  # noqa: E402
from shared.push import (  # noqa: E402
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    EVENT_TYPE_VIDEO,
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_DEGRADED,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_QUEUED,
    REASON_CHANNEL_OFFLINE,
    REASON_OFFLINE_BACKLOG,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_PENDING,
    TARGET_STATUS_SENT,
    ChannelAvailabilityService,
    PlannedTarget,
    PushEnqueueRequest,
    PushQueueStore,
    build_request_from_legacy_dynamic_entry,
    build_request_from_legacy_x_pending,
    dedupe_key_for,
)
from shared.push import channel_state as channel_state_mod  # noqa: E402
from shared.push import media as push_media_mod  # noqa: E402
from shared.push import queue_store as queue_store_mod  # noqa: E402


class _MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


@pytest.fixture
async def isolated_push_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
):
    """Real isolated SQLite file DB wired into PushQueueStore and ChannelAvailabilityService."""
    db_file = tmp_path / "push_queue_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    await initialize_push_database(engine, db_file, Model.metadata, pytestconfig)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _get_session():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(channel_state_mod, "get_session", _get_session)
    monkeypatch.setattr(queue_store_mod, "get_session", _get_session)
    monkeypatch.setattr(push_media_mod, "PUSH_MEDIA_DIR", tmp_path / "push_media")
    monkeypatch.setattr(pending_media, "PENDING_MEDIA_DIR", tmp_path / "pending_media")
    monkeypatch.setattr(pending_media, "_last_prune", 0.0)

    try:
        svc = ChannelAvailabilityService()
        for channel in [CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ]:
            await svc.record_channel_connected(channel)
        yield _get_session, tmp_path
    finally:
        await engine.dispose()


async def test_dual_channel_independent_recovery_and_partitioning(
    isolated_push_db,
) -> None:
    """OneBot online + Official QQ offline routes ONLY offline channel targets to queue."""
    t_start = datetime(2026, 12, 18, 5, 50, tzinfo=timezone.utc)
    clock = _MutableClock(t_start)
    svc = ChannelAvailabilityService(clock=clock)
    await svc.record_process_startup()

    # 13:50 UTC+8 (05:50 UTC): OneBot online, Official QQ stays offline.
    await svc.record_channel_connected(CHANNEL_ONEBOT)

    # 14:00 UTC+8 (06:00 UTC): new event after OneBot recovery; Official QQ still offline.
    clock.advance(minutes=10)
    event_time = clock.current
    auto_groups, auto_users, queued = svc.partition_targets(
        ["10001", "OPENID_GROUP_AAA"],
        ["20002", "OPENID_USER_BBB"],
        event_time,
    )
    assert auto_groups == ["10001"]
    assert auto_users == ["20002"]
    assert {
        (t.target_type, t.target_id, t.channel, reason) for t, reason in queued
    } == {
        ("group", "OPENID_GROUP_AAA", CHANNEL_OFFICIAL_QQ, REASON_CHANNEL_OFFLINE),
        ("user", "OPENID_USER_BBB", CHANNEL_OFFICIAL_QQ, REASON_CHANNEL_OFFLINE),
    }

    # 18:00 UTC+8 (10:00 UTC): Official QQ finally connects; event from 14:00 is backlog.
    clock.advance(hours=4)
    await svc.record_channel_connected(CHANNEL_OFFICIAL_QQ)

    decision_onebot = svc.decide_for_channel(CHANNEL_ONEBOT, event_time)
    decision_official = svc.decide_for_channel(CHANNEL_OFFICIAL_QQ, event_time)
    assert decision_onebot.action == "auto"
    assert decision_official.action == "queue"
    assert decision_official.reason == REASON_OFFLINE_BACKLOG

    # 18:01 UTC+8: brand new event after Official QQ recovery -> auto on BOTH channels.
    clock.advance(minutes=1)
    fresh_time = clock.current
    assert svc.decide_for_channel(CHANNEL_ONEBOT, fresh_time).action == "auto"
    assert svc.decide_for_channel(CHANNEL_OFFICIAL_QQ, fresh_time).action == "auto"


async def test_channel_restart_crash_resets_recovery_boundary(isolated_push_db) -> None:
    """Unclean restart (without shutdown hook) still establishes new recovered_at on boot."""
    t_1350 = datetime(2026, 12, 18, 5, 50, tzinfo=timezone.utc)
    clock = _MutableClock(t_1350)
    svc1 = ChannelAvailabilityService(clock=clock)
    await svc1.record_process_startup()
    await svc1.record_channel_connected(CHANNEL_ONEBOT)

    # Simulate power loss at 13:50 (no disconnect/shutdown call); reboot at 18:00.
    t_1800 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    clock.current = t_1800
    svc2 = ChannelAvailabilityService(clock=clock)
    await svc2.record_process_startup()
    assert not svc2.is_available(CHANNEL_ONEBOT)
    await svc2.record_channel_connected(CHANNEL_ONEBOT)

    # Multi-bot check: disconnecting one bot while another remains connected keeps channel online.
    await svc2.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=True)
    assert svc2.is_available(CHANNEL_ONEBOT)

    # 14:00 & 17:50 events must be queued; 18:01 event auto-pushes.
    t_1400 = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
    t_1750 = datetime(2026, 12, 18, 9, 50, tzinfo=timezone.utc)
    t_1801 = datetime(2026, 12, 18, 10, 1, tzinfo=timezone.utc)
    assert svc2.decide_for_channel(CHANNEL_ONEBOT, t_1400).action == "queue"
    assert svc2.decide_for_channel(CHANNEL_ONEBOT, t_1750).action == "queue"
    assert svc2.decide_for_channel(CHANNEL_ONEBOT, t_1801).action == "auto"


async def test_unreliable_event_time_always_queued(isolated_push_db) -> None:
    """Items missing reliable publish time are never mistaken for freshly published."""
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    svc = ChannelAvailabilityService(clock=lambda: now)
    await svc.record_process_startup()
    await svc.record_channel_connected(CHANNEL_ONEBOT)

    d1 = svc.decide_for_channel(CHANNEL_ONEBOT, None, event_time_reliable=False)
    d2 = svc.decide_for_channel(
        CHANNEL_ONEBOT, now + timedelta(minutes=1), event_time_reliable=False
    )
    assert d1.action == "queue"
    assert d1.reason == REASON_UNRELIABLE_EVENT_TIME
    assert d2.action == "queue"
    assert d2.reason == REASON_UNRELIABLE_EVENT_TIME


async def test_dedupe_pinned_vs_normal_and_ignore_never_resurrects(
    isolated_push_db,
) -> None:
    """Normal dynamic and pinned change keep separate entries; ignored items stay dead."""
    store = PushQueueStore()
    event_time = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    normal_req = PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_DYNAMIC,
        source_key="12345",
        source_name="测试UP",
        event_id="999001",
        event_time=event_time,
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        summary="普通动态正文",
        source_url="https://t.bilibili.com/999001",
        targets=[
            PlannedTarget(target_type="group", target_id="10001"),
            PlannedTarget(target_type="group", target_id="10002"),
        ],
    )
    pinned_req = PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_PINNED,
        source_key="12345",
        source_name="测试UP",
        event_id="999001",
        event_time=event_time,
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        summary="置顶变更",
        source_url="https://t.bilibili.com/999001",
        targets=[PlannedTarget(target_type="group", target_id="10001")],
    )

    out_normal = await store.enqueue(normal_req)
    out_pinned = await store.enqueue(pinned_req)
    assert out_normal.action == "created"
    assert out_pinned.action == "created"
    assert out_normal.item_id != out_pinned.item_id
    # Normal dynamic has 2 groups, pinned has 1 -> total pending items == 2 (not 3).
    assert await store.count_pending() == 2

    # Repeated polling / delayed pagination for same normal dynamic merges without dupes.
    repeat = await store.enqueue(normal_req)
    assert repeat.action == "merged"
    assert repeat.item_id == out_normal.item_id
    assert repeat.added_targets == 0
    assert await store.count_pending() == 2

    # Video post and normal dynamic share dynamic dedupe namespace.
    assert dedupe_key_for("bilibili", EVENT_TYPE_VIDEO, "12345", "999001") == (
        dedupe_key_for("bilibili", EVENT_TYPE_DYNAMIC, "12345", "999001")
    )

    # Ignore normal dynamic -> pinned stays pending; re-enqueueing normal does NOT resurrect it.
    ignored_ids, results = await store.ignore_items(
        [out_normal.item_id], actor="admin", reason="不需要补发"
    )
    assert ignored_ids == [out_normal.item_id]
    assert results[0].status == "ignored"
    assert await store.count_pending() == 1

    resurrect_attempt = await store.enqueue(normal_req)
    assert resurrect_attempt.action == "ignored"
    assert await store.count_pending() == 1
    row = await store.get_item(out_normal.item_id)
    assert row is not None and row.status == QUEUE_STATUS_IGNORED


async def test_transactional_consistency_with_monitor_cursor_rollback(
    isolated_push_db,
) -> None:
    """Simulated DB failure rolls back BOTH queue enqueue and monitor cursor update."""
    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()

    # Seed existing monitor state at cursor 100.
    async with get_session_fn() as session:
        async with session.begin():
            session.add(
                DynamicMonitorState(
                    uid="42",
                    last_dynamic_id=100,
                    initialized=True,
                    pending_deliveries="[]",
                )
            )

    req = PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_DYNAMIC,
        source_key="42",
        event_id="200",
        event_time=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        targets=[PlannedTarget(target_type="group", target_id="10001")],
    )

    # Simulate failure mid-transaction after enqueue + cursor advance -> both rollback!
    with pytest.raises(RuntimeError, match="disk full"):
        async with get_session_fn() as session:
            async with session.begin():
                await store.enqueue(req, session=session)
                state = await session.get(DynamicMonitorState, "42")
                assert state is not None
                state.last_dynamic_id = 200
                raise RuntimeError("disk full")

    assert await store.count_pending() == 0
    async with get_session_fn() as session:
        state = await session.get(DynamicMonitorState, "42")
        assert state is not None and state.last_dynamic_id == 100

    # Retry succeeds atomically -> queue item created & cursor advanced to 200 (not blocked).
    async with get_session_fn() as session:
        async with session.begin():
            outcome = await store.enqueue(req, session=session)
            state = await session.get(DynamicMonitorState, "42")
            assert state is not None
            state.last_dynamic_id = 200
    assert outcome.action == "created"
    assert await store.count_pending() == 1
    async with get_session_fn() as session:
        state = await session.get(DynamicMonitorState, "42")
        assert state is not None and state.last_dynamic_id == 200


async def test_restart_recovery_and_concurrent_claim_protection(
    isolated_push_db,
) -> None:
    """In-flight queued/sending items revert to pending on restart without losing progress."""
    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()

    out = await store.enqueue(
        PushEnqueueRequest(
            platform="x",
            source_plugin="x_monitor",
            event_type=EVENT_TYPE_TWEET,
            source_key="alice",
            event_id="5001",
            event_time=datetime(2026, 12, 18, 9, 50, tzinfo=timezone.utc),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="OPENID_G1"),
            ],
        )
    )

    async with get_session_fn() as session:
        async with session.begin():
            batch = PushBatch(status="running", created_by="admin", total_items=1)
            session.add(batch)
            await session.flush()
            batch_id = batch.id

    accepted1, res1 = await store.claim_for_release([out.item_id], batch_id=batch_id)
    accepted2, res2 = await store.claim_for_release([out.item_id], batch_id=batch_id)
    assert accepted1 == [out.item_id]
    assert res1[0].status == "accepted"
    assert accepted2 == []
    assert res2[0].status == "conflict"
    assert res2[0].current_status == QUEUE_STATUS_QUEUED
    # Claimed (queued) item is excluded from awaiting-decision count!
    assert await store.count_pending() == 0

    # Mark target 1 sent and target 2 at part_progress=2 before simulated crash/restart.
    assert await store.mark_sending(out.item_id, batch_id=batch_id)
    await store.mark_target_outcome(
        out.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )
    await store.update_target_progress(
        out.item_id, "group", "OPENID_G1", part_progress=2, total_parts=3
    )

    reverted, aborted_batches = await store.recover_interrupted_items()
    assert reverted == 1
    assert aborted_batches == 1
    assert await store.count_pending() == 1

    restored = await store.get_item(out.item_id)
    assert restored is not None
    assert restored.status == QUEUE_STATUS_PENDING
    by_target = {t.target_id: t for t in restored.targets}
    assert by_target["10001"].status == TARGET_STATUS_SENT
    assert by_target["OPENID_G1"].status == TARGET_STATUS_PENDING
    assert by_target["OPENID_G1"].part_progress == 2
    assert by_target["OPENID_G1"].total_parts == 3


async def test_legacy_pending_migration_media_protection_and_terminal_cleanup(
    isolated_push_db,
) -> None:
    """Legacy snapshots promote media out of 12h pending_media and survive until terminal cleanup."""
    _, tmp_path = isolated_push_db
    store = PushQueueStore()

    image_bytes = os.urandom(20_000)
    legacy = PendingDelivery(
        Message([MessageSegment.text("历史动态"), MessageSegment.image(image_bytes)]),
        groups=["10001", "OPENID_G2"],
        users=[],
        at_all=True,
        group_starts={"OPENID_G2": 1},
    )
    legacy_entry = {"dynamic_id": 8888, "is_pinned": False, **legacy.to_data()}

    # Promote into PushEnqueueRequest -> copies media to push_media dir & flags time unreliable.
    req = build_request_from_legacy_dynamic_entry(
        "123", legacy_entry, source_name="老UP"
    )
    assert req.event_time is None
    assert req.event_time_reliable is False
    assert req.media_status == MEDIA_STATUS_AVAILABLE
    assert req.at_all_configured is True

    out = await store.enqueue(req)
    assert out.action == "created"

    # Delete ephemeral pending_media files (simulating 12h prune): push_media copy survives!
    for f in (tmp_path / "pending_media").iterdir():
        f.unlink()

    item = await store.get_item(out.item_id)
    assert item is not None
    by_target = {t.target_id: t for t in item.targets}
    assert by_target["OPENID_G2"].part_progress == 1
    assert by_target["OPENID_G2"].had_at_all_prefix is True

    import json

    payload = json.loads(item.payload_json)
    inlined, missing = push_media_mod.materialize_push_segments(payload["segments"])
    assert missing == []
    assert inlined[1]["data"]["file"].startswith("base64://")

    # Terminal cleanup NEVER deletes pending items or their media even far in the future.
    future = datetime.now(timezone.utc) + timedelta(days=90)
    deleted, pruned = await store.cleanup_terminal_items(
        retention_days=30, now=future, prune_media_min_age_seconds=0
    )
    assert deleted == 0
    assert pruned == 0
    assert await store.count_pending() == 1

    # Once ignored and past retention window, cleanup deletes item AND unreferenced media.
    await store.ignore_items([out.item_id], actor="admin")
    # Also verify legacy X pending compatibility preserves confirmed vs partial targets.
    x_req = build_request_from_legacy_x_pending(
        "elon",
        tweet_id="7777",
        fingerprint="roster:v2:abc",
        group_entries=[("10001", CONFIRMED_TARGET), ("OPENID_X", 2)],
        user_entries=[("20001", 1)],
    )
    assert x_req.event_time_reliable is False
    x_out = await store.enqueue(x_req)
    x_item = await store.get_item(x_out.item_id)
    assert x_item is not None
    x_targets = {(t.target_type, t.target_id): t for t in x_item.targets}
    assert x_targets[("group", "10001")].status == TARGET_STATUS_SENT
    assert x_targets[("group", "OPENID_X")].status == TARGET_STATUS_PENDING
    assert x_targets[("group", "OPENID_X")].part_progress == 2
    assert x_targets[("group", "OPENID_X")].plan_fingerprint == "v2:abc"
    assert x_targets[("user", "20001")].part_progress == 1

    # Touch media file mtime to past so prune removes it once item is gone.
    for path in (tmp_path / "push_media").iterdir():
        old_ts = time.time() - 7200
        os.utime(path, (old_ts, old_ts))

    deleted2, pruned2 = await store.cleanup_terminal_items(
        retention_days=30, now=future, prune_media_min_age_seconds=0
    )
    assert deleted2 == 1
    assert pruned2 == 1
    assert await store.count_pending() == 1  # x_item still pending!

    # Tampered/missing media degrades cleanly.
    degraded_req = build_request_from_legacy_dynamic_entry(
        "123",
        {
            "dynamic_id": 8889,
            "is_pinned": False,
            "message": [
                {"type": "text", "data": {"text": "已丢图动态"}},
                {"type": "image", "data": {"file": "pending-media://" + "f" * 64}},
            ],
            "groups": ["10001"],
            "users": [],
            "at_all": False,
            "group_starts": {},
            "user_starts": {},
        },
    )
    assert degraded_req.media_status == MEDIA_STATUS_DEGRADED
    assert degraded_req.media_note is not None

    # Finalize completed check.
    await store.mark_target_outcome(
        x_out.item_id, "group", "OPENID_X", status=TARGET_STATUS_SENT
    )
    await store.mark_target_outcome(
        x_out.item_id, "user", "20001", status=TARGET_STATUS_SENT
    )
    final_status, final_outcome = await store.finalize_item_after_attempt(x_out.item_id)
    assert final_status == QUEUE_STATUS_COMPLETED
    assert final_outcome == "success"
    assert await store.count_pending() == 0

    # Tampered push-media reference must never resolve outside PUSH_MEDIA_DIR.
    assert push_media_mod.resolve_media_path("push-media://../../etc/passwd") is None


async def test_merge_never_downgrades_confirmed_target_or_part_progress(
    isolated_push_db,
) -> None:
    """Delayed re-enqueue merges missing targets without regressing confirmed targets."""
    store = PushQueueStore()
    t = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
    first = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="99",
            event_id="1001",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="10001",
                    status=TARGET_STATUS_SENT,
                ),
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_1",
                    status=TARGET_STATUS_PENDING,
                    part_progress=2,
                    total_parts=3,
                ),
            ],
        )
    )
    second = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="99",
            event_id="1001",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="10001",
                    status=TARGET_STATUS_PENDING,
                ),
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_1",
                    status=TARGET_STATUS_PENDING,
                    part_progress=0,
                ),
                PlannedTarget(
                    target_type="user",
                    target_id="OPENID_U1",
                    status=TARGET_STATUS_PENDING,
                ),
            ],
        )
    )
    assert second.action == "merged"
    assert second.added_targets == 1

    item = await store.get_item(first.item_id)
    assert item is not None
    by_key = {(tg.target_type, tg.target_id): tg for tg in item.targets}
    assert by_key[("group", "10001")].status == TARGET_STATUS_SENT
    assert by_key[("group", "OPENID_1")].part_progress == 2
    assert by_key[("user", "OPENID_U1")].status == TARGET_STATUS_PENDING


@pytest.mark.asyncio
async def test_recover_interrupted_items_completes_all_sent_and_reverts_partial(
    isolated_push_db,
) -> None:
    """崩溃重启恢复：目标已全部送达的 sending 项应收敛为 completed，未完成项才回退 pending。"""
    store = PushQueueStore()
    t = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
    done_enq = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="1",
            event_id="done-1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "10001")],
        )
    )
    partial_enq = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="1",
            event_id="partial-2",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget("group", "10001"),
                PlannedTarget("group", "10002"),
            ],
        )
    )

    accepted, _ = await store.claim_for_release(
        [done_enq.item_id, partial_enq.item_id], batch_id=1
    )
    assert len(accepted) == 2
    await store.mark_sending(done_enq.item_id, batch_id=1)
    await store.mark_sending(partial_enq.item_id, batch_id=1)
    await store.mark_target_outcome(
        done_enq.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )
    await store.mark_target_outcome(
        partial_enq.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )

    reverted, _ = await store.recover_interrupted_items()
    assert reverted == 1

    done_item = await store.get_item(done_enq.item_id)
    partial_item = await store.get_item(partial_enq.item_id)
    assert done_item is not None and done_item.status == QUEUE_STATUS_COMPLETED
    assert partial_item is not None and partial_item.status == QUEUE_STATUS_PENDING
    assert await store.count_pending() == 1


@pytest.mark.asyncio
async def test_channel_disconnect_rechecks_runtime_bots_inside_lock(
    isolated_push_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快速断线重连竞态：disconnect 拿到锁后若检测到仍有活跃 Bot，不得把通道覆盖为离线。"""
    svc = ChannelAvailabilityService()
    await svc.record_channel_connected(
        CHANNEL_ONEBOT, at=datetime(2026, 6, 1, 18, 0, tzinfo=timezone.utc)
    )

    # 模拟连接钩子正在持锁重连，锁释放后 has_runtime_bots 已恢复为 True。
    bots_present = [False]
    monkeypatch.setattr(
        channel_state_mod, "has_runtime_bots", lambda _ch: bots_present[0]
    )

    async with svc._lock:
        disconnect_task = asyncio.create_task(
            svc.record_channel_disconnected(
                CHANNEL_ONEBOT, at=datetime(2026, 6, 1, 18, 1, tzinfo=timezone.utc)
            )
        )
        await asyncio.sleep(0)
        # 在 disconnect 等待锁期间 Bot 已重新上线
        bots_present[0] = True

    state = await disconnect_task
    assert state.available is True
    assert svc.is_available(CHANNEL_ONEBOT) is True


def test_store_bytes_concurrent_same_payload_no_tmp_collision(
    tmp_path: Path, monkeypatch
) -> None:
    """并发写入相同字节内容时使用唯一临时文件名，不发生 .tmp 冲突。"""
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(push_media_mod, "PUSH_MEDIA_DIR", tmp_path / "push_media")
    payload = b"concurrent-identical-image-bytes" * 100

    with ThreadPoolExecutor(max_workers=8) as pool:
        refs = list(
            pool.map(
                lambda _: push_media_mod.store_bytes(payload, ext=".png"), range(16)
            )
        )

    assert len(set(refs)) == 1
    assert push_media_mod.resolve_media_path(refs[0]) is not None
    # 无残留临时文件
    assert not list((tmp_path / "push_media").glob("*.tmp"))


@pytest.mark.asyncio
async def test_claim_for_release_works_with_expire_on_commit_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """生产 ORM 默认 expire_on_commit=True 下，claim_for_release 不得触发 DetachedInstanceError。"""
    db_file = tmp_path / "expire_on_commit.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Model.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=True)

    @asynccontextmanager
    async def prod_like_session():
        async with factory() as session:
            yield session

    monkeypatch.setattr(queue_store_mod, "get_session", prod_like_session)
    store = PushQueueStore()
    monkeypatch.setattr(channel_state_mod, "get_session", prod_like_session)
    await ChannelAvailabilityService().record_channel_connected(CHANNEL_ONEBOT)
    try:
        o_newer = await store.enqueue(
            PushEnqueueRequest(
                platform="bilibili",
                source_plugin="dynamic_monitor",
                event_type=EVENT_TYPE_DYNAMIC,
                source_key="100",
                event_id="newer",
                event_time=datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc),
                enqueue_reason=REASON_OFFLINE_BACKLOG,
                targets=[PlannedTarget(target_type="group", target_id="10001")],
            )
        )
        o_older = await store.enqueue(
            PushEnqueueRequest(
                platform="bilibili",
                source_plugin="dynamic_monitor",
                event_type=EVENT_TYPE_DYNAMIC,
                source_key="100",
                event_id="older",
                event_time=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
                enqueue_reason=REASON_OFFLINE_BACKLOG,
                targets=[PlannedTarget(target_type="group", target_id="10001")],
            )
        )
        accepted, results = await store.claim_for_release(
            [o_newer.item_id, o_older.item_id], batch_id=1
        )
        assert accepted == [o_older.item_id, o_newer.item_id]
        assert all(r.status == "accepted" for r in results)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cleanup_terminal_items_cleans_targets_and_nulls_records_on_sqlite(
    isolated_push_db,
) -> None:
    """SQLite 未开 FK PRAGMA 时，cleanup_terminal_items 仍须显式删子目标并置空审计外键。"""
    from sqlalchemy import func, select

    from shared.db.models import PushDeliveryRecord, PushQueueTarget

    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()
    old_time = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    enq = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="old_term",
            event_time=old_time,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="10002"),
            ],
        )
    )
    ignored_ids, _ = await store.ignore_items([enq.item_id], actor="admin")
    assert ignored_ids == [enq.item_id]

    # Verify ignore audit record did NOT count pending targets as failed.
    async with get_session_fn() as session:
        rec = await session.scalar(
            select(PushDeliveryRecord).where(
                PushDeliveryRecord.queue_item_id == enq.item_id
            )
        )
        assert rec is not None
        assert rec.target_failed == 0
        assert rec.target_skipped == 2

    deleted, _ = await store.cleanup_terminal_items(
        retention_days=30,
        now=datetime.now(timezone.utc) + timedelta(days=40),
    )
    assert deleted == 1

    async with get_session_fn() as session:
        orphan_targets = await session.scalar(
            select(func.count())
            .select_from(PushQueueTarget)
            .where(PushQueueTarget.item_id == enq.item_id)
        )
        assert orphan_targets == 0
        rec_after = await session.scalar(select(PushDeliveryRecord))
        assert rec_after is not None and rec_after.queue_item_id is None


@pytest.mark.asyncio
async def test_enqueue_reopens_completed_for_unseen_channel_and_supports_reopen_terminal(
    isolated_push_db,
) -> None:
    """双通道延迟回退引入新目标时重开 completed 项且不重发已送达目标；reopen_terminal 支持新置顶周期。"""
    store = PushQueueStore()
    t = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)

    first = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="dual_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    await store.mark_target_outcome(
        first.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )
    await store.finalize_item_after_attempt(first.item_id)
    done = await store.get_item(first.item_id)
    assert done is not None and done.status == QUEUE_STATUS_COMPLETED

    # Same target again -> still already_completed
    dup = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="dual_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    assert dup.action == "already_completed"

    # Unseen Official QQ target falling back later -> reopens to pending with ONLY new target pending!
    fallback = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="dual_1",
            event_time=t,
            enqueue_reason=REASON_CHANNEL_OFFLINE,
            targets=[PlannedTarget(target_type="group", target_id="OPENID_LATE")],
        )
    )
    assert fallback.action == "merged"
    assert fallback.added_targets == 1
    reopened = await store.get_item(first.item_id)
    assert reopened is not None and reopened.status == QUEUE_STATUS_PENDING
    by_tid = {tg.target_id: tg.status for tg in reopened.targets}
    assert by_tid == {"10001": TARGET_STATUS_SENT, "OPENID_LATE": TARGET_STATUS_PENDING}

    # New pin cycle reopening a prior expired item replaces targets cleanly.
    await store.expire_item(first.item_id, reason="旧周期失效")
    repin = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="dual_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        ),
        reopen_terminal=True,
    )
    assert repin.action == "created"
    assert repin.item_id != first.item_id
    old = await store.get_item(first.item_id)
    assert old.status == QUEUE_STATUS_EXPIRED
    assert len(old.targets) == 2
    fresh = await store.get_item(repin.item_id)
    assert fresh is not None and fresh.status == QUEUE_STATUS_PENDING
    assert [(tg.target_id, tg.status) for tg in fresh.targets] == [
        ("10001", TARGET_STATUS_PENDING)
    ]


@pytest.mark.asyncio
async def test_channel_connect_verify_connected_skips_when_no_runtime_bots(
    isolated_push_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """connect 钩子滞后于 disconnect 拿到锁时，若当前无活跃 Bot，不得把离线通道覆写为在线。"""
    svc = ChannelAvailabilityService()
    monkeypatch.setattr(channel_state_mod, "has_runtime_bots", lambda _ch: False)
    state = await svc.record_channel_connected(
        CHANNEL_ONEBOT,
        at=datetime(2026, 6, 1, 18, 0, tzinfo=timezone.utc),
        verify_connected=True,
    )
    assert state.available is False
    assert svc.is_available(CHANNEL_ONEBOT) is False


def test_push_migration_has_no_mysql_text_server_defaults() -> None:
    """MySQL 不允许 TEXT/BLOB 列带 server_default，迁移脚本中不得出现。"""
    src = Path("shared/db/migrations/f2g3h4i5j6k7_add_push_queue_tables.py").read_text(
        encoding="utf-8"
    )
    for line in src.splitlines():
        if "sa.Text()" in line:
            assert "server_default" not in line, (
                f"MySQL-incompatible TEXT default: {line}"
            )


@pytest.mark.asyncio
async def test_enqueue_merge_bumps_version_and_finalize_reloads_fresh_state(
    isolated_push_db,
) -> None:
    """活跃项合并目标须递增 version，且 finalize CAS 失败时必须重载真实终态而非陈旧内存态。"""
    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()
    t = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)

    first = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="cas_race_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    before = await store.get_item(first.item_id)
    assert before is not None
    v0 = before.version

    # Merge unseen target + progress with had_at_all_prefix (empty plan_fingerprint)
    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="cas_race_1",
            event_time=t,
            enqueue_reason=REASON_CHANNEL_OFFLINE,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="10001",
                    part_progress=1,
                    had_at_all_prefix=True,
                ),
                PlannedTarget(target_type="group", target_id="OPENID_G2"),
            ],
        )
    )
    after = await store.get_item(first.item_id)
    assert after is not None
    assert after.version == v0 + 1
    t1 = next(tg for tg in after.targets if tg.target_id == "10001")
    assert t1.part_progress == 1 and t1.had_at_all_prefix is True

    # Simulate finalize reading stale row in a session while external expire commits.
    await store.mark_target_outcome(
        first.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )
    await store.mark_target_outcome(
        first.item_id, "group", "OPENID_G2", status=TARGET_STATUS_SENT
    )

    async with get_session_fn() as s1:
        async with s1.begin():
            # Preload item into s1 identity map before external expiration.
            loaded = await store.get_item(first.item_id, session=s1)
            assert loaded is not None and loaded.status == QUEUE_STATUS_PENDING
            await store.expire_item(first.item_id, reason="并发失效")
            status, outcome = await store.finalize_item_after_attempt(
                first.item_id, session=s1
            )
            assert status == QUEUE_STATUS_EXPIRED
            assert outcome == "expired"


@pytest.mark.asyncio
async def test_enqueue_completed_reopen_preserves_unseen_sent_and_caller_reopen_terminal(
    isolated_push_db,
) -> None:
    """completed 重开应同时持久化未见 sent 目标；调用方事务内连续 reopen_terminal 不得因陈旧 targets 报错。"""
    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()
    t = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)

    first = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="reopen_sent_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    await store.mark_target_outcome(
        first.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )
    await store.finalize_item_after_attempt(first.item_id)

    # Second channel had O1 already sent and O2 pending: both must be persisted!
    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="100",
            event_id="reopen_sent_1",
            event_time=t,
            enqueue_reason=REASON_CHANNEL_OFFLINE,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_SENT",
                    status=TARGET_STATUS_SENT,
                ),
                PlannedTarget(
                    target_type="group",
                    target_id="OPENID_PEND",
                    status=TARGET_STATUS_PENDING,
                ),
            ],
        )
    )
    reopened = await store.get_item(first.item_id)
    assert reopened is not None and reopened.status == QUEUE_STATUS_PENDING
    by_tid = {tg.target_id: tg.status for tg in reopened.targets}
    assert by_tid == {
        "10001": TARGET_STATUS_SENT,
        "OPENID_SENT": TARGET_STATUS_SENT,
        "OPENID_PEND": TARGET_STATUS_PENDING,
    }

    # Same caller session: expire -> reopen_terminal -> merge must not hit IntegrityError.
    await store.expire_item(first.item_id, reason="周期结束")
    async with get_session_fn() as db:
        async with db.begin():
            _ = await store.get_item(first.item_id, session=db)
            await store.enqueue(
                PushEnqueueRequest(
                    platform="bilibili",
                    source_plugin="dynamic_monitor",
                    event_type=EVENT_TYPE_DYNAMIC,
                    source_key="100",
                    event_id="reopen_sent_1",
                    event_time=t,
                    enqueue_reason=REASON_OFFLINE_BACKLOG,
                    targets=[PlannedTarget(target_type="group", target_id="10001")],
                ),
                session=db,
                reopen_terminal=True,
            )
            res2 = await store.enqueue(
                PushEnqueueRequest(
                    platform="bilibili",
                    source_plugin="dynamic_monitor",
                    event_type=EVENT_TYPE_DYNAMIC,
                    source_key="100",
                    event_id="reopen_sent_1",
                    event_time=t,
                    enqueue_reason=REASON_OFFLINE_BACKLOG,
                    targets=[PlannedTarget(target_type="group", target_id="10001")],
                ),
                session=db,
            )
            assert res2.action == "merged" and res2.added_targets == 0


def test_legacy_compat_had_at_all_prefix_channel_gating_and_queued_skip() -> None:
    """旧版迁移仅在对应通道确实存在独立 @全体 前缀段时置 had_at_all_prefix，并跳过 X_QUEUED_TARGET。"""
    from shared.push.legacy_compat import (
        X_COMPLETED_TARGET,
        X_QUEUED_TARGET,
        build_request_from_legacy_pending_delivery,
        build_request_from_legacy_x_pending,
    )

    dyn_req = build_request_from_legacy_pending_delivery(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_DYNAMIC,
        source_key="100",
        source_name="UP",
        event_id="9001",
        pending_data={
            "message": [{"type": "text", "data": {"text": "hello"}}],
            "groups": ["10001", "OPENID_GRP"],
            "users": [],
            "at_all": True,
            "group_starts": {"10001": 1, "OPENID_GRP": 1},
        },
    )
    by_gid = {t.target_id: t for t in dyn_req.targets}
    assert by_gid["10001"].had_at_all_prefix is False
    assert by_gid["OPENID_GRP"].had_at_all_prefix is True

    x_req = build_request_from_legacy_x_pending(
        username="demo",
        tweet_id="7001",
        fingerprint="v2:abc",
        group_entries=[
            ("10001", 1),
            ("OPENID_GRP", 1),
            ("OPENID_QUEUED", X_QUEUED_TARGET),
            ("10002", X_COMPLETED_TARGET),
        ],
        user_entries=[("OPENID_U_Q", X_QUEUED_TARGET)],
        at_all_configured=True,
    )
    x_by_gid = {t.target_id: t for t in x_req.targets}
    assert "OPENID_QUEUED" not in x_by_gid
    assert "OPENID_U_Q" not in x_by_gid
    assert x_by_gid["10001"].had_at_all_prefix is True
    assert x_by_gid["OPENID_GRP"].had_at_all_prefix is False
    assert x_by_gid["10002"].status == "uncertain"


@pytest.mark.asyncio
async def test_batch_ownership_guards_expire_cas_and_merge_invariants(
    isolated_push_db,
) -> None:
    """批次归属守卫禁止旧批次篡改新批次项；expire_item 支持 stale identity_map 重试；合并不覆写 had_at_all_prefix。"""
    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()
    t = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)

    # 1. Batch ownership guards on mark_target_outcome / finalize_item_after_attempt / expire_item
    first = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="200",
            event_id="own_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="10001",
                    part_progress=2,
                    plan_fingerprint="a|t|i",
                    had_at_all_prefix=True,
                )
            ],
        )
    )
    # A matching zero-progress observation must not erase a confirmed prefix,
    # and an explicit receipt wins over a duplicate pending entry in either order.
    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="200",
            event_id="own_1",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="10001",
                    part_progress=0,
                    plan_fingerprint="a|t|i",
                    had_at_all_prefix=False,
                ),
                PlannedTarget(
                    target_type="group",
                    target_id="10002",
                    status=TARGET_STATUS_PENDING,
                ),
                PlannedTarget(
                    target_type="group",
                    target_id="10002",
                    status=TARGET_STATUS_SENT,
                ),
            ],
        )
    )
    merged = await store.get_item(first.item_id)
    assert merged is not None
    by_tid = {tg.target_id: tg for tg in merged.targets}
    assert by_tid["10001"].had_at_all_prefix is True
    assert by_tid["10001"].plan_fingerprint == "a|t|i"
    assert by_tid["10002"].status == TARGET_STATUS_SENT

    async with get_session_fn() as db:
        async with db.begin():
            b1 = PushBatch(total_items=1)
            b2 = PushBatch(total_items=1)
            db.add_all([b1, b2])
            await db.flush()
            b1_id, b2_id = int(b1.id), int(b2.id)

    await store.claim_for_release([first.item_id], batch_id=b2_id)
    await store.mark_target_outcome(
        first.item_id,
        "group",
        "10001",
        status="failed",
        error="wrong batch",
        batch_id=b1_id,
    )
    assert (
        await store.finalize_item_after_attempt(
            first.item_id, aborted=True, batch_id=b1_id
        )
        is None
    )
    assert (
        await store.expire_item(first.item_id, reason="wrong batch", batch_id=b1_id)
        is False
    )
    still_b2 = await store.get_item(first.item_id)
    assert still_b2 is not None and still_b2.current_batch_id == b2_id
    assert (
        next(tg for tg in still_b2.targets if tg.target_id == "10001").status
        == TARGET_STATUS_PENDING
    )

    # 2. expire_item succeeds via populate_existing even when caller session cached older version.
    async with get_session_fn() as s1:
        async with s1.begin():
            _ = await store.get_item(first.item_id, session=s1)
            await store.enqueue(
                PushEnqueueRequest(
                    platform="bilibili",
                    source_plugin="dynamic_monitor",
                    event_type=EVENT_TYPE_DYNAMIC,
                    source_key="200",
                    event_id="own_1",
                    event_time=t,
                    enqueue_reason=REASON_OFFLINE_BACKLOG,
                    targets=[PlannedTarget(target_type="group", target_id="10003")],
                )
            )
            assert (
                await store.expire_item(first.item_id, reason="live ended", session=s1)
                is True
            )

    # 3. allow_reopen_expired refuses to reopen if all projected targets become SENT.
    e2 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="200",
            event_id="own_exp_only_sent",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    await store.expire_item(e2.item_id, reason="expired")
    no_reopen = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="200",
            event_id="own_exp_only_sent",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group", target_id="10001", status=TARGET_STATUS_SENT
                )
            ],
        ),
        allow_reopen_expired=True,
    )
    assert no_reopen.action == "already_expired"
    still_exp = await store.get_item(e2.item_id)
    assert still_exp is not None and still_exp.status == QUEUE_STATUS_EXPIRED


@pytest.mark.asyncio
async def test_round5_progress_media_guards_dedupe_merge_and_sqlite_cleanup(
    isolated_push_db,
) -> None:
    """Round-5 regressions:
    1) update_target_progress / update_item_media / update_item_payload_segments honor batch_id.
    2) Duplicate target keys in enqueue() never reopen COMPLETED/EXPIRED into 0-sendable pending.
    3) Active merge SENDABLE -> SENT preserves incoming part_progress.
    4) cleanup_terminal_items succeeds on SQLite with a caller session holding loaded items.
    """
    from shared.db.models import PushBatch

    get_session_fn, _ = isolated_push_db
    store = PushQueueStore()
    t = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

    # 1. Stale batch cannot overwrite reopened item's target progress, media, or segments.
    e1 = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="300",
            event_id="r5_guard",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="OPENID_G1")],
        )
    )
    async with get_session_fn() as db:
        async with db.begin():
            b1 = PushBatch(total_items=1)
            db.add(b1)
            await db.flush()
            b1_id = int(b1.id)
    await store.claim_for_release([e1.item_id], batch_id=b1_id)
    assert await store.mark_sending(e1.item_id, batch_id=b1_id) is True
    assert await store.expire_item(e1.item_id, reason="superseded") is True
    new_cycle = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="300",
            event_id="r5_guard",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            media_status="available",
            targets=[PlannedTarget(target_type="group", target_id="OPENID_G1")],
        ),
        reopen_terminal=True,
    )
    await store.update_target_progress(
        e1.item_id,
        "group",
        "OPENID_G1",
        part_progress=2,
        total_parts=3,
        batch_id=b1_id,
    )
    await store.update_item_media(
        e1.item_id,
        media_status="degraded",
        media_note="stale",
        batch_id=b1_id,
    )
    assert (
        await store.update_item_payload_segments(
            e1.item_id,
            [{"type": "text", "data": {"text": "stale"}}],
            batch_id=b1_id,
        )
        is False
    )
    assert new_cycle.item_id != e1.item_id
    fresh = await store.get_item(new_cycle.item_id)
    assert fresh is not None
    assert fresh.media_status == "available"
    assert fresh.targets[0].part_progress == 0
    assert fresh.targets[0].total_parts is None

    # 2. Duplicate target keys on COMPLETED item must not reopen into 0-sendable pending.
    e_comp = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="300",
            event_id="r5_comp_dup",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(target_type="group", target_id="10001")],
        )
    )
    await store.mark_target_outcome(
        e_comp.item_id, "group", "10001", status=TARGET_STATUS_SENT
    )
    await store.finalize_item_after_attempt(e_comp.item_id)
    dup_out = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="300",
            event_id="r5_comp_dup",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group", target_id="10002", status=TARGET_STATUS_SENT
                ),
                PlannedTarget(
                    target_type="group", target_id="10002", status=TARGET_STATUS_PENDING
                ),
            ],
        )
    )
    assert dup_out.action == "already_completed"
    comp_row = await store.get_item(e_comp.item_id)
    assert comp_row is not None and comp_row.status == QUEUE_STATUS_COMPLETED

    # 3. Active merge SENDABLE -> SENT preserves part_progress.
    e_prog = await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="300",
            event_id="r5_prog",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(target_type="group", target_id="10001"),
                PlannedTarget(target_type="group", target_id="10002"),
            ],
        )
    )
    await store.enqueue(
        PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_DYNAMIC,
            source_key="300",
            event_id="r5_prog",
            event_time=t,
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[
                PlannedTarget(
                    target_type="group",
                    target_id="10001",
                    status=TARGET_STATUS_SENT,
                    part_progress=3,
                    total_parts=3,
                ),
            ],
        )
    )
    prog_row = await store.get_item(e_prog.item_id)
    assert prog_row is not None
    t1 = next(tg for tg in prog_row.targets if tg.target_id == "10001")
    assert (
        t1.status == TARGET_STATUS_SENT
        and t1.part_progress == 3
        and t1.total_parts == 3
    )

    # 4. cleanup_terminal_items works on SQLite with a caller session holding loaded items.
    async with get_session_fn() as s_clean:
        async with s_clean.begin():
            loaded = await store.get_item(e_comp.item_id, session=s_clean)
            assert loaded is not None
            deleted, _ = await store.cleanup_terminal_items(
                retention_days=0,
                now=datetime(2099, 1, 1, tzinfo=timezone.utc),
                session=s_clean,
            )
            assert deleted >= 1


async def test_stale_queue_selection_cannot_affect_new_recipients(isolated_push_db):
    store = PushQueueStore()

    def plan(group):
        return PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type=EVENT_TYPE_PINNED,
            source_key="42",
            event_id="123",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", group)],
        )

    out = await store.enqueue(plan("10001"))
    first = await store.get_item(out.item_id)
    await store.enqueue(plan("10002"))
    ids, versions = [first.id], {first.id: first.version}
    accepted, results = await store.claim_for_release(
        ids, batch_id=10, expected_versions=versions
    )
    assert not accepted and results[0].status == "conflict"
    ignored, results = await store.ignore_items(ids, expected_versions=versions)
    assert not ignored and results[0].status == "conflict"
    await store.expire_item(first.id, reason="已取消置顶")
    fresh = await store.enqueue(plan("10003"), reopen_terminal=True)
    assert fresh.item_id != first.id
    assert not (await store.claim_for_release(ids, batch_id=11))[0]
    assert not (await store.ignore_items(ids))[0]
    assert (await store.get_item(fresh.item_id)).status == QUEUE_STATUS_PENDING
    assert (await store.get_by_dedupe_key(out.dedupe_key)).id == fresh.item_id


async def test_approved_membership_and_unknown_receipt(isolated_push_db):
    """A new target remains pending while the original plan is sending."""
    get_session, _ = isolated_push_db
    svc = ChannelAvailabilityService()
    await svc.record_process_startup()
    connected = await svc.record_channel_connected(CHANNEL_ONEBOT)
    store = PushQueueStore()

    def request(gid):
        return PushEnqueueRequest(
            platform="bilibili",
            source_plugin="dynamic_monitor",
            event_type="dynamic",
            source_key="12",
            event_id="300",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", gid)],
        )

    async def batch():
        async with get_session() as db, db.begin():
            row = PushBatch(total_items=1)
            db.add(row)
            await db.flush()
            return row.id

    out = await store.enqueue(request("10001"))
    a = await batch()
    assert (await store.claim_for_release([out.item_id], batch_id=a))[0] == [
        out.item_id
    ]
    first = await store.get_item(out.item_id)
    ta = first.targets[0]
    assert await store.plan_epochs(a) == {ta.id: connected.epoch}
    await store.enqueue(request("10002"))
    assert await store.count_pending() == 1
    assert await store.mark_sending(out.item_id, batch_id=a)
    assert await store.count_pending() == 1
    b = await batch()
    assert (await store.claim_for_release([out.item_id], batch_id=b))[0] == [
        out.item_id
    ]
    second = await store.get_item(out.item_id)
    tb = second.targets[1]
    assert await store.plan_epochs(b) == {tb.id: connected.epoch}
    assert not await store.reserve_part(a, tb.id, 0, connected.epoch)
    assert await store.reserve_part(a, ta.id, 0, connected.epoch)
    assert not await store.reserve_part(a, ta.id, 0, connected.epoch)
    await svc.record_channel_disconnected(CHANNEL_ONEBOT, still_connected=False)
    restored = await svc.record_channel_connected(CHANNEL_ONEBOT)
    assert restored.epoch > connected.epoch
    assert not await store.reserve_part(b, tb.id, 0, connected.epoch)
    assert not await store.reserve_part(b, tb.id, 0, restored.epoch)
    await store.recover_interrupted_items()
    current = await store.get_item(out.item_id)
    assert [t.status for t in current.targets] == ["uncertain", "pending"]
    assert all(t.owner_batch_id is None for t in current.targets)
    c = await batch()
    await store.claim_for_release([out.item_id], batch_id=c)
    assert await store.plan_epochs(c) == {tb.id: restored.epoch}
    assert await store.count_pending() == 1


async def test_competing_approvals_have_only_one_owner(isolated_push_db):
    get_session, _ = isolated_push_db
    store = PushQueueStore()
    out = await store.enqueue(
        PushEnqueueRequest(
            platform="x",
            source_plugin="x_monitor",
            event_type="tweet",
            source_key="demo",
            event_id="305",
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget("group", "10001")],
        )
    )
    async with get_session() as db, db.begin():
        batches = [PushBatch(total_items=1) for _ in range(2)]
        db.add_all(batches)
        await db.flush()
        ids = [row.id for row in batches]
    results = await asyncio.gather(
        *(
            store.claim_for_release(
                [out.item_id], batch_id=bid, expected_versions={out.item_id: 1}
            )
            for bid in ids
        )
    )
    assert sum(len(accepted) for accepted, _ in results) == 1
    assert sorted([len(await store.plan_epochs(bid)) for bid in ids]) == [0, 1]


async def test_progress_owner_fence_and_last_receipt_recovery(isolated_push_db):
    get_session, _ = isolated_push_db
    store = PushQueueStore()
    req = PushEnqueueRequest(
        platform="x",
        source_plugin="x_monitor",
        event_type="tweet",
        source_key="x",
        event_id="90",
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        targets=[
            PlannedTarget("group", "10001", part_progress=1, plan_fingerprint="first")
        ],
    )
    i = (await store.enqueue(req)).item_id
    req.targets = [
        PlannedTarget("group", "10001", part_progress=3, plan_fingerprint="other")
    ]
    await store.enqueue(req)
    assert (await store.get_item(i)).targets[0].part_progress == 1
    async with get_session() as db, db.begin():
        b = PushBatch(total_items=1)
        db.add(b)
        await db.flush()
        bid = b.id
        await store.claim_for_release([i], batch_id=bid, session=db)
    target = (await store.get_item(i)).targets[0]
    epoch = (await store.plan_epochs(bid))[target.id]
    assert await store.reserve_part(bid, target.id, 1, epoch)
    await store.update_target_progress(
        i, "group", "10001", batch_id=bid, part_progress=2, total_parts=2
    )
    await store.update_target_progress(
        i, "group", "10001", batch_id=bid, part_progress=1
    )
    await store.recover_interrupted_items()
    item = await store.get_item(i)
    assert item.status == QUEUE_STATUS_COMPLETED
    assert item.targets[0].status == TARGET_STATUS_SENT
    assert item.targets[0].part_progress == 2


async def test_bot_replacement_vs_continuous_overlap(isolated_push_db, monkeypatch):
    svc = ChannelAvailabilityService()
    a, b, c = object(), object(), object()
    bots = [a]
    monkeypatch.setattr(channel_state_mod, "iter_onebot_bots", lambda: list(bots))
    state = await svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
    bots.append(b)
    await svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
    bots.remove(a)
    assert (await svc.record_channel_disconnected(CHANNEL_ONEBOT)).epoch == state.epoch
    bots[:] = [c]
    assert not svc.connection_unchanged(CHANNEL_ONEBOT)
    restored = await svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
    assert restored.epoch > state.epoch and restored.available


async def test_subscription_identity_must_survive_both_capture_and_approval(
    isolated_push_db,
):
    from shared.push.subscriptions import capture_subscriptions, update_subscriptions

    factory, _ = isolated_push_db
    store = PushQueueStore()
    source = ("dynamic_monitor", "120")
    a, b = ("group", "1001"), ("user", "1001")

    async def set_members(*members):
        async with factory() as db, db.begin():
            await update_subscriptions(db, *source, set(members))

    await set_members(a, b)
    scope = await capture_subscriptions(*source, ["1001"], ["1001"])
    await set_members(b)
    await set_members(a, b)
    current = await capture_subscriptions(*source, ["1001"], ["1001"])
    assert current["user:1001"] == scope["user:1001"]
    assert current["group:1001"] != scope["group:1001"]
    req = PushEnqueueRequest(
        platform="bilibili",
        source_plugin=source[0],
        source_key=source[1],
        event_type=EVENT_TYPE_DYNAMIC,
        event_id="888",
        enqueue_reason=REASON_OFFLINE_BACKLOG,
        subscription_scope=scope,
        targets=[PlannedTarget(*a), PlannedTarget(*b)],
    )
    out = await store.enqueue(req)
    item = await store.get_item(out.item_id)
    assert [(t.target_type, t.target_id) for t in item.targets] == [b]
    # Even if an older pending row survives a configuration replacement,
    # approval cannot transfer that row to a new subscription.
    await set_members(a)
    await set_members(a, b)
    assert not (await store.claim_for_release([item.id], batch_id=9))[0]
    assert (await store.enqueue(req)).action == "skipped"
    await set_members()
    assert await capture_subscriptions(*source, ["1001"], ["1001"]) == {}


@pytest.mark.parametrize(
    "plugin,event_type",
    [
        ("dynamic_monitor", "dynamic"),
        ("dynamic_monitor", "video"),
        ("x_monitor", "tweet"),
        ("live_monitor", "live_start"),
    ],
)
async def test_pre_subscription_events_are_excluded_at_ingestion(
    isolated_push_db, monkeypatch, plugin, event_type
):
    from shared.push import subscriptions

    factory, _ = isolated_push_db
    store = PushQueueStore()
    key = (plugin, "100")
    at = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    now = _MutableClock(at)
    monkeypatch.setattr(subscriptions, "utcnow", now)
    a, b, c = ("group", "12345"), ("user", "12345"), ("group", "OPENID_B")

    async def set_targets(*entries):
        async with factory() as db, db.begin():
            await subscriptions.update_subscriptions(
                db, *key, set(entries), previous=set()
            )

    await set_targets(a, b)
    now.advance(minutes=10)
    await set_targets(a)
    now.advance(minutes=10)
    await set_targets(a, b, c)
    now.advance(minutes=10)
    await set_targets(a, b, c)

    async def stage(minute):
        req = PushEnqueueRequest(
            platform="x" if event_type == "tweet" else "bilibili",
            source_plugin=plugin,
            event_type=event_type,
            source_key=key[1],
            event_id=str(minute),
            event_time=at + timedelta(minutes=minute),
            enqueue_reason=REASON_OFFLINE_BACKLOG,
            targets=[PlannedTarget(*t) for t in (a, b, c, ("group", "012345"))],
        )
        out = await store.enqueue(req)
        if out.action == "skipped":
            return set()
        item = await store.get_item(out.item_id)
        return {(t.target_type, t.target_id) for t in item.targets}

    assert await stage(-1) == set()
    assert await stage(0) == {a}
    assert await stage(15) == {a}
    assert await stage(20) == {a, b, c}
    assert await stage(21) == {a, b, c}
    assert await store.count_pending() == 4


async def test_legacy_promotion_preserves_inline_bytes_if_dest_unwritable(
    isolated_push_db,
):
    from base64 import b64encode

    data = b"mock media" * 2000
    encoded = "base64://" + b64encode(data).decode("ascii")
    src = pending_media.externalize_segments(
        [{"type": "image", "data": {"file": encoded}}]
    )
    assert src[0]["data"]["file"].startswith("pending-media://")
    push_media_mod.PUSH_MEDIA_DIR.write_bytes(b"unavailable")
    promoted, refs, missing = push_media_mod.promote_pending_segments(src)
    assert not refs and not missing
    assert promoted[0]["data"]["file"] == encoded


async def test_storing_video_does_not_load_whole_file(isolated_push_db, monkeypatch):
    _, tmp = isolated_push_db
    data = b"abc" * 750000
    source = tmp / "clip.mp4"
    source.write_bytes(data)
    expected = push_media_mod.store_bytes(data, ext=".mp4")

    def forbid_read_bytes(*_):
        raise AssertionError("whole-file read")

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", forbid_read_bytes)
        assert push_media_mod.store_file(source) == expected
    assert push_media_mod.resolve_media_path(expected).read_bytes() == data
