"""X 旧名单中的回执标记和 v2 分段计划，供发送和历史恢复共同使用。"""

import json
import re
from base64 import urlsafe_b64encode
from collections.abc import Callable, Iterable
from hashlib import file_digest, sha256
from pathlib import Path
from typing import TYPE_CHECKING, List, NamedTuple

from nonebot.adapters.onebot.v11.message import Message, MessageSegment

from shared.adapter.ids import normalize_target_id
from shared.notify.message_template import build_message_from_template

if TYPE_CHECKING:
    from utils.x_api.models import TweetItem

# -1 只说明老版本停止重试。-2 已由旧交接流程占用。
COMPLETED_TARGET = -1
QUEUED_TARGET = -2
CONFIRMED_TARGET = -3
REJECTED_TARGET = -4
UNKNOWN_TARGET = -5
ROSTER_PREFIX = "roster:"
MAX_MEDIA_PER_MESSAGE = 10


def render_tweet(
    tweet: TweetItem,
    template: str,
    media: Callable[[], Iterable[MessageSegment | str]],
) -> Message:
    """发送与带模板的历史导入使用同一套占位符及分段规则。"""
    return build_message_from_template(
        template,
        {
            "name": tweet.name or tweet.username,
            "username": tweet.username,
            "time": tweet.format_time(),
            "text": tweet.text or "",
            "url": tweet.url,
            "tweet_id": str(tweet.id),
        },
        {"media": media},
    )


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


def layout_fingerprint(batches: List[Message], *, at_all_enabled: bool) -> str:
    legacy = batch_plan_fingerprint([_batch_kind_key(batch) for batch in batches])
    return "v2:" + sha256(f"{at_all_enabled}:{legacy}".encode()).hexdigest()


class SavedPlan(NamedTuple):
    layout: str
    at_all: bool | None
    body: str


def saved_plan(fingerprint: str) -> SavedPlan:
    match = re.fullmatch(r"(v2:[0-9a-f]{64}):([01]):([a-zA-Z0-9_-]{43}=)", fingerprint)
    if not match:
        return SavedPlan(fingerprint, None, "")
    layout, prefix, body = match.groups()
    return SavedPlan(layout, prefix == "1", body)


def retry_offsets(
    entries: list[tuple[str, int]],
    previous: SavedPlan,
    current: SavedPlan,
    *,
    group: bool,
    configured: list[str] | None = None,
) -> dict[str, int]:
    """按当前名单和正文核对旧证据。退订只撤销可发进度，止发保留到该推文结束。"""
    offsets = pending_offsets(entries)
    compatible = previous == current or (
        not group and current.body and previous.body == current.body
    )
    active: dict[str, list[str]] = {}
    for target in configured or ():
        active.setdefault(normalize_target_id(target), []).append(target)
    result = {}
    for name, value in offsets.items():
        removed = configured is not None and name not in active
        if removed and value >= 0:
            continue
        if removed or not compatible:
            if value == CONFIRMED_TARGET:
                value = COMPLETED_TARGET
            elif value < UNKNOWN_TARGET:
                value = UNKNOWN_TARGET
            elif value > 0:
                value = 0
        for target in active.get(name, [name]):
            result[target] = value
    return result


def plan_fingerprint(batches: List[Message], *, at_all_enabled: bool) -> str:
    """保留 v2 布局，追加群提醒开关与不含提醒的正文摘要，合计小于 128 字符。"""
    layout = layout_fingerprint(batches, at_all_enabled=at_all_enabled)
    parts = []
    for batch in batches:
        segments = []
        for segment in batch:
            data = segment.data
            file = data.get("file")
            if segment.type in ("image", "video") and str(file).startswith("file:"):
                # X 重试下载使用随机文件名。同一文件名也可能已换成另一份内容。
                with Path.from_uri(str(file)).open("rb") as source:
                    digest = file_digest(source, "sha256").hexdigest()
                data = {**data, "file": {"sha256": digest}}
            segments.append((segment.type, data))
        parts.append(segments)
    encoded = json.dumps(
        parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    body = urlsafe_b64encode(sha256(encoded.encode()).digest()).decode()
    return f"{layout}:{int(at_all_enabled)}:{body}"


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
