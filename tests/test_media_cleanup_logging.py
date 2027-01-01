"""Cleanup must not alter delivery decisions or mask task cancellation."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.log import logger
from test_plugin_message_logging import _init_nonebot as _init_nonebot
from test_plugin_message_logging import _plugin

from utils.bilibili_api import video_download
from utils.douyin_api.download import _persist_stream
from utils.media_download import DownloadFailure
from utils.x_api.download import (
    cleanup_media_files,
    download_url,
    materialize_tweet_media,
)
from utils.x_api.models import TweetMediaItem

_MARKER = "private-media-path"


@pytest.fixture
def messages():
    lines = []
    sink = logger.add(lines.append, level="DEBUG", diagnose=False)
    try:
        yield lines
    finally:
        logger.remove(sink)
    assert _MARKER not in "".join(lines)
    assert all(line.record["exception"] is None for line in lines)


def cleanup_warnings(messages):
    return [line.record["message"] for line in messages if "临时媒体清理失败" in line]


@pytest.fixture
def fail_cleanup(monkeypatch, tmp_path):
    directory = tmp_path / _MARKER
    directory.mkdir()
    original = Path.unlink

    def remove(path, *args, **kwargs):
        if (
            path.parent == directory
            and path.exists()
            and not path.name.startswith("ok-")
        ):
            raise PermissionError(f"{_MARKER} {path}")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", remove)
    return directory


def asset(directory, name):
    path = directory / name
    path.write_bytes(b"test")
    return path


@pytest.mark.parametrize("cancelled", [False, True])
async def test_douyin_preview_and_sources_are_cleaned_together(
    monkeypatch, fail_cleanup, messages, cancelled
):
    plugin = _plugin("douyin_link_parser", monkeypatch)
    monkeypatch.setattr(plugin, "logger", logger)
    monkeypatch.setattr(plugin, "is_official_qq_bot", lambda _: True)
    monkeypatch.setattr(plugin, "official_reply_remaining", lambda _: 4)
    monkeypatch.setattr(plugin, "ensure_shared_media_dir", lambda _: fail_cleanup)
    source = asset(fail_cleanup, "source.jpg")
    other = asset(fail_cleanup, "ok-other.jpg")
    preview = asset(fail_cleanup, "preview.jpg")
    result = SimpleNamespace(
        aweme_id="42",
        file_path=source,
        items=[SimpleNamespace(file_path=p) for p in (source, other)],
    )
    monkeypatch.setattr(plugin, "resolve_and_download", AsyncMock(return_value=result))
    monkeypatch.setattr(plugin, "build_douyin_link_message", MagicMock())
    monkeypatch.setattr(
        plugin, "prepare_official_reply", AsyncMock(return_value=("reply", [preview]))
    )
    monkeypatch.setattr(plugin, "reply_batches", lambda _: ["reply"])
    send = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(plugin, "send_event_message", send)
    call = plugin._download_and_reply(
        MagicMock(), SimpleNamespace(user_id=456), plugin.Config(), ""
    )
    if cancelled:
        send.side_effect = asyncio.CancelledError("original cancellation")
        with pytest.raises(asyncio.CancelledError, match="original cancellation"):
            await call
    else:
        await call
        assert any("已回复抖音" in line for line in messages)
    send.assert_awaited_once()
    assert not other.exists()
    (warning,) = cleanup_warnings(messages)
    assert "2 项" in warning and "抖音预览" in warning and "抖音回复媒体" in warning


async def test_x_cancelled_download_still_cleans_earlier_attachments(
    fail_cleanup, messages
):
    async def complete():
        yield b"complete"

    async def partial():
        yield b"partial"
        raise asyncio.CancelledError("original cancellation")

    def response(stream):
        context = MagicMock()
        context.__aenter__.return_value = SimpleNamespace(
            status=200, content=SimpleNamespace(iter_chunked=lambda _: stream())
        )
        return context

    session = SimpleNamespace(
        get=MagicMock(side_effect=[response(complete), response(partial)])
    )
    items = [
        TweetMediaItem("image", f"https://example.invalid/{i}.jpg") for i in range(2)
    ]
    with pytest.raises(asyncio.CancelledError, match="original cancellation"):
        await materialize_tweet_media(
            session, SimpleNamespace(id="42", media_items=items), fail_cleanup
        )
    assert all(item.file_path is None for item in items)
    (warning,) = cleanup_warnings(messages)
    assert "2 项" in warning and "X 下载分片" in warning and "X 临时媒体" in warning


async def test_x_download_error_keeps_original_reason(fail_cleanup, messages):
    async def failed():
        yield b"partial"
        raise TimeoutError(_MARKER)

    response = SimpleNamespace(
        status=200, content=SimpleNamespace(iter_chunked=lambda _: failed())
    )
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response
    failure = DownloadFailure()
    assert not await download_url(
        session, "https://example.invalid/x", fail_cleanup / "file.mp4", failure=failure
    )
    assert failure.reason == "TimeoutError"
    assert len(cleanup_warnings(messages)) == 1


async def test_shared_download_cancellation_preserves_existing_file(
    fail_cleanup, messages
):
    async def partial():
        yield b"partial"
        raise asyncio.CancelledError("cancelled transfer")

    target = asset(fail_cleanup, "previous.mp4")
    with pytest.raises(asyncio.CancelledError, match="cancelled transfer"):
        await _persist_stream(partial(), target, None, max_bytes=1000)
    assert target.read_bytes() == b"test"
    assert len(cleanup_warnings(messages)) == 1


def test_x_cleanup_continues_without_logging_paths(fail_cleanup, messages):
    media = [asset(fail_cleanup, name) for name in ("a.jpg", "ok-b.jpg", "c.jpg")]
    cleanup_media_files(media)
    assert not media[1].exists()
    (warning,) = cleanup_warnings(messages)
    assert "2 项" in warning and "PermissionError × 2" in warning


async def test_bili_tracks_and_final_file_cannot_mask_cancellation(
    fail_cleanup, messages, monkeypatch
):
    unrelated = asset(fail_cleanup, "ok-unrelated.mp4")

    async def save(_session, _urls, dest, **kwargs):
        dest.write_bytes(b"track")

    async def merge(audio, video, final):
        final.write_bytes(b"partial")
        raise asyncio.CancelledError("cancelled merge")

    monkeypatch.setattr(video_download, "fetch_playurl", AsyncMock(return_value={}))
    monkeypatch.setattr(video_download, "select_dash_streams", lambda *_: ({}, {}))
    monkeypatch.setattr(video_download, "_download_cdn", save)
    monkeypatch.setattr(video_download, "_merge_av", merge)
    monkeypatch.setattr(video_download.shutil, "which", lambda _: "ffmpeg")
    with pytest.raises(asyncio.CancelledError, match="cancelled merge"):
        await video_download.download_bilibili_video(
            MagicMock(), bvid="BV1xx411c7mD", cid=1, output_dir=fail_cleanup
        )
    assert unrelated.is_file()
    (warning,) = cleanup_warnings(messages)
    assert (
        "3 项" in warning and "B 站音视频分轨" in warning and "B 站下载产物" in warning
    )


async def test_owned_cleanup_error_preserves_bili_download_failure(
    tmp_path, messages, monkeypatch
):
    work = tmp_path / _MARKER
    monkeypatch.setattr(video_download.tempfile, "mkdtemp", lambda **_: str(work))
    monkeypatch.setattr(
        video_download,
        "fetch_playurl",
        AsyncMock(
            side_effect=video_download.BilibiliVideoDownloadError("lookup failed")
        ),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            video_download.shutil,
            "rmtree",
            MagicMock(side_effect=PermissionError(_MARKER)),
        )
        with pytest.raises(
            video_download.BilibiliVideoDownloadError, match="lookup failed"
        ):
            await video_download.download_bilibili_video(
                MagicMock(), bvid="BV1xx411c7mD", cid=1
            )
    (warning,) = cleanup_warnings(messages)
    assert "B 站下载目录" in warning and "PermissionError" in warning


async def test_douyin_failure_does_not_delete_similarly_named_files(
    tmp_path, monkeypatch
):
    from utils.douyin_api import resolve

    client = MagicMock()
    client.__aenter__.return_value = client
    client.get_video_detail = AsyncMock(return_value={"aweme_type": 0})
    client.get_session = AsyncMock()
    monkeypatch.setattr(resolve, "DouyinAPIClient", lambda *_: client)
    monkeypatch.setattr(
        resolve, "build_video_url_candidates", lambda *_: [("test", {})]
    )
    files = []

    async def cancelled(_url, path, *_args, **_kwargs):
        path.write_bytes(b"partial")
        other = path.with_suffix(".unrelated")
        other.write_bytes(b"keep")
        files.extend([path, other])
        raise asyncio.CancelledError("download interrupted")

    monkeypatch.setattr(resolve, "download_file", cancelled)
    with pytest.raises(asyncio.CancelledError, match="download interrupted"):
        await resolve.resolve_and_download(
            "https://www.douyin.com/video/42", "", tmp_dir=tmp_path
        )
    assert not files[0].exists()
    assert files[1].read_bytes() == b"keep"


async def test_concurrent_requests_report_separately(fail_cleanup, messages):
    from utils.media_cleanup import media_cleanup_scope

    async def clean(name):
        async with media_cleanup_scope():
            cleanup_media_files([asset(fail_cleanup, name)])
            await asyncio.sleep(0)
            cleanup_media_files([asset(fail_cleanup, name + ".tmp")])

    await asyncio.gather(clean("a"), clean("b"))
    warnings = cleanup_warnings(messages)
    assert len(warnings) == 2
    assert all("2 项" in warning and "序号=1" in warning for warning in warnings)
