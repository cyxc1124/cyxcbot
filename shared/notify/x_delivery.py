"""X 旧名单中的回执标记和 v2 分段计划，供发送和历史恢复共同使用。"""

from hashlib import sha256
from typing import List

from nonebot.adapters.onebot.v11.message import Message

from shared.adapter.ids import normalize_target_id

# -1 只说明老版本停止重试。-2 已由旧交接流程占用。
COMPLETED_TARGET = -1
QUEUED_TARGET = -2
CONFIRMED_TARGET = -3
REJECTED_TARGET = -4
UNKNOWN_TARGET = -5
ROSTER_PREFIX = "roster:"
MAX_MEDIA_PER_MESSAGE = 10


def pending_offsets(entries: list[tuple[str, int]]) -> dict[str, int]:
    """同一收件人的别名不能把停止决定覆盖成待发送。"""
    offsets: dict[str, int] = {}
    for raw, value in entries:
        name = normalize_target_id(raw)
        pair = (offsets.get(name, 0), int(value))
        for stop in (CONFIRMED_TARGET, QUEUED_TARGET, REJECTED_TARGET):
            if stop in pair:
                offsets[name] = stop
                break
        else:
            offsets[name] = min(pair) if min(pair) < 0 else max(pair)
    return offsets


def batch_plan_fingerprint(batch_kinds: list[str], *, at_all: bool = False) -> str:
    """Stable fingerprint from per-batch kind strings (e.g. ``tti``, ``v``)."""
    parts: list[str] = []
    if at_all:
        parts.append("a")
    for kind in batch_kinds:
        parts.append(str(kind or "e"))
    return "|".join(parts)


def plan_fingerprint(batches: List[Message], *, at_all_enabled: bool) -> str:
    legacy = batch_plan_fingerprint([_batch_kind_key(batch) for batch in batches])
    return "v2:" + sha256(f"{at_all_enabled}:{legacy}".encode()).hexdigest()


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


def _text_image_batches(non_video: Message) -> list[Message]:
    """文字 + 图片可同条（对齐抖音图集）；图片过多再拆。"""
    if not non_video:
        return []
    image_count = sum(1 for seg in non_video if seg.type == "image")
    if image_count <= MAX_MEDIA_PER_MESSAGE:
        return [non_video]

    images = Message([seg for seg in non_video if seg.type == "image"])
    caption = Message([seg for seg in non_video if seg.type != "image"])
    chunks = _chunk_media(images)
    if not caption:
        return chunks
    first_image = next(
        (i for i, seg in enumerate(non_video) if seg.type == "image"), None
    )
    first_caption = next(
        (i for i, seg in enumerate(non_video) if seg.type != "image"), None
    )
    if (
        first_caption is not None
        and first_image is not None
        and first_caption < first_image
    ):
        return [caption, *chunks]
    return [*chunks, caption]


def reply_batches(message: Message) -> list[Message]:
    """对齐抖音：视频必须单独发；文字与图片可同条。

    单次扫描保序：遇到视频先冲刷已有文字/图，再发该视频批，避免
    ``video, image, video`` 被重排成 ``video, video, image``。
    """
    if not message:
        return []

    batches: list[Message] = []
    pending = Message()

    def flush_pending() -> None:
        nonlocal pending
        if pending:
            batches.extend(_text_image_batches(pending))
            pending = Message()

    for seg in message:
        if seg.type == "video":
            flush_pending()
            batches.append(Message([seg]))
            continue
        if seg.type == "text" and not str(seg.data.get("text", "")).strip():
            continue
        pending.append(seg)
    flush_pending()
    return batches


def _batch_kind_key(batch: Message) -> str:
    kinds: list[str] = []
    for seg in batch:
        if seg.type == "video":
            kinds.append("v")
        elif seg.type == "image":
            kinds.append("i")
        elif seg.type == "text":
            kinds.append("t")
        else:
            kinds.append("x")
    return "".join(kinds) or "e"
