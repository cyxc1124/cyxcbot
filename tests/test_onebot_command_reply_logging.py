"""Failed OneBot replies must not expose the quoted image or RCON output."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_image_helpers import image_event
from nonebot.adapters.onebot.v11.exception import (
    ActionFailed,
    ApiNotAvailable,
    NetworkError,
)
from nonebot.exception import FinishedException
from nonebot.log import logger

import plugins.ai_image_detector as detector
import plugins.rust_rcon as rcon
from shared.config.rust_rcon import RustRconBindingRecord
from shared.logging.broadcast import LogEntry


@pytest.fixture
def errors():
    lines = []
    sink = logger.add(lines.append, level="WARNING", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    for line in lines:
        assert line.record["exception"] is None
        assert "private-marker" not in str(line)
        assert "private-marker" not in LogEntry.from_loguru_record(line.record).message


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("scope", ["group", "private"])
async def test_image_reply_failure_is_safe_and_not_retried(
    monkeypatch, errors, busy, scope
):
    event = image_event(scope=scope, quoted="private-marker")
    send = AsyncMock(
        side_effect=ActionFailed(retcode=100, data={"raw": "private-marker"})
    )
    bot = SimpleNamespace(send_group_msg=send, send_private_msg=send)
    detect = AsyncMock(return_value="private-marker")
    lock = asyncio.Lock()
    monkeypatch.setattr(detector, "_detection_lock", lock)
    monkeypatch.setattr(detector, "detect_quoted_image", detect)
    if busy:
        await lock.acquire()
    try:
        await detector.handle_ai_image(bot, event)
    finally:
        if busy:
            lock.release()
    send.assert_awaited_once()
    assert detect.await_count == int(not busy)
    assert send.await_args.kwargs["message"][0].data["id"] == "1"
    assert len(errors) == 1 and "retcode=100" in errors[0]
    assert ("繁忙" if busy else "检测结果") in errors[0]


@pytest.mark.parametrize(
    ("error", "summary"),
    [
        (
            ActionFailed(retcode="private-marker", message="private-marker"),
            "retcode=unknown",
        ),
        (ActionFailed(retcode="101", data={"echo": "private-marker"}), "retcode=101"),
        (NetworkError("private-marker"), "NetworkError"),
        (ApiNotAvailable(), "ApiNotAvailable"),
        (FinishedException(), None),
        (asyncio.CancelledError(), None),
    ],
)
async def test_rcon_reply_never_reexecutes_command(monkeypatch, errors, error, summary):
    execute = AsyncMock(return_value="private-marker")
    finish = AsyncMock(side_effect=error)
    monkeypatch.setattr(rcon, "execute_rcon_command", execute)
    monkeypatch.setattr(rcon.rust_rcon_cmd, "finish", finish)
    work = rcon._execute_and_reply(
        binding=RustRconBindingRecord(7, "east", "example.invalid", 28016, "synthetic"),
        command="status",
        context="group=456",
        user_id="123",
        label="example",
    )
    if summary is None:
        with pytest.raises(type(error)):
            await work
        assert not errors
    else:
        await work
        assert len(errors) == 1 and summary in errors[0] and "binding=7" in errors[0]
    execute.assert_awaited_once()
    finish.assert_awaited_once()
    assert "private-marker" in str(finish.await_args.args[0])
