"""The API client owns the final lookup diagnostic for each shared X link."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_plugin_message_logging import _init_nonebot as _init_nonebot
from test_plugin_message_logging import _plugin

from utils.x_api.client import XApiClient

_MARKER = "private-upstream-marker"


@pytest.fixture
def parser(monkeypatch):
    plugin = _plugin("x_link_parser", monkeypatch)
    session = MagicMock(close=AsyncMock())
    monkeypatch.setattr(plugin, "logger", logger)
    monkeypatch.setattr(plugin, "create_session", lambda _: session)
    monkeypatch.setattr(plugin, "ensure_shared_media_dir", MagicMock())
    monkeypatch.setattr(plugin, "materialize_tweet_media", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        plugin, "send_event_message", AsyncMock(return_value={"message_id": 42})
    )
    records = []
    sink = logger.add(records.append, level="WARNING", diagnose=False)
    try:
        yield plugin, session, records
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(records)
    assert all(r.record["exception"] is None for r in records)


@pytest.mark.parametrize(
    ("status", "payload", "reason"),
    [
        (429, None, "HTTP 429 限流"),
        (404, None, "内容不可用"),
        (503, None, "HTTP 503"),
        (_MARKER, None, "HTTP 状态无效"),
        (200, {"errors": [{"message": _MARKER}]}, "内容不可用"),
        (200, {"data": {"text": _MARKER}}, "响应格式异常"),
        (200, {"data": {"id": "44"}}, "响应格式异常"),
        (200, {"data": {"id": {"text": _MARKER}}}, "响应格式异常"),
        (
            200,
            {
                "data": {"id": _MARKER, "attachments": {"media_keys": ["m"]}},
                "includes": {
                    "media": [
                        {
                            "media_key": "m",
                            "type": "photo",
                            "url": "https://example.invalid/image.jpg",
                        }
                    ]
                },
            },
            "响应格式异常",
        ),
        (200, {"data": {"id": "42", "attachments": _MARKER}}, "响应格式异常"),
        (200, ValueError(_MARKER), "响应格式异常"),
        (200, TimeoutError(_MARKER), "网络异常 TimeoutError"),
    ],
)
async def test_one_diagnostic_per_failure_and_next_link_still_works(
    parser, status, payload, reason
):
    plugin, session, records = parser
    first, second = MagicMock(), MagicMock()
    response = first.__aenter__.return_value
    response.status = status
    response.json.side_effect = [payload]
    response = second.__aenter__.return_value
    response.status = 200
    response.json.return_value = {"data": {"id": "43", "text": "sample"}}
    session.get.side_effect = [first, second]
    await plugin._fetch_and_reply(
        MagicMock(),
        SimpleNamespace(group_id=1, user_id=2),
        plugin.Config(x_api_bearer="sample"),
        "https://x.com/author/status/42 https://x.com/author/status/43",
    )
    assert session.get.call_count == 2
    plugin.materialize_tweet_media.assert_awaited_once()
    assert plugin.materialize_tweet_media.await_args.args[1].id == "43"
    plugin.send_event_message.assert_awaited_once()
    session.close.assert_awaited_once()
    (record,) = records
    assert "tweet_id=42" in record and reason in record


async def test_lookup_cancellation_is_not_a_failure(parser):
    _, session, records = parser
    session.get.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await XApiClient(session, "sample").get_tweet_by_id("42")
    assert not records


@pytest.mark.parametrize("invalid", ["0", "042", "４２", "1" * 33, _MARKER])
async def test_invalid_request_id_is_hidden_and_skips_lookup(parser, invalid):
    _, session, records = parser
    assert await XApiClient(session, "sample").get_tweet_by_id(invalid) is None
    session.get.assert_not_called()
    (record,) = records
    assert "tweet_id=未知" in record


@pytest.mark.parametrize("value", [42, "42", "1" * 32])
async def test_matching_numeric_ids_are_preserved(parser, value):
    _, session, records = parser
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.return_value = {"data": {"id": value, "text": "sample"}}
    tweet = await XApiClient(session, "sample").get_tweet_by_id(str(value))
    assert tweet.id == str(value) and tweet.text == "sample"
    assert not records
