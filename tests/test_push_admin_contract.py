"""Admin actions and projections over the real SQL outbox and OneBot adapter."""

import asyncio
import secrets
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.exception import ActionFailed
from push_collection import stage_collected
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env

from admin.auth.jwt import create_access_token
from shared.adapter import outbound
from shared.db.defaults import utcnow
from shared.db.models import User
from shared.push import TargetSendResult, outbox

api_env = _api_env


async def _api(env, path, body=None, *, status=200, headers=None):
    response = await env["client"].request(
        "GET" if body is None else "POST",
        f"/api/v1/push/{path}",
        headers=headers or env["admin_headers"],
        json=body,
    )
    assert response.status_code == status, response.text
    return response.json()


async def _pending(env, *ids, active=0):
    summary = await _api(env, "summary")
    queue = await _api(env, "queue")
    assert (
        summary["pending_count"] == queue["pending_total"] == queue["total"] == len(ids)
    )
    assert summary["active_batches"] == active
    assert summary["by_platform"] == ({"bilibili": len(ids)} if ids else {})
    assert summary["by_event_type"] == ({"dynamic": len(ids)} if ids else {})
    rows = {row["id"]: row for row in queue["items"]}
    assert set(rows) == set(ids)
    return rows


def _selection(row):
    return {"id": row["id"], "version": row["version"]}


def _onebot(env, monkeypatch, send_group_msg):
    # Only the protocol endpoint is simulated. The adapter reserves each part,
    # records explicit rejections with not_sent and validates successful receipts.
    class Handler(_SimpleHandler):
        async def send_to_target(
            self,
            item,
            prepared,
            target,
            *,
            can_send,
            on_part_sent,
            effective_start,
            at_all,
        ):
            try:
                await outbound.send_group(
                    target.target_id,
                    Message(item.event_id),
                    start=effective_start,
                    at_all=at_all,
                    can_send=can_send,
                    on_part_sent=on_part_sent,
                )
            except (TimeoutError, ActionFailed) as exc:
                return TargetSendResult(False, error=str(exc))
            return TargetSendResult(True, part_progress=1, total_parts=1)

    bot = SimpleNamespace(send_group_msg=send_group_msg)
    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [bot])
    env["dispatcher"].register_handler(
        "dynamic_monitor", Handler({"100": {"10001", "10002", "10003"}})
    )


async def test_abort_returns_before_inflight_receipt_and_stops_next_item(
    api_env, monkeypatch
):
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*, group_id, message):
        calls.append((group_id, str(message)))
        entered.set()
        await resume.wait()
        return {"message_id": 123}

    _onebot(api_env, monkeypatch, send)
    first, second = [
        (
            await api_env["store"].enqueue(
                replace(_claim_request("10001"), event_id=event)
            )
        ).item_id
        for event in ("201", "202")
    ]
    rows = await _pending(api_env, first, second)
    release = await _api(
        api_env,
        "queue/release",
        {"items": [_selection(rows[i]) for i in (second, first)]},
    )
    assert release["accepted_ids"] == [first, second]
    bid = release["batch"]["id"]
    path = f"batches/{bid}"
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            for _ in range(2):
                stopping = await _api(api_env, f"{path}/abort", {}, status=202)
                assert stopping["batch"]["execution_phase"] == "stopping"
                assert stopping["batch"]["abort_requested"]
                assert stopping["batch"]["status"] == "running"
                assert stopping["pending_count"] == 0
            assert (await _api(api_env, path))["execution_phase"] == "stopping"
            await _pending(api_env, active=1)
            current = await _api(api_env, f"queue/{first}")
            assert current["targets"][0]["owner_batch_id"] == bid
            assert current["target_counts"]["sending"] == 1
            assert not current["records"]
    finally:
        resume.set()
        await api_env["dispatcher"].wait_for_batch(bid)

    result = await _api(api_env, f"{path}/abort", {})
    assert calls == [(10001, "201")]
    assert result["pending_count"] == 1
    batch = await _api(api_env, path)
    assert batch == result["batch"]
    assert batch["status"] == "aborted" and batch["failed_items"] == 0
    assert batch["completed_items"] == batch["aborted_items"] == 1
    await _pending(api_env, second)
    records = await _api(api_env, "records")
    assert records["total"] == 2
    by_id = {r["queue_item_id"]: r for r in records["items"]}
    assert {r["actor"] for r in records["items"]} == {"admin"}
    assert by_id[first]["outcome"] == "success"
    assert by_id[first]["targets"][0]["part_progress"] == 1
    assert by_id[second]["outcome"] == "aborted"
    assert by_id[second]["targets"][0]["part_progress"] == 0
    assert by_id[second]["can_re_release"] and by_id[second]["reason"]


async def test_unclaimed_automatic_plan_requires_manual_approval_after_sweep(
    api_env, monkeypatch
):
    dispatcher = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001", "10002"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    async with dispatcher.session() as db, db.begin():
        staged = await stage_collected(
            dispatcher,
            _claim_request("10001", "10002"),
            session=db,
            auto_targets={("group", "10001"), ("group", "10002")},
        )
    assert staged.batch_id
    await _pending(api_env)
    assert not (await _api(api_env, "batches"))["items"]
    await _api(api_env, f"batches/{staged.batch_id}/abort", {}, status=404)
    queued = await _api(api_env, f"queue/{staged.item_id}")
    assert queued["status"] == "queued"
    assert queued["target_counts"]["sending"] == 2

    # Lose the post-commit handoff. Only the platform sweep may retire this plan.
    with monkeypatch.context() as patch:
        after_handoff = utcnow() + outbox.HANDOFF + timedelta(seconds=1)
        patch.setattr(outbox, "utcnow", lambda: after_handoff)
        await dispatcher.reconcile()
        await dispatcher.reconcile()
    await dispatcher.start_auto(staged)
    assert not handler.sent
    row = (await _pending(api_env, staged.item_id))[staged.item_id]
    assert row["version"] > queued["version"]
    assert row["target_counts"]["pending"] == 2
    assert all(t["owner_batch_id"] is None for t in row["targets"])
    records = await _api(api_env, "records?trigger_mode=auto")
    assert records["total"] == 1
    record = records["items"][0]
    assert record["batch_id"] == staged.batch_id and record["actor"] == "system"
    assert record["action"] == "push" and record["outcome"] == "aborted"
    assert record["target_succeeded"] == 0 and record["target_total"] == 2
    assert record["can_re_release"] and record["reason"]
    release = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await dispatcher.wait_for_batch(release["batch"]["id"])
    assert sorted(handler.sent) == [("201", "10001"), ("201", "10002")]
    await _pending(api_env)
    assert not (await _api(api_env, "records?trigger_mode=auto"))["items"][0][
        "can_re_release"
    ]


async def test_partial_receipts_need_fresh_versions_and_explicit_reauthorization(
    api_env, monkeypatch
):
    dispatcher = api_env["dispatcher"]
    now = 0
    monkeypatch.setattr(dispatcher.rate_limiter, "_clock", lambda: now)
    calls = []

    async def send(*, group_id, message):
        calls.append(group_id)
        if calls.count(group_id) == 1:
            if group_id == 10002:
                raise TimeoutError()
            if group_id == 10003:
                raise ActionFailed(status="failed", retcode=100, message="暂时拒绝")
        return {"message_id": 123}

    _onebot(api_env, monkeypatch, send)
    item_id = (
        await api_env["store"].enqueue(_claim_request("10001", "10002", "10003"))
    ).item_id
    first = (await _pending(api_env, item_id))[item_id]
    original = {"items": [_selection(first)], "command_id": "initial"}
    path = "queue/release"
    release = await _api(api_env, path, original)
    bid = release["batch"]["id"]
    await dispatcher.wait_for_batch(bid)
    assert sorted(calls) == [10001, 10002, 10003]
    row = (await _pending(api_env, item_id))[item_id]
    assert row["version"] > first["version"]
    counts = row["target_counts"]
    assert counts["sent"] == counts["uncertain"] == counts["failed"] == 1
    detail = await _api(api_env, f"queue/{item_id}")
    (record,) = detail["records"]
    assert record["outcome"] == "partial" and record["can_re_release"]
    targets = {t["target_id"]: t for t in record["targets"]}
    assert targets["10001"]["status"] == "sent"
    assert targets["10002"]["status"] == "uncertain" and targets["10002"]["error"]
    assert targets["10003"]["status"] == "failed" and targets["10003"]["error"]

    replay = await _api(api_env, path, original)
    assert replay["batch"]["id"] == bid and replay["results"] == release["results"]
    for action in ("release", "ignore"):
        stale = await _api(api_env, f"queue/{action}", {"items": original["items"]})
        assert stale["results"][0]["status"] == "conflict"

    now += release["interval_seconds"] + 1
    retry = await _api(api_env, path, {"items": [_selection(row)]})
    await dispatcher.wait_for_batch(retry["batch"]["id"])
    assert len(calls) == 4 and calls[-1] == 10003
    remaining = (await _pending(api_env, item_id))[item_id]
    assert remaining["target_counts"]["sent"] == 2
    assert remaining["target_counts"]["uncertain"] == 1
    request = {"items": [_selection(remaining)], "command_id": "retry"}
    denied = await _api(api_env, path, request)
    assert denied["batch"] is None and denied["results"][0]["status"] == "conflict"
    await _api(api_env, path, {**request, "allow_uncertain": True}, status=409)
    confirmed = {**request, "allow_uncertain": True, "command_id": "confirmed"}
    accepted, repeated = await asyncio.gather(
        *(_api(api_env, path, confirmed) for _ in range(2))
    )
    assert accepted["batch"]["id"] == repeated["batch"]["id"]
    await dispatcher.wait_for_batch(accepted["batch"]["id"])
    assert len(calls) == 5 and calls[-1] == 10002
    await _pending(api_env)
    done = await _api(api_env, f"queue/{item_id}")
    assert done["status"] == "completed" and done["target_counts"]["sent"] == 3
    assert len(done["records"]) == 3
    assert all(not r["can_re_release"] for r in done["records"])
    assert (await _api(api_env, path, request)) == denied


async def test_cleanup_preserves_audits_and_only_undecided_messages_are_counted(
    api_env,
):
    dispatcher, store = api_env["dispatcher"], api_env["store"]
    handler = _SimpleHandler({"100": {"10001", "10002"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    requests = [
        replace(
            _claim_request("10001", "10002"), event_id=event, summary=f"动态 {event}"
        )
        for event in ("201", "202", "203")
    ]
    sent, ignored, pending = [(await store.enqueue(req)).item_id for req in requests]
    rows = await _pending(api_env, sent, ignored, pending)
    command = {"items": [_selection(rows[sent])], "command_id": "send-before-cleanup"}
    batch = (await _api(api_env, "queue/release", command))["batch"]
    await dispatcher.wait_for_batch(batch["id"])
    await _api(
        api_env,
        "queue/ignore",
        {"items": [_selection(rows[ignored])], "reason": "已过时"},
    )
    before = await _pending(api_env, pending)
    history = await _api(api_env, "records")
    assert history["total"] == 2
    assert {r["outcome"] for r in history["items"]} == {"success", "ignored"}

    async with dispatcher.session() as db, db.begin():
        removed, _ = await store.cleanup_terminal_items(
            retention_days=1, now=utcnow() + timedelta(days=2), session=db
        )
    assert removed == 2
    for item_id in (sent, ignored):
        await _api(api_env, f"queue/{item_id}", status=404)
    records = await _api(api_env, "records")
    assert records["items"] == [
        {
            **r,
            "queue_item_id": None,
            "queue_item_status": None,
            "queue_item_version": None,
            "can_re_release": False,
        }
        for r in history["items"]
    ]
    # Neither polling the same events nor replaying the original command can rearm delivery.
    assert (await store.enqueue(requests[0])).action == "already_completed"
    assert (await store.enqueue(requests[1])).action == "ignored"
    replay = await _api(api_env, "queue/release", command)
    assert replay["batch"]["id"] == batch["id"]
    assert replay["batch"]["status"] == "completed"
    assert sorted(handler.sent) == [("201", "10001"), ("201", "10002")]
    assert await _pending(api_env, pending) == before
    assert await _api(api_env, "records") == records


async def test_two_admins_releasing_and_ignoring_one_version_change_it_once(api_env):
    dispatcher = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    dispatcher.register_handler("dynamic_monitor", handler)
    password_hash = secrets.token_hex(32)
    async with dispatcher.session() as db, db.begin():
        db.add(User(username="operator", password_hash=password_hash, is_admin=True))
    token = create_access_token("operator", password_hash=password_hash)
    operator = {"Authorization": f"Bearer {token}"}

    item_id = (await api_env["store"].enqueue(_claim_request("10001"))).item_id
    row = (await _pending(api_env, item_id))[item_id]
    body = {"items": [_selection(row)]}
    release, ignore = await asyncio.gather(
        _api(api_env, "queue/release", body, headers=operator),
        _api(api_env, "queue/ignore", body),
    )
    assert release["accepted_ids"] + ignore["ignored_ids"] == [item_id]
    if release["accepted_ids"]:
        assert ignore["results"][0]["status"] == "conflict"
        assert release["batch"]["created_by"] == "operator"
        await dispatcher.wait_for_batch(release["batch"]["id"])
        assert handler.sent == [("201", "10001")]
        expected = ("release", "success", "operator")
    else:
        assert release["results"][0]["status"] == "conflict"
        assert release["batch"] is None and not handler.sent
        expected = ("ignore", "ignored", "admin")
    await _pending(api_env)
    (record,) = (await _api(api_env, "records"))["items"]
    assert (record["action"], record["outcome"], record["actor"]) == expected


async def test_unavailable_source_does_not_claim_or_change_replay(api_env):
    store, d = api_env["store"], api_env["dispatcher"]
    iid = (await store.enqueue(_claim_request("10001"))).item_id
    row = (await _pending(api_env, iid))[iid]
    assert not row["handler_available"]
    assert row["targets"][0]["channel_available"]
    command = dict(command_id="not-ready", items=[_selection(row)])
    rejected = await _api(api_env, "queue/release", command)
    assert not rejected["accepted_ids"] and rejected["batch"] is None
    assert rejected["results"][0]["status"] == "conflict"
    assert (await store.get_item(iid)).version == row["version"]
    assert not (await _api(api_env, "records"))["items"]
    h = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", h)
    assert (await _api(api_env, "queue/release", command)) == rejected
    assert not h.sent
    accepted = await _api(
        api_env, "queue/release", {**command, "command_id": "connected"}
    )
    await d.wait_for_batch(accepted["batch"]["id"])
    assert h.sent == [("201", "10001")]
    d.unregister_handler("dynamic_monitor")
    repeat = await _api(
        api_env, "queue/release", {**command, "command_id": "connected"}
    )
    assert repeat["batch"]["id"] == accepted["batch"]["id"]
    assert repeat["batch"]["execution_phase"] == "finished"


async def test_manual_job_phases_are_read_only_and_never_expose_ticket(
    api_env, monkeypatch
):
    from sqlalchemy import update

    from shared.db.models import PushDispatchJob

    store, d = api_env["store"], api_env["dispatcher"]
    d.register_handler("dynamic_monitor", _SimpleHandler({"100": {"10001"}}))
    iid = (await store.enqueue(_claim_request("10001"))).item_id
    item = (await _pending(api_env, iid))[iid]
    with monkeypatch.context() as patch:
        patch.setattr(d, "_launch", lambda *args, **kw: None)
        res = await _api(
            api_env,
            "queue/release",
            {"items": [_selection(item)], "command_id": "delayed"},
        )
    bid = res["batch"]["id"]
    assert res["batch"]["execution_phase"] == "queued"
    async with d.session() as session, session.begin():
        job = await session.get(PushDispatchJob, bid)
        assert job.claim_token and job.claim_token not in str(res)
        await session.execute(
            update(PushDispatchJob)
            .where(PushDispatchJob.batch_id == bid)
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
    assert (await _api(api_env, "batches?status=running"))["items"][0][
        "execution_phase"
    ] == "recovering"
    assert (await _api(api_env, f"queue/{iid}"))["targets"][0]["status"] == "recovering"
    assert not (await _api(api_env, "summary"))["pending_count"]
    await d.reconcile()
    assert (await _api(api_env, f"batches/{bid}"))["status"] == "aborted"
    await _pending(api_env, iid)


async def test_attempts_are_scoped_to_the_original_message_and_auditable(
    api_env, monkeypatch
):
    async def unconfirmed(**kwargs):
        return {}

    _onebot(api_env, monkeypatch, unconfirmed)
    store = api_env["store"]
    iid = (await store.enqueue(_claim_request("10001"))).item_id
    other = (
        await store.enqueue(replace(_claim_request("10002"), event_id="202"))
    ).item_id
    rows = await _pending(api_env, iid, other)
    res = await _api(api_env, "queue/release", {"items": [_selection(rows[iid])]})
    bid = res["batch"]["id"]
    await api_env["dispatcher"].wait_for_batch(bid)
    detail = await _api(api_env, f"queue/{iid}")
    (attempt,) = detail["delivery_attempts"]
    assert attempt == dict(
        batch_id=bid,
        channel="onebot",
        target_type="group",
        target_id="10001",
        part_key="body:0",
        status="unknown",
        updated_at=attempt["updated_at"],
    )
    assert detail["target_counts"]["uncertain"] == 1
    assert not (await _api(api_env, f"queue/{other}"))["delivery_attempts"]
    assert all(
        "delivery_attempts" not in i for i in (await _api(api_env, "queue"))["items"]
    )


async def test_ignore_locks_in_id_order_across_pages_but_preserves_selection(
    api_env, monkeypatch
):
    from shared.push import queue_store

    store = api_env["store"]
    ids = [
        (await store.enqueue(replace(_claim_request("10001"), event_id=str(i)))).item_id
        for i in (201, 202, 203, 204)
    ]
    rows = await _pending(api_env, *ids)
    observed = []
    original = store._item_record

    def record(row, *args, **kw):
        observed.append(row.id)
        return original(row, *args, **kw)

    monkeypatch.setattr(queue_store, "_MAINTENANCE_PAGE", 2)
    monkeypatch.setattr(store, "_item_record", record)
    selected = [ids[i] for i in (3, 1, 0, 2)]
    result = await _api(
        api_env, "queue/ignore", {"items": [_selection(rows[i]) for i in selected]}
    )
    assert observed == sorted(ids)
    assert result["ignored_ids"] == selected
    assert [r["item_id"] for r in result["results"]] == selected
