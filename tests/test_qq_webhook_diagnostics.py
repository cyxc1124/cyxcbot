"""Webhook lookup failures must keep unverified request headers out of all sinks."""

from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.qq import Adapter
from nonebot.adapters.qq.config import Config
from nonebot.drivers import Request
from nonebot.log import logger

from shared.adapter import official_runtime as runtime
from shared.logging.broadcast import LogEntry


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(Adapter, "setup", lambda self: None)
    monkeypatch.setattr(
        "nonebot.adapters.qq.adapter.get_plugin_config", lambda _: Config()
    )
    adapter = runtime.OfficialQQAdapter(None)
    adapter.qq_config.qq_bots = [runtime._bot_info("current", "mock-secret", False)]
    adapter.request = AsyncMock(
        side_effect=AssertionError("Unexpected network request")
    )
    return adapter


@pytest.fixture
def warnings():
    output = []
    handler = logger.add(output.append, level="WARNING", diagnose=False)
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield output
    finally:
        logger.remove(handler)
    assert "private-" not in "".join(output)
    assert all(
        "private-" not in LogEntry.from_loguru_record(line.record).message
        for line in output
    )


def request(app_id):
    headers = {} if app_id is None else {"X-Bot-Appid": app_id}
    return Request(
        "POST",
        "https://example.invalid/qq/webhook",
        headers=headers,
        content='{"op":0,"t":"C2C_MESSAGE_CREATE","s":1,"d":{}}',
    )


async def test_rejections_are_counted_per_adapter_not_by_unverified_id(
    adapter, warnings, monkeypatch
):
    now = 0.0
    monkeypatch.setattr(runtime, "monotonic", lambda: now)
    for i in range(10):
        response = await adapter._handle_http(request(f"private-{i}"))
        assert response.status_code == 403 and response.content == "Bot not found"
    now = 59.99
    missing = await adapter._handle_http(request(None))
    assert (
        missing.status_code == 403 and missing.content == "Missing X-Bot-Appid header"
    )
    assert len(warnings) == 1
    now = 60.0
    assert (await adapter._handle_http(request("private-next"))).status_code == 403
    first, summary = warnings
    assert all(row.record["level"].name == "WARNING" for row in warnings)
    assert "缺失 0 次，未匹配 1 次" in first
    assert "缺失 1 次，未匹配 10 次" in summary
    now = 130.0
    assert (await adapter._handle_http(request(None))).status_code == 403
    assert len(warnings) == 3 and "缺失 1 次，未匹配 0 次" in warnings[-1]
    assert not adapter.bots
    adapter.request.assert_not_awaited()


async def test_known_app_still_verifies_signature_during_warning_cooldown(
    adapter, warnings
):
    await adapter._handle_http(request("private-unrecognized"))
    response = await adapter._handle_http(request("current"))
    assert response.status_code == 403
    assert len(warnings) == 2
    assert "Missing signature or timestamp" in warnings[-1]
    assert not adapter.bots
    adapter.request.assert_not_awaited()
