"""The Bilibili link parser owns the warning when signing prevents video delivery."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import pipeline as pipeline

from utils.bilibili_api import video_download, wbi

_MARKER = "private-marker"


@pytest.fixture
def logs(monkeypatch):
    monkeypatch.setattr(wbi, "_wbi_key_cache", None)
    monkeypatch.setattr(wbi, "_wbi_key_expire", 0)
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(lines)
    assert "w_rid=" not in "".join(lines)


def _response(status, body):
    request = MagicMock()
    response = request.__aenter__.return_value
    response.status = status
    response.json = AsyncMock(return_value=body)
    return request


@pytest.mark.parametrize(
    "result,reason",
    [
        (_response(503, None), "HTTP 503"),
        (_response(200, {"code": -352, "message": _MARKER}), "API code=-352"),
        (_response(200, {"code": _MARKER}), "API code=未知"),
        (_response(200, {"code": 0}), "数据不完整"),
        (TimeoutError(_MARKER), "TimeoutError"),
    ],
)
async def test_wbi_failure_warns_once_at_video_fallback(
    pipeline, logs, tmp_path, result, reason
):
    plugin, _, manager = pipeline
    manager.api.session.get.side_effect = [result]
    video = SimpleNamespace(bvid="BV1xx411c7mD", cid=42)
    path = await plugin._maybe_download_video(
        video, enabled=True, cookie=_MARKER, shared_media_dir=str(tmp_path)
    )
    assert path is None
    manager.api.session.get.assert_called_once()
    (warning,) = [line for line in logs if line.record["level"].no >= 30]
    assert warning.record["level"].name == "WARNING"
    assert "bvid=BV1xx411c7mD cid=42" in warning and reason in warning
    assert "WBI" in warning and "降级为封面+文字" in warning
    assert warning.record["exception"] is None


async def test_playurl_retries_nav_on_recovery_and_reuses_cache(logs):
    session = MagicMock()
    resources = {
        "img_url": f"https://example.invalid/{_MARKER}abcdefghijklmnopqrstuv.png",
        "sub_url": "https://example.invalid/0123456789abcdef0123456789abcdef.png",
    }
    success = _response(200, {"code": 0, "data": {"dash": {}}})
    session.get.side_effect = [
        _response(503, None),
        _response(200, {"code": 0, "data": {"wbi_img": resources}}),
        success,
        success,
    ]
    kwargs = dict(bvid="BV1xx411c7mD", cid=42, cookie=_MARKER, qn=64)
    with pytest.raises(video_download.BilibiliVideoDownloadError, match="HTTP 503"):
        await video_download.fetch_playurl(session, **kwargs)
    for _ in range(2):
        assert await video_download.fetch_playurl(session, **kwargs) == {"dash": {}}
    calls = [call.args[0] for call in session.get.call_args_list]
    assert [url.endswith("/nav") for url in calls] == [True, True, False, False]
    assert all("w_rid=" in url for url in calls[2:])
    assert not any(line.record["level"].no >= 30 for line in logs)
