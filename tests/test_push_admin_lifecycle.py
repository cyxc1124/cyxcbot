"""Admin projections and commands during active dispatch and handoff."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed
from push_collection import stage_collected
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api, _onebot, _selection

from admin.services.push import queries
from shared.db.defaults import utcnow
from shared.db.models import PushAttempt, PushDispatchJob, PushTargetClock
from shared.push import ReleaseValidationResult, execution, outbox

api_env = _api_env


@pytest.mark.parametrize(
    "step", ["plan_items", "plan_epochs", "get_item", "route_live_item"]
)
@pytest.mark.parametrize("disconnect", [False, True])
async def test_stop_cancels_initial_reads_before_any_submission(
    api_env, monkeypatch, step, disconnect
):
    dispatcher = api_env["dispatcher"]
    store = dispatcher.store
    handler = _SimpleHandler({"100": {"10001"}})
    dispatcher.register_handler("live_monitor", handler)
    request = replace(
        _claim_request("10001"),
        source_plugin="live_monitor",
        event_type="live_start",
        event_id="100:201",
    )
    iid = (await store.enqueue(request)).item_id
    entered, resume = asyncio.Event(), asyncio.Event()
    source = {"plan_items": outbox, "route_live_item": execution}.get(step, store)
    original = getattr(source, step)

    async def pause(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(source, step, pause)
        bid = (await dispatcher.release_items([iid])).batch_id
        try:
            async with asyncio.timeout(3):
                await entered.wait()
                if disconnect:
                    channels = api_env["ch_svc"]
                    await channels.record_channel_disconnected(
                        "onebot", still_connected=False
                    )
                    await channels.record_channel_connected("onebot")
                else:
                    response = await api_env["client"].post(
                        f"/api/v1/push/batches/{bid}/abort",
                        headers=api_env["admin_headers"],
                        json={},
                    )
                    # A plan blocked before submission has no outstanding
                    # receipt. It may finish before the API rereads its phase.
                    observed = response.json()["batch"]
                    assert observed["abort_requested"]
                    assert (
                        response.status_code,
                        observed["execution_phase"],
                        observed["status"],
                    ) in {
                        (202, "stopping", "running"),
                        (200, "finished", "aborted"),
                    }
                await dispatcher.wait_for_batch(bid)
                async with dispatcher.session() as db:
                    assert (await db.get(PushDispatchJob, bid)).phase == outbox.CLOSED
        finally:
            resume.set()
            await dispatcher.wait_for_batch(bid)
    row = await _api(api_env, f"queue/{iid}")
    assert not handler.sent and not row["delivery_attempts"]
    assert row["status"] == "pending" and row["targets"][0]["owner_batch_id"] is None
    (audit,) = row["records"]
    cause = "通道离线" if disconnect else "管理员请求中止"
    assert audit["outcome"] == "aborted" and cause in audit["reason"]
    assert [t["target_id"] for t in audit["targets"]] == ["10001"]
    batch = await dispatcher.get_batch(bid)
    assert batch.abort_requested is not disconnect
    assert (batch.completed_items, batch.failed_items, batch.aborted_items) == (0, 0, 1)


@pytest.mark.parametrize("mixed", [False, True])
async def test_initial_disconnect_uses_approved_channels_only(
    api_env, monkeypatch, mixed
):
    d = api_env["dispatcher"]
    channels = api_env["ch_svc"]
    handler = _SimpleHandler({"100": {"10001", "OPENID_B"}})
    d.register_handler("dynamic_monitor", handler)
    approved = {("group", "10001")}
    if mixed:
        approved.add(("group", "OPENID_B"))
    async with d.session() as db, db.begin():
        plan = await stage_collected(
            d, _claim_request("10001", "OPENID_B"), session=db, auto_targets=approved
        )
    original = d.store.plan_epochs
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause(bid):
        epochs = await original(bid)
        entered.set()
        await resume.wait()
        return epochs

    monkeypatch.setattr(d.store, "plan_epochs", pause)
    task = d.start_auto(plan)
    try:
        async with asyncio.timeout(4):
            await entered.wait()
            await channels.record_channel_disconnected("onebot", still_connected=False)
            await channels.record_channel_connected("onebot")
            if mixed:
                assert not task.done()
                async with d.session() as db, db.begin():
                    assert await outbox.renew(
                        db, d._active_batches[plan.batch_id].claim
                    )
                resume.set()
            await asyncio.shield(task)
    finally:
        resume.set()
        await task
    assert handler.sent == ([("201", "OPENID_B")] if mixed else [])
    row = await _api(api_env, f"queue/{plan.item_id}")
    assert row["status"] == "pending" and row["enqueue_reason"] == "channel_offline"
    assert all(t["owner_batch_id"] is None for t in row["targets"])
    (record,) = row["records"]
    assert record["target_total"] == 1 + int(mixed)
    assert record["target_succeeded"] == int(mixed)
    assert await d.store.recover_interrupted_items() == (0, 0)
    await d.start_auto(plan)
    assert handler.sent == ([("201", "OPENID_B")] if mixed else [])


@pytest.mark.parametrize("phase", ["initialize", "prepare"])
async def test_disconnect_before_retry_preserves_previous_attempts(
    api_env, monkeypatch, phase
):
    d = api_env["dispatcher"]
    calls = []

    async def send(*, group_id, message):
        calls.append(group_id)
        if group_id == 10001:
            raise TimeoutError
        raise ActionFailed(status="failed", retcode=100, message="暂时拒绝")

    _onebot(api_env, monkeypatch, send)
    iid = (await d.store.enqueue(_claim_request("10001", "10002"))).item_id
    await d.release_items([iid], wait_for_completion=True)
    first = await _api(api_env, f"queue/{iid}")
    assert {t["status"] for t in first["targets"]} == {"uncertain", "failed"}
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        entered.set()
        await resume.wait()
        pytest.fail("an interrupted approval must stop waiting")

    if phase == "initialize":
        monkeypatch.setattr(d.store, "plan_epochs", pause)
    else:
        monkeypatch.setattr(d.get_handler("dynamic_monitor"), "prepare_message", pause)
    retry = await d.release_items([iid], allow_uncertain=True)
    try:
        async with asyncio.timeout(4):
            await entered.wait()
            await d.channel_service.record_channel_disconnected(
                "onebot", still_connected=False
            )
            await d.wait_for_batch(retry.batch_id)
    finally:
        resume.set()
        await d.wait_for_batch(retry.batch_id)
    batch = await d.get_batch(retry.batch_id)
    assert batch.aborted_items == 1 and not batch.failed_items
    row = await _api(api_env, f"queue/{iid}")
    assert sorted(calls) == [10001, 10002]
    assert row["delivery_attempts"] == first["delivery_attempts"]
    record = row["records"][0]
    assert record["outcome"] == "aborted" and record["target_failed"] == 0
    assert [(t["status"], t["error"]) for t in record["targets"]] == [
        ("pending", None),
        ("pending", None),
    ]
    assert {t["status"] for t in row["targets"]} == {"uncertain", "failed"}


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize(
    "stop,receipt",
    [
        ("shutdown", "rejected"),
        ("disconnect", "rejected"),
        ("abort", "rejected"),
        ("shutdown", "timeout"),
        ("shutdown", "interrupted"),
    ],
)
async def test_receipt_during_stop_agrees_with_recovery(
    api_env, monkeypatch, stop, receipt, recover
):
    dispatcher = api_env["dispatcher"]
    entered, reply = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*, group_id, message):
        calls.append(group_id)
        entered.set()
        if receipt == "interrupted":
            await asyncio.Future()
        await reply.wait()
        if receipt == "timeout":
            raise TimeoutError
        raise ActionFailed(status="failed", retcode=100, message="暂时拒绝")

    async def defer(*args):
        return None

    if recover:
        monkeypatch.setattr(execution.BatchExecution, "_settle_item", defer)
    _onebot(api_env, monkeypatch, send)
    iid = (await dispatcher.store.enqueue(_claim_request("10001"))).item_id
    bid = (await dispatcher.release_items([iid])).batch_id
    stopping = None
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            if stop == "shutdown":
                timeout = 0.1 if receipt == "interrupted" else 5
                stopping = asyncio.create_task(dispatcher.shutdown(timeout=timeout))
                await dispatcher._active_batches[bid].abort_event.wait()
            elif stop == "disconnect":
                await dispatcher.channel_service.record_channel_disconnected(
                    "onebot", still_connected=False
                )
            else:
                await _api(api_env, f"batches/{bid}/abort", {}, status=202)
    finally:
        reply.set()
        if stopping:
            await stopping
        await dispatcher.wait_for_batch(bid)
    assert calls == [10001]
    await dispatcher.reconcile()
    assert await dispatcher.store.recover_interrupted_items() == (0, 0)
    batch = await _api(api_env, f"batches/{bid}")
    assert batch["abort_requested"] == (stop == "abort")
    # A refusal is a failed delivery even if the batch was stopped meanwhile.
    aborted = (stop == "abort" and receipt != "rejected") or receipt == "interrupted"
    assert batch["status"] == ("aborted" if aborted or stop == "abort" else "failed")
    assert (batch["aborted_items"], batch["failed_items"]) == (
        int(aborted),
        int(not aborted),
    )
    row = await _api(api_env, f"queue/{iid}")
    rejected = receipt == "rejected"
    assert [a["status"] for a in row["delivery_attempts"]] == [
        "rejected" if rejected else "unknown"
    ]
    (record,) = row["records"]
    assert record["outcome"] == ("aborted" if aborted else "failed") and record[
        "target_failed"
    ] == int(rejected)
    assert row["targets"][0]["status"] == ("failed" if rejected else "uncertain")


async def test_last_unsubscription_audits_only_newly_removed_targets(api_env):
    d = api_env["dispatcher"]
    groups = ("10001", "OPENID_B", "OPENID_C")
    handler = _SimpleHandler({"100": set(groups)})
    d.register_handler("dynamic_monitor", handler)
    await api_env["ch_svc"].record_channel_disconnected(
        "official_qq", still_connected=False
    )
    targets = {("group", gid) for gid in groups}
    async with d.session() as db, db.begin():
        plan = await stage_collected(
            d, _claim_request(*groups), session=db, auto_targets=targets
        )
    await d.start_auto(plan)
    path = f"queue/{plan.item_id}"
    (original,) = (await _api(api_env, path))["records"]
    assert original["action"] == "push" and original["target_succeeded"] == 1

    for gid in ("OPENID_C", "OPENID_B"):
        keep = targets - {("group", gid)}
        async with d.session() as db, db.begin():
            await d.store.revoke_removed(
                db, "dynamic_monitor", "100", keep, previous=targets
            )
        targets = keep
        row = await _api(api_env, path)
        if gid == "OPENID_C":
            assert row["status"] == "pending" and len(row["records"]) == 1

    assert row["status"] == "expired"
    expiration, sent = row["records"]
    assert sent["id"] == original["id"] and sent["targets"] == original["targets"]
    assert expiration["action"] == "expire" and not expiration["targets_incomplete"]
    assert expiration["target_total"] == expiration["target_skipped"] == 1
    assert expiration["target_succeeded"] == 0
    (removed,) = expiration["targets"]
    assert (removed["target_id"], removed["status"]) == ("OPENID_B", "unsubscribed")
    assert sum(record["target_succeeded"] for record in row["records"]) == 1
    assert handler.sent == [("201", "10001")]


@pytest.mark.parametrize("in_flight", [False, True])
@pytest.mark.parametrize("by_batch", [False, True])
async def test_expiry_audits_only_the_triggering_plan_or_the_whole_event(
    api_env, monkeypatch, in_flight, by_batch
):
    d = api_env["dispatcher"]
    entered, resume = asyncio.Event(), asyncio.Event()
    posted = []

    async def send(*, group_id, message):
        posted.append(group_id)
        entered.set()
        if in_flight:
            await resume.wait()
        return {"message_id": 123}

    async def expired(item):
        return ReleaseValidationResult("expired", "置顶已失效")

    _onebot(api_env, monkeypatch, send)
    request = replace(_claim_request("10001", "10002"), event_type="pinned")
    async with d.session() as db, db.begin():
        first = await stage_collected(
            d, request, session=db, auto_targets={("group", "10001")}
        )
    task = d.start_auto(first)
    second = None
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            if not in_flight:
                await task
            if by_batch:
                handler = d.get_handler("dynamic_monitor")
                monkeypatch.setattr(handler, "validate_before_release", expired)
                second = (await d.release_items([first.item_id])).batch_id
                assert second
                await d.wait_for_batch(second)
            else:
                assert await d.store.expire_item(first.item_id, reason="置顶已失效")
    finally:
        resume.set()
        await task

    assert posted == [10001]
    assert await d.store.recover_interrupted_items() == (0, 0)
    row = await _api(api_env, f"queue/{first.item_id}")
    assert row["status"] == "expired"
    assert len(row["records"]) == 2
    records = {record["batch_id"]: record for record in row["records"]}
    assert set(records) == {first.batch_id, second}
    sent, expired_record = records[first.batch_id], records[second]
    assert sent["target_succeeded"] == sent["target_total"] == 1
    assert [t["target_id"] for t in sent["targets"]] == ["10001"]
    assert expired_record["action"] == "expire"
    expected = ["10002"] if by_batch else ["10001", "10002"]
    assert [t["target_id"] for t in expired_record["targets"]] == expected
    assert expired_record["target_total"] == len(expected)
    # Prior successes belong to the execution record, never to the expiry operation.
    assert expired_record["target_succeeded"] == 0
    assert sum(record["target_succeeded"] for record in row["records"]) == 1


@pytest.mark.parametrize("receipt", ["confirmed", "unknown"])
async def test_aborted_expired_pin_keeps_late_receipt_and_counts_once(
    api_env, monkeypatch, receipt
):
    d = api_env["dispatcher"]
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*, group_id, message):
        calls.append(group_id)
        entered.set()
        await resume.wait()
        if receipt == "unknown":
            raise TimeoutError
        return {"message_id": 123}

    _onebot(api_env, monkeypatch, send)
    request = replace(_claim_request("10001"), event_type="pinned")
    iid = (await d.store.enqueue(request)).item_id
    bid = (await d.release_items([iid])).batch_id
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await _api(api_env, f"batches/{bid}/abort", {}, status=202)
        assert await d.store.expire_item(iid, reason="置顶已失效")
    finally:
        resume.set()
        await d.wait_for_batch(bid)
    assert calls == [10001]
    assert await d.store.recover_interrupted_items() == (0, 0)
    batch = await _api(api_env, f"batches/{bid}")
    confirmed = receipt == "confirmed"
    assert batch["abort_requested"] and batch["total_items"] == 1
    assert batch["status"] == ("completed" if confirmed else "aborted")
    assert batch["aborted_items"] == 0
    assert (batch["completed_items"], batch["failed_items"]) == (
        int(confirmed),
        int(not confirmed),
    )
    row = await _api(api_env, f"queue/{iid}")
    assert row["status"] == "expired"
    assert [a["status"] for a in row["delivery_attempts"]] == [receipt]
    audit, expiration = row["records"]
    assert audit["action"] == "release" and expiration["action"] == "expire"
    assert audit["outcome"] == ("success" if confirmed else "expired")
    assert not (await d.release_items([iid], allow_uncertain=True)).accepted_ids


@pytest.mark.parametrize("in_flight", [False, True])
async def test_abort_during_reservation_commit_only_drains_submitted_requests(
    api_env, monkeypatch, in_flight
):
    d = api_env["dispatcher"]
    d._network = asyncio.Semaphore(2)
    committed, resume = asyncio.Event(), asyncio.Event()
    submitted, receipt = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*, group_id, message):
        calls.append(group_id)
        submitted.set()
        await receipt.wait()
        return {"message_id": 123}

    _onebot(api_env, monkeypatch, send)
    groups = ["10001", "10002"] if in_flight else ["10001"]
    iid = (await d.store.enqueue(_claim_request(*groups))).item_id
    targets = {t.target_id: t.id for t in (await d.store.get_item(iid)).targets}

    def pause(_session):
        committed.set()
        await_only(resume.wait())

    def watch(session, *_):
        if any(
            isinstance(row, PushAttempt) and row.target_pk == targets["10001"]
            for row in session.new
        ):
            event.listen(session, "after_commit", pause)

    bid = None
    event.listen(Session, "before_flush", watch)
    try:
        bid = (await d.release_items([iid])).batch_id
        async with asyncio.timeout(5):
            await committed.wait()
            if in_flight:
                await submitted.wait()
            await _api(api_env, f"batches/{bid}/abort", {}, status=202)
            if in_flight:
                # Only the submitted target may still keep the lease alive.
                while any(
                    t.target_id == "10001" and t.in_flight_part is not None
                    for t in (await d.store.get_item(iid)).targets
                ):
                    await asyncio.sleep(0.01)
                async with d.session() as db, db.begin():
                    assert await outbox.renew(db, d._active_batches[bid].claim)
                receipt.set()
            await d.wait_for_batch(bid)
            await d.reconcile()
            async with d.session() as db:
                assert (await db.get(PushDispatchJob, bid)).phase == outbox.CLOSED
                attempts = await db.execute(
                    select(PushAttempt.target_pk, PushAttempt.status)
                )
                expected = [(targets["10001"], "not_sent")]
                if in_flight:
                    expected.append((targets["10002"], "confirmed"))
                assert sorted(attempts) == sorted(expected)
                assert (
                    list(await db.scalars(select(PushTargetClock.target_id)))
                    == groups[1:]
                )
    finally:
        event.remove(Session, "before_flush", watch)
        resume.set()
        receipt.set()
        if bid is not None:
            await d.wait_for_batch(bid)

    assert calls == ([10002] if in_flight else [])
    assert d._network._value == 2
    row = await _api(api_env, f"queue/{iid}")
    assert row["status"] == "pending" and row["records"][0]["can_re_release"]
    assert all(t["owner_batch_id"] is None for t in row["targets"])
    assert (await d.get_batch(bid)).aborted_items == 1
    async with asyncio.timeout(3):
        await d.release_items([iid], wait_for_completion=True)
    assert calls == ([10002, 10001] if in_flight else [10001])


@pytest.mark.parametrize("additional", [False, True])
async def test_repeated_abort_keeps_first_actor_and_drains_receipt(
    api_env, monkeypatch, additional
):
    dispatcher = api_env["dispatcher"]
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*, group_id, message):
        calls.append((group_id, str(message)))
        entered.set()
        await resume.wait()
        return {"message_id": 123}

    _onebot(api_env, monkeypatch, send)
    ids = [
        (
            await dispatcher.store.enqueue(
                replace(_claim_request("10001"), event_id=key)
            )
        ).item_id
        for key in (("201", "202") if additional else ("201",))
    ]
    bid = (await dispatcher.release_items(ids)).batch_id
    waiting = asyncio.Queue()
    wait = dispatcher.wait_for_batch

    async def observe_wait(batch_id):
        waiting.put_nowait(batch_id)
        await wait(batch_id)

    monkeypatch.setattr(dispatcher, "wait_for_batch", observe_wait)
    requests = []
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            for actor in ("first", "second"):
                requests.append(
                    asyncio.create_task(dispatcher.abort_batch(bid, actor=actor))
                )
                assert await waiting.get() == bid
                batch = await _api(api_env, f"batches/{bid}")
                assert batch["execution_phase"] == "stopping"
                assert batch["error"] == "first 已请求中止"
            assert not any(task.done() for task in requests)
    finally:
        resume.set()
        results = await asyncio.gather(*requests)
        await wait(bid)

    assert calls == [(10001, "201")]
    for batch in results:
        assert batch.status == ("aborted" if additional else "completed")
        assert batch.abort_requested and batch.error == "first 已请求中止"
        assert batch.completed_items == 1 and batch.aborted_items == int(additional)
    assert (await _api(api_env, f"queue/{ids[0]}"))["targets"][0]["status"] == "sent"
    if additional:
        pending = await _api(api_env, f"queue/{ids[1]}")
        assert pending["status"] == "pending" and not pending["delivery_attempts"]
        assert pending["targets"][0]["channel_available"]
        assert pending["records"][0]["reason"] == "管理员请求中止"


@pytest.mark.parametrize("replace_handler", [False, True])
async def test_handler_loss_during_preparation_requires_new_approval(
    api_env, replace_handler
):
    dispatcher = api_env["dispatcher"]
    entered, resume = asyncio.Event(), asyncio.Event()

    class Paused(_SimpleHandler):
        async def prepare_message(self, item, *, at_all):
            entered.set()
            await resume.wait()
            return await super().prepare_message(item, at_all=at_all)

    active = {"100": {"10001"}}
    initial, replacement = Paused(active), _SimpleHandler(active)
    dispatcher.register_handler("dynamic_monitor", initial)
    iid = (await dispatcher.store.enqueue(_claim_request("10001"))).item_id
    command = {
        "items": [_selection(await _api(api_env, f"queue/{iid}"))],
        "command_id": "original",
    }
    bid = (await _api(api_env, "queue/release", command))["batch"]["id"]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        dispatcher.unregister_handler("dynamic_monitor")
        if replace_handler:
            dispatcher.register_handler("dynamic_monitor", replacement)
    finally:
        resume.set()
        await dispatcher.wait_for_batch(bid)

    row = await _api(api_env, f"queue/{iid}")
    (record,) = row["records"]
    assert row["status"] == "pending" and record["outcome"] == "failed"
    assert "处理器" in record["reason"]
    assert (
        record["targets"][0]["error"]
        == record["reason"]
        == row["targets"][0]["last_error"]
    )
    assert not initial.sent and not replacement.sent
    dispatcher.register_handler("dynamic_monitor", replacement)
    assert (await _api(api_env, "queue/release", command))["batch"]["id"] == bid
    assert not replacement.sent
    fresh = await _api(
        api_env, "queue/release", {"items": [_selection(row)], "command_id": "new"}
    )
    await dispatcher.wait_for_batch(fresh["batch"]["id"])
    assert replacement.sent == [("201", "10001")]


@pytest.mark.parametrize("same_source", [False, True])
async def test_automatic_handoff_phase_matches_sweep_without_renewing(
    api_env, monkeypatch, same_source
):
    dispatcher = api_env["dispatcher"]
    now = utcnow()
    monkeypatch.setattr(outbox, "utcnow", lambda: now)
    monkeypatch.setattr(queries, "utcnow", lambda: now)

    async def stage(key, source):
        async with dispatcher.session() as db, db.begin():
            return await stage_collected(
                dispatcher,
                replace(
                    _claim_request("10001", "OPENID_B"), event_id=key, source_key=source
                ),
                session=db,
                auto_targets={("group", "10001")},
            )

    first = await stage("201", "100")
    async with dispatcher.session() as db, db.begin():
        assert await outbox.take_job(
            db, first.batch_id, dispatcher._run_id, "worker", ticket=first.ticket
        )
    second = await stage("202", "100" if same_source else "101")

    async def phase():
        queue = await _api(api_env, "queue")
        item = next(row for row in queue["items"] if row["id"] == second.item_id)
        return next(t["status"] for t in item["targets"] if t["target_id"] == "10001")

    async def deadline():
        async with dispatcher.session() as db:
            return (await db.get(PushDispatchJob, second.batch_id)).expires_at

    original = await deadline()
    assert await phase() == "queued"
    now += outbox.HANDOFF + timedelta(seconds=1)
    assert await phase() == ("queued" if same_source else "recovering")
    assert await deadline() == original
    await dispatcher.reconcile()
    assert await phase() == ("queued" if same_source else "pending")
    async with dispatcher.session() as db, db.begin():
        claim = await outbox.take_job(
            db, second.batch_id, dispatcher._run_id, "worker", ticket=second.ticket
        )
    assert bool(claim) == same_source
