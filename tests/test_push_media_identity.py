"""An acknowledgement must match the media in the original submission."""

import hashlib
import json

import pytest
from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment
from nonebot.adapters.onebot.v11.utils import handle_api_result
from sqlalchemy import select
from test_push_dispatcher import _FakeHandler
from test_push_dispatcher import dispatcher_env as _dispatcher_env
from test_push_transport import req

from shared.adapter import outbound
from shared.db.models import PushAttempt, PushPlanTarget, PushQueueTarget
from shared.notify import pending_media
from shared.push import (
    CHANNEL_ONEBOT,
    PlannedTarget,
    PreparedPushMessage,
    TargetSendResult,
    media,
)

dispatcher_env = _dispatcher_env


@pytest.fixture(autouse=True)
def _isolate_media(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "PUSH_MEDIA_DIR", tmp_path / "push")
    monkeypatch.setattr(pending_media, "PENDING_MEDIA_DIR", tmp_path / "old")


@pytest.mark.parametrize("kind, ext", [("image", ".jpg"), ("video", ".mp4")])
def test_corrupt_blob_is_missing_until_repaired(tmp_path, kind, ext):
    ref = media.store_bytes(b"original", ext=ext)
    path = media.resolve_media_path(ref)
    path.write_bytes(b"impostor")
    segments = [{"type": kind, "data": {"file": ref}}]
    placeholder = [{"type": pending_media.MISSING_PENDING_MEDIA, "data": {}}]
    assert media.resolve_media_path(ref) is None
    assert media.inspect_media_refs([ref])[0] == "missing"
    assert media.materialize_push_segments(segments) == (placeholder, [ref])
    assert media.promote_pending_segments(segments) == (placeholder, [], [ref])

    if kind == "video":
        source = tmp_path / "source.mp4"
        source.write_bytes(b"original")
        assert media.store_file(source) == ref
    else:
        assert media.store_bytes(b"original", ext=ext) == ref
    assert media.resolve_media_path(ref).read_bytes() == b"original"
    assert media.materialize_push_segments(segments)[1] == []


def test_corrupt_legacy_blob_cannot_be_promoted_or_inlined():
    digest = hashlib.sha256(b"original").hexdigest()
    pending_media.PENDING_MEDIA_DIR.mkdir()
    pending_media._path_for(digest).write_bytes(b"impostor")
    ref = "pending-media://" + digest
    segments = [{"type": "image", "data": {"file": ref}}]
    placeholder = [{"type": pending_media.MISSING_PENDING_MEDIA, "data": {}}]
    assert media.promote_pending_segments(segments) == (placeholder, [], [ref])
    assert media.materialize_push_segments(segments) == (placeholder, [ref])
    assert not media.PUSH_MEDIA_DIR.exists()


async def _prepare(item, **kwargs):
    segments = json.loads(item.payload_json)["segments"]
    parts, _ = media.materialize_push_segments(segments)
    return PreparedPushMessage(
        payload=Message(MessageSegment(p["type"], p["data"]) for p in parts),
        fingerprint=hashlib.sha256(item.payload_json.encode()).hexdigest(),
        total_parts_by_channel={CHANNEL_ONEBOT: 1},
        frozen_segments=True,
    )


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "degraded, caption", [(False, True), (True, True), (False, False)]
)
async def test_onebot_unknown_requires_identical_media(
    dispatcher_env, monkeypatch, scope, degraded, caption
):
    store, dispatcher, _, _, clock = dispatcher_env
    address = "10001"
    request = req()
    request.targets = [PlannedTarget(scope, address)]
    first, second = media.store_bytes(b"A"), media.store_bytes(b"B")
    request.payload = {
        "segments": [
            {"type": "text", "data": {"text": "caption"}},
            {"type": "image", "data": {"file": first}},
            {"type": "image", "data": {"file": second}},
        ]
    }
    if not caption:
        request.payload["segments"].pop(0)

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        deliver = outbound.send_group if scope == "group" else outbound.send_user
        await deliver(
            address, prepared.payload, can_send=can_send, on_part_sent=on_part_sent
        )
        return TargetSendResult(True, part_progress=1)

    posts = []

    class Transport:
        async def _call_api(self, bot, api, **kwargs):
            posts.append(str(kwargs["message"]))
            data = {} if len(posts) == 1 else {"message_id": 77}
            return handle_api_result({"status": "ok", "retcode": 0, "data": data})

    monkeypatch.setattr(outbound, "iter_onebot_bots", lambda: [Bot(Transport(), "123")])
    contacts = {"100": {address}}
    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups=contacts,
            active_users=contacts,
            prepare_fn=_prepare,
            on_send=send,
        ),
    )
    pk = (await store.enqueue(request)).item_id

    async def release(**kwargs):
        await clock.drive_until(
            dispatcher.release_items([pk], wait_for_completion=True, **kwargs)
        )
        return (await store.get_item(pk)).targets[0]

    if degraded:
        media.resolve_media_path(first).unlink()
    original = await release()
    assert original.status == "uncertain"
    assert len(posts) == 1 and posts[0].count("[CQ:image") == (1 if degraded else 2)
    assert not (await dispatcher.release_items([pk])).accepted_ids

    if not caption:
        media.resolve_media_path(first).unlink()
        media.resolve_media_path(second).unlink()
        waiting = await release(allow_uncertain=True)
        assert waiting.status == "uncertain" and waiting.part_progress == 0
        assert waiting.plan_fingerprint == original.plan_fingerprint
        assert len(posts) == 1
        media.store_bytes(b"B")

    # The number of images can stay the same even when the omitted image changes.
    media.store_bytes(b"A")
    media.resolve_media_path(second).write_bytes(b"X")
    waiting = await release(allow_uncertain=True)
    assert (waiting.status, waiting.part_progress) == ("uncertain", 0)
    assert waiting.plan_fingerprint == original.plan_fingerprint
    assert len(posts) == 1

    media.store_bytes(b"B")
    if degraded:
        assert (await release(allow_uncertain=True)).status == "uncertain"
        assert "分段计划" in (await store.get_item(pk)).status_reason
        assert len(posts) == 1
        media.resolve_media_path(first).unlink()
    assert (await release(allow_uncertain=True)).status == "sent"
    assert posts == [posts[0], posts[0]]
    async with dispatcher.session() as db:
        attempts = await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        assert attempts.all() == ["unknown", "confirmed"]


@pytest.mark.parametrize(
    "case",
    [
        "replaced",
        "old_digest",
        "not_sent",
        "rejected",
        "different_body",
        "different_plan",
        "partial",
        "reserved",
        "unknown",
        "confirmed",
        "legacy_unknown",
    ],
)
async def test_only_never_delivered_frozen_body_can_restore(dispatcher_env, case):
    store, dispatcher, _, _, clock = dispatcher_env
    request = req()
    request.targets = [PlannedTarget("group", "10001")]
    image = media.store_bytes(b"original")
    media.resolve_media_path(image).unlink()
    request.payload = {
        "segments": [
            {"type": "text", "data": {"text": "caption"}},
            {"type": "image", "data": {"file": image}},
        ]
    }
    pk = (await store.enqueue(request)).item_id
    posts = []
    restored = False

    async def prepare(item, **kwargs):
        parts = await _prepare(item)
        if not restored and case == "old_digest":
            parts.frozen_segments = False
        if restored and case == "different_body":
            parts.payload[0] = MessageSegment.text("changed")
        if restored and case == "different_plan":
            parts.fingerprint = "other"
        return parts

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        if not restored and case == "replaced":
            dispatcher.unregister_handler("dynamic_monitor")
            dispatcher.register_handler("dynamic_monitor", handler)
            return TargetSendResult(False, actually_attempted=False)
        assert await can_send.before_part()
        if restored or case == "rejected":
            assert can_send.take_permit()
        if not restored:
            await can_send.not_sent(attempted=case == "rejected")
            return TargetSendResult(False)
        posts.append(str(prepared.payload))
        await on_part_sent(1)
        return TargetSendResult(True, part_progress=1)

    handler = _FakeHandler(
        active_groups={"100": {"10001"}}, prepare_fn=prepare, on_send=send
    )
    dispatcher.register_handler("dynamic_monitor", handler)

    async def release():
        result = await clock.drive_until(
            dispatcher.release_items([pk], wait_for_completion=True)
        )
        assert result.accepted_ids == [pk]
        return result.batch_id

    first = await release()
    original = (await store.get_item(pk)).targets[0]
    assert original.part_progress == 0 and original.plan_fingerprint.startswith("ob:")
    attempts = (
        [] if case == "replaced" else ["rejected" if case == "rejected" else "not_sent"]
    )
    if case == "partial":
        async with dispatcher.session() as db, db.begin():
            (await db.get(PushQueueTarget, original.id)).part_progress = 1
    if case in {"unknown", "legacy_unknown", "confirmed", "reserved"}:
        # Historical target state alone must not overrule contradictory transport evidence.
        async with dispatcher.session() as db, db.begin():
            db.add(
                PushAttempt(
                    target_pk=original.id,
                    batch_id=first,
                    part_key="body:0",
                    status=case,
                )
            )
        attempts.append(case)

    assert media.store_bytes(b"original") == image
    restored = True
    await release()
    item = await store.get_item(pk)
    if case in {"replaced", "not_sent", "rejected", "old_digest"}:
        assert item.status == "completed" and len(posts) == 1
        assert "[CQ:image" in posts[0]
        attempts.append("confirmed")
    else:
        assert item.status == "pending" and not posts
        assert item.targets[0].plan_fingerprint == original.plan_fingerprint
        assert "分段计划" in item.status_reason
    async with dispatcher.session() as db:
        plans = (
            await db.scalars(
                select(PushPlanTarget.plan_fingerprint).order_by(
                    PushPlanTarget.batch_id
                )
            )
        ).all()
        assert plans == [original.plan_fingerprint, item.targets[0].plan_fingerprint]
        assert (
            await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        ).all() == attempts


async def test_empty_placeholder_does_not_freeze_or_submit_a_body(dispatcher_env):
    store, dispatcher, _, _, clock = dispatcher_env
    request = req()
    request.targets = [PlannedTarget("group", "10001")]
    image = media.store_bytes(b"photo")
    media.resolve_media_path(image).unlink()
    request.payload = {"segments": [{"type": "image", "data": {"file": image}}]}
    pk = (await store.enqueue(request)).item_id
    handler = _FakeHandler(active_groups={"100": {"10001"}}, prepare_fn=_prepare)
    dispatcher.register_handler("dynamic_monitor", handler)
    await clock.drive_until(dispatcher.release_items([pk], wait_for_completion=True))
    item = await store.get_item(pk)
    assert not handler.sent_log and not item.targets[0].plan_fingerprint
    assert item.status == "pending" and "没有可发送的正文" in item.status_reason
    assert media.store_bytes(b"photo") == image
    await clock.drive_until(dispatcher.release_items([pk], wait_for_completion=True))
    assert len(handler.sent_log) == 1
    assert (await store.get_item(pk)).status == "completed"
