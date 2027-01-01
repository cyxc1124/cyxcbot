"""Exercise the client, resolver and plugin together without a live Douyin session."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_douyin_client import _FakeResp
from test_douyin_official_links import native_plugin as native_plugin

from utils.douyin_api import resolve
from utils.douyin_api.client import DouyinAPIClient

_MARKER = "private-upstream-marker"


@pytest.fixture
def flow(native_plugin, monkeypatch, tmp_path):
    client = DouyinAPIClient({"msToken": _MARKER})
    session = MagicMock(closed=False, cookie_jar=None, close=AsyncMock())
    client._session = session
    monkeypatch.setattr(
        client,
        "build_signed_path",
        lambda *a, **kw: ("/detail?token=" + _MARKER, "test"),
    )
    monkeypatch.setattr(resolve, "DouyinAPIClient", lambda _: client)
    monkeypatch.setattr("utils.douyin_api.client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(native_plugin, "get_config_service", MagicMock())
    monkeypatch.setattr(native_plugin, "ensure_shared_media_dir", lambda _: tmp_path)
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield native_plugin, client, session.get, lines
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(lines)
    assert not any(row.record["exception"] for row in lines)


async def run(plugin, text="https://www.douyin.com/video/42"):
    await plugin._download_and_reply(
        MagicMock(), SimpleNamespace(group_id=123, user_id=456), plugin.Config(), text
    )


def notices(lines):
    return [row.record["message"] for row in lines if row.record["level"].no >= 20]


@pytest.mark.parametrize(
    ("response", "count", "reason"),
    [
        (lambda: TimeoutError("/detail?token=" + _MARKER), 6, "TimeoutError"),
        (lambda: _FakeResp(429, _MARKER.encode()), 6, "HTTP 429"),
        (lambda: _FakeResp(200, b""), 6, "空响应"),
        (lambda: _FakeResp(200, _MARKER.encode()), 2, "非 JSON"),
        (
            lambda: _FakeResp(
                200, b'{"filter_detail":{"filter_reason":"private-upstream-marker"}}'
            ),
            2,
            "作品被过滤",
        ),
        (
            lambda: _FakeResp(
                403,
                b"Blocked by ArgusSecurityPlugin Uifid Not Found private-upstream-marker",
            ),
            2,
            "Uifid Not Found",
        ),
    ],
)
async def test_detail_logs_one_final_failure(flow, response, count, reason):
    plugin, _, get, lines = flow
    get.side_effect = [response() for _ in range(count)]
    await run(plugin)
    assert get.call_count == count
    (summary,) = notices(lines)
    assert (
        f"attempts={count}" in summary
        and "aweme_id=42" in summary
        and reason in summary
    )
    assert "重试" not in summary
    assert lines[-1].record["level"].name == "WARNING"
    assert sum("切换 aid" in row for row in lines) == 1


@pytest.mark.parametrize("failures", [1, 3])
async def test_success_after_retry_or_aid_fallback_has_only_debug(flow, failures):
    _, client, get, lines = flow
    get.side_effect = [
        *[TimeoutError(_MARKER) for _ in range(failures)],
        _FakeResp(200, b'{"aweme_detail":{"aweme_id":"42"}}'),
    ]
    assert await client.get_video_detail("42") == {"aweme_id": "42"}
    assert get.call_count == failures + 1
    assert lines and not notices(lines)


async def test_short_link_timeout_is_reported_once(flow):
    plugin, _, get, lines = flow
    get.side_effect = TimeoutError(_MARKER)
    await run(plugin, f"https://v.douyin.com/abc/?token={_MARKER}")
    get.assert_called_once()
    (summary,) = notices(lines)
    assert "短链" in summary and "超时" in summary


@pytest.mark.parametrize("path", ["abc", "second"])
async def test_short_link_without_resolved_work_warns_once(flow, path):
    plugin, _, get, lines = flow
    url = f"https://v.douyin.com/{path}/?token={_MARKER}"
    get.return_value = _FakeResp(200, b"", url=url)
    await run(plugin, f"https://v.douyin.com/abc/?token={_MARKER}")
    get.assert_called_once()
    (summary,) = notices(lines)
    assert "短链" in summary and "作品" in summary
    assert lines[-1].record["level"].name == "WARNING"


async def test_login_required_stops_immediately(flow):
    plugin, _, get, lines = flow
    get.return_value = _FakeResp(
        200, b'{"status_code":2483,"status_msg":"private-upstream-marker"}'
    )
    await run(plugin)
    get.assert_called_once()
    (summary,) = notices(lines)
    assert "登录已失效" in summary and "aweme_id=42 attempts=1" in summary


async def test_cancelled_request_propagates_without_warning(flow):
    plugin, _, get, lines = flow
    get.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await run(plugin)
    get.assert_called_once()
    assert not notices(lines)
