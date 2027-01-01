"""Official QQ adapter routing, inbound helpers, and outbound conversion."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq import Message as QQMessage
from nonebot.adapters.qq.event import (
    C2CMessageCreateEvent,
    FriendAddEvent,
    FriendDelEvent,
    GroupAtMessageCreateEvent,
)

from shared.adapter import outbound, sessions
from shared.adapter.ids import is_numeric_qq_id
from shared.adapter.inbound import (
    group_id_of,
    is_group_event,
    is_official_c2c_event,
    is_official_group_event,
    is_private_event,
    is_tome,
    user_id_of,
)
from shared.adapter.official_runtime import _bot_info
from shared.adapter.outbound import (
    convert_onebot_message,
    send_group,
    strip_urls,
)


def _official_event(scope: str):
    cls = GroupAtMessageCreateEvent if scope == "group" else C2CMessageCreateEvent
    return cls.model_validate(
        {
            "id": "test-message",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "content": "/status",
            **(
                {"group_id": "test-group", "group_openid": "test-group"}
                if scope == "group"
                else {}
            ),
            "author": {
                "id": "test-user",
                "user_openid": "test-user",
                "member_openid": "test-user",
                "bot": False,
                "member_role": "member",
            },
        }
    )


def test_numeric_id_routes_to_onebot() -> None:
    assert is_numeric_qq_id("1001")
    assert is_numeric_qq_id(" 120674547 ")
    assert not is_numeric_qq_id("C2C_OPENID")
    assert not is_numeric_qq_id("")


def test_inbound_official_group() -> None:
    event = SimpleNamespace(
        group_openid="g-openid",
        author=SimpleNamespace(member_openid="m-openid"),
        id="msg-1",
    )
    assert is_official_group_event(event)
    assert is_group_event(event)
    assert not is_private_event(event)
    assert group_id_of(event) == "g-openid"
    assert user_id_of(event) == "m-openid"
    assert is_tome(event)


def test_inbound_official_c2c() -> None:
    event = SimpleNamespace(
        author=SimpleNamespace(user_openid="u-openid"),
        id="msg-2",
    )
    assert is_official_c2c_event(event)
    assert is_private_event(event)
    assert not is_group_event(event)
    assert user_id_of(event) == "u-openid"
    assert is_tome(event)


def test_inbound_onebot_group_not_official() -> None:
    event = SimpleNamespace(group_id=1001, user_id=2002)
    assert is_group_event(event)
    assert not is_official_group_event(event)
    assert group_id_of(event) == "1001"
    assert user_id_of(event) == "2002"
    assert not is_tome(event)


def test_convert_drops_at_all_and_keeps_text() -> None:
    message = Message(
        [MessageSegment.at("all"), MessageSegment.text(" 新动态 https://b23.tv/x ")]
    )
    parts = convert_onebot_message(message)
    assert parts == [("text", " 新动态 https://b23.tv/x ")]


def test_strip_urls() -> None:
    assert "http" not in strip_urls("看 https://example.com/a 这里")
    assert strip_urls("无链接") == "无链接"


@pytest.mark.asyncio
async def test_send_group_numeric_uses_onebot() -> None:
    bot = MagicMock()
    bot.send_group_msg = AsyncMock()
    with patch("shared.adapter.outbound.iter_onebot_bots", return_value=[bot]):
        await send_group("1001", Message("hi"))
    bot.send_group_msg.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_group_openid_is_proactive() -> None:
    bot = MagicMock()
    bot.send_to_group = AsyncMock()
    interval = outbound._OFFICIAL_MIN_INTERVAL
    outbound._OFFICIAL_MIN_INTERVAL = 0
    outbound._official_last_sent.clear()
    try:
        with patch("shared.adapter.outbound.iter_official_bots", return_value=[bot]):
            await send_group("group-openid", Message("hi"), at_all=True)
    finally:
        outbound._OFFICIAL_MIN_INTERVAL = interval
        outbound._official_last_sent.clear()
    seqs = [call.kwargs["msg_seq"] for call in bot.send_to_group.await_args_list]
    assert seqs == [1, 2]
    assert all(
        "msg_id" not in call.kwargs for call in bot.send_to_group.await_args_list
    )
    assert bot.send_to_group.await_args_list[0].kwargs["group_openid"] == "group-openid"


@pytest.mark.asyncio
async def test_proactive_resume_keeps_at_all_prefix_offset(monkeypatch):
    from shared.adapter.qq_errors import LoggedQQApiError

    accepted = []
    failed = False

    async def send(**kwargs):
        nonlocal failed
        message = kwargs["message"]
        if message[0].type == "file_image" and not failed:
            failed = True
            raise LoggedQQApiError(50055001, "临时发送失败")
        accepted.append((message[0].type, kwargs["msg_seq"]))

    bot = SimpleNamespace(send_to_group=send)
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    callback = AsyncMock()
    message = Message([MessageSegment.text("caption"), MessageSegment.image(b"image")])
    with pytest.raises(LoggedQQApiError):
        await send_group("group-openid", message, at_all=True, on_part_sent=callback)
    assert callback.await_args.args == (2,)
    await send_group(
        "group-openid", message, at_all=True, start=2, on_part_sent=callback
    )
    assert accepted == [("text", 1), ("text", 2), ("file_image", 3)]
    assert callback.await_args.args == (3,)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["group", "user"])
async def test_checkpoint_failure_stops_official_fallback(target, monkeypatch):
    bots = [
        SimpleNamespace(send_to_group=AsyncMock(), send_to_c2c=AsyncMock())
        for _ in range(2)
    ]
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: bots)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    send = send_group if target == "group" else outbound.send_user
    with pytest.raises(RuntimeError, match="checkpoint failed"):
        await send(
            f"{target}-openid",
            Message("caption"),
            on_part_sent=AsyncMock(side_effect=RuntimeError("checkpoint failed")),
        )
    api = "send_to_group" if target == "group" else "send_to_c2c"
    getattr(bots[0], api).assert_awaited_once()
    getattr(bots[1], api).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "c2c"])
async def test_official_passive_reply_budget_stops_before_excess_api_call(
    scope, monkeypatch
):
    event = _official_event(scope)
    limit = 5 if scope == "group" else 4
    event._reply_seq = limit - 2
    bot = QQBot(MagicMock(), "test-app", _bot_info("test-app", "test-secret", False))
    api = AsyncMock()
    monkeypatch.setattr(
        bot, "send_to_group" if scope == "group" else "send_to_c2c", api
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    message = Message([MessageSegment.image(b"image") for _ in range(3)])
    with pytest.raises(outbound.OfficialReplyLimitError):
        await outbound.send_event_message(bot, event, message)
    assert api.await_count == 2
    assert [call.kwargs["msg_seq"] for call in api.await_args_list] == [
        limit - 1,
        limit,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "c2c"])
async def test_rejected_url_retry_does_not_consume_reply_budget(scope, monkeypatch):
    event = _official_event(scope)
    bot = QQBot(MagicMock(), "test-app", _bot_info("test-app", "test-secret", False))
    accepted = []

    async def send(**kwargs):
        message = kwargs["message"]
        if "https://" in message.extract_plain_text():
            raise outbound.note_qq_api_error(SimpleRejected(), target="test")
        accepted.append(kwargs)

    class SimpleRejected(Exception):
        code = 40054010
        message = "不允许发送URL"

    monkeypatch.setattr(
        bot, "send_to_group" if scope == "group" else "send_to_c2c", send
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    limit = 5 if scope == "group" else 4
    message = Message([MessageSegment.image(b"image") for _ in range(limit - 1)])
    message.append(MessageSegment.text("caption https://example.com/blocked"))
    await outbound.send_event_message(bot, event, message)
    assert len(accepted) == limit
    assert accepted[-1]["msg_seq"] == limit + 1
    assert outbound.official_reply_remaining(event) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "c2c"])
async def test_official_batches_share_native_reply_sequence_and_send_bytes(
    scope, monkeypatch
):
    event = _official_event(scope)
    bot = QQBot(MagicMock(), "test-app", _bot_info("test-app", "test-secret", False))
    send = AsyncMock()
    monkeypatch.setattr(
        bot, "send_to_group" if scope == "group" else "send_to_c2c", send
    )
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    await outbound.send_event_message(bot, event, Message("first batch"))
    # Matcher 的原生回复与共享适配层必须使用同一条序号链。
    await bot.send(event, QQMessage("native reply"))
    image = b"\x89PNG\r\n\x1a\n"
    await outbound.send_event_message(bot, event, Message(MessageSegment.image(image)))
    assert [call.kwargs["msg_seq"] for call in send.await_args_list] == [1, 2, 3]
    assert all(call.kwargs["msg_id"] == event.id for call in send.await_args_list)
    assert send.await_args.kwargs["message"][0].data["content"] == image


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", [None, "base64://!invalid!", "/missing/official-media.png"]
)
async def test_invalid_official_media_does_not_report_success(value):
    bot = QQBot(MagicMock(), "test-app", _bot_info("test-app", "test-secret", False))
    with patch.object(bot, "send", new=AsyncMock()) as send:
        with pytest.raises(ValueError):
            await outbound.send_event_message(
                bot,
                _official_event("group"),
                Message(MessageSegment("image", {"file": value})),
            )
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_cache_survives_sibling_preprocessor_cancel() -> None:
    import anyio
    from nonebot.exception import IgnoredException

    finished = asyncio.Event()

    async def upsert(openid: str, kind: str, name: str = "") -> None:
        await asyncio.sleep(0.05)
        finished.set()

    event = SimpleNamespace(author=SimpleNamespace(user_openid="u-openid"), id="msg")

    async def ignore() -> None:
        await asyncio.sleep(0.01)
        raise IgnoredException("disabled")

    with patch.object(sessions, "upsert_session", upsert):
        with pytest.raises(BaseExceptionGroup):
            async with anyio.create_task_group() as tg:
                tg.start_soon(sessions.remember_official_session, event)
                tg.start_soon(ignore)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_repeated_session_events_write_once_until_changed() -> None:
    event = SimpleNamespace(author=SimpleNamespace(user_openid="u-openid"), id="msg")
    with patch.object(sessions, "upsert_session", new=AsyncMock()) as upsert:
        # 守卫与缓存预处理器并行各调一次，随后同一会话的后续消息也不再写库。
        await asyncio.gather(
            sessions.remember_official_session(event),
            sessions.remember_official_session(event),
        )
        await sessions.remember_official_session(event)
        assert upsert.await_count == 1

        event.author.username = "新昵称"
        await sessions.remember_official_session(event)
        assert upsert.await_count == 2

        later = sessions.time.monotonic() + sessions._UPSERT_INTERVAL_SECONDS + 1
        with patch.object(sessions.time, "monotonic", return_value=later):
            await sessions.remember_official_session(event)
        assert upsert.await_count == 3


@pytest.mark.asyncio
async def test_failed_or_deleted_session_is_written_again() -> None:
    event = SimpleNamespace(author=SimpleNamespace(user_openid="u-openid"), id="msg")
    upsert = AsyncMock(side_effect=[RuntimeError("db down"), None, None])
    db = MagicMock()
    db.__aenter__.return_value = db
    db.begin.return_value.__aenter__.return_value = None
    db.get = AsyncMock(return_value=None)
    with (
        patch.object(sessions, "upsert_session", upsert),
        patch.object(sessions, "_orm_session", return_value=db),
        patch.object(sessions, "_session_model"),
    ):
        with pytest.raises(RuntimeError):
            await sessions.remember_official_session(event)
        await sessions.remember_official_session(event)
        await sessions.delete_session("u-openid")
        await sessions.remember_official_session(event)
    assert upsert.await_count == 3


@pytest.mark.asyncio
async def test_friend_notice_openid_updates_session_cache():
    data = {
        "id": "event-test",
        "timestamp": datetime.now(timezone.utc),
        "openid": "test-friend",
    }
    with (
        patch.object(sessions, "upsert_session", new=AsyncMock()) as add,
        patch.object(sessions, "delete_session", new=AsyncMock()) as delete,
    ):
        await sessions.cache_official_qq_session(FriendAddEvent.model_validate(data))
        await sessions.cache_official_qq_session(FriendDelEvent.model_validate(data))
    add.assert_awaited_once_with("test-friend", "c2c", "")
    delete.assert_awaited_once_with("test-friend")


@pytest.mark.asyncio
async def test_disconnect_cancels_adapter_forward_tasks() -> None:
    from shared.adapter.official_runtime import _disconnect

    started = asyncio.Event()

    async def sleeper() -> None:
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(sleeper())
    await started.wait()
    bot = SimpleNamespace(self_id="test-app")
    adapter = SimpleNamespace(
        qq_config=SimpleNamespace(qq_bots=[object()]),
        tasks={task},
        bots={bot.self_id: bot},
        bot_disconnect=MagicMock(),
    )
    await _disconnect(adapter)
    assert task.cancelled()
    assert adapter.tasks == set()
    assert adapter.qq_config.qq_bots == []
    adapter.bot_disconnect.assert_called_once_with(bot)


@pytest.mark.asyncio
async def test_apply_skips_webhook_when_already_applied() -> None:
    from nonebot.adapters.qq.config import Config as QQConfig

    from shared.adapter import official_runtime as runtime

    snap = SimpleNamespace(
        official_qq_app_id="123456",
        official_qq_app_secret="secret",
        official_qq_is_sandbox=False,
        official_qq_use_websocket=False,
    )
    adapter = SimpleNamespace(
        qq_config=QQConfig(),
        run_bot_websocket=AsyncMock(),
    )
    runtime._applied_key = ("123456", "secret", False)
    try:
        with (
            patch.object(runtime, "_get_adapter", return_value=adapter),
            patch("shared.adapter.bots.iter_official_bots", return_value=[]),
            patch.object(runtime, "_disconnect", new=AsyncMock()) as disconnect,
        ):
            await runtime.apply_official_runtime(snap)
            snap.official_qq_is_sandbox = True
            await runtime.apply_official_runtime(snap)
        disconnect.assert_not_awaited()
        adapter.run_bot_websocket.assert_not_called()
    finally:
        runtime._applied_key = None


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_sandbox", [False, True])
async def test_startup_starts_official_websocket_once_and_reload_reconnects(
    monkeypatch, legacy_sandbox
):
    import importlib.util
    import sys
    from pathlib import Path

    import nonebot
    from nonebot.adapters.qq import Adapter as QQAdapter
    from nonebot.adapters.qq.config import Config as QQConfig
    from nonebot.internal.driver._lifespan import Lifespan
    from test_config_service_load_perf import _ensure_real_db_modules

    _ensure_real_db_modules()
    from shared import push
    from shared.adapter import official_runtime as runtime

    # Each simulated lifespan owns its own shutdown state and never opens a real DB.
    channels = push.ChannelAvailabilityService()
    monkeypatch.setattr(channels, "record_process_startup", AsyncMock())
    monkeypatch.setattr(push, "get_channel_availability_service", lambda: channels)
    monkeypatch.setattr(push, "get_push_queue_store", lambda: AsyncMock())
    if hasattr(push, "get_push_dispatcher"):
        monkeypatch.setattr(
            push, "get_push_dispatcher", lambda: MagicMock(shutdown=AsyncMock())
        )
    lifespan = Lifespan()
    driver = SimpleNamespace(
        on_startup=lifespan.on_startup,
        on_shutdown=lifespan.on_shutdown,
        _bot_connect=MagicMock(),
        _bot_disconnect=MagicMock(),
    )
    monkeypatch.setattr(nonebot, "get_driver", lambda: driver)
    spec = importlib.util.spec_from_file_location(
        "test_admin_startup", Path(__file__).resolve().parents[1] / "admin/startup.py"
    )
    startup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(startup)
    # 只验证配置和 QQ 生命周期，不启动 Web Admin 或系统采样器。
    lifespan._startup_funcs = [startup.init_shared_services]
    lifespan._shutdown_funcs = []
    monkeypatch.setattr(QQAdapter, "setup", lambda self: None)
    monkeypatch.setattr(
        "nonebot.adapters.qq.adapter.get_plugin_config", lambda _: QQConfig()
    )
    adapter = runtime.OfficialQQAdapter(driver)
    send = AsyncMock()
    monkeypatch.setattr(adapter, "run_bot_websocket", send)
    lifespan.on_ready(adapter.startup)
    lifespan.on_shutdown(adapter.shutdown)
    monkeypatch.setattr(runtime, "_get_adapter", lambda: adapter)
    monkeypatch.setattr(runtime, "_applied_key", None)
    monkeypatch.setattr("shared.adapter.bots.iter_official_bots", lambda: [])
    snapshot = SimpleNamespace(
        log_level="INFO",
        log_file_level="INFO",
        official_qq_app_id="test-app",
        official_qq_app_secret="first-secret",
        official_qq_is_sandbox=legacy_sandbox,
        official_qq_use_websocket=True,
    )
    config = SimpleNamespace(
        load=AsyncMock(return_value=snapshot),
        register_reload_callback=MagicMock(),
        stop_reloads=MagicMock(return_value=None),
    )
    monkeypatch.setitem(
        sys.modules,
        "shared.config.service",
        SimpleNamespace(get_config_service=lambda: config),
    )
    async with lifespan:
        await asyncio.sleep(0)
        send.assert_awaited_once()
        config.register_reload_callback.assert_any_call(runtime.on_config_reload)
        snapshot.official_qq_app_secret = "second-secret"
        await runtime.on_config_reload(snapshot)
        await asyncio.sleep(0)
        assert send.await_count == 2
        assert adapter.qq_config.qq_bots[0].secret == "second-secret"
        snapshot.official_qq_app_secret = ""
        await runtime.on_config_reload(snapshot)
        assert not adapter.qq_config.qq_bots
        assert not adapter.tasks


def _webhook_adapter(monkeypatch):
    from nonebot.adapters.qq import Adapter as QQAdapter
    from nonebot.adapters.qq.config import Config as QQConfig

    from shared.adapter import official_runtime as runtime

    monkeypatch.setattr(QQAdapter, "setup", lambda self: None)
    monkeypatch.setattr(
        "nonebot.adapters.qq.adapter.get_plugin_config", lambda _: QQConfig()
    )
    driver = SimpleNamespace(_bot_connect=MagicMock(), _bot_disconnect=MagicMock())
    adapter = runtime.OfficialQQAdapter(driver)
    monkeypatch.setattr(runtime, "_get_adapter", lambda: adapter)
    monkeypatch.setattr(runtime, "_applied_key", None)
    monkeypatch.setattr("nonebot.get_bots", lambda: adapter.bots)
    return adapter


def _webhook_payload():
    return json.dumps(
        {
            "op": 0,
            "t": "C2C_MESSAGE_CREATE",
            "s": 1,
            "id": "event-test",
            "d": _official_event("c2c").model_dump(mode="json"),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_sandbox", [False, True])
async def test_webhook_credentials_verify_signed_event_and_clear(
    monkeypatch, legacy_sandbox
):
    from nonebot.drivers import Request

    from shared.adapter import official_runtime as runtime

    adapter = _webhook_adapter(monkeypatch)
    snap = SimpleNamespace(
        official_qq_app_id="test-app",
        official_qq_app_secret="test-secret",
        official_qq_is_sandbox=legacy_sandbox,
        official_qq_use_websocket=False,
    )
    await runtime.apply_official_runtime(snap)
    info = adapter.qq_config.qq_bots[0]
    assert not info.use_websocket
    assert "token" not in info.model_dump()
    assert str(adapter.qq_config.qq_api_base) == "https://api.bot.qq.com/"
    assert not adapter.tasks
    headers = {"X-Bot-Appid": info.id}
    challenge = json.dumps(
        {"op": 13, "d": {"plain_token": "challenge", "event_ts": "123"}}
    )
    response = await adapter._handle_http(
        Request("POST", "http://test/qq/webhook", headers=headers, content=challenge)
    )
    assert response.status_code == 200
    assert json.loads(response.content)["plain_token"] == "challenge"
    assert not adapter.bots  # 回调验证不等同于收到有效事件。

    payload = _webhook_payload()
    response = await adapter._handle_http(
        Request("POST", "http://test/qq/webhook", headers=headers, content=payload)
    )
    assert response.status_code == 403
    assert not adapter.bots
    key = adapter._get_ed25519_key(QQBot(adapter, info.id, info))
    headers.update(
        {
            "X-Signature-Timestamp": "123",
            "X-Signature-Ed25519": key.sign(b"123" + payload.encode()).hex(),
        }
    )
    with (
        patch.object(
            QQBot,
            "me",
            new=AsyncMock(return_value=SimpleNamespace(id="bot", username="test")),
        ),
        patch.object(adapter, "dispatch_event") as dispatch,
    ):
        response = await adapter._handle_http(
            Request("POST", "http://test/qq/webhook", headers=headers, content=payload)
        )
        assert response.status_code == 200
        assert info.id in adapter.bots
        dispatch.assert_called_once()

        snap.official_qq_app_secret = "rotated-secret"
        await runtime.apply_official_runtime(snap)
        assert not adapter.bots
        response = await adapter._handle_http(
            Request("POST", "http://test/qq/webhook", headers=headers, content=payload)
        )
        assert response.status_code == 403
        rotated = adapter.qq_config.qq_bots[0]
        key = adapter._get_ed25519_key(QQBot(adapter, rotated.id, rotated))
        headers["X-Signature-Ed25519"] = key.sign(b"123" + payload.encode()).hex()
        response = await adapter._handle_http(
            Request("POST", "http://test/qq/webhook", headers=headers, content=payload)
        )
        assert response.status_code == 200
        assert rotated.id in adapter.bots
        assert dispatch.call_count == 2
    snap.official_qq_app_secret = ""
    await runtime.apply_official_runtime(snap)
    assert not adapter.bots
    assert not adapter.qq_config.qq_bots
    response = await adapter._handle_http(
        Request("POST", "http://test/qq/webhook", headers=headers, content=payload)
    )
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["switch", "clear", "rotate", "switch_back"])
async def test_late_first_webhook_cannot_reconnect_or_dispatch(monkeypatch, change):
    from nonebot.adapters.qq import Adapter as QQAdapter
    from nonebot.drivers import Request
    from test_config_service_load_perf import _ensure_real_db_modules

    _ensure_real_db_modules()
    from shared.adapter import official_runtime as runtime
    from shared.push.channel_state import CHANNEL_OFFICIAL_QQ, has_runtime_bots

    adapter = _webhook_adapter(monkeypatch)
    snap = SimpleNamespace(
        official_qq_app_id="test-app",
        official_qq_app_secret="test-secret",
        official_qq_use_websocket=False,
    )
    await runtime.apply_official_runtime(snap)
    first = adapter.qq_config.qq_bots[0]
    payload = _webhook_payload()

    def request(info):
        key = adapter._get_ed25519_key(QQBot(adapter, info.id, info))
        return Request(
            "POST",
            "http://test/qq/webhook",
            headers={
                "X-Bot-Appid": info.id,
                "X-Signature-Timestamp": "123",
                "X-Signature-Ed25519": key.sign(b"123" + payload.encode()).hex(),
            },
            content=payload,
        )

    started = asyncio.Event()
    resume = asyncio.Event()

    async def me(bot):
        if bot.bot_info is first:
            started.set()
            await resume.wait()
        return SimpleNamespace(id="bot", username="test")

    monkeypatch.setattr(QQBot, "me", me)
    dispatch = MagicMock()
    monkeypatch.setattr(QQAdapter, "dispatch_event", dispatch)
    old = asyncio.create_task(adapter._handle_http(request(first)))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if change == "clear":
            snap.official_qq_app_secret = ""
        elif change == "rotate":
            snap.official_qq_app_secret = "rotated-secret"
        else:
            snap.official_qq_app_id = "second-app"
        await runtime.on_config_reload(snap)
        if change == "switch_back":
            snap.official_qq_app_id = first.id
            await runtime.on_config_reload(snap)
            # 同一 AppID 已重新上线，迟到的回调会跳过 SDK 的注册步骤。
            await adapter._handle_http(request(adapter.qq_config.qq_bots[0]))
    finally:
        resume.set()
        await old

    await runtime.on_config_reload(snap)
    if change != "switch_back":
        assert not adapter.bots
        adapter.driver._bot_connect.assert_not_called()
        dispatch.assert_not_called()

    # 即使上游列表仍残留旧实例，在线判断与出站也必须排除它。
    stale = QQBot(adapter, first.id, first)
    monkeypatch.setattr("nonebot.get_bots", lambda: {"old": stale, **adapter.bots})
    if change != "switch_back":
        assert not has_runtime_bots(CHANNEL_OFFICIAL_QQ)
        assert not outbound.iter_official_bots()
        if change == "clear":
            return
        await adapter._handle_http(request(adapter.qq_config.qq_bots[0]))

    current = adapter.bots[snap.official_qq_app_id]
    assert current.bot_info is adapter.qq_config.qq_bots[0]
    adapter.driver._bot_connect.assert_called_once_with(current)
    dispatch.assert_called_once()
    assert dispatch.call_args.args[0] is current
    assert has_runtime_bots(CHANNEL_OFFICIAL_QQ)
    assert outbound.iter_official_bots() == [current]

    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(current, "send_to_group", AsyncMock())
    await send_group("group-openid", Message("hello"))
    current.send_to_group.assert_awaited_once()
