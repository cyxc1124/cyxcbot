"""Platform-level invariants, independent of the monitoring plugins."""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine, event, select, text
from test_alembic_upgrade import _config
from test_push_maintenance import claim, request, reserve
from test_push_queue import _MutableClock
from test_push_queue import isolated_push_db as _isolated_push_db

from shared.db.models import PushBatch, PushDeliveryRecord, PushTargetClock
from shared.push import (
    CHANNEL_ONEBOT,
    ChannelAvailabilityService,
    PushQueueStore,
    channel_state,
    media,
)
from shared.push.pin_origins import pin_origins_with_receipts

isolated_push_db = _isolated_push_db


@pytest.mark.parametrize("when", ["reset", "recovery"])
async def test_boot_recovers_after_lock_without_a_second_connection(
    isolated_push_db, monkeypatch, when
):
    session, _ = isolated_push_db
    store = PushQueueStore()
    clock = _MutableClock(datetime(2026, 12, 1, tzinfo=timezone.utc))
    svc = ChannelAvailabilityService(clock=clock)
    item_id = (await store.enqueue(request("boot", "1001", "1002"))).item_id
    bid, _ = await claim(session, store, [item_id], interval_seconds=45)
    a, b = (await store.get_item(item_id)).targets
    await reserve(store, bid, a, b)
    await store.update_target_progress(
        item_id, "group", "1001", batch_id=bid, part_progress=1, total_parts=1
    )
    bot = object()
    monkeypatch.setattr(channel_state, "iter_onebot_bots", lambda: [bot])
    recovered = asyncio.Event()
    initialized = False

    async def recover():
        nonlocal initialized
        if not initialized:
            await svc.record_process_startup()
            initialized = True
        await store.recover_interrupted_items()
        recovered.set()

    async with session() as db:

        @event.listens_for(db.get_bind(), "checkout")
        def timeout(conn, *_):
            conn.execute("PRAGMA busy_timeout=5").close()

    if when == "recovery":
        await svc.record_process_startup()
        initialized = True
    try:
        async with session() as db, db.begin():
            await db.execute(text("BEGIN IMMEDIATE"))
            assert not await svc.initialize_queue(recover)
            await svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
            assert not svc.is_available(CHANNEL_ONEBOT)
            assert not recovered.is_set()
            clock.advance(minutes=5)
        await asyncio.wait_for(recovered.wait(), 3)
        async with asyncio.timeout(3):
            while not svc.is_available(CHANNEL_ONEBOT):
                await asyncio.sleep(0.01)
        assert svc.get_state(CHANNEL_ONEBOT).recovered_at == clock.current
        item = await store.get_item(item_id)
        assert item.status == "pending"
        assert [t.status for t in item.targets] == ["sent", "uncertain"]
        async with session() as db:
            assert (await db.get(PushBatch, bid)).status == "aborted"
            timer = await db.get(PushTargetClock, ("onebot", "group", "1002"))
            assert timer.manual_deadline - timer.last_sent_at == timedelta(seconds=45)
    finally:
        await svc.record_process_shutdown()


async def test_shutdown_stops_boot_retry(isolated_push_db):
    svc = ChannelAvailabilityService()

    async def recover():
        raise RuntimeError("temporary failure")

    assert not await svc.initialize_queue(recover)
    task = svc._startup_retry
    await svc.record_process_shutdown()
    assert task.done()
    assert not (await svc.record_channel_connected(CHANNEL_ONEBOT)).available


@pytest.mark.parametrize("owner", ["startup", "connect", "retry"])
async def test_shutdown_fences_in_progress_and_late_recovery(
    isolated_push_db, monkeypatch, owner
):
    svc = ChannelAvailabilityService()
    bot = object()
    monkeypatch.setattr(channel_state, "iter_onebot_bots", lambda: [bot])
    entered = asyncio.Event()
    finished = asyncio.Event()
    attempts = 0

    async def recover():
        nonlocal attempts
        attempts += 1
        if owner != "startup" and attempts == 1:
            raise RuntimeError("boot locked")
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async with asyncio.timeout(3):
        if owner == "startup":
            caller = asyncio.create_task(svc.initialize_queue(recover))
        else:
            assert not await svc.initialize_queue(recover)
            caller = None
            if owner == "connect":
                caller = asyncio.create_task(
                    svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
                )
        await entered.wait()
        await svc.record_process_shutdown()
        assert finished.is_set()
        if caller is not None:
            await caller
        assert svc._startup_retry is None and svc._startup_task is None
        before = svc.snapshot_all()
        assert not await svc.initialize_queue(recover)
        await svc.record_process_startup()
        await svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
        assert svc.stopping and svc.snapshot_all() == before
        assert not any(s.available for s in before.values())
        assert not any(
            s.available
            for s in (await ChannelAvailabilityService().load_from_db()).values()
        )


@pytest.mark.parametrize("parts", [1, 2])
async def test_confirmed_part_still_needs_clock_after_crash(isolated_push_db, parts):
    session, _ = isolated_push_db
    store = PushQueueStore()
    item_id = (await store.enqueue(request("confirmed", "1001"))).item_id
    bid, _ = await claim(session, store, [item_id], interval_seconds=12)
    target = (await store.get_item(item_id)).targets[0]
    await reserve(store, bid, target)
    await store.update_target_progress(
        item_id,
        "group",
        "1001",
        batch_id=bid,
        part_progress=1,
        total_parts=parts,
        keep_in_flight=True,
    )
    await store.recover_interrupted_items()
    assert await store.recover_interrupted_items() == (0, 0)
    target = (await store.get_item(item_id)).targets[0]
    assert target.in_flight_part is None and target.owner_batch_id is None
    assert target.part_progress == 1 and target.status == (
        "sent" if parts == 1 else "pending"
    )
    async with session() as db:
        batch = await db.get(PushBatch, bid)
        assert batch.status == ("completed" if parts == 1 else "aborted")
        records = (await db.scalars(select(PushDeliveryRecord))).all()
        assert len(records) == 1
        assert records[0].target_succeeded == int(parts == 1)
        timer = await db.get(PushTargetClock, ("onebot", "group", "1001"))
        assert timer.manual_deadline - timer.last_sent_at == timedelta(seconds=12)


@pytest.mark.parametrize("subscription,expected", [("new", 200), ("old", 100)])
def test_old_pin_receipt_does_not_overwrite_confirmed_rejoin(subscription, expected):
    state = SimpleNamespace(
        pin_origins={"group:1001": [subscription, 200]},
        pinned_queue_item_id=12,
        pinned_dynamic_id=100,
        uid="1",
    )
    recipient = SimpleNamespace(
        target_type="group",
        target_id="1001",
        subscription_id="old",
        status="sent",
        part_progress=1,
    )
    item = SimpleNamespace(
        id=12,
        source_plugin="dynamic_monitor",
        event_type="pinned",
        source_key="1",
        event_id="100",
        targets=[recipient],
    )
    assert pin_origins_with_receipts(state, item) == {
        "group:1001": [subscription, expected]
    }


def test_only_stale_owned_temporaries_are_pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path)
    current = 100000
    for name in [
        "." + "1" * 32 + ".tmp",
        "2" * 64 + ".mp4.12345678.tmp",
        ".unrelated.tmp",
    ]:
        path = tmp_path / name
        path.write_bytes(b"tmp")
        os.utime(path, (0, 0))
    recent = tmp_path / ("." + "9" * 32 + ".tmp")
    recent.touch()
    assert media.prune_unreferenced_media(set(), now=current) == 2
    assert recent.is_file() and (tmp_path / ".unrelated.tmp").is_file()


def test_upgrade_joins_live_aliases_and_preserves_terminal_receipt(tmp_path):
    cfg, path = _config(tmp_path)
    command.upgrade(cfg, "eb93d1046a76")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO shared_db_livetarget (id,room_id,enabled,at_all,created_at,updated_at) VALUES (1,'0777',1,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),(2,'777',1,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),(3,'00777',0,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_livetargetgroup(live_target_id,group_id) VALUES (1,'01001'),(2,'1002'),(3,'1003')"
            )
            db.execute(
                text(
                    "INSERT INTO shared_db_pushsubscriptionstate(source_plugin,source_key,members,joined_at) VALUES ('live_monitor','777',:members,:starts)"
                ),
                dict(
                    members=json.dumps({"group:1002": "subscription"}),
                    starts=json.dumps({"group:1002": "2026-12-01T12:00:00+00:00"}),
                ),
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueueitem(id,dedupe_key,platform,source_plugin,event_type,source_key,event_id,status,summary,payload_json,observed_at,enqueue_reason,created_at,updated_at) VALUES (7,'key','bilibili','live_monitor','live_start','0777','0777:123','completed','x','{}',CURRENT_TIMESTAMP,'offline',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
            db.exec_driver_sql(
                "INSERT INTO shared_db_pushqueuetarget(item_id,channel,target_type,target_id,status,updated_at) VALUES (7,'onebot','group','01001','sent',CURRENT_TIMESTAMP),(7,'onebot','group','1001','skipped',CURRENT_TIMESTAMP)"
            )
        for _ in range(2):
            command.upgrade(cfg, "head")
            with engine.connect() as db:
                assert (
                    db.exec_driver_sql(
                        "SELECT target_id FROM shared_db_pushqueuetarget WHERE status='sent'"
                    ).scalar_one()
                    == "1001"
                )
                assert (
                    db.exec_driver_sql(
                        "SELECT count(*) FROM shared_db_pushqueuetarget"
                    ).scalar_one()
                    == 2
                )
                rows = db.exec_driver_sql(
                    "SELECT source_key,members,joined_at FROM shared_db_pushsubscriptionstate"
                ).all()
                assert {row.source_key for row in rows} == {"0777", "777"}
                for row in rows:
                    assert json.loads(row.members) == {
                        "group:1001": "",
                        "group:1002": "subscription",
                    }
                    assert json.loads(row.joined_at) == {
                        "group:1002": "2026-12-01T12:00:00+00:00"
                    }
                assert not db.exec_driver_sql("PRAGMA foreign_key_check").all()
            command.downgrade(cfg, "eb93d1046a76")
    finally:
        engine.dispose()


@pytest.mark.parametrize("occupied", [False, True])
async def test_readiness_includes_real_settings_and_runtime_after_write_lock(
    isolated_push_db, monkeypatch, occupied
):
    from unittest.mock import AsyncMock, MagicMock

    from admin import startup
    from shared import push
    from shared.adapter import official_runtime
    from shared.config import service
    from shared.db.models import DynamicTarget, DynamicTargetGroup, SystemSetting
    from shared.logging import levels

    factory, _ = isolated_push_db
    cfg = service.ConfigService()
    svc = ChannelAvailabilityService()
    store = PushQueueStore()
    bot = object()
    ready = []
    stops = []
    driver = SimpleNamespace(
        _lifespan=SimpleNamespace(on_ready=ready.append),
        on_shutdown=stops.append,
        on_bot_connect=MagicMock(),
        on_bot_disconnect=MagicMock(),
    )
    monkeypatch.setattr(startup, "driver", driver)
    monkeypatch.setattr(startup, "_push_shutdown_registered", False, raising=False)
    monkeypatch.setattr(startup, "_register_push_cleanup_job", MagicMock())
    monkeypatch.setattr(channel_state, "_hooks_installed", False)
    monkeypatch.setattr(channel_state, "iter_onebot_bots", lambda: [bot])
    monkeypatch.setattr(push, "get_channel_availability_service", lambda: svc)
    monkeypatch.setattr(push, "get_push_queue_store", lambda: store)
    monkeypatch.setattr(service, "get_session", factory)
    monkeypatch.setattr(service, "get_config_service", lambda: cfg)
    monkeypatch.setattr(official_runtime, "apply_official_runtime", AsyncMock())
    monkeypatch.setattr(levels, "on_config_reload", AsyncMock())
    async with factory() as db, db.begin():
        db.add(
            DynamicTarget(
                uid="100", name="test", groups=[DynamicTargetGroup(group_id="1001")]
            )
        )
        db.add(SystemSetting(key="live_monitor_interval", value="180"))

        @event.listens_for(db.get_bind(), "checkout")
        def short_timeout(conn, *_):
            conn.execute("PRAGMA busy_timeout=5").close()

    monitor = AsyncMock()
    try:
        async with factory() as db, db.begin():
            if occupied:
                await db.execute(text("BEGIN IMMEDIATE"))
            await startup.init_shared_services()
            if hasattr(push, "get_push_dispatcher"):
                assert "_shutdown_push_dispatcher" in {f.__name__ for f in stops}
            for cb in ready:
                await cb()
            cfg.register_reload_callback(monitor)
            await svc.record_channel_connected(CHANNEL_ONEBOT, verify_connected=True)
            if occupied:
                assert not svc.is_available(CHANNEL_ONEBOT)
                official_runtime.apply_official_runtime.assert_not_awaited()
        async with asyncio.timeout(4):
            while not svc.is_available(CHANNEL_ONEBOT):
                await asyncio.sleep(0.01)
        snapshot = cfg.get_snapshot()
        assert snapshot.live_monitor_interval == 180
        assert snapshot.dynamic_monitor_mapping == {"100": ["1001"]}
        assert official_runtime.on_config_reload in cfg._reload_callbacks
        official_runtime.apply_official_runtime.assert_awaited_once_with(
            snapshot, start_websocket=occupied
        )
        if occupied:
            monitor.assert_awaited_once_with(snapshot)
        startup._register_push_cleanup_job.assert_called_once_with(store)
    finally:
        await svc.record_process_shutdown()


@pytest.mark.parametrize(
    "status,identified,expected",
    [
        ("sent", True, "sent"),
        ("sent", False, "uncertain"),
        ("pending", False, "pending"),
    ],
)
async def test_first_observation_caps_members_when_time_is_unknown(
    isolated_push_db, monkeypatch, status, identified, expected
):
    from shared.push import PlannedTarget, ensure_utc, subscriptions

    factory, _ = isolated_push_db
    clock = _MutableClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(subscriptions, "utcnow", clock)
    store = PushQueueStore()

    async def update(*ids):
        async with factory() as db, db.begin():
            await subscriptions.update_subscriptions(
                db,
                "dynamic_monitor",
                "100",
                {("group", target) for target in ids},
                previous=set(),
            )

    await update("1001")
    clock.advance(minutes=1)
    first = request("obs", "1001")
    if identified:
        async with factory() as db:
            first.subscription_scope = await subscriptions.capture_subscriptions(
                "dynamic_monitor", "100", ["1001"], [], session=db
            )
        assert first.subscription_scope["group:1001"]
    first.targets = [PlannedTarget("group", "1001", status=status)]
    first.observed_at = clock()
    first.event_time_reliable = False
    item_id = (await store.enqueue(first)).item_id
    clock.advance(minutes=1)
    await update("1001", "1002")
    clock.advance(minutes=1)
    retry = request("obs", "1001", "1002")
    retry.event_time_reliable = False
    retry.observed_at = clock()
    await store.enqueue(retry)
    item = await store.get_item(item_id)
    assert ensure_utc(item.observed_at) == first.observed_at
    assert [(t.target_id, t.status) for t in item.targets] == [("1001", expected)]
