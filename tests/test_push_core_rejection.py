"""A QQ refusal must be durable before the source handler can be interrupted."""

from contextlib import asynccontextmanager

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.drivers import Response
from sqlalchemy import select
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req

from shared.db.models import PushAttempt, PushDeliveryRecord, PushTargetClock


@pytest.mark.parametrize("rollbacks", [0, 1, 2])
async def test_terminal_rejection_survives_lost_commit_reply(
    dispatcher_env, monkeypatch, rollbacks
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts, failures, committed = [], [], []
    transaction = store.worker_transaction

    def refuse(request):
        posts.append(request.url.path)
        return Response(400, content=b'{"code":40054013}')

    _connect(dispatcher_env, monkeypatch, refuse, Message("refused"), accounts=2)
    item = (await store.enqueue(req())).item_id

    @asynccontextmanager
    async def fail_commit(db):
        async with transaction(db):
            yield
            if posts and len(failures) < rollbacks:
                failures.append("rollback")
                raise ConnectionError("commit rolled back")
        if posts and not committed:
            # Observe the actual committed state before returning to the handler.
            committed.append((await store.get_item(item)).targets[0].status)
            raise ConnectionError("commit reply lost")

    monkeypatch.setattr(store, "worker_transaction", fail_commit)
    batch = await clock.drive_until(
        dispatcher.release_items([item], wait_for_completion=True)
    )
    assert failures == ["rollback"] * rollbacks
    assert committed == ["rejected"]
    assert batch.batch_status == "failed"
    await dispatcher.reconcile()
    assert await store.recover_interrupted_items() == (0, 0)
    row = await store.get_item(item)
    assert (row.status, row.targets[0].status) == ("completed", "rejected")
    async with dispatcher.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == ["rejected"]
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        assert (audit.target_failed, audit.target_rejected) == (0, 1)
        assert await db.scalar(select(PushTargetClock.last_sent_at))
    replay = await clock.drive_until(
        dispatcher.release_items([item], wait_for_completion=True)
    )
    assert not replay.accepted_ids
    assert posts == ["/v2/groups/OPENID_B/messages"]


@pytest.mark.parametrize("status", [401, 404, 405])
@pytest.mark.parametrize("conflict", [False, True])
async def test_refusal_before_sdk_refresh_or_body_discard(
    dispatcher_env, monkeypatch, status, conflict
):
    store, dispatcher, _, _, clock = dispatcher_env
    posts = []

    def respond(request):
        posts.append(request.url.path)
        if len(posts) > 1:
            return Response(200, content=b'{"id":"unexpected"}')
        content = (
            b'{"code":40054013,"id":"conflicting"}'
            if conflict
            else b'{"code":40054013}'
        )
        return Response(status, content=content)

    _connect(dispatcher_env, monkeypatch, respond, Message("refused"), accounts=2)
    item = (await store.enqueue(req())).item_id
    await clock.drive_until(dispatcher.release_items([item], wait_for_completion=True))
    await dispatcher.reconcile()
    assert await store.recover_interrupted_items() == (0, 0)
    target = (await store.get_item(item)).targets[0]
    assert target.status == ("uncertain" if conflict else "rejected")
    assert not (await dispatcher.release_items([item])).accepted_ids
    assert posts == ["/v2/groups/OPENID_B/messages"]
    async with dispatcher.session() as db:
        assert list(await db.scalars(select(PushAttempt.status))) == [
            "unknown" if conflict else "rejected"
        ]
        [audit] = list(await db.scalars(select(PushDeliveryRecord)))
        assert audit.target_rejected == int(not conflict)
