"""Tests for douyin_link_parser message builders."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SENDER_PATH = _ROOT / "plugins" / "douyin_link_parser" / "sender.py"
_spec = importlib.util.spec_from_file_location(
    "douyin_link_parser_sender", _SENDER_PATH
)
assert _spec and _spec.loader
_sender = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_sender)


def test_video_parts_uses_file_uri_not_base64(tmp_path: Path):
    video = tmp_path / "clip.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42fake"
    video.write_bytes(payload)

    parts = list(_sender._video_parts(video))
    assert len(parts) == 1
    seg = parts[0]
    assert seg.type == "video"
    file_val = str(seg.data["file"])
    assert file_val.startswith("file://"), file_val
    assert "base64://" not in file_val
    assert str(video.resolve()) in file_val


def test_video_parts_missing_or_empty(tmp_path: Path):
    assert list(_sender._video_parts(tmp_path / "missing.mp4")) == []
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    assert list(_sender._video_parts(empty)) == []


def test_max_bytes_matches_llbot_raw_file_ceiling():
    from utils.douyin_api.download import DEFAULT_MAX_BYTES

    # file:// 直读，上限对齐 LuckyLilliaBot SendElement.video 原始文件硬顶。
    assert DEFAULT_MAX_BYTES == 1024 * 1024 * 1024


def test_douyin_link_message_escapes_cq_in_title_and_author(tmp_path: Path):
    from utils.douyin_api.resolve import DouyinVideoResult

    video = tmp_path / "1.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    result = DouyinVideoResult(
        aweme_id="1",
        title="[CQ:at,qq=all] owned",
        author="[CQ:image,file=http://127.0.0.1/x]",
        share_url="https://www.douyin.com/video/1",
        file_path=video,
        detail={},
    )
    message = _sender.build_douyin_link_message(result)
    text_parts = [seg for seg in message if seg.type == "text"]
    assert text_parts
    serialized = str(message)
    assert "[CQ:at" not in serialized
    assert "&#91;CQ:at,qq=all&#93;" in serialized
    assert "&#91;CQ:image,file=http://127.0.0.1/x&#93;" in serialized
    assert any(seg.type == "video" for seg in message)


def test_album_message_emits_images_and_live_video(tmp_path: Path):
    from utils.douyin_api.resolve import DouyinMediaItem, DouyinVideoResult

    img = tmp_path / "0.jpg"
    live = tmp_path / "1.mp4"
    img.write_bytes(b"\xff\xd8\xfffakejpg")
    live.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    result = DouyinVideoResult(
        aweme_id="2",
        title="album",
        author="a",
        share_url="https://www.douyin.com/note/2",
        file_path=img,
        detail={},
        content_type="album",
        items=[
            DouyinMediaItem(kind="image", file_path=img),
            DouyinMediaItem(kind="video", file_path=live),
        ],
    )
    message = _sender.build_douyin_link_message(result)
    types = [seg.type for seg in message if seg.type in {"image", "video", "text"}]
    assert types.count("image") == 1
    assert types.count("video") == 1
    assert any(seg.type == "text" for seg in message)


def test_reply_batches_splits_video_caption(tmp_path: Path):
    from utils.douyin_api.resolve import DouyinVideoResult

    video = tmp_path / "1.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    result = DouyinVideoResult(
        aweme_id="1",
        title="hello",
        author="bob",
        share_url="https://www.douyin.com/video/1",
        file_path=video,
        detail={},
    )
    message = _sender.build_douyin_link_message(result)
    batches = _sender.reply_batches(message)
    assert len(batches) == 2
    assert all(seg.type == "video" for seg in batches[0])
    assert any(seg.type == "text" for seg in batches[1])
    assert "标题：hello" in str(batches[1])
    assert "作者：bob" in str(batches[1])


def test_reply_batches_sends_live_clips_individually_and_links_to_rest(tmp_path: Path):
    from shared.config.message_templates import DouyinLinkMessageTemplates
    from utils.douyin_api.resolve import DouyinMediaItem, DouyinVideoResult

    items: list[DouyinMediaItem] = []
    for index, kind in enumerate(("video", "image", "video", "video")):
        path = tmp_path / f"{index}.{('mp4' if kind == 'video' else 'jpg')}"
        path.write_bytes(b"media")
        items.append(DouyinMediaItem(kind=kind, file_path=path))
    result = DouyinVideoResult(
        aweme_id="7717703052615222634",
        title="Live 图集",
        author="tester",
        share_url="https://www.douyin.com/note/7717703052615222634",
        file_path=items[0].file_path,
        detail={},
        content_type="album",
        items=items,
        omitted_live_count=32,
    )
    message = _sender.build_douyin_link_message(
        result, DouyinLinkMessageTemplates(video="{video}{title}{video}")
    )
    batches = _sender.reply_batches(message)

    assert [[seg.type for seg in batch] for batch in batches] == [
        ["video"],
        ["image"],
        ["video"],
        ["video"],
        ["text", "text"],
    ]
    caption = batches[-1].extract_plain_text()
    assert "另有 32 段实况" in caption
    assert result.share_url in caption


def test_reply_batches_keeps_image_album_as_one(tmp_path: Path):
    from utils.douyin_api.resolve import DouyinMediaItem, DouyinVideoResult

    img = tmp_path / "0.jpg"
    img.write_bytes(b"\xff\xd8\xfffakejpg")
    result = DouyinVideoResult(
        aweme_id="3",
        title="pics",
        author="a",
        share_url="https://www.douyin.com/note/3",
        file_path=img,
        detail={},
        content_type="album",
        items=[DouyinMediaItem(kind="image", file_path=img)],
    )
    message = _sender.build_douyin_link_message(result)
    batches = _sender.reply_batches(message)
    assert len(batches) == 1
    assert any(seg.type == "image" for seg in batches[0])
    assert any(seg.type == "text" for seg in batches[0])


def test_reply_batches_chunks_large_image_album(tmp_path: Path):
    from utils.douyin_api.resolve import DouyinMediaItem, DouyinVideoResult

    items: list[DouyinMediaItem] = []
    for i in range(26):
        path = tmp_path / f"{i}.jpg"
        path.write_bytes(b"\xff\xd8\xff" + bytes([i]))
        items.append(DouyinMediaItem(kind="image", file_path=path))
    result = DouyinVideoResult(
        aweme_id="4",
        title="big",
        author="a",
        share_url="https://www.douyin.com/note/4",
        file_path=items[0].file_path,
        detail={},
        content_type="album",
        items=items,
    )
    batches = _sender.reply_batches(_sender.build_douyin_link_message(result))
    media_batches = [b for b in batches if any(seg.type == "image" for seg in b)]
    caption_batches = [b for b in batches if all(seg.type == "text" for seg in b)]
    assert len(media_batches) == 3  # 10 + 10 + 6
    assert sum(sum(1 for seg in b if seg.type == "image") for b in media_batches) == 26
    assert all(
        sum(1 for seg in b if seg.type == "image") <= _sender.MAX_MEDIA_PER_MESSAGE
        for b in media_batches
    )
    assert len(caption_batches) == 1
    assert "标题：big" in str(caption_batches[0])
