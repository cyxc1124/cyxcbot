"""Forward adapters must never log a peer's close reason or exception chain."""

import asyncio
import logging

import pytest
from nonebot.adapters.onebot.v11.utils import log as onebot_log
from nonebot.adapters.qq.utils import log as qq_log
from nonebot.exception import WebSocketClosed
from nonebot.log import logger

from shared.logging import inbound
from shared.logging.broadcast import LogEntry, web_broadcast_filter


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
    monkeypatch.setattr(inbound, "_shutting_down", False)
    inbound.install_inbound_log_policy()
    lines = []
    handler = logger.add(lines.append, level=0, diagnose=False)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield lines
    finally:
        logger.remove(handler)
    assert "close-marker" not in "".join(lines)


def _closed(log, code):
    try:
        raise ValueError("close-marker from transport")
    except ValueError:
        try:
            raise WebSocketClosed(code, "close-marker from peer")
        except WebSocketClosed as exc:
            log("ERROR", "<r><bg #f8bbd0>WebSocket Closed</bg #f8bbd0></r>", exc)


@pytest.mark.parametrize("log,adapter", [(onebot_log, "OneBot V11"), (qq_log, "QQ")])
@pytest.mark.parametrize("code", [1000, 1011])
async def test_same_close_code_depends_on_lifecycle(messages, log, adapter, code):
    _closed(log, code)
    await inbound.mark_websocket_shutdown()
    _closed(log, code)
    assert [line.record["level"].name for line in messages] == ["WARNING", "DEBUG"]
    for line, status in zip(messages, ("等待重连", "停止连接")):
        record = line.record
        assert record["exception"] is None
        assert web_broadcast_filter(record)
        assert LogEntry.from_loguru_record(record).message == (
            f"{adapter} | WebSocket 断开（关闭码 {code}），{status}"
        )


async def test_cancelled_forward_task_is_expected_during_hot_reload(messages):
    async def disconnect():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            _closed(qq_log, 1000)
            raise

    task = asyncio.create_task(disconnect())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _closed(qq_log, "close-marker")
    assert [line.record["level"].name for line in messages] == ["DEBUG", "WARNING"]
    assert "关闭码 unknown" in messages[1]
