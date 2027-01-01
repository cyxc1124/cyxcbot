"""QQ sends use the websockets driver's send path, not its receive wrapper."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from nonebot.adapters.qq import Bot
from nonebot.adapters.qq.utils import log
from nonebot.drivers import Request
from nonebot.drivers.websockets import WebSocket
from nonebot.exception import WebSocketClosed
from test_forward_ws_logging import messages as messages
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from shared.adapter.official_runtime import OfficialQQAdapter, _bot_info
from shared.logging import inbound
from shared.logging.broadcast import LogEntry


async def _send(stage, error):
    adapter = object.__new__(OfficialQQAdapter)
    info = _bot_info("test", "placeholder", True)
    bot = Bot(adapter, info.id, info)
    bot._get_authorization_header = AsyncMock(return_value="synthetic")
    if stage != "Identify":
        bot._self_info = SimpleNamespace(id=info.id)
        bot._session_id = "session"
        bot._sequence = 1

    async def fail(_data):
        raise error from RuntimeError("close-marker transport")

    socket = WebSocket(
        request=Request("GET", "wss://example.invalid/"),
        websocket=SimpleNamespace(send=fail),
    )
    if stage == "心跳":
        # Stop after one real heartbeat iteration without altering the shared loop.
        sleep = AsyncMock(side_effect=asyncio.CancelledError)
        with patch("nonebot.adapters.qq.adapter.asyncio", SimpleNamespace(sleep=sleep)):
            with pytest.raises(asyncio.CancelledError):
                await adapter._heartbeat(bot, socket, 1000)
    else:
        assert await adapter._authenticate(bot, socket, (0, 1)) is None


@pytest.mark.parametrize("stage", ["Identify", "Resume", "心跳"])
@pytest.mark.parametrize("stopping", [False, True])
async def test_qq_ws_send_close_hides_transport_and_peer(messages, stage, stopping):
    if stopping:
        await inbound.mark_websocket_shutdown()
    await _send(stage, ConnectionClosedError(Close(1011, "close-marker peer"), None))
    (record,) = [row.record for row in messages if row.record["level"].name != "TRACE"]
    assert record["exception"] is None
    entry = LogEntry.from_loguru_record(record)
    assert stage in entry.message and "1011" in entry.message
    assert ("停止连接" if stopping else "等待重连") in entry.message
    assert entry.level == ("DEBUG" if stopping else "WARNING")


async def test_qq_ws_send_close_on_credential_switch(messages):
    async def old_connection():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await _send("Resume", WebSocketClosed(1000, "close-marker peer"))
            raise

    task = asyncio.create_task(old_connection())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (line,) = messages
    assert "停止连接" in line and "1000" in line
    assert line.record["level"].name == "DEBUG"


async def test_qq_send_exception_keeps_cause_category_without_inventing_close(messages):
    await _send("Identify", TimeoutError("close-marker request"))
    (line,) = messages
    assert "Identify" in line and "TimeoutError" in line and "关闭码" not in line
    assert line.record["exception"] is None
    assert line.record["level"].name == "ERROR"
    log("WARNING", "unrelated", ValueError("normal"))
    assert messages[-1].record["exception"].type is ValueError
