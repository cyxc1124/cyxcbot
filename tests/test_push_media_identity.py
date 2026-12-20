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
from shared.db.models import PushAttempt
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


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("degraded", [False, True])
async def test_onebot_unknown_requires_identical_media(
    dispatcher_env, monkeypatch, scope, degraded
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

    async def prepare(item, **kwargs):
        segments = json.loads(item.payload_json)["segments"]
        parts, _ = media.materialize_push_segments(segments)
        return PreparedPushMessage(
            payload=Message(MessageSegment(p["type"], p["data"]) for p in parts),
            fingerprint=hashlib.sha256(item.payload_json.encode()).hexdigest(),
            total_parts_by_channel={CHANNEL_ONEBOT: 1},
            frozen_segments=True,
        )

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
            prepare_fn=prepare,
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
        assert len(posts) == 1
        media.resolve_media_path(first).unlink()
    assert (await release(allow_uncertain=True)).status == "sent"
    assert posts == [posts[0], posts[0]]
    async with dispatcher.session() as db:
        attempts = await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        assert attempts.all() == ["unknown", "confirmed"]
