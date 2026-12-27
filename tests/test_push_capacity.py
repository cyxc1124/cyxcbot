"""Separate official uploads from submission and recheck after capacity waits."""

import asyncio
import json

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.drivers import Response
from push_collection import stage_collected
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    PlannedTarget,
    ReleaseValidationResult,
    TargetSendResult,
    _FakeHandler,
    _part_request,
)
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req
from test_push_waits import _Network

from shared.adapter import outbound


@pytest.mark.parametrize("expired", [False, True])
async def test_validity_after_waiting_for_submission(
    dispatcher_env, monkeypatch, expired
):
    store, dispatcher, _, _, clock = dispatcher_env
    network = dispatcher._network = _Network()
    checking, resume = asyncio.Event(), asyncio.Event()
    checks, posts = [], []

    async def validate(item):
        checks.append((clock.now, network.locked()))
        if len(checks) == 3:
            checking.set()
            await resume.wait()
        return ReleaseValidationResult(
            "expired" if expired and clock.now >= 130 else "valid"
        )

    def respond(request):
        posts.append((clock.now, network.locked()))
        return Response(200, content=b'{"id":"sent"}')

    _connect(dispatcher_env, monkeypatch, respond, Message("text"), validate=validate)
    queued = await store.enqueue(req())
    batch = await dispatcher.release_items([queued.item_id])
    async with asyncio.timeout(5):
        await checking.wait()
        async with network:
            resume.set()
            await network.waiting.wait()
            clock.now += 30
        await dispatcher.wait_for_batch(batch.batch_id)

    assert checks[-1] == (130, False)
    assert posts == ([] if expired else [(130, True)])
    item = await store.get_item(queued.item_id)
    assert item.status == ("expired" if expired else "completed")
    assert item.targets[0].in_flight_part is None and not network.locked()


@pytest.mark.parametrize("disconnect", [False, True])
async def test_full_upload_pool_does_not_block_other_targets(
    dispatcher_env, monkeypatch, disconnect
):
    store, dispatcher, _, channels, _ = dispatcher_env
    ready, resume = asyncio.Event(), asyncio.Event()
    uploads, posts = [], []
    bot, _ = _connect(
        dispatcher_env, monkeypatch, None, Message(MessageSegment.image(b"photo"))
    )

    async def respond(request):
        path = request.url.path
        if path == "/ready":
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        if path.endswith("/files"):
            uploads.append(path)
            if len(uploads) == 16:
                ready.set()
            await resume.wait()
            return Response(200, content=b'{"file_info":"photo","ttl":90}')
        posts.append(path)
        return Response(200, content=b'{"id":"sent"}')

    bot.adapter.request = respond
    groups = {f"OPENID_{index}" for index in range(17)}
    dispatcher.get_handler("dynamic_monitor").active_groups["100"] = groups
    request = req()
    request.targets = [PlannedTarget("group", group) for group in groups]
    slow = await store.enqueue(request)

    async def send_text(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        await outbound.send_group(
            target.target_id,
            Message("text"),
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=1, total_parts=1)

    # Exercise an official text POST while online and OneBot after QQ disconnects.
    address = "10001" if disconnect else "OPENID_B"
    dispatcher.register_handler(
        "x_monitor",
        _FakeHandler(
            active_groups={"101": {address}}, on_send=None if disconnect else send_text
        ),
    )
    fast = _part_request("401", address)
    fast.platform, fast.source_plugin, fast.event_type, fast.source_key = (
        "x",
        "x_monitor",
        "tweet",
        "101",
    )
    batch = await dispatcher.release_items([slow.item_id])
    try:
        async with asyncio.timeout(8):
            await ready.wait()
            assert dispatcher._uploads.locked() and dispatcher._network._value == 16
            if disconnect:
                await channels.record_channel_disconnected(
                    CHANNEL_OFFICIAL_QQ, still_connected=False
                )
            async with dispatcher.session() as db, db.begin():
                staged = await stage_collected(
                    dispatcher, fast, session=db, auto_targets={("group", address)}
                )
            await dispatcher.start_auto(staged)
            assert (await store.get_item(staged.item_id)).status == "completed"
            assert len(uploads) == 16
            assert posts == ([] if disconnect else ["/v2/groups/OPENID_B/messages"])
    finally:
        resume.set()
        await asyncio.wait_for(dispatcher.wait_for_batch(batch.batch_id), 8)
    assert len(uploads) == (16 if disconnect else 17)
    assert len(posts) == (0 if disconnect else 18)
    assert dispatcher._uploads._value == dispatcher._network._value == 16


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "stop_at, outcome",
    [
        (None, "completed"),
        ("upload_prepare", "pending"),
        ("part1", "pending"),
        ("upload_prepare", "expired"),
        ("part1", "expired"),
        ("upload_prepare", "source"),
        ("part1", "source"),
    ],
)
async def test_each_sdk_upload_request_checks_connection(
    dispatcher_env, monkeypatch, scope, stop_at, outcome
):
    store, dispatcher, _, channels, _ = dispatcher_env
    requests = []
    video = Message(MessageSegment.video(bytes(10 * 1024 * 1024 + 1)))

    async def validate(item):
        expired = outcome == "source" and stop_at in requests
        return ReleaseValidationResult("expired" if expired else "valid")

    bot, _ = _connect(dispatcher_env, monkeypatch, None, video, validate=validate)

    async def respond(request):
        path = request.url.path.split("/")[-1]
        if path == "ready":
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        requests.append(path)
        if path == stop_at and outcome != "source":
            if outcome == "expired":
                await store.expire_item(queued.item_id, reason="closed")
            else:
                await channels.record_channel_disconnected(
                    CHANNEL_OFFICIAL_QQ, still_connected=False
                )
        if path == "upload_prepare":
            plan = {
                "upload_id": "video",
                "block_size": 6 * 1024 * 1024,
                "parts": [
                    {"index": index, "presigned_url": f"https://qq.invalid/part{index}"}
                    for index in (1, 2)
                ],
                "upload_config": {
                    "concurrency": 1,
                    "retry_timeout": 2,
                    "retry_delay": 1,
                },
            }
            return Response(200, content=json.dumps(plan).encode())
        if path == "files":
            return Response(200, content=b'{"file_info":"video","ttl":90}')
        if path == "messages":
            return Response(200, content=b'{"id":"sent"}')
        return Response(200, content=b"{}")

    bot.adapter.request = respond
    request = req()
    request.targets = [PlannedTarget(scope, "OPENID_B")]
    queued = await store.enqueue(request)
    await dispatcher.release_items([queued.item_id], wait_for_completion=True)
    expected = [
        "upload_prepare",
        "part1",
        "upload_part_finish",
        "part2",
        "upload_part_finish",
        "files",
        "messages",
    ]
    if outcome == "source" and stop_at == "part1":
        # The SDK may acknowledge the part it already uploaded.
        assert requests == expected[:3]
    else:
        assert requests == (
            expected[: expected.index(stop_at) + 1] if stop_at else expected
        )
    item = await store.get_item(queued.item_id)
    assert item.status == ("expired" if outcome == "source" else outcome)
    assert item.targets[0].in_flight_part is None
