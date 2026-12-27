"""Official uploads must recheck eligibility without reserving a message."""

import asyncio
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.drivers import Response
from sqlalchemy import select
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req
from test_push_waits import _Network

from shared.db.models import PushAttempt, PushDeliveryRecord, PushTargetClock
from shared.push import ReleaseValidationResult


async def _assert_no_submission(dispatcher):
    async with dispatcher.session() as db:
        assert await db.scalar(select(PushAttempt.id)) is None
        assert await db.scalar(select(PushTargetClock.last_sent_at)) is None


@pytest.mark.parametrize("delay", ["slot", "login", "reauth", "custom"])
async def test_upload_rechecks_source_after_wait(dispatcher_env, monkeypatch, delay):
    store, dispatcher, *_ = dispatcher_env
    expired = False
    calls = []

    async def validate(item):
        return ReleaseValidationResult("expired" if expired else "valid")

    bot, _ = _connect(
        dispatcher_env,
        monkeypatch,
        None,
        Message(MessageSegment.image(b"photo")),
        validate=validate,
    )

    async def respond(request):
        nonlocal expired
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "ready":
            if delay == "login" or (delay == "reauth" and calls):
                expired = True
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        calls.append(endpoint)
        if delay == "reauth" and len(calls) == 1:
            return Response(401, content=b'{"code":401}')
        return Response(200, content=b'{"file_info":"photo","ttl":90}')

    async def custom_upload(self, **kwargs):
        calls.append("custom")
        return SimpleNamespace(file_info="photo", ttl=90)

    if delay == "custom":
        monkeypatch.setattr(type(bot), "post_group_files", custom_upload)
    bot.adapter.request = respond
    item = (await store.enqueue(req())).item_id
    if delay in ("slot", "custom"):
        uploads = dispatcher._uploads = _Network()
        async with uploads:
            batch = await dispatcher.release_items([item])
            await asyncio.wait_for(uploads.waiting.wait(), 5)
            expired = True
        await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 5)
        assert not uploads.locked()
    else:
        await dispatcher.release_items([item], wait_for_completion=True)
    assert calls == (["files"] if delay == "reauth" else [])
    assert (await store.get_item(item)).status == "expired"
    await _assert_no_submission(dispatcher)


@pytest.mark.parametrize("change", ["unsubscribe", "rollback", "expire", "lost_abort"])
async def test_change_after_upload_eligibility_read(
    dispatcher_env, monkeypatch, change
):
    store, dispatcher, _, _, clock = dispatcher_env
    checked, resume = asyncio.Event(), asyncio.Event()
    requests = []
    bot, _ = _connect(
        dispatcher_env, monkeypatch, None, Message(MessageSegment.image(b"photo"))
    )

    async def respond(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        requests.append(endpoint)
        if endpoint == "ready":
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        if endpoint == "files":
            return Response(200, content=b'{"file_info":"photo","ttl":90}')
        return Response(200, content=b'{"id":"ok"}')

    bot.adapter.request = respond
    read = store.get_claimed_target

    async def pause_after_read(*args, **kwargs):
        current = await read(*args, **kwargs)
        if requests == ["ready"] and not checked.is_set():
            checked.set()
            await resume.wait()
        return current

    monkeypatch.setattr(store, "get_claimed_target", pause_after_read)
    item = (await store.enqueue(req())).item_id
    batch = await dispatcher.release_items([item])
    try:
        await asyncio.wait_for(checked.wait(), 5)
        if change == "lost_abort":
            async with dispatcher.session() as db:
                dialect = db.get_bind().dialect
            commit = dialect.do_commit

            def lose_ack(connection):
                commit(connection)
                raise OSError("lost abort")

            with monkeypatch.context() as patch:
                patch.setattr(dialect, "do_commit", lose_ack)
                with pytest.raises(OSError, match="lost abort"):
                    await dispatcher.abort_batch(batch.batch_id)
            assert (await dispatcher.get_batch(batch.batch_id)).abort_requested
        elif change == "expire":
            assert await store.expire_item(item, reason="closed")
        else:
            async with dispatcher.session() as db, db.begin():
                await store.revoke_removed(db, "dynamic_monitor", "100", set())
                if change == "rollback":
                    await db.rollback()
    finally:
        resume.set()
    await clock.drive_until(dispatcher.wait_for_batch(batch.batch_id))
    if change == "rollback":
        assert requests == ["ready", "files", "messages"]
        assert (await store.get_item(item)).status == "completed"
        return
    assert requests == ["ready"]
    await _assert_no_submission(dispatcher)
    if change == "lost_abort":
        async with dispatcher.session() as db:
            assert await db.scalar(select(PushDeliveryRecord.outcome)) == "aborted"
