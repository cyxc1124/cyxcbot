"""Failed media requests should log once without disclosing signed URLs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_bilibili_official_links import pipeline as pipeline
from test_card_image_downloader import CardImageDownloader

from utils.bilibili_api import video_download
from utils.douyin_api import download, resolve
from utils.x_api.download import materialize_tweet_media
from utils.x_api.models import TweetItem, TweetMediaItem

URL = "https://media.example.invalid/a.jpg?signature=private-marker"


@pytest.fixture
async def logs():
    records = []
    sink = logger.add(records.append, level="DEBUG", diagnose=True)
    try:
        yield records
        assert not any("private-marker" in row for row in records)
    finally:
        logger.remove(sink)


def response(status, headers=None):
    context = MagicMock()
    context.__aenter__.return_value = SimpleNamespace(
        status=status, headers=headers or {}
    )
    return context


@pytest.mark.parametrize("reason", ["HTTP 403", "TimeoutError"])
async def test_x_attachment_has_one_diagnostic(tmp_path, logs, reason):
    session = MagicMock()
    if reason == "HTTP 403":
        session.get.return_value = response(403)
    else:
        session.get.side_effect = TimeoutError(URL)
    tweet = TweetItem(
        "123", "", "", "u", "U", "", media_items=[TweetMediaItem("image", URL)]
    )
    assert await materialize_tweet_media(session, tweet, tmp_path) == []
    assert len(logs) == 1
    assert "tweet_id=123 kind=image index=0" in logs[0] and reason in logs[0]
    assert logs[0].record["exception"] is None


async def test_douyin_retry_and_all_candidates_fail_without_lower_level_logs(
    tmp_path, logs, monkeypatch
):
    client = MagicMock()
    client.get_session = AsyncMock(return_value=MagicMock())
    client.get_session.return_value.get.side_effect = [TimeoutError(URL), response(403)]
    monkeypatch.setattr(
        resolve, "build_video_url_candidates", lambda *_: [(URL, {}), (URL, {})]
    )
    monkeypatch.setattr(
        download.httpx, "AsyncClient", MagicMock(side_effect=ValueError(URL))
    )
    with pytest.raises(resolve.DouyinResolveError) as failure:
        await resolve._download_video(
            client, {}, "42", tmp_path, file_stem="video", max_bytes=12
        )
    assert "aweme_id=42" in str(failure.value)
    assert "HTTP 403 回退 ValueError" in str(failure.value)
    assert "private-marker" not in str(failure.value)
    assert not logs


async def test_album_fallback_summarizes_only_failed_items(tmp_path, logs):
    client = SimpleNamespace(
        BASE_URL="https://example.invalid",
        headers={},
        get_session=AsyncMock(return_value=MagicMock()),
    )
    ok = response(200)
    data = ok.__aenter__.return_value
    data.content_length = 3

    async def chunks(_):
        yield b"abc"

    data.content = SimpleNamespace(iter_chunked=chunks)
    client.get_session.return_value.get.side_effect = [
        response(206, {"Content-Range": URL}),
        response(404),
        ok,
    ]
    detail = {
        "images": [{"url": URL.replace("a.jpg", f"image{i}.jpg")} for i in range(3)]
    }
    items, _ = await resolve._download_album(
        client, detail, "42", tmp_path, file_stem="test", max_bytes=12
    )
    assert len(items) == 1
    warnings = [row for row in logs if row.record["level"].name == "WARNING"]
    assert len(warnings) == 1
    assert "index=0 kind=image 原因=HTTP 206" in warnings[0]
    assert "index=1 kind=image 原因=HTTP 404" in warnings[0]


async def test_bilibili_cdn_retries_before_one_warning(
    pipeline, tmp_path, logs, monkeypatch
):
    plugin, _, manager = pipeline
    streams = {
        "dash": {
            "video": [{"id": 32, "codecid": 7, "baseUrl": URL, "backupUrl": [URL]}]
        }
    }
    monkeypatch.setattr(
        video_download, "fetch_playurl", AsyncMock(return_value=streams)
    )
    monkeypatch.setattr(video_download.shutil, "which", lambda _: "ffmpeg")
    manager.api.session.get.side_effect = [TimeoutError(URL), response(404)]
    video = SimpleNamespace(bvid="BV1xx411c7mD", cid=42)
    result = await plugin._maybe_download_video(
        video, enabled=True, cookie=None, shared_media_dir=str(tmp_path)
    )
    assert result is None
    assert manager.api.session.get.call_count == 2
    assert len(logs) == 1
    assert "bvid=BV1xx411c7mD cid=42" in logs[0]
    assert "视频轨" in logs[0] and "CDN[1] HTTP 404" in logs[0]


async def test_bilibili_playurl_excludes_external_message_and_redirect_error(
    monkeypatch,
):
    monkeypatch.setattr(
        video_download.wbi, "sign_params", AsyncMock(return_value="sign=marker")
    )
    ok = response(200)
    ok.__aenter__.return_value.json = AsyncMock(
        return_value={"code": -403, "message": URL}
    )
    session = MagicMock()
    session.get.side_effect = [ok, TimeoutError(URL)]
    for reason in ("code=-403", "TimeoutError"):
        with pytest.raises(video_download.BilibiliVideoDownloadError) as failure:
            await video_download.fetch_playurl(
                session, bvid="BV1xx411c7mD", cid=42, cookie=None, qn=64
            )
        assert reason in str(failure.value) and "private-marker" not in str(
            failure.value
        )


async def test_live_card_download_omits_url_and_exception_details(logs):
    downloader = CardImageDownloader()
    downloader._session = SimpleNamespace(
        closed=False, get=MagicMock(side_effect=TimeoutError(URL))
    )
    assert await downloader.download(URL) is None
    assert len(logs) == 1 and "TimeoutError" in logs[0]


@pytest.mark.parametrize(("status", "reason"), [(403, "HTTP 403"), (200, "解码失败")])
async def test_live_card_shared_failure_logs_once_and_allows_retry(
    logs, status, reason
):
    downloader = CardImageDownloader()
    entered, release = asyncio.Event(), asyncio.Event()

    async def chunks(_):
        yield b"invalid image"

    async def open_response():
        entered.set()
        await release.wait()
        return SimpleNamespace(
            status=status, content=SimpleNamespace(iter_chunked=chunks)
        )

    request = MagicMock()
    request.__aenter__.side_effect = open_response
    get = MagicMock(return_value=request)
    downloader._session = SimpleNamespace(closed=False, get=get, close=AsyncMock())
    try:
        waiters = [asyncio.create_task(downloader.download(URL)) for _ in range(3)]
        await entered.wait()
        release.set()
        assert await asyncio.gather(*waiters) == [None, None, None]
        get.assert_called_once()
        assert URL not in downloader._cache
        assert not downloader._inflight
        warnings = [row for row in logs if row.record["level"].no >= 30]
        assert len(warnings) == 1 and reason in warnings[0]
        assert await downloader.download(URL) is None
        assert get.call_count == 2
    finally:
        await downloader.close()
