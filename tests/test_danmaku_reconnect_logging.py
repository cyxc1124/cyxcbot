"""同一次弹幕断线只报告一次，重试告警不能改变连接和退避。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from nonebot.log import logger
from test_danmaku_client_reconnect import danmaku_client_module as danmaku_client_module


@pytest.fixture
def module(danmaku_client_module, monkeypatch):
    clock = SimpleNamespace(
        create_task=asyncio.create_task,
        current_task=asyncio.current_task,
        CancelledError=asyncio.CancelledError,
        TimeoutError=asyncio.TimeoutError,
        sleep=AsyncMock(),
    )
    monkeypatch.setattr(danmaku_client_module, "asyncio", clock)
    monkeypatch.setattr(danmaku_client_module, "monotonic", lambda: 0)
    return danmaku_client_module


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert "private-marker" not in "".join(lines)


def _messages(logs, level):
    return [
        line.record["message"] for line in logs if line.record["level"].name == level
    ]


@pytest.mark.parametrize("heartbeat_first", [True, False])
async def test_simultaneous_disconnect_starts_one_reconnect(
    module, logs, heartbeat_first
):
    client = module.DanmakuClient(MagicMock(), 123)
    client._running = True
    client._ws = SimpleNamespace(
        closed=True,
        send_bytes=AsyncMock(side_effect=OSError("private-marker")),
        receive=AsyncMock(side_effect=ConnectionError("private-marker")),
    )
    client._update_danmu_info = AsyncMock()
    release = asyncio.Event()
    client._connect = AsyncMock(side_effect=release.wait)
    loops = [client._heartbeat_loop, client._message_loop]
    if not heartbeat_first:
        loops.reverse()
    await asyncio.gather(*(loop() for loop in loops))
    release.set()
    await client._reconnect_task
    client._connect.assert_awaited_once()
    (message,) = _messages(logs, "WARNING")
    assert "已安排弹幕重连" in message
    assert ("心跳发送失败" if heartbeat_first else "消息接收异常") in message
    assert _messages(logs, "INFO") == ["房间 123 弹幕连接已恢复，共尝试 1 次"]


async def test_retry_window_and_recovery_reset_per_disconnect(
    module, logs, monkeypatch
):
    client = module.DanmakuClient(MagicMock(), 123)
    client._running = True
    client._update_danmu_info = AsyncMock()
    client._connect = AsyncMock(
        side_effect=[TimeoutError("private-marker")] * 4 + [None, TimeoutError, None]
    )
    times = iter([0, 10, 59, 60, 60])
    monkeypatch.setattr(module, "monotonic", lambda: next(times))
    for _ in range(2):
        client.schedule_reconnect()
        await client._reconnect_task
    warnings = _messages(logs, "WARNING")
    assert len(warnings) == 5
    assert "累计失败 1 次" in warnings[1]
    assert "累计失败 4 次" in warnings[2] and "TimeoutError" in warnings[2]
    assert "累计失败 1 次" in warnings[4]
    assert _messages(logs, "INFO") == [
        "房间 123 弹幕连接已恢复，共尝试 5 次",
        "房间 123 弹幕连接已恢复，共尝试 2 次",
    ]
    assert client._update_danmu_info.await_count == 7
    assert [call.args[0] for call in module.asyncio.sleep.await_args_list] == [
        3,
        10,
        20,
        40,
        60,
        3,
        10,
    ]


async def test_fallback_refresh_transport_and_auth_are_counted_separately(module, logs):
    for room in (123, 456):
        session = MagicMock()
        client = module.DanmakuClient(session, room)
        client._running = True
        client._heartbeat_loop = AsyncMock()
        client._message_loop = AsyncMock()

        def socket(code):
            ws = AsyncMock(closed=True)
            ws.receive.return_value = SimpleNamespace(
                type=aiohttp.WSMsgType.BINARY,
                data=module.Frame.encode(
                    module.WS.OP_CONNECT_SUCCESS,
                    '{"code":%d,"token":"private-marker"}' % code,
                ),
            )
            return ws

        session.ws_connect = AsyncMock(
            side_effect=[
                OSError("private-marker"),
                OSError("private-marker"),
                socket(-101),
                socket(-101),
                socket(0),
            ]
        )

        def refresh():
            client._log_info_fallback("HTTP 503")

        client._update_danmu_info = AsyncMock(side_effect=refresh)
        client.schedule_reconnect()
        await client._reconnect_task
        await client._cancel_io_tasks()
        assert session.ws_connect.await_count == 5
        warnings = [
            line
            for line in _messages(logs, "WARNING")
            if line.startswith(f"房间 {room} ")
        ]
        assert len(warnings) == 4
        assert "HTTP 503" in warnings[1] and "尝试默认服务器" in warnings[1]
        assert "连接阶段" in warnings[2] and "OSError" in warnings[2]
        assert "认证阶段" in warnings[3] and "code=-101" in warnings[3]
    assert len(_messages(logs, "INFO")) == 2


async def test_stop_cancels_retry_without_false_recovery(module, logs):
    client = module.DanmakuClient(MagicMock(), 123)
    client._running = True
    entered = asyncio.Event()

    async def refresh():
        entered.set()
        await asyncio.Event().wait()

    client._update_danmu_info = refresh
    client.schedule_reconnect()
    await asyncio.wait_for(entered.wait(), 1)
    await client.stop()
    client.schedule_reconnect()
    assert client._reconnect_task is None
    assert len(_messages(logs, "WARNING")) == 1
    assert not any("已恢复" in message for message in _messages(logs, "INFO"))
