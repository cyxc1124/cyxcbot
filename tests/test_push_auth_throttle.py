"""QQ 登录、重鉴权和媒体上传的频控不允许同一段换号。"""

import asyncio
import json

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.drivers import Response
from nonebot.exception import MockApiException
from push_collection import stage_collected
from sqlalchemy import select
from test_push_dispatcher import PlannedTarget
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_protocol_boundary import _connect
from test_push_transport import req
from test_push_transport_gateway import qq as qq

from shared.adapter import outbound
from shared.adapter.qq_errors import (
    LoggedQQApiError,
    QQPreparationThrottledError,
    is_qq_send_rejection,
    is_qq_throttled,
    is_terminal_qq_error_text,
    qq_api_code,
)
from shared.db.models import PushAttempt
from shared.push import CHANNEL_OFFICIAL_QQ

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("stage", ["login", "renew", "files", "files_renew"])
async def test_preparation_throttle_stays_on_selected_account(
    dispatcher_env, monkeypatch, scope, automatic, stage
):
    store, dispatcher, limiter, _, clock = dispatcher_env
    body = (
        Message(MessageSegment.image(b"photo"))
        if stage.startswith("files")
        else Message("text")
    )
    _connect(dispatcher_env, monkeypatch, None, body, accounts=2)
    bots = outbound.iter_official_bots()
    wire = []

    async def respond(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        account = request.headers.get("X-Union-Appid", request.json.get("appId"))
        wire.append((account, endpoint))
        if endpoint == "ready":
            if stage == "login":
                return Response(429, content=b"{}")
            if stage.endswith("renew") and len(wire) == 3:
                # 刷新失败后 SDK 只重抛旧 401。下一次自动重试还会重新枚举账号。
                bots.reverse()
                return Response(429, content=b'{"code":40034105}')
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        if endpoint == "files":
            assert request.json["srv_send_msg"] is False
            if stage == "files":
                return Response(401, content=b'{"code":"40034100"}')
            return Response(401, content=b'{"code":401}')
        assert endpoint == "messages"
        if len(wire) == 2:
            return Response(401, content=b'{"code":401}')
        return Response(200, content=b'{"id":"confirmed"}')

    for bot in bots:
        bot.adapter.request = respond

    request = req()
    request.targets = [PlannedTarget(scope, "OPENID_B")]
    if automatic:
        async with dispatcher.session() as db, db.begin():
            event = await stage_collected(
                dispatcher,
                request,
                session=db,
                auto_targets={(scope, "OPENID_B")},
                interval_seconds=15,
                auto_rate_limit_enabled=True,
            )
        await clock.drive_until(dispatcher.start_auto(event))
    else:
        event = await store.enqueue(request)
        await clock.drive_until(
            dispatcher.release_items([event.item_id], wait_for_completion=True)
        )

    target = (await store.get_item(event.item_id)).targets[0]
    async with dispatcher.session() as db:
        attempts = list(
            await db.scalars(select(PushAttempt.status).order_by(PushAttempt.id))
        )
    assert target.in_flight_part is None
    expected = {
        "login": ["ready"],
        "files": ["ready", "files"],
        "files_renew": ["ready", "files", "ready"],
        "renew": ["ready", "messages", "ready"],
    }[stage]
    if stage == "renew":
        if automatic:
            expected.extend(["ready", "messages"])
        assert attempts == (["rejected", "confirmed"] if automatic else ["rejected"])
        assert target.status == ("sent" if automatic else "failed")
    else:
        assert target.status == "pending" and not attempts
        assert limiter.last_sent_at(CHANNEL_OFFICIAL_QQ, scope, "OPENID_B") is None
    assert target.part_progress == int(automatic and stage == "renew")
    assert wire == [("0", endpoint) for endpoint in expected]


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize(
    "status,code",
    [(429, None), (429, 40054013), (429, 40054010), (401, 40034100), (200, 40034100)],
)
async def test_login_limit_is_distinct_from_message_rejection(qq, legacy, status, code):
    guard, bots, _, posts, _ = qq

    async def throttle(request):
        assert request.url.path == "/ready"
        payload = {"code": code, "message": "ignored detail", "expires_in": 60}
        return Response(status, content=json.dumps(payload).encode())

    bots[0].adapter.request = throttle
    with pytest.raises(QQPreparationThrottledError) as failure:
        await outbound.send_user(
            "OPENID_A",
            Message("hello https://example.invalid"),
            can_send=outbound.RequireReceipt(None) if legacy else guard,
        )
    assert not posts and not guard.handoffs and not guard.denied_accounts
    assert guard.retry_account == (None if legacy else "1")
    error = failure.value
    assert is_qq_throttled(error) and not is_qq_send_rejection(error)
    assert not is_terminal_qq_error_text(str(error))
    assert error.status_code == status and qq_api_code(error) == code
    assert "ignored detail" not in str(error)


@pytest.mark.parametrize(
    "step", ["upload_prepare", "piece", "upload_part_finish", "files"]
)
async def test_multipart_401_with_throttle_stops_before_refresh(qq, monkeypatch, step):
    _, bots, _, posts, _ = qq
    wire = []
    stages = ["ready", "upload_prepare", "piece", "upload_part_finish", "files"]
    plan = {
        "upload_id": "clip",
        "block_size": 1,
        "parts": [{"index": 1, "presigned_url": "https://qq.invalid/piece"}],
        "upload_config": {"concurrency": 1, "retry_timeout": 2, "retry_delay": 1},
    }

    async def respond(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        wire.append(endpoint)
        if endpoint == step:
            return Response(401, content=b'{"code":40034100}')
        if endpoint == "ready":
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        if endpoint == "upload_prepare":
            return Response(200, content=json.dumps(plan).encode())
        return Response(200, content=b"{}")

    # 只替换大文件阈值判断，分片、完成和最终引用仍走 SDK。
    monkeypatch.setattr(
        bots[0],
        "_extract_qq_media",
        lambda _: {"file_name": "clip.mp4", "file_type": 2, "file_data": b"a"},
    )
    bots[0].adapter.request = respond
    with pytest.raises(QQPreparationThrottledError):
        await outbound.send_group(
            "OPENID_A",
            Message(MessageSegment.video(b"a")),
            can_send=outbound.RequireReceipt(None),
        )
    assert wire == stages[: stages.index(step) + 1]
    assert not posts


@pytest.mark.parametrize("stage", ["login", "messages"])
async def test_limit_survives_interrupted_called_hook(qq, monkeypatch, stage):
    guard, bots, _, posts, _ = qq
    entered = asyncio.Event()

    async def throttle(request):
        if request.url.path == "/ready" and stage == "messages":
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        return Response(429, content=b"{}")

    async def after_call(*_):
        entered.set()
        await asyncio.Event().wait()

    bots[0].adapter.request = throttle
    monkeypatch.setattr(bots[0], "_called_api_hook", {after_call})
    task = asyncio.create_task(
        outbound.send_group("OPENID_A", Message("body"), can_send=guard)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert guard.retry_account == "1"
    assert guard.handoffs == int(stage == "messages")
    assert not guard.in_flight and not posts


@pytest.mark.parametrize("stage", ["login", "renew", "files", "messages"])
async def test_called_hook_cannot_replace_qq_limit(qq, monkeypatch, stage):
    _, bots, _, other_posts, _ = qq
    wire, observed = [], []

    async def respond(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        wire.append(endpoint)
        if endpoint == "ready":
            if stage == "login" or wire.count("ready") == 2:
                return Response(429, content=b"{}")
            return Response(200, content=b'{"access_token":"","expires_in":3600}')
        if stage == "renew":
            return Response(401, content=b'{"code":401}')
        if stage == "files":
            return Response(401, content=b'{"code":40034100}')
        return Response(429, content=b'{"code":40034105}')

    async def after(bot, exc, api, data, result):
        observed.append((bot, exc is not None))
        mock = MockApiException({"id": "hook"})
        if stage == "messages":
            raise ExceptionGroup("hooks", [mock])
        raise mock

    bots[0].adapter.request = respond
    monkeypatch.setattr(bots[0], "_called_api_hook", {after})
    body = Message(MessageSegment.image(b"a")) if stage == "files" else Message("body")
    with pytest.raises(LoggedQQApiError) as failure:
        await outbound.send_group(
            "OPENID_A", body, can_send=outbound.RequireReceipt(None)
        )
    assert is_qq_throttled(failure.value)
    assert observed == [(bots[0], True)]
    assert not other_posts
    assert (
        wire
        == {
            "login": ["ready"],
            "renew": ["ready", "messages", "ready"],
            "files": ["ready", "files"],
            "messages": ["ready", "messages"],
        }[stage]
    )
