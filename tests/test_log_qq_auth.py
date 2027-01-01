"""Exercise QQ SDK authentication and gateway failures without any real requests."""

import json
import logging
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.qq import Adapter, Bot
from nonebot.adapters.qq.config import Config
from nonebot.adapters.qq.exception import ActionFailed, NetworkError
from nonebot.drivers import Request, Response
from nonebot.log import logger

from shared.adapter.official_runtime import OfficialQQAdapter, _bot_info
from shared.logging.broadcast import LogEntry
from shared.logging.inbound import install_inbound_log_policy


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(Adapter, "setup", lambda self: None)
    monkeypatch.setattr(
        "nonebot.adapters.qq.adapter.get_plugin_config", lambda _: Config()
    )
    adapter = OfficialQQAdapter(None)
    adapter.qq_config.qq_bots = [_bot_info("test-app", "fake-key", False)]
    adapter.request = AsyncMock(
        return_value=Response(200, content=b'{"access_token":"test-marker"}')
    )
    return adapter


@pytest.fixture
def messages(monkeypatch):
    monkeypatch.setattr(logger._core, "patcher", None)
    for name in (
        "websockets.client",
        "websockets.server",
        "uvicorn.error",
        "uvicorn.asgi",
    ):
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    install_inbound_log_policy()
    output = []
    handler = logger.add(output.append, level="ERROR", diagnose=False)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield output
    finally:
        logger.remove(handler)
    assert "test-marker" not in "".join(output)
    assert all(
        "test-marker" not in LogEntry.from_loguru_record(line.record).message
        for line in output
    )


@pytest.mark.parametrize("gateway", [False, True])
async def test_gateway_error_omits_auth_and_gateway_responses(
    adapter, messages, gateway
):
    if gateway:
        adapter.request.side_effect = [
            Response(200, content=b'{"access_token":"token","expires_in":3600}'),
            Response(403, content=b'{"message":"test-marker"}'),
        ]
    await adapter.run_bot_websocket(adapter.qq_config.qq_bots[0])
    (line,) = messages
    assert "Failed to get gateway info" in line
    assert ("ActionFailed" if gateway else "NetworkError") in line
    assert line.record["exception"] is None
    assert not adapter.bots


@pytest.mark.parametrize("identity", [False, True])
async def test_first_webhook_preserves_failure_without_logging_input(
    adapter, messages, identity
):
    if identity:
        adapter.request.side_effect = [
            Response(200, content=b'{"access_token":"token","expires_in":3600}'),
            Response(403, content=b'{"message":"test-marker"}'),
        ]
    adapter.qq_config.qq_verify_webhook = False
    request = Request(
        "POST",
        "https://example.invalid/qq/webhook",
        headers={"X-Bot-Appid": "test-app"},
        content=json.dumps({"op": 0, "t": "C2C_MESSAGE_CREATE", "s": 1, "d": {}}),
    )
    with pytest.raises(ActionFailed if identity else NetworkError):
        try:
            await adapter._handle_http(request)
        except Exception:
            logger.opt(exception=True).error("Exception in ASGI application")
            raise
    assert not adapter.bots
    (line,) = messages
    assert ("ActionFailed" if identity else "NetworkError") in line


async def test_send_auth_response_is_not_exposed_to_callers(adapter, messages):
    info = adapter.qq_config.qq_bots[0]
    bot = Bot(adapter, info.id, info)
    with pytest.raises(NetworkError) as error:
        await bot.post_group_messages(
            group_openid="group", content="example", msg_type=0
        )
    assert "test-marker" not in str(error.value)
    logger.opt(exception=error.value).error("消息发送失败")
    assert "NetworkError" in messages[0]
    adapter.request.assert_awaited_once()


async def test_bad_expiry_omits_value_and_keeps_failure_stage(adapter, messages):
    info = adapter.qq_config.qq_bots[0]
    adapter.request.return_value = Response(
        200, content=b'{"access_token":"fake","expires_in":"test-marker"}'
    )
    with pytest.raises(ValueError) as error:
        await Bot(adapter, info.id, info).post_group_messages(
            group_openid="group", content="example", msg_type=0
        )
    logger.opt(exception=error.value).error("消息发送失败")
    assert "官方 QQ 鉴权失败 (ValueError)" in messages[0]


async def test_message_rejection_retains_status_and_code(adapter, messages):
    info = adapter.qq_config.qq_bots[0]
    adapter.request.side_effect = [
        Response(200, content=b'{"access_token":"token","expires_in":3600}'),
        Response(403, content=b'{"code":40054013}'),
    ]
    with pytest.raises(ActionFailed) as error:
        await Bot(adapter, info.id, info).post_group_messages(
            group_openid="group", content="example", msg_type=0
        )
    assert error.value.status_code == 403
    assert error.value.code == 40054013
    assert messages == []
