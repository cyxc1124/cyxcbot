"""Quoted QQ download failures are independent of model health and user errors."""

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from ai_image_helpers import image_event
from nonebot.adapters.onebot.v11 import MessageSegment
from PIL import Image

import plugins.ai_image_detector as plugin
from plugins.ai_image_detector import image
from shared.config.ai_image import VisionProviderRecord
from shared.config.types import AppConfigSnapshot
from shared.logging.broadcast import LogEntry
from utils.vision_api import VisionImage


@pytest.fixture
def runtime(monkeypatch):
    snapshot = AppConfigSnapshot(
        ai_image_openai_c2pa_enabled=False, ai_image_openai_synthid_enabled=False
    )
    monkeypatch.setattr(
        plugin,
        "get_config_service",
        lambda: SimpleNamespace(get_snapshot=lambda: snapshot),
    )
    monkeypatch.setattr(plugin, "_detection_lock", asyncio.Lock())
    monkeypatch.setattr(plugin, "_last_warnings", {})
    monkeypatch.setattr(
        plugin, "cached_result", AsyncMock(return_value=("cached", False))
    )
    send = AsyncMock()
    monkeypatch.setattr(plugin, "send_event_message", send)
    session = MagicMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(image.aiohttp, "ClientSession", MagicMock(return_value=session))
    response = MagicMock()
    response.__aenter__.return_value = response
    session.get.return_value = response
    response.status = 503
    response.content_length = None
    data = BytesIO()
    Image.new("RGB", (2, 2)).save(data, "PNG")
    response.content.iter_chunked.return_value.__aiter__.return_value = [
        data.getvalue()
    ]
    event = image_event(
        quoted=MessageSegment.image("https://gchat.qpic.cn/a?sign=private-marker")
    )

    async def detect():
        await plugin.handle_ai_image(MagicMock(), event)
        return str(send.await_args.args[2])

    logs = []
    sink = plugin.logger.add(
        lambda msg: logs.append(msg.record),
        filter=lambda record: record["file"].path == plugin.__file__,
        diagnose=False,
    )
    try:
        yield SimpleNamespace(
            detect=detect, get=session.get, response=response, send=send, logs=logs
        )
    finally:
        plugin.logger.remove(sink)
    assert all(r["exception"] is None for r in logs)
    assert all(
        "private-" not in r["message"] and "qpic.cn" not in r["message"] for r in logs
    )


async def test_download_warnings_repeat_only_after_interval_or_recovery(
    monkeypatch, runtime
):
    now = 0
    monkeypatch.setattr(plugin, "monotonic", lambda: now)
    for now in (0, 59):
        assert "下载失败" in await runtime.detect()
    runtime.get.side_effect = TimeoutError("private-timeout")
    for _ in range(2):
        assert "下载失败或超时" in await runtime.detect()
    runtime.get.side_effect = aiohttp.ClientConnectionError("private-host")
    await runtime.detect()
    runtime.get.side_effect = None
    now = 60
    await runtime.detect()
    runtime.response.status = 200
    for _ in range(2):
        assert "cached" in await runtime.detect()
    runtime.response.status = 503
    await runtime.detect()
    assert runtime.send.await_count == 9
    assert [r["level"].name for r in runtime.logs] == ["WARNING"] * 4 + [
        "INFO",
        "WARNING",
    ]
    for record, reason in zip(
        runtime.logs,
        [
            "HTTP 503",
            "TimeoutError",
            "ClientConnectionError",
            "HTTP 503",
            "已恢复",
            "HTTP 503",
        ],
        strict=True,
    ):
        assert "QQ 图片下载" in record["message"] and reason in record["message"]


async def test_rejected_input_does_not_warn_or_reset_download_failures(runtime):
    await runtime.detect()
    runtime.response.status = 200
    runtime.response.content_length = image.MAX_IMAGE_BYTES + 1
    assert "超过" in await runtime.detect()
    runtime.response.content_length = None
    runtime.response.content.iter_chunked.return_value.__aiter__.return_value = [
        b"private-image"
    ]
    assert "损坏" in await runtime.detect()
    runtime.response.status = 503
    await runtime.detect()
    assert len(runtime.logs) == 1
    assert "HTTP 503" in runtime.logs[0]["message"]


async def test_download_recovery_leaves_model_failure_pending(runtime, monkeypatch):
    check = AsyncMock(
        side_effect=image.ImageDetectionError("请求失败", log_reason="HTTP 503")
    )
    monkeypatch.setattr(plugin, "check_openai", check)
    args = (
        b"",
        "image/png",
        AppConfigSnapshot(ai_image_openai_api_key="private-key"),
        frozenset({"c2pa"}),
    )
    await plugin._openai_outcome(*args)
    await runtime.detect()
    runtime.response.status = 200
    assert "cached" in await runtime.detect()
    await plugin._openai_outcome(*args)
    assert [record["level"].name for record in runtime.logs] == [
        "WARNING",
        "WARNING",
        "INFO",
    ]
    assert "OpenAI" in runtime.logs[0]["message"]
    assert "QQ 图片下载" in runtime.logs[2]["message"]


async def test_web_reports_original_types_without_details(runtime, monkeypatch):
    for error in (ValueError, KeyError):
        runtime.get.side_effect = error("private-input")
        assert "无法判断" in await runtime.detect()
    monkeypatch.setattr(
        plugin, "check_openai", AsyncMock(side_effect=TypeError("private-response"))
    )
    await plugin._openai_outcome(
        b"",
        "image/png",
        AppConfigSnapshot(ai_image_openai_api_key="private-key"),
        frozenset({"c2pa"}),
    )
    monkeypatch.setattr(
        plugin, "judge_image", AsyncMock(side_effect=IndexError("private-response"))
    )
    provider = VisionProviderRecord(
        id="p1", name="private-name", api_type="openai", model="private-model"
    )
    await plugin._vision_outcome(
        provider, VisionImage("image/png", ""), AppConfigSnapshot()
    )
    messages = [LogEntry.from_loguru_record(record).message for record in runtime.logs]
    for msg, typ in zip(
        messages, ("ValueError", "KeyError", "TypeError", "IndexError"), strict=True
    ):
        assert typ in msg and "RuntimeError" not in msg
