"""Command decisions and receipt ownership across retries and restarts."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api, _onebot

from admin.services.push.commands import ignore_push_items
from shared.db.defaults import utcnow
from shared.db.models import PushCommand, PushDispatchJob
from shared.push import (
    ChannelAvailabilityService,
    PushDispatcher,
    TargetRateLimiter,
    approvals,
    outbox,
    set_channel_availability_service,
    set_push_dispatcher,
    set_target_rate_limiter,
)
from shared.push.approvals import approve_release
from shared.push.command_store import CommandConflict, reserve_command
from shared.push.policy import read_policy

api_env = _api_env


async def test_shutdown_while_waiting_for_sql_writer_rejects_command_across_restart(
    api_env,
):
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    iid = (await d.store.enqueue(_claim_request("10001"))).item_id
    request = dict(
        items=[dict(id=iid, version=1)],
        command_id="blocked",
        expected_interval_seconds=15,
    )
    writing = asyncio.Event()
    async with d.session() as writer:
        # Contend for the same policy row on PostgreSQL and the writer on SQLite.
        await read_policy(writer, lock=True)
        engine = writer.get_bind()

        def waiting(conn, cursor, sql, *args):
            if sql.lstrip().upper().startswith(("INSERT", "UPDATE")):
                writing.set()

        event.listen(engine, "before_cursor_execute", waiting)
        pending = asyncio.create_task(_api(api_env, "queue/release", request))
        try:
            await asyncio.wait_for(writing.wait(), 3)
            api_env["ch_svc"].begin_shutdown()
            stopping = asyncio.create_task(d.shutdown(), eager_start=True)
            assert d._closing and not pending.done()
        finally:
            event.remove(engine, "before_cursor_execute", waiting)
            await writer.rollback()

    denied = await pending
    await stopping
    assert denied["results"][0]["status"] == "conflict"
    assert "正在关闭" in denied["results"][0]["message"]
    assert denied["batch"] is None and not denied["accepted_ids"]
    assert not await d.list_batches()
    async with d.session() as db:
        assert await db.scalar(select(PushDispatchJob)) is None

    await api_env["ch_svc"].record_process_shutdown()
    channels, limiter = ChannelAvailabilityService(), TargetRateLimiter()
    restarted = PushDispatcher(
        store=d.store, channel_service=channels, rate_limiter=limiter
    )
    set_push_dispatcher(restarted)
    set_channel_availability_service(channels)
    set_target_rate_limiter(limiter)
    await channels.record_process_startup()
    await restarted.store.recover_interrupted_items()
    await channels.record_channel_connected("onebot")
    restarted.register_handler("dynamic_monitor", handler)

    assert await _api(api_env, "queue/release", request) == denied
    await _api(api_env, "queue/release", {**request, "at_all": True}, status=409)
    assert not handler.sent and (await d.store.get_item(iid)).version == 1
    fresh = await _api(api_env, "queue/release", {**request, "command_id": "fresh"})
    await restarted.wait_for_batch(fresh["batch"]["id"])
    assert handler.sent == [("201", "10001")]
    await restarted.shutdown()


async def test_ignore_retry_returns_original_decision_even_after_cleanup(api_env):
    store = api_env["store"]
    iid = (await store.enqueue(_claim_request("10001"))).item_id
    items = [{"id": iid, "version": 1}, {"id": iid + 1, "version": 1}]
    request = dict(items=items, command_id="ignore-1", reason="过期")
    first, retry = await asyncio.gather(
        *(_api(api_env, "queue/ignore", request) for _ in range(2))
    )
    assert first == retry
    assert first["ignored_ids"] == [iid]
    assert [row["status"] for row in retry["results"]] == ["ignored", "not_found"]
    assert (await _api(api_env, "records"))["total"] == 1
    for change in (dict(reason="改为不需要"), dict(items=items[:1])):
        await _api(api_env, "queue/ignore", {**request, **change}, status=409)
    await _api(api_env, "queue/ignore", {**request, "command_id": "!"}, status=422)
    for actor in ("admin", "another"):
        decision = await ignore_push_items(
            {iid: 1}, actor=actor, command_id=None if actor == "admin" else "ignore-1"
        )
        assert decision["results"][0]["message"] == "该消息已忽略"
        assert not decision["ignored_ids"]

    await store.cleanup_terminal_items(now=utcnow() + timedelta(days=35))
    assert await store.get_item(iid) is None
    new = await store.enqueue(replace(_claim_request("10001"), event_id="202"))
    assert new.item_id == iid + 1
    replay = await _api(api_env, "queue/ignore", {**request, "items": items[::-1]})
    assert replay == first
    assert (await store.get_item(new.item_id)).status == "pending"
    assert (await _api(api_env, "records"))["total"] == 1


async def test_ignore_failure_rolls_back_identifier_and_audit(api_env, monkeypatch):
    d = api_env["dispatcher"]
    iid = (await d.store.enqueue(_claim_request("10001"))).item_id
    original = d.store.record_delivery

    async def fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("injected audit failure")

    with monkeypatch.context() as patch:
        patch.setattr(d.store, "record_delivery", fail)
        with pytest.raises(RuntimeError, match="audit failure"):
            await ignore_push_items({iid: 1}, actor="admin", command_id="one")
    async with d.session() as db:
        assert await db.scalar(select(PushCommand)) is None
    assert (await d.store.get_item(iid)).status == "pending"
    assert (await _api(api_env, "records"))["total"] == 0
    result = await ignore_push_items({iid: 1}, actor="admin", command_id="one")
    assert result["ignored_ids"] == [iid]
    assert (await _api(api_env, "records"))["total"] == 1


async def test_concurrent_settings_retries_share_one_decision(api_env):
    d = api_env["dispatcher"]

    async def write(version, payload):
        async with d.session() as db, db.begin():
            row = await reserve_command(
                db, action="settings", actor="admin", command_id="same", payload=payload
            )
            if row.result is None:
                row.result = {"version": version}
            return row.result

    first, other = await asyncio.gather(write(2, {"i": 7}), write(3, {"i": 7}))
    assert first == other
    assert first["version"] in (2, 3)
    with pytest.raises(CommandConflict):
        await write(4, {"i": 10})


@pytest.mark.parametrize("restart", [False, True])
async def test_abort_unclaimed_batch_recovered_without_its_worker(api_env, restart):
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    iid = (await d.store.enqueue(_claim_request("10001"))).item_id
    result = await approve_release(
        d.store,
        d.session,
        [iid],
        run_id=d._run_id,
        resolve_interval=d._resolve_interval,
        epochs=d._epochs(),
        closing=lambda: False,
        actor="release-admin",
        command_id="release-id",
    )
    bid = result.batch_id
    path = f"batches/{bid}/abort"
    accepted = await _api(api_env, path, {}, status=202)
    assert accepted["batch"]["execution_phase"] == "stopping"
    assert accepted["batch"]["error"] == "admin 已请求中止"
    await d.abort_batch(bid, actor="second", wait_for_completion=False)
    async with d.session() as db, db.begin():
        assert not await outbox.take_job(
            db, bid, d._run_id, d._run_id, ticket=result.ticket
        )
    if restart:
        await d.store.recover_interrupted_items()
    else:
        await d.reconcile()
    await d.store.recover_interrupted_items()
    final = await _api(api_env, path, {})
    assert final["batch"]["status"] == "aborted"
    assert final["batch"]["error"] == "admin 已请求中止"
    assert final["pending_count"] == 1
    assert not handler.sent
    assert (await _api(api_env, "records"))["total"] == 1
    async with d.session() as db:
        assert (await db.get(PushDispatchJob, bid)).phase == outbox.CLOSED


@pytest.mark.parametrize("saved,stale,approved", [(7, 7, 15), (25, 15, 25)])
async def test_release_checks_committed_interval_before_reload(
    api_env, saved, stale, approved
):
    from shared.db.models import SystemSetting

    d = api_env["dispatcher"]
    h = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", h)
    iid = (await d.store.enqueue(_claim_request("10001"))).item_id
    request = {
        "items": [{"id": iid, "version": 1}],
        "command_id": "original",
        "expected_interval_seconds": stale,
    }
    async with d.session() as db, db.begin():
        await db.merge(
            SystemSetting(key="push_target_interval_seconds", value=str(saved))
        )
    assert api_env["cfg"].get_snapshot().push_target_interval_seconds == 15
    await _api(api_env, "queue/release", request, status=409)
    assert not await d.list_batches()
    assert (await d.store.get_item(iid)).version == 1
    request.update(command_id="reconfirmed", expected_interval_seconds=approved)
    first = await _api(api_env, "queue/release", request)
    assert first["interval_seconds"] == first["batch"]["interval_seconds"] == approved
    await d.wait_for_batch(first["batch"]["id"])
    replay = await _api(api_env, "queue/release", request)
    assert replay["results"] == first["results"]
    assert replay["batch"]["status"] == "completed"
    assert h.sent == [("201", "10001")]


def _pause_approval(monkeypatch, delay):
    paused, finish = asyncio.Event(), asyncio.Event()
    owner, name = (
        (approvals, "_read_command") if delay == "lookup" else (AsyncSession, "commit")
    )
    original = getattr(owner, name)

    async def pause_second(*args, **kwargs):
        result = await original(*args, **kwargs)
        if not paused.is_set():
            paused.set()
            await finish.wait()
        return result

    monkeypatch.setattr(owner, name, pause_second)
    return paused, finish


@pytest.mark.parametrize("delay", ["lookup", "commit_reply"])
async def test_shutdown_drains_receipts_while_another_approval_is_stalled(
    api_env, monkeypatch, delay
):
    d = api_env["dispatcher"]
    submitted, receipt, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*, group_id, message):
        calls.append(group_id)
        if len(calls) == 2:
            submitted.set()
        if group_id == 10001:
            await receipt.wait()
            return {"message_id": 123}
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    _onebot(api_env, monkeypatch, send)
    first = await d.store.enqueue(_claim_request("10001", "10002"))
    second = await d.store.enqueue(replace(_claim_request("10003"), event_id="202"))
    active = await d.release_items([first.item_id])
    await asyncio.wait_for(submitted.wait(), 3)

    paused, finish = _pause_approval(monkeypatch, delay)
    pending = asyncio.create_task(d.release_items([second.item_id], command_id="slow"))
    await asyncio.wait_for(paused.wait(), 3)
    api_env["ch_svc"].begin_shutdown()
    stopping = asyncio.create_task(d.shutdown(timeout=0.3))
    try:
        await asyncio.wait_for(d._active_batches[active.batch_id].abort_event.wait(), 2)
        assert not cancelled.is_set()
        receipt.set()
        await asyncio.wait_for(asyncio.shield(stopping), 2)
        assert cancelled.is_set() and not pending.done()
    finally:
        receipt.set()
        finish.set()
        result = await pending
        await stopping

    assert sorted(calls) == [10001, 10002]
    item = await d.store.get_item(first.item_id)
    assert {t.target_id: t.status for t in item.targets} == {
        "10001": "sent",
        "10002": "uncertain",
    }
    assert (await d.store.get_item(second.item_id)).status == "pending"
    assert not d._active_batches
    replay = await d.release_items([second.item_id], command_id="slow")
    assert replay.batch_id == result.batch_id
    if delay == "lookup":
        assert replay == result and replay.results[0].status == "conflict"
    else:
        assert replay.batch_status == "aborted"


@pytest.mark.parametrize("delay", ["lookup", "commit_reply"])
async def test_abort_does_not_wait_for_another_approval(api_env, monkeypatch, delay):
    d = api_env["dispatcher"]
    sends = []

    async def send(*, group_id, message):
        sends.append(group_id)
        return {"message_id": 789}

    _onebot(api_env, monkeypatch, send)
    handler = d.get_handler("dynamic_monitor")
    prepare = handler.prepare_message
    preparing, resume = asyncio.Event(), asyncio.Event()

    async def pause_first(item, **kwargs):
        if item.event_id == "201":
            preparing.set()
            await resume.wait()
        return await prepare(item, **kwargs)

    monkeypatch.setattr(handler, "prepare_message", pause_first)

    async def release(group, event):
        item = await d.store.enqueue(replace(_claim_request(group), event_id=event))
        return await _api(
            api_env,
            "queue/release",
            {"items": [{"id": item.item_id, "version": 1}], "command_id": event},
        )

    first = await release("10001", "201")
    bid = first["batch"]["id"]
    await asyncio.wait_for(preparing.wait(), 3)
    paused, finish = _pause_approval(monkeypatch, delay)
    second = asyncio.create_task(release("10002", "202"))
    try:
        await asyncio.wait_for(paused.wait(), 3)
        stop = asyncio.create_task(
            api_env["client"].post(
                f"/api/v1/push/batches/{bid}/abort",
                headers=api_env["admin_headers"],
                json={},
            )
        )
        response = await asyncio.wait_for(asyncio.shield(stop), 3)
        assert response.status_code in (200, 202)
        assert response.json()["batch"]["abort_requested"]
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(bid), 3)
        assert (await d.get_batch(bid)).status == "aborted"
        assert not sends and not second.done()
    finally:
        resume.set()
        finish.set()
        result = await second
        await d.wait_for_batch(result["batch"]["id"])
    assert sends == [10002]


async def test_late_release_cannot_revive_interval_conflict(api_env, monkeypatch):
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    iid = (await d.store.enqueue(_claim_request("10001"))).item_id
    request = dict(
        items=[dict(id=iid, version=1)],
        expected_interval_seconds=15,
        command_id="stale",
    )

    async def change_interval(seconds):
        response = await api_env["client"].patch(
            "/api/v1/push/settings",
            headers=api_env["admin_headers"],
            json={"push_target_interval_seconds": seconds},
        )
        assert response.status_code == 200

    entered, resume = asyncio.Event(), asyncio.Event()
    release = d.release_items

    async def delayed(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await release(*args, **kwargs)

    monkeypatch.setattr(d, "release_items", delayed)
    late = asyncio.create_task(_api(api_env, "queue/release", request, status=409))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await change_interval(30)
        denied = await _api(api_env, "queue/release", request, status=409)
        assert "30 秒" in denied["detail"]
        assert denied["code"] == "push_interval_conflict"
        await change_interval(15)
    finally:
        resume.set()
    assert await late == denied
    changed = await _api(
        api_env, "queue/release", {**request, "at_all": True}, status=409
    )
    assert "同一操作标识" in changed["detail"]
    assert "code" not in changed
    assert not await d.list_batches() and not handler.sent
    assert (await d.store.get_item(iid)).version == 1
    accepted = await _api(api_env, "queue/release", {**request, "command_id": "fresh"})
    await d.wait_for_batch(accepted["batch"]["id"])
    await d.store.cleanup_terminal_items(now=utcnow() + timedelta(days=35))
    assert await d.store.get_item(iid) is None
    assert await _api(api_env, "queue/release", request, status=409) == denied
    assert handler.sent == [("201", "10001")]
