"""Exercise the video command through the real API parser and an in-memory response."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_video_query_reply_budget import _official_event
from test_video_query_reply_budget import pipeline as pipeline

from utils.bilibili_api import VideoApi, wbi

_MARKER = "private-upstream"
_VALID = {"aid": 42, "title": "可用投稿", "author": "UP"}
_INVALID = {"aid": 43, "cid": _MARKER}


def _page(*items):
    return {"code": 0, "data": {"list": {"vlist": list(items)}}}


@pytest.mark.parametrize(
    "status,payload,expected,diagnostic",
    [
        (200, _page(), "暂无投稿视频", None),
        (200, _page(_VALID), "video/av42", None),
        (429, None, "视频查询失败", "HTTP 429"),
        (200, {"code": -352, "message": _MARKER}, "视频查询失败", "API code=-352"),
        (200, {"code": _MARKER}, "视频查询失败", "API code=未知"),
        (200, {"code": 0}, "视频查询失败", "响应格式异常"),
        (
            200,
            {"code": 0, "data": {"list": {"vlist": {}}}},
            "视频查询失败",
            "响应格式异常",
        ),
        (200, ValueError(_MARKER), "视频查询失败", "ValueError"),
        (200, _page(_INVALID, {}, None), "视频查询失败", "跳过 3 条，保留 0 条"),
        (200, _page(_INVALID, _VALID, _INVALID), "video/av42", "跳过 2 条，保留 1 条"),
    ],
)
async def test_query_reports_each_failure_once(
    pipeline, monkeypatch, status, payload, expected, diagnostic
):
    plugin, bot, api, set_results = pipeline
    manager = set_results({"123": None})
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = status
    if isinstance(payload, Exception):
        response.json = AsyncMock(side_effect=payload)
    else:
        response.json = AsyncMock(return_value=payload)
    manager.get_user_videos = VideoApi(session).get_user_videos
    monkeypatch.setattr(wbi, "sign_params", AsyncMock(return_value=f"sig={_MARKER}"))
    lines = []
    sink = logger.add(lines.append, level="TRACE", diagnose=False)
    try:
        await plugin.handle_video_commands(bot, _official_event())
    finally:
        logger.remove(sink)

    api.assert_awaited_once()
    text = api.await_args.kwargs["message"].extract_plain_text()
    assert expected in text
    assert _MARKER not in text and _MARKER not in "".join(lines)
    assert "成功获取UP主 123 的 0 个视频" not in "".join(lines)
    warnings = [m.record for m in lines if m.record["level"].no >= 30]
    if diagnostic is None:
        assert not warnings
    else:
        (record,) = warnings
        assert "123" in record["message"] and diagnostic in record["message"]
        assert record["exception"] is None
