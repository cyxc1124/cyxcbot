"""Only adapter errors reported by NoneBot's matcher boundary lose their body."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot import message
from nonebot.adapters.onebot.v11 import Bot
from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError
from nonebot.adapters.qq.exception import ActionFailed as QQActionFailed
from nonebot.drivers import Response
from nonebot.log import logger
from nonebot.matcher import Matcher
from test_dynamic_extract_reply import DYNAMIC_ID, _event
from test_dynamic_extract_reply import extraction as extraction
from test_log_inbound import inbound_policy as inbound_policy

from shared.logging.broadcast import LogEntry


@pytest.fixture
def failures(monkeypatch, inbound_policy):
    for name in (
        "_event_preprocessors",
        "_event_postprocessors",
        "_run_preprocessors",
        "_run_postprocessors",
    ):
        monkeypatch.setattr(message, name, set())
    lines = []
    sink = logger.add(lines.append, level="ERROR", diagnose=False, colorize=True)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield lines
    finally:
        logger.remove(sink)
    assert "private-marker" not in "".join(lines)
    assert all(
        "private-marker" not in LogEntry.from_loguru_record(line.record).message
        for line in lines
    )


def _bot(send):
    return Bot(SimpleNamespace(get_name=lambda: "OneBot V11", _call_api=send), "999")


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            ActionFailed(
                retcode=100, wording="private-marker", data={"value": "private-marker"}
            ),
            "retcode=100",
        ),
        (ActionFailed(retcode="100 private-marker"), "retcode=unknown"),
        (NetworkError("private-marker"), "NetworkError"),
        (
            QQActionFailed(
                Response(400, content=b'{"code":40054013,"message":"private-marker"}')
            ),
            "HTTP 400",
        ),
    ],
)
async def test_matcher_failure_logged_once_without_protocol_payload(
    monkeypatch, failures, failure, reason
):
    class Command(Matcher):
        handlers = []

    @Command.handle()
    async def reply():
        await Command.finish("result")

    monkeypatch.setattr(message, "matchers", {1: [Command]})
    post = AsyncMock(side_effect=failure)
    await message.handle_event(_bot(post), _event("command"))
    post.assert_awaited_once()
    (line,) = failures
    assert line.record["exception"] is None
    assert "Running Command(" in line.record["message"]
    assert reason in line.record["message"]


async def test_unrelated_matcher_failure_keeps_exception(monkeypatch, failures):
    class Command(Matcher):
        handlers = []

    @Command.handle()
    async def calculate():
        raise ValueError("ordinary business error")

    monkeypatch.setattr(message, "matchers", {1: [Command]})
    await message.handle_event(_bot(AsyncMock()), _event("command"))
    (line,) = failures
    assert line.record["exception"].type is ValueError
    assert "ordinary business error" in line


async def test_failed_extraction_and_failed_reply_have_separate_diagnostics(
    extraction, monkeypatch, failures
):
    module = extraction.module
    monkeypatch.setattr(message, "matchers", {4: [module.group_dynamic_extract]})
    extraction.fetch.side_effect = TimeoutError("private-marker fetch")
    reply_error = ActionFailed(retcode=100, message="private-marker response")
    extraction.send.side_effect = reply_error
    await message.handle_event(_bot(AsyncMock()), _event("/提取"))
    extraction.fetch.assert_awaited_once()
    extraction.send.assert_awaited_once()
    assert reply_error.__context__ is None
    assert len(failures) == 2
    assert DYNAMIC_ID in failures[0].record["message"]
    assert "TimeoutError" in failures[0].record["message"]
    assert "retcode=100" in failures[1].record["message"]


async def test_successful_finish_still_ends_the_matcher(monkeypatch, failures):
    class Command(Matcher):
        handlers = []

    @Command.handle()
    async def reply():
        await Command.finish("result")
        pytest.fail("finish returned")

    monkeypatch.setattr(message, "matchers", {1: [Command]})
    post = AsyncMock(return_value={"message_id": 42})
    await message.handle_event(_bot(post), _event("command"))
    post.assert_awaited_once()
    assert not failures
