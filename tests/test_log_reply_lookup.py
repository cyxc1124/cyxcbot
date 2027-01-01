"""Reply lookup failures must not copy quoted messages or remote error bodies."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.bot import _check_reply as check_onebot_reply
from nonebot.adapters.onebot.v11.exception import ActionFailed as OneBotError
from nonebot.adapters.qq.bot import _check_reply as check_qq_reply
from nonebot.adapters.qq.event import GuildMessageEvent
from nonebot.adapters.qq.exception import ActionFailed as QQError
from nonebot.drivers import Response
from nonebot.log import logger

from shared.logging.broadcast import LogEntry, web_broadcast_filter
from shared.logging.inbound import install_inbound_log_policy


@pytest.fixture
def warnings(monkeypatch):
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
    handler = logger.add(output.append, level="WARNING", filter=web_broadcast_filter)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield output
    finally:
        logger.remove(handler)


@pytest.mark.parametrize("reason", ["ValidationError", "ActionFailed"])
async def test_onebot_reply_error_only_keeps_category(warnings, reason):
    data = {"message": "private-quote"}
    bot = SimpleNamespace(get_msg=AsyncMock(return_value=data))
    if reason == "ActionFailed":
        bot.get_msg.side_effect = OneBotError(retcode=100, data=data)
    event = SimpleNamespace(message=Message(MessageSegment.reply(123)))
    await check_onebot_reply(bot, event)

    bot.get_msg.assert_awaited_once_with(message_id=123)
    (warning,) = warnings
    assert "private-quote" not in warning
    entry = LogEntry.from_loguru_record(warning.record)
    assert entry.level == "WARNING"
    assert (
        entry.message
        == f"OneBot V11 | Error when getting message reply info: ({reason})"
    )


async def test_qq_reply_error_drops_preformatted_body_and_exception(warnings):
    error = QQError(Response(400, content=b'{"message":"private-quote"}'))
    bot = SimpleNamespace(get_message_of_id=AsyncMock(side_effect=error))
    event = MagicMock(
        spec=GuildMessageEvent,
        channel_id="channel",
        message_reference=SimpleNamespace(message_id="123"),
    )
    await check_qq_reply(bot, event)

    (warning,) = warnings
    assert warning.record["exception"] is None
    assert "private-quote" not in warning
    assert LogEntry.from_loguru_record(warning.record).message == (
        "QQ | Error when getting message reply info: (ActionFailed)"
    )
