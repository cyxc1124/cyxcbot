"""Persisted push policy, command replays and automatic admission."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from push_collection import stage_collected
from sqlalchemy import event
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as _api_env
from test_push_admin_auto import _stage

from shared.db.models import PushDispatchJob
from shared.push import policy
from shared.push.types import ensure_utc

api_env = _api_env
TIMEOUT = policy.TIMEOUT_KEY
INTERVAL = "push_target_interval_seconds"
RATE = "push_auto_rate_limit_enabled"
PUSH = "/api/v1/push/settings"
GENERAL = "/api/v1/settings"


async def _patch(env, body, path=PUSH, *, status=200):
    response = await env["client"].patch(path, headers=env["admin_headers"], json=body)
    assert response.status_code == status, response.text
    return response.json() if status == 200 else None


async def _read(env, path=PUSH):
    response = await env["client"].get(path, headers=env["admin_headers"])
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("path", [GENERAL, PUSH])
async def test_failed_reload_and_idempotent_retry(api_env, monkeypatch, path):
    env = api_env
    original = await _patch(env, {TIMEOUT: 90})
    cfg = env["cfg"]
    body = {
        TIMEOUT: 0,
        "expected_version": original["push_version"],
        "command_id": "save_1",
    }

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        await _patch(env, body, path, status=503)
    for endpoint in (PUSH, GENERAL):
        row = await _read(env, endpoint)
        assert row[TIMEOUT] == 0 and row["push_effective"][TIMEOUT] == 90
        assert row["push_version"] == 2 and row["push_effective_version"] == 1
        assert not row["push_synced"]
    replay = await _patch(env, body, path)
    assert replay["push_applied"] and replay["replayed"]
    assert replay["command_version"] == replay["push_effective_version"] == 2
    await _patch(env, {**body, TIMEOUT: 1}, path, status=409)
    await _patch(env, {TIMEOUT: 5}, GENERAL)
    replay = await _patch(env, body, path)
    assert replay["replayed"] and not replay["push_applied"]
    assert replay["push_version"] == 3 and replay[TIMEOUT] == 5
    assert replay["command_id"] == "save_1" and replay["command_version"] == 2


async def test_expected_values_apply_only_to_changed_fields(api_env):
    env = api_env
    await _patch(env, {INTERVAL: 9, "expected_version": 0})
    await _patch(env, {RATE: True, "expected_version": 0}, GENERAL, status=409)
    result = await _patch(env, {RATE: True, "expected": {RATE: False}}, GENERAL)
    assert result[INTERVAL] == 9 and result[RATE] is True
    await _patch(env, {INTERVAL: 6, "expected": {INTERVAL: 15}}, status=409)
    await _patch(env, {TIMEOUT: 5, "expected": {RATE: True}}, status=400)
    assert (await _read(env))["push_version"] == 2


async def test_slow_reload_does_not_confirm_stale_values(api_env, monkeypatch):
    env = api_env
    entered, resume, overwritten = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cfg = env["cfg"]
    load = cfg.load
    original = cfg.set_settings

    async def wait():
        entered.set()
        await resume.wait()
        return await load()

    async def save(values, **kwargs):
        result = await original(values, **kwargs)
        if values.get(TIMEOUT) == "0":
            overwritten.set()
        return result

    monkeypatch.setattr(cfg, "load", wait)
    monkeypatch.setattr(cfg, "set_settings", save)
    first = asyncio.create_task(_patch(env, {TIMEOUT: 5}))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        saved = await _read(env)
        assert saved[TIMEOUT] == 5 and saved["push_effective"][TIMEOUT] == 0
        assert not saved["push_synced"]
        second = asyncio.create_task(_patch(env, {TIMEOUT: 0}, GENERAL))
        await asyncio.wait_for(overwritten.wait(), 3)
        # Both values are now zero but the intermediate reload hasn't finished.
        pending = await _read(env)
        assert pending[TIMEOUT] == pending["push_effective"][TIMEOUT] == 0
        assert not pending["push_synced"]
    finally:
        resume.set()
    old, current = await asyncio.gather(first, second)
    assert not old["push_applied"] and old["command_version"] == 1
    assert current["push_applied"] and current["command_version"] == 2


async def test_delayed_callback_does_not_claim_sync(api_env):
    env = api_env
    entered, resume = asyncio.Event(), asyncio.Event()

    async def callback(_):
        entered.set()
        await resume.wait()

    env["cfg"].register_reload_callback(callback)
    patch = asyncio.create_task(_patch(env, {TIMEOUT: 3}))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        saved = await _read(env)
        assert saved[TIMEOUT] == 3 and saved["push_effective"][TIMEOUT] == 0
        assert saved["push_effective_version"] == 0
        assert not saved["push_synced"]
    finally:
        resume.set()
    assert (await patch)["push_synced"]


@pytest.mark.parametrize("path", [GENERAL, PUSH])
async def test_approval_uses_committed_values_and_retains_earliest_cutoff(
    api_env, monkeypatch, path
):
    env = api_env
    cfg, dispatcher = env["cfg"], env["dispatcher"]
    await cfg.set_settings({RATE: "true", INTERVAL: "21"})
    request = replace(_claim_request("10001", "10002"), event_type="video")
    staged = await _stage(env, request)
    assert staged.auto_rate_limit_enabled and staged.interval_seconds == 21
    assert not cfg.get_snapshot().push_auto_rate_limit_enabled
    second = await _stage(env, replace(request, event_id="202", event_type="dynamic"))
    entered, resume = asyncio.Event(), asyncio.Event()
    original = dispatcher.store.plan_epochs

    async def pause(*args):
        entered.set()
        await resume.wait()
        return await original(*args)

    monkeypatch.setattr(dispatcher.store, "plan_epochs", pause)
    task = dispatcher.start_auto(staged)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await _patch(env, {TIMEOUT: 1}, path)
        await _patch(env, {TIMEOUT: 0}, path)
        async with dispatcher.session() as session:
            for item, phase in ((staged, "claimed"), (second, "ready")):
                job = await session.get(PushDispatchJob, item.batch_id)
                assert job.phase == phase
                assert ensure_utc(
                    job.auto_deadline_at
                ) == request.event_time + timedelta(minutes=1)
    finally:
        resume.set()
        await task
        await dispatcher.shutdown()


async def test_rollback_preserves_policy_and_job(api_env):
    env = api_env
    dispatcher = env["dispatcher"]
    staged = await _stage(env, _claim_request("10001"))
    async with dispatcher.session() as session:
        engine = session.bind.sync_engine

    def fail(_, __, statement, *args):
        if (
            statement.startswith(
                (
                    "INSERT INTO shared_db_systemsetting",
                    "UPDATE shared_db_systemsetting",
                )
            )
            and "DO NOTHING" not in statement
        ):
            raise RuntimeError("settings write failed")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="settings write failed"):
            await env["cfg"].set_settings({TIMEOUT: "1"})
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    assert (await _read(env))["push_version"] == 0
    async with dispatcher.session() as session:
        assert (
            await session.get(PushDispatchJob, staged.batch_id)
        ).auto_deadline_at is None
    await dispatcher.shutdown()


@pytest.mark.parametrize("path", [PUSH, GENERAL])
async def test_relaxation_requires_successful_reload(api_env, monkeypatch, path):
    env = api_env
    cfg, dispatcher = env["cfg"], env["dispatcher"]
    await _patch(env, {TIMEOUT: 1})
    request = _claim_request("10001")

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        await _patch(env, {TIMEOUT: 0}, path, status=503)
    staged = await _stage(env, request)
    async with dispatcher.session() as session:
        job = await session.get(PushDispatchJob, staged.batch_id)
        assert ensure_utc(job.auto_deadline_at) == request.event_time + timedelta(
            minutes=1
        )
    await cfg.reload()
    second = await _stage(env, replace(request, event_id="202"))
    async with dispatcher.session() as session:
        assert (
            await session.get(PushDispatchJob, second.batch_id)
        ).auto_deadline_at is None
    await dispatcher.shutdown()


async def test_pending_relaxation_cannot_erase_failed_tightening(api_env, monkeypatch):
    env = api_env
    cfg, dispatcher = env["cfg"], env["dispatcher"]

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        await _patch(env, {TIMEOUT: 1}, status=503)
        await _patch(env, {TIMEOUT: 0}, status=503)
    request = _claim_request("10001")
    item = await _stage(env, request)
    async with dispatcher.session() as session:
        job = await session.get(PushDispatchJob, item.batch_id)
        assert ensure_utc(job.auto_deadline_at) == request.event_time + timedelta(
            minutes=1
        )
    await dispatcher.shutdown()


async def test_approval_and_tightening_serialize(api_env, monkeypatch):
    env = api_env
    dispatcher = env["dispatcher"]
    request = _claim_request("10001")
    started = asyncio.Event()
    original = policy.read_policy

    async def observe(*args, **kwargs):
        started.set()
        return await original(*args, **kwargs)

    async with dispatcher.session() as session, session.begin():
        staged = await stage_collected(
            dispatcher, request, session=session, auto_targets={("group", "10001")}
        )
        monkeypatch.setattr(policy, "read_policy", observe)
        patch = asyncio.create_task(_patch(env, {TIMEOUT: 1}))
        await asyncio.wait_for(started.wait(), 3)
        assert not patch.done()
    assert (await patch)["push_applied"]
    async with dispatcher.session() as session:
        job = await session.get(PushDispatchJob, staged.batch_id)
        assert ensure_utc(job.auto_deadline_at) == request.event_time + timedelta(
            minutes=1
        )
    await dispatcher.shutdown()


async def test_pending_update_preserves_tighter_limit_without_releasing_backlog(
    api_env, monkeypatch
):
    from test_push_admin_api import _SimpleHandler
    from test_push_admin_contract import _api

    env = api_env
    cfg, dispatcher = env["cfg"], env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001", "10002"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    held = await dispatcher.store.enqueue(
        replace(_claim_request("10001"), event_id="held")
    )

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as mp:
        mp.setattr(cfg, "load", fail)
        await _patch(env, {RATE: True}, status=503)
    original = await _stage(env, _claim_request("10001"))
    await dispatcher.start_auto(original)
    row = await _api(env, f"queue/{original.item_id}")
    assert original.auto_rate_limit_enabled and original.interval_seconds == 15
    assert row["status"] == "completed" and handler.sent == [("201", "10001")]
    assert not (await _read(env))["push_synced"]
    await cfg.reload()
    newer = await _stage(env, replace(_claim_request("10002"), event_id="202"))
    await dispatcher.start_auto(newer)
    assert handler.sent == [("201", "10001"), ("202", "10002")]
    assert (await _api(env, f"queue/{held.item_id}"))["status"] == "pending"
    assert (await _api(env, "summary"))["pending_count"] == 1


@pytest.mark.parametrize("path", [PUSH, GENERAL])
async def test_commit_without_driver_reply_cannot_relax_the_effective_limit(
    api_env, monkeypatch, path
):
    import aiosqlite
    from test_push_admin_api import _SimpleHandler
    from test_push_admin_contract import _api

    env = api_env
    d = env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    await _patch(env, {RATE: True})
    async with d.session() as db:
        if db.get_bind().dialect.name != "sqlite":
            pytest.skip("aiosqlite COMMIT driver fault")
        engine = db.get_bind().engine
    writers = []

    def changed(conn, cursor, stmt, *_):
        if stmt.startswith("UPDATE shared_db_systemsetting"):
            writers.append(conn.connection.driver_connection)

    commit = aiosqlite.Connection.commit

    async def no_reply(conn):
        await commit(conn)
        if writers and writers[0] is conn:
            writers.clear()
            raise OSError("lost reply after commit")

    command = {RATE: False, "command_id": "relax"}
    event.listen(engine, "after_cursor_execute", changed)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(aiosqlite.Connection, "commit", no_reply)
            mp.setattr(env["client"]._transport, "raise_app_exceptions", False)
            await _patch(env, command, path, status=500)
    finally:
        event.remove(engine, "after_cursor_execute", changed)
    staged = await _stage(env, _claim_request("10001"))
    await d.start_auto(staged)
    row = await _api(env, f"queue/{staged.item_id}")
    assert staged.auto_rate_limit_enabled and staged.interval_seconds == 15
    assert row["status"] == "completed" and handler.sent == [("201", "10001")]
    saved = await _read(env)
    assert (
        not saved["push_synced"] and saved["push_effective"][RATE] and not saved[RATE]
    )
    ack = await _patch(env, command, path)
    assert ack["push_applied"] and ack["replayed"] and ack["push_version"] == 2


@pytest.mark.parametrize("change", [{RATE: False}, {INTERVAL: 1}, {INTERVAL: 4}])
@pytest.mark.parametrize("first,second", [(PUSH, GENERAL), (GENERAL, PUSH)])
async def test_unapplied_rate_cannot_weaken_an_approved_plan(
    api_env, monkeypatch, first, second, change
):
    from shared.db.models import PushBatch

    await _patch(api_env, {RATE: True, INTERVAL: 2}, first)

    async def fail():
        raise RuntimeError("reload failed")

    with monkeypatch.context() as patch:
        patch.setattr(api_env["cfg"], "load", fail)
        await _patch(api_env, change, second, status=503)
    saved = await _read(api_env)
    assert not saved["push_synced"] and saved["push_effective"][RATE]
    assert saved["push_effective"][INTERVAL] == 2
    staged = await _stage(api_env, _claim_request("10001"))
    restored = await _patch(api_env, {RATE: True, INTERVAL: 2}, first)
    assert restored["push_synced"]
    async with api_env["dispatcher"].session() as db:
        job = await db.get(PushDispatchJob, staged.batch_id)
        batch = await db.get(PushBatch, staged.batch_id)
        assert job.auto_rate_limit_enabled and staged.auto_rate_limit_enabled
        assert (
            batch.interval_seconds
            == staged.interval_seconds
            == max(2, change.get(INTERVAL, 0))
        )
    fresh = await _patch(api_env, {RATE: False, INTERVAL: 1}, second)
    assert fresh["push_applied"]
    new = await _stage(api_env, replace(_claim_request("10001"), event_id="202"))
    assert not new.auto_rate_limit_enabled and new.interval_seconds == 1


@pytest.mark.parametrize("pause", ["validation", "deadline_read"])
async def test_lost_deadline_notification_before_render_is_recovered(
    api_env, monkeypatch, pause
):
    from test_push_admin_api import _SimpleHandler
    from test_push_admin_contract import _api

    from shared.db.defaults import utcnow
    from shared.push import CHANNEL_ONEBOT

    d = api_env["dispatcher"]
    await d.channel_service.record_channel_disconnected(
        CHANNEL_ONEBOT, still_connected=False, at=utcnow() - timedelta(minutes=10)
    )
    await d.channel_service.record_channel_connected(
        CHANNEL_ONEBOT, at=utcnow() - timedelta(minutes=9)
    )
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    started, resume = asyncio.Event(), asyncio.Event()
    rendered = []
    validate, prepare = handler.validate_before_release, handler.prepare_message

    from sqlalchemy.ext.asyncio import AsyncSession

    validated = False
    original_scalar = AsyncSession.scalar

    async def blocked(item):
        nonlocal validated
        if pause == "validation":
            started.set()
            await resume.wait()
        result = await validate(item)
        validated = True
        return result

    async def delayed_read(db, stmt, *args, **kwargs):
        result = await original_scalar(db, stmt, *args, **kwargs)
        if validated and not started.is_set() and "auto_deadline_at" in str(stmt):
            started.set()
            await resume.wait()
        return result

    if pause == "deadline_read":
        monkeypatch.setattr(AsyncSession, "scalar", delayed_read)

    async def render(item, *, at_all):
        rendered.append(item.id)
        return await prepare(item, at_all=at_all)

    monkeypatch.setattr(handler, "validate_before_release", blocked)
    monkeypatch.setattr(handler, "prepare_message", render)
    stale = replace(
        _claim_request("10001"), event_time=utcnow() - timedelta(seconds=100)
    )
    staged = await _stage(api_env, stale)
    task = d.start_auto(staged)
    try:
        await asyncio.wait_for(started.wait(), 3)
        # Drop both fast notifications, including the one during reload. The
        # worker must independently read the original stored limit after validation.
        with monkeypatch.context() as patch:
            patch.setattr(d, "tighten_deadlines", lambda _deadlines: None)
            await _patch(api_env, {TIMEOUT: 1}, GENERAL)
            await _patch(api_env, {TIMEOUT: 0}, PUSH)
    finally:
        resume.set()
        await asyncio.wait_for(task, 4)
    row = await _api(api_env, f"queue/{staged.item_id}")
    assert not handler.sent and not rendered
    assert row["status"] == "pending" and row["enqueue_reason"] == "online_timeout"
    assert "时限" in row["status_reason"] and "时限" in row["records"][0]["reason"]


@pytest.mark.parametrize("first, second", [(PUSH, GENERAL), (GENERAL, PUSH)])
async def test_unsynced_release_uses_stricter_interval(
    api_env, monkeypatch, first, second
):
    from test_push_admin_api import _SimpleHandler
    from test_push_admin_contract import _api, _selection

    d = api_env["dispatcher"]
    d.register_handler("dynamic_monitor", _SimpleHandler({"100": {"10001"}}))
    await _patch(api_env, {INTERVAL: 3}, first)

    async def fail():
        raise RuntimeError("reload not applied")

    with monkeypatch.context() as mp:
        mp.setattr(api_env["cfg"], "load", fail)
        await _patch(api_env, {INTERVAL: 1}, second, status=503)
    saved = await _read(api_env, first)
    assert not saved["push_synced"] and saved[INTERVAL] == 1
    assert saved["release_interval_seconds"] == 3
    out = await d.store.enqueue(_claim_request("10001"))
    row = await _api(api_env, f"queue/{out.item_id}")
    body = {"items": [_selection(row)], "expected_interval_seconds": 1}
    await _api(api_env, "queue/release", body, status=409)
    body["expected_interval_seconds"] = 3
    result = await _api(api_env, "queue/release", body)
    assert result["batch"]["interval_seconds"] == 3
    await d.wait_for_batch(result["batch"]["id"])
    await api_env["cfg"].reload()
    assert (await _read(api_env, second))["release_interval_seconds"] == 1


async def test_unrelated_reload_failure_keeps_applied_policy_synced(api_env):
    first = await _patch(api_env, {INTERVAL: 2})

    async def fail(_):
        raise RuntimeError("unrelated callback failure")

    remove = api_env["cfg"].register_reload_callback(fail)
    try:
        saved = await _patch(api_env, {"log_level": "WARNING"}, GENERAL)
        assert saved["push_version"] == first["push_effective_version"]
        assert saved["push_synced"] and not api_env["cfg"].push_policy_pending
        changed = await _patch(api_env, {INTERVAL: 3})
        assert not changed["push_synced"] and api_env["cfg"].push_policy_pending
        assert changed["release_interval_seconds"] == 3
    finally:
        remove()


@pytest.mark.parametrize("path", [PUSH, GENERAL])
async def test_preview_observes_tightening_during_read(api_env, monkeypatch, path):
    env = api_env
    cfg = env["cfg"]
    await _patch(env, {INTERVAL: 1})
    method = "read_push_policy"
    read = getattr(cfg, method)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await read()

    async def fail():
        raise RuntimeError("simulated reload failure")

    monkeypatch.setattr(cfg, method, delayed)
    monkeypatch.setattr(cfg, "load", fail)
    task = asyncio.create_task(_read(env, path))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        await _patch(env, {INTERVAL: 12}, status=503)
        await _patch(env, {INTERVAL: 2}, status=503)
    finally:
        release.set()
        result = await task
    assert result[INTERVAL] == 2 and result["push_effective"][INTERVAL] == 1
    assert result["release_interval_seconds"] == 12
