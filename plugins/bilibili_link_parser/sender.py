"""链接解析结果消息构建。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Union

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.config.message_templates import LinkMessageTemplates
from shared.notify.message_template import build_message_from_template
from utils.bilibili_api import DynamicItem, RoomInfo, UserInfo, VideoInfo
from utils.bilibili_api.live_models import LiveStatus

SegmentPart = Union[MessageSegment, str]

# QQ / NapCat：同条消息里 video 段常吞掉后续文字；图集（纯 image）可混排。
_MEDIA_SEG_TYPES = frozenset({"video", "image"})
MAX_MEDIA_PER_MESSAGE = 10


def _format_live_status(room: RoomInfo) -> str:
    if room.live_status == LiveStatus.LIVE:
        return "直播中"
    if room.live_status == LiveStatus.ROUND:
        return "轮播中"
    return "未开播"


def _format_live_start_time(room: RoomInfo) -> str:
    if room.live_status != LiveStatus.LIVE or room.live_start_time <= 0:
        return "—"
    return datetime.fromtimestamp(room.live_start_time).strftime("%Y-%m-%d %H:%M:%S")


def _cover_parts(cover_url: str | None) -> Iterable[SegmentPart]:
    if not cover_url:
        return []
    try:
        return [MessageSegment.image(cover_url)]
    except Exception as exc:
        logger.warning("添加封面失败: {}", type(exc).__name__)
        return []


def _video_parts(file_path: Path | None) -> Iterable[SegmentPart]:
    if not file_path or not file_path.exists():
        return []
    try:
        if file_path.stat().st_size <= 0:
            logger.warning("B 站视频文件为空")
            return []
        # 传 Path → file://；协议端须与 bot 同路径可见（NAS / 共享目录）。
        # 不再 read_bytes → base64://，避免反向 WS 大包超时与内存峰值。
        return [MessageSegment.video(file_path.resolve())]
    except Exception as exc:
        logger.warning("添加 B 站视频段失败: {}", type(exc).__name__)
        return []


def _dynamic_cover_parts(
    dynamic: DynamicItem,
    *,
    screenshot_image: bytes | None = None,
    include_dynamic_media: bool = False,
) -> Iterable[SegmentPart]:
    """与动态监控一致：优先网页截图，失败或未启用时降级为 API 图片。"""
    if include_dynamic_media:
        parts: list[SegmentPart] = []
        if dynamic.body_text:
            parts.append(f"{dynamic.body_text}\n")
        for image_url in dynamic.images:
            try:
                parts.append(MessageSegment.image(image_url))
            except Exception as exc:
                logger.warning("添加动态图片失败: {}", type(exc).__name__)
        return parts
    if screenshot_image:
        try:
            return [MessageSegment.image(screenshot_image)]
        except Exception as exc:
            logger.warning("添加动态截图失败: {}", type(exc).__name__)
    return _cover_parts(dynamic.images[0] if dynamic.images else None)


def build_video_link_message(
    video: VideoInfo,
    templates: Optional[LinkMessageTemplates] = None,
    *,
    video_path: Path | None = None,
) -> Message:
    """严格按模板顺序构建视频链接解析消息。

    ``{cover}`` 始终按模板展开；开启发送视频时附带 ``video_path``。
    若自定义模板未含 ``{video}`` 仍会前置视频段。发送时由 ``reply_batches``
    把 video 与封面/文案拆开，避免同条混排被 QQ 吞掉。
    """
    tpl = templates or LinkMessageTemplates()
    page_title = ""
    if video.page is not None and len(video.pages) > 1:
        page_title = f"P{video.page} {video.pages[video.page - 1].part}"
    text_variables = {
        "title": (video.title or "暂无标题")
        + (f"\n{page_title}" if page_title else ""),
        "author": video.author_name or "未知",
        "pub_date": video.format_pub_date(),
        "url": video.get_video_url(),
        "bvid": video.bvid or "",
        "aid": str(video.aid) if video.aid else "",
    }
    message = build_message_from_template(
        tpl.video,
        text_variables,
        {
            "cover": lambda: _cover_parts(video.cover),
            "video": lambda: _video_parts(video_path),
        },
    )
    if page_title and "{title}" not in tpl.video:
        message.append(MessageSegment.text(f"\n{page_title}"))
    if video_path and not any(seg.type == "video" for seg in message):
        prepend = Message()
        for part in _video_parts(video_path):
            if isinstance(part, MessageSegment):
                prepend.append(part)
            else:
                prepend.append(MessageSegment.text(str(part)))
        if prepend:
            return prepend + message
    return message


def build_video_page_menu(video: VideoInfo) -> Message:
    title = " ".join(video.title.split())[:160] or "暂无标题"
    lines = [f"《{title}》共 {len(video.pages)} P：", ""]
    lines.extend(
        f"P{page.page} {' '.join(page.part.split())[:80] or '未命名'}"
        for page in video.pages[:10]
    )
    if len(video.pages) > 10:
        lines.append(f"其余 {len(video.pages) - 10} P 未展开，仍可回复对应序号。")
    lines.append(f"\n请在 5 分钟内回复 1～{len(video.pages)} 之间的数字，选择分 P。")
    return Message(MessageSegment.text("\n".join(lines)))


def build_live_link_message(
    room: RoomInfo,
    user_info: UserInfo | None = None,
    templates: Optional[LinkMessageTemplates] = None,
) -> Message:
    """严格按模板顺序构建直播间链接解析消息。"""
    tpl = templates or LinkMessageTemplates()
    streamer_name = user_info.name if user_info and user_info.name else "未知"
    text_variables = {
        "title": room.title or "暂无标题",
        "streamer_name": streamer_name,
        "status": _format_live_status(room),
        "live_start_time": _format_live_start_time(room),
        "area": room.area_name or "",
        "url": room.get_live_url(),
        "room_id": str(room.room_id),
    }
    return build_message_from_template(
        tpl.live,
        text_variables,
        {"cover": lambda: _cover_parts(room.cover)},
    )


def build_dynamic_link_message(
    dynamic: DynamicItem,
    templates: Optional[LinkMessageTemplates] = None,
    *,
    screenshot_image: bytes | None = None,
    include_dynamic_media: bool = False,
) -> Message:
    """复用视频链接模板构建动态/opus 链接解析消息。"""
    tpl = templates or LinkMessageTemplates()
    title = (
        dynamic.title or dynamic.body_text or dynamic.get_type_description()
    ).strip()
    if len(title) > 100:
        title = f"{title[:100]}…"
    text_variables = {
        "title": title or "暂无标题",
        "author": dynamic.name or "未知",
        "pub_date": dynamic.format_beijing_time(),
        "url": dynamic.url or f"https://www.bilibili.com/opus/{dynamic.id}",
        "bvid": "",
        "aid": "",
    }
    return build_message_from_template(
        tpl.video,
        text_variables,
        {
            "cover": lambda: _dynamic_cover_parts(
                dynamic,
                screenshot_image=screenshot_image,
                include_dynamic_media=include_dynamic_media,
            ),
            "video": lambda: [],
        },
    )


def split_media_and_caption(message: Message) -> tuple[Message, Message]:
    """Split into (media, caption). Caption may be empty Message."""
    media = Message()
    caption = Message()
    for seg in message:
        if seg.type in _MEDIA_SEG_TYPES:
            media.append(seg)
        elif seg.type == "text" and not str(seg.data.get("text", "")).strip():
            continue
        else:
            caption.append(seg)
    return media, caption


def official_reply_message(message: Message, remaining: int) -> Message:
    """保留一条文案预算，超出官方群/C2C 次数的媒体提示用户查看原内容。"""
    if remaining <= 0:
        return Message()
    media, text = split_media_and_caption(message)
    caption = text.extract_plain_text()
    limit = remaining - 1 if caption or len(media) > remaining else remaining
    omitted = max(0, len(media) - limit)
    if omitted:
        caption = (
            f"官方 Bot 回复次数有限，另有 {omitted} 项媒体请查看原链接。\n{caption}"
        )
    parts = list(media[:limit])
    if caption.strip():
        parts.append(MessageSegment.text(caption))
    return Message(parts)


def _chunk_media(media: Message, *, size: int = MAX_MEDIA_PER_MESSAGE) -> list[Message]:
    chunks: list[Message] = []
    current = Message()
    count = 0
    for seg in media:
        if count >= size:
            chunks.append(current)
            current = Message()
            count = 0
        current.append(seg)
        count += 1
    if current:
        chunks.append(current)
    return chunks


def reply_batches(message: Message) -> list[Message]:
    """Split for QQ limits: video 单独一条；封面图可与文案同条；图片过多再拆批。"""
    if not message:
        return []
    media, caption = split_media_and_caption(message)
    if not media:
        return [caption] if caption else []

    videos = Message()
    images = Message()
    for seg in media:
        if seg.type == "video":
            videos.append(seg)
        else:
            images.append(seg)

    batches: list[Message] = []
    # 每个 video 单独一条，避免与 image/text 混排被 QQ 吞掉
    for seg in videos:
        batches.append(Message([seg]))

    image_chunks = _chunk_media(images)
    if (
        len(image_chunks) == 1
        and caption
        and len(image_chunks[0]) <= MAX_MEDIA_PER_MESSAGE
    ):
        combined = Message()
        for seg in image_chunks[0]:
            combined.append(seg)
        for seg in caption:
            combined.append(seg)
        batches.append(combined)
        return batches

    batches.extend(image_chunks)
    if caption:
        batches.append(caption)
    return batches
