"""外部图片检测的故障按供应商和原因限频，只在真实检测成功后报告恢复。"""

from collections import deque
from dataclasses import replace

import ai_image_helpers  # noqa: F401
import httpx
import pytest

import plugins.ai_image_detector as plugin
from shared.config.ai_image import VisionProviderRecord
from shared.config.types import AppConfigSnapshot
from utils.vision_api import VisionImage

_SNAPSHOT = AppConfigSnapshot(ai_image_openai_api_key="private-key")
_PROVIDER = VisionProviderRecord(
    id="p1",
    name="private-name",
    api_type="openai",
    model="private-model",
    base_url="https://private-server.invalid",
    api_key="private-key",
)
_IMAGE = VisionImage("image/png", "private-image")
_KINDS = frozenset({"c2pa"})
_VERDICT = {"choices": [{"message": {"content": '{"verdict":"ai"}'}}]}
_PROVENANCE = {
    "object": "content_provenance_check",
    "results": [
        {"type": "c2pa", "outcome": "not_detected", "validation_state": "not_present"},
        {"type": "synthid", "outcome": "not_detected"},
    ],
}


@pytest.fixture
def replies(monkeypatch):
    queue = deque()
    real_client = httpx.AsyncClient

    def respond(request):
        result = queue.popleft()
        if isinstance(result, Exception):
            raise result
        if isinstance(result, int):
            return httpx.Response(result, json={"error": {"message": "private-detail"}})
        return httpx.Response(200, json=result)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond)),
    )
    yield queue
    assert not queue


@pytest.fixture
def logs(monkeypatch):
    monkeypatch.setattr(plugin, "_last_warnings", {})
    records = []
    sink = plugin.logger.add(
        lambda line: records.append(line.record),
        filter=lambda record: record["file"].path == plugin.__file__,
        diagnose=False,
    )
    try:
        yield records
    finally:
        plugin.logger.remove(sink)
    assert all("private-" not in record["message"] for record in records)
    assert all(record["exception"] is None for record in records)


async def _openai(snapshot=_SNAPSHOT):
    return await plugin._openai_outcome(b"private-image", "image/png", snapshot, _KINDS)


async def test_rate_limit_is_per_provider_and_reason(monkeypatch, replies, logs):
    now = 0
    monkeypatch.setattr(plugin, "monotonic", lambda: now)
    replies.extend([401, 401, 403, 401, 401, 401, 401, 401])
    for now in (0, 59):
        result = await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
        assert result.error == "API Key 无效，请管理员检查配置。"
    assert len(logs) == 1
    second = replace(_PROVIDER, id="p2")
    await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
    await plugin._vision_outcome(second, _IMAGE, _SNAPSHOT)
    await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
    _, message = await _openai()
    assert message == "OpenAI API Key 无效，请管理员检查检测配置。"
    assert len(logs) == 4
    now = 60
    await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
    await _openai()
    assert [record["level"].name for record in logs] == ["WARNING"] * 5
    for record, (provider, status) in zip(
        logs, [("p1", 401), ("p1", 403), ("p2", 401), ("OpenAI", 401), ("p1", 401)]
    ):
        assert provider in record["message"]
        assert f"HTTP {status}" in record["message"]


async def test_only_success_recovers_each_source_once(replies, logs):
    replies.extend(
        [
            429,
            429,
            httpx.ReadTimeout("private-network"),
            _VERDICT,
            _VERDICT,
            _PROVENANCE,
            429,
        ]
    )
    await _openai()
    await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
    await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
    assert await _openai(replace(_SNAPSHOT, ai_image_openai_api_key="")) == (None, "")
    assert len(logs) == 3
    assert "请求超时" in logs[2]["message"]
    for _ in range(2):
        result = await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)
        assert result.verdict == "ai"
    assert len(logs) == 4
    assert "p1" in logs[3]["message"]
    assert (await _openai())[1] == ""
    assert "OpenAI" in logs[4]["message"]
    await _openai()
    assert [record["level"].name for record in logs[3:]] == ["INFO", "INFO", "WARNING"]


async def test_image_rejection_does_not_warn_or_recover(replies, logs):
    replies.extend(
        [400, 413, {"choices": [{"message": {"refusal": "private-detail"}}]}]
    )
    assert "不受支持" in (await _openai())[1]
    assert (
        "图片过大" in (await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)).error
    )
    assert "拒绝" in (await plugin._vision_outcome(_PROVIDER, _IMAGE, _SNAPSHOT)).error
    assert not logs


@pytest.mark.parametrize(
    "response, reason",
    [
        (httpx.ConnectError("private-network"), "连接失败"),
        (httpx.ReadTimeout("private-network"), "请求超时"),
        ({"private-detail": "malformed"}, "响应异常"),
        (503, "HTTP 503"),
    ],
)
async def test_provenance_failure_only_logs_safe_category(
    response, reason, replies, logs
):
    replies.append(response)
    result, error = await _openai()
    assert result is None and error and "private-" not in error
    assert len(logs) == 1 and reason in logs[0]["message"]
