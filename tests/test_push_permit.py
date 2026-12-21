"""Submission and revocation must have a single order, even after a stale SQL read."""

import asyncio
from types import SimpleNamespace

import pytest
from test_push_admin_api import _claim_request
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api, _onebot, _selection

from shared.push.permit import SubmissionPermit, invalidate

api_env = _api_env


def _permit(target=1, watch_policy=True):
    item = SimpleNamespace(id=3, source_plugin="dynamic_monitor", source_key="100")
    recipient = SimpleNamespace(
        id=target, target_type="group", target_id=str(10000 + target)
    )
    return SubmissionPermit(8, item, recipient, 99, watch_policy=watch_policy)


@pytest.mark.parametrize("rollback", [False, True])
async def test_pending_writer_and_savepoint_retire_only_related_permits(
    api_env, rollback
):
    prior, other = _permit(), _permit(target=2)
    await prior.begin()
    await other.begin()
    d = api_env["dispatcher"]
    async with d.session() as session:
        txn = await session.begin()
        async with session.begin_nested():
            invalidate(session, membership=("dynamic_monitor", "100", "group:10001"))
            assert not prior.take(99)
        after = _permit()
        waiter = asyncio.create_task(after.begin())
        await asyncio.sleep(0)
        assert not waiter.done()
        assert other.take(99) and not other.take(99)
        if rollback:
            await txn.rollback()
        else:
            await txn.commit()
        await asyncio.wait_for(waiter, 2)
    assert not prior.take(99)
    assert not after.take(100)
    assert after.take(99) and not after.take(99)


async def test_policy_change_preserves_manual_authority(api_env):
    auto, manual = _permit(), _permit(watch_policy=False)
    await auto.begin()
    await manual.begin()
    async with api_env["dispatcher"].session() as session, session.begin():
        invalidate(session, policy=True)
    assert not auto.take(99)
    assert manual.take(99)


@pytest.mark.parametrize(
    "change", ["expire", "unsubscribe", "remove_other", "unchanged"]
)
async def test_revocation_after_last_db_read_blocks_first_transport(
    api_env, monkeypatch, change
):
    d = api_env["dispatcher"]
    sent = []

    async def send(*, group_id, message):
        sent.append(group_id)
        return {"message_id": 1}

    _onebot(api_env, monkeypatch, send)
    iid = (await d.store.enqueue(_claim_request("10001"))).item_id
    gate, resume = asyncio.Event(), asyncio.Event()
    original = d.store.get_claimed_target

    async def hold_read(item_id, batch_id, pk, attempt_id=None):
        result = await original(item_id, batch_id, pk, attempt_id)
        if attempt_id and not gate.is_set():
            gate.set()
            await resume.wait()
        return result

    monkeypatch.setattr(d.store, "get_claimed_target", hold_read)
    row = await _api(api_env, f"queue/{iid}")
    approved = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    try:
        await asyncio.wait_for(gate.wait(), 3)
        if change == "expire":
            assert await d.store.expire_item(iid, reason="事件失效")
        elif change != "unchanged":
            keep = set() if change == "unsubscribe" else {("group", "10001")}
            async with d.session() as session, session.begin():
                await d.store.revoke_removed(
                    session,
                    "dynamic_monitor",
                    "100",
                    keep,
                    previous={("group", "10001"), ("group", "10002")},
                )
    finally:
        resume.set()
        await asyncio.wait_for(d.wait_for_batch(approved["batch"]["id"]), 5)
    submitted = change in {"remove_other", "unchanged"}
    assert sent == ([10001] if submitted else [])
    detail = await _api(api_env, f"queue/{iid}")
    assert [r["status"] for r in detail["delivery_attempts"]] == [
        "confirmed" if submitted else "not_sent"
    ]


async def test_waiting_for_revocation_yields_the_last_network_slot(
    api_env, monkeypatch
):
    from dataclasses import replace

    d = api_env["dispatcher"]
    d._network = asyncio.Semaphore(1)
    sent = []

    async def send(*, group_id, message):
        sent.append(group_id)
        return {"message_id": len(sent)}

    _onebot(api_env, monkeypatch, send)
    waiting = asyncio.Event()
    begin = SubmissionPermit.begin

    async def observe(self):
        if self.waiting:
            waiting.set()
        return await begin(self)

    monkeypatch.setattr(SubmissionPermit, "begin", observe)
    first = await d.store.enqueue(_claim_request("10001"))
    second = await d.store.enqueue(replace(_claim_request("10002"), event_id="202"))
    async with d.session() as session:
        tx = await session.begin()
        invalidate(session, item_id=first.item_id)
        try:
            a = await d.release_items([first.item_id])
            await asyncio.wait_for(waiting.wait(), 3)
            b = await d.release_items([second.item_id])
            await asyncio.wait_for(d.wait_for_batch(b.batch_id), 3)
            assert sent == [10002]
        finally:
            await tx.rollback()
    await asyncio.wait_for(d.wait_for_batch(a.batch_id), 3)
    assert sent == [10002, 10001]
