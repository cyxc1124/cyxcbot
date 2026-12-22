"""Command decisions and receipt ownership across retries and restarts."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api

from admin.services.push.commands import ignore_push_items
from shared.db.defaults import utcnow
from shared.db.models import PushCommand, PushDispatchJob
from shared.push import outbox
from shared.push.approvals import approve_release
from shared.push.command_store import CommandConflict, reserve_command

api_env = _api_env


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
