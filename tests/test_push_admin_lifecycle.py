"""Admin projections and commands during active dispatch and handoff."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api, _onebot, _selection

from admin.services.push import queries
from shared.db.defaults import utcnow
from shared.db.models import PushDispatchJob
from shared.push import execution, outbox

api_env = _api_env


@pytest.mark.parametrize(
    "step", ["plan_items", "plan_epochs", "get_item", "route_live_item"]
)
async def test_abort_cancels_initial_reads_before_any_submission(
    api_env, monkeypatch, step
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
                await _api(api_env, f"batches/{bid}/abort", {}, status=202)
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
    assert audit["outcome"] == "aborted" and "管理员请求中止" in audit["reason"]
    assert [t["target_id"] for t in audit["targets"]] == ["10001"]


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
        assert pending["records"][0]["reason"] == "管理员请求中止，未继续发送"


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
            return await dispatcher.stage_event(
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
