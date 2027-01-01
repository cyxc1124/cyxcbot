"""QQ SDK requests keep their destinations, but the log channels never receive them."""

import logging
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.qq import Adapter, Bot
from nonebot.adapters.qq.config import Config
from nonebot.adapters.qq.utils import log
from nonebot.drivers import Response
from nonebot.log import default_filter, logger

from shared.adapter.official_runtime import OfficialQQAdapter, _bot_info
from shared.logging import levels
from shared.logging.broadcast import LogEntry, web_broadcast_filter
from shared.logging.inbound import install_inbound_log_policy


@pytest.fixture
def channels(monkeypatch):
    monkeypatch.setattr(logger._core, "patcher", None)
    for name in (
        "websockets.client",
        "websockets.server",
        "uvicorn.error",
        "uvicorn.asgi",
    ):
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    monkeypatch.setattr(levels, "_file_level_no", logger.level("TRACE").no)
    install_inbound_log_policy()
    terminal, disk, web = [], [], []
    sinks = [
        logger.add(terminal.append, level=0, filter=default_filter, colorize=True),
        logger.add(disk.append, level=0, filter=levels.file_log_filter),
        logger.add(
            lambda line: web.append(LogEntry.from_loguru_record(line.record)),
            level="DEBUG",
            filter=web_broadcast_filter,
        ),
    ]
    try:
        with logger.contextualize(nonebot_log_level="TRACE"):
            yield terminal, disk, web
    finally:
        for sink in sinks:
            logger.remove(sink)
    for text in ("".join(terminal), "".join(disk), "".join(row.message for row in web)):
        assert "private-" not in text
        assert "example.invalid" not in text


async def test_qq_startup_and_signed_upload_keep_safe_diagnostics(
    monkeypatch, channels
):
    terminal, disk, web = channels
    config = Config(
        qq_api_base="https://test:private-password@example.invalid/private-base/"
    )
    monkeypatch.setattr(Adapter, "setup", lambda self: None)
    monkeypatch.setattr(
        "nonebot.adapters.qq.adapter.get_plugin_config", lambda _: config
    )
    adapter = OfficialQQAdapter(None)
    await adapter.startup()
    info = _bot_info("sample-app", "sample-secret", False)
    bot = Bot(adapter, info.id, info)
    bot.get_authorization_header = AsyncMock(return_value={})
    url = "https://example.invalid/private-upload?signature=private-token"
    trace = "private-trace"

    async def upload(req):
        assert req.method == "PUT" and str(req.url) == url
        return Response(
            200, headers={"X-Tps-trace-ID": trace}, content=b"{}", request=req
        )

    adapter.request = AsyncMock(side_effect=upload)
    await bot.put_upload_part(presigned_url=url, data=b"sample")
    adapter.request.assert_awaited_once()
    fingerprint = sha256(trace.encode()).hexdigest()[:12]
    for output in (terminal, disk):
        assert sum("QQ API 服务地址已省略" in line for line in output) == 1
        assert any("put_upload_part" in line for line in output)
        (response,) = [line for line in output if fingerprint in line]
        assert "HTTP 200" in response and response.record["level"].name == "TRACE"
    assert any("QQ API 服务地址已省略" in row.message for row in web)
    assert all(fingerprint not in row.message for row in web)


def test_qq_unexpected_trace_layout_is_redacted_only_for_sdk(channels):
    terminal, disk, web = channels
    log("TRACE", "Called API https://example.invalid/private-path unexpected layout")
    logger.debug("QQ | Called API diagnostic")
    for output in (terminal, disk):
        assert any("QQ API 响应（地址已省略）" in line for line in output)
    assert [row.message for row in web] == ["QQ | Called API diagnostic"]
