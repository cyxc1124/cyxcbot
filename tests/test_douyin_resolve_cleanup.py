"""resolve_and_download must not leak owned temp dirs on download failure."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.douyin_api.resolve import (
    DouyinResolveError,
    _share_url,
    resolve_and_download,
)


def test_share_url_prefers_canonical_over_tracking_share():
    messy = (
        "https://www.iesdouyin.com/share/video/7669019015309872827/"
        "?region=CN&share_sign=x"
    )
    detail = {
        "aweme_id": "7669019015309872827",
        "share_info": {"share_url": messy},
    }
    assert (
        _share_url(detail, "https://v.douyin.com/x/", content_type="album")
        == "https://www.douyin.com/note/7669019015309872827"
    )
    assert (
        _share_url(detail, "https://v.douyin.com/x/", content_type="video")
        == "https://www.douyin.com/video/7669019015309872827"
    )


@pytest.mark.asyncio
async def test_resolve_cleans_owned_temp_when_all_downloads_fail(tmp_path: Path):
    detail = {
        "aweme_id": "1234567890",
        "desc": "unit test",
        "author": {"nickname": "tester"},
        "share_info": {"share_url": "https://www.douyin.com/video/1234567890"},
        "video": {
            "play_addr": {
                "url_list": ["https://cdn.example/video.mp4"],
            }
        },
    }

    created_dirs: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created_dirs.append(Path(path))
        return path

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.resolve_short_url = AsyncMock(
        return_value="https://www.douyin.com/video/1234567890"
    )
    client.get_video_detail = AsyncMock(return_value=detail)
    client.get_session = AsyncMock(return_value=MagicMock())

    with (
        patch(
            "utils.douyin_api.resolve.tempfile.mkdtemp", side_effect=tracking_mkdtemp
        ),
        patch("utils.douyin_api.resolve.DouyinAPIClient", return_value=client),
        patch(
            "utils.douyin_api.resolve.build_video_url_candidates",
            return_value=[("https://cdn.example/video.mp4", {})],
        ),
        patch(
            "utils.douyin_api.resolve.download_file",
            new=AsyncMock(return_value=False),
        ),
    ):
        with pytest.raises(DouyinResolveError, match="视频下载失败"):
            await resolve_and_download(
                "https://v.douyin.com/AbCdEf/",
                cookie_header="",
            )

    assert created_dirs, "expected mkdtemp to run"
    for directory in created_dirs:
        assert not directory.exists(), f"leaked temp dir: {directory}"


@pytest.mark.asyncio
async def test_resolve_keeps_temp_on_success_for_caller_cleanup(tmp_path: Path):
    detail = {
        "aweme_id": "1234567890",
        "desc": "unit test",
        "author": {"nickname": "tester"},
        "share_info": {"share_url": "https://www.douyin.com/video/1234567890"},
        "video": {
            "play_addr": {
                "url_list": ["https://cdn.example/video.mp4"],
            }
        },
    }
    work_dir = tmp_path / "caller_owned"
    work_dir.mkdir()

    async def fake_download(url, path, session, **kwargs):
        path.write_bytes(b"fake-mp4")
        return True

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.get_video_detail = AsyncMock(return_value=detail)
    client.get_session = AsyncMock(return_value=MagicMock())

    with (
        patch("utils.douyin_api.resolve.DouyinAPIClient", return_value=client),
        patch(
            "utils.douyin_api.resolve.build_video_url_candidates",
            return_value=[("https://cdn.example/video.mp4", {})],
        ),
        patch(
            "utils.douyin_api.resolve.download_file",
            new=AsyncMock(side_effect=fake_download),
        ),
    ):
        result = await resolve_and_download(
            "https://www.douyin.com/video/1234567890",
            cookie_header="",
            tmp_dir=work_dir,
        )

    assert result.content_type == "video"
    assert len(result.items) == 1
    assert result.items[0].kind == "video"
    assert result.file_path == result.items[0].file_path
    assert result.file_path.parent == work_dir
    assert result.file_path.name.startswith("douyin_1234567890_")
    assert result.file_path.suffix == ".mp4"
    assert result.file_path.exists()
    assert work_dir.exists()


@pytest.mark.asyncio
async def test_resolve_caps_live_downloads_in_large_album(tmp_path: Path):
    live_urls = [f"https://cdn.example/live-{i}.mp4" for i in range(35)]
    image_url = "https://cdn.example/still.jpg"
    detail = {
        "aweme_id": "7717703052615222634",
        "aweme_type": 68,
        "images": [
            *[{"video": {"play_addr": {"url_list": [url]}}} for url in live_urls],
            {"url_list": [image_url]},
        ],
    }

    async def fake_download(url, path, session, **kwargs):
        path.write_bytes(b"media")
        return True

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.get_video_detail = AsyncMock(return_value=detail)
    client.get_session = AsyncMock(return_value=MagicMock())

    with (
        patch("utils.douyin_api.resolve.DouyinAPIClient", return_value=client),
        patch(
            "utils.douyin_api.resolve.download_file",
            new=AsyncMock(side_effect=fake_download),
        ) as download,
    ):
        result = await resolve_and_download(
            "https://www.douyin.com/note/7717703052615222634",
            cookie_header="",
            tmp_dir=tmp_path,
        )

    assert [call.args[0] for call in download.await_args_list] == [
        *live_urls[:3],
        image_url,
    ]
    assert [item.kind for item in result.items] == ["video", "video", "video", "image"]
    assert result.omitted_live_count == 32


@pytest.mark.asyncio
async def test_resolve_album_downloads_images_and_live(tmp_path: Path):
    detail = {
        "aweme_id": "9988776655",
        "aweme_type": 68,
        "desc": "album unit",
        "author": {"nickname": "tester"},
        "share_info": {
            "share_url": (
                "https://www.iesdouyin.com/share/video/9988776655/"
                "?region=CN&share_sign=x"
            )
        },
        "images": [
            {"url_list": ["https://cdn.example/a.jpg"]},
            {
                "live_photo_type": 1,
                "url_list": ["https://cdn.example/cover.jpg"],
                "video": {
                    "play_addr": {"url_list": ["https://cdn.example/live.mp4"]},
                },
            },
        ],
    }
    work_dir = tmp_path / "album_owned"
    work_dir.mkdir()

    async def fake_download(url, path, session, **kwargs):
        path.write_bytes(b"payload-" + url.encode())
        return True

    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.get_video_detail = AsyncMock(return_value=detail)
    client.get_session = AsyncMock(return_value=MagicMock())
    client.BASE_URL = "https://www.douyin.com"
    client.headers = {"User-Agent": "test"}

    with (
        patch("utils.douyin_api.resolve.DouyinAPIClient", return_value=client),
        patch(
            "utils.douyin_api.resolve.download_file",
            new=AsyncMock(side_effect=fake_download),
        ),
    ):
        result = await resolve_and_download(
            "https://www.douyin.com/note/9988776655",
            cookie_header="",
            tmp_dir=work_dir,
        )

    assert result.content_type == "album"
    assert result.title == "album unit"
    assert result.share_url == "https://www.douyin.com/note/9988776655"
    assert [item.kind for item in result.items] == ["image", "video"]
    assert all(item.file_path.exists() for item in result.items)
    assert work_dir.exists()
