"""Unified push queue adapter and manual release handler for X tweet monitor."""

from __future__ import annotations

import json
import shutil
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import unquote, urlparse

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.outbound import convert_onebot_message
from shared.adapter.qq_errors import is_terminal_qq_error_text
from shared.config.service import get_config_service
from shared.config.shared_media import (
    chmod_shared_media_file,
    ensure_shared_media_dir,
)
from shared.notify.at_all import X_AT_ALL_FALLBACK
from shared.push.dispatcher import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
)
from shared.push.media import resolve_media_path, store_file
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_TWEET,
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_MISSING,
    MEDIA_STATUS_NONE,
    MEDIA_STATUS_PARTIAL_MISSING,
    PLATFORM_X,
    PLUGIN_X_MONITOR,
    PlannedTarget,
    PushEnqueueRequest,
    channel_for_target_id,
)
from utils.x_api.models import TweetItem, TweetMediaItem

from .delivery_retry import COMPLETED_TARGET, parse_resume_from
from .sender import reply_batches

if TYPE_CHECKING:
    from shared.db.models import PushQueueItem, PushQueueTarget

    from .x_monitor import XMonitor


def build_tweet_summary(tweet: TweetItem, *, limit: int = 200) -> str:
    """Build concise human-readable queue summary for an X tweet."""
    author = (tweet.name or "").strip()
    handle = (tweet.username or "").strip()
    label = f"{author} (@{handle})" if author and author != handle else f"@{handle}"
    text = " ".join((tweet.text or "").split())
    media_count = len(tweet.media_items) or len(tweet.media_urls)
    if text:
        summary = f"{label}：{text}"
    elif media_count:
        summary = f"{label} 发布了 {media_count} 项媒体推文"
    else:
        summary = f"{label} 发布了新推文"
    if len(summary) > limit:
        return summary[: limit - 1] + "…"
    return summary


def persist_tweet_media_to_push_store(
    tweet: TweetItem,
) -> tuple[list[dict[str, Any]], str, Optional[str]]:
    """Copy downloaded tweet media into durable push_media storage before temp cleanup."""
    items: list[TweetMediaItem] = list(tweet.media_items or [])
    if not items and tweet.media_urls:
        items = [TweetMediaItem(kind="image", url=u) for u in tweet.media_urls]

    if not items:
        return [], MEDIA_STATUS_NONE, None

    entries: list[dict[str, Any]] = []
    saved_count = 0
    missing_count = 0
    for item in items:
        media_ref: Optional[str] = None
        if item.file_path is not None:
            path = Path(item.file_path)
            if path.is_file() and path.stat().st_size > 0:
                try:
                    media_ref = store_file(path)
                except Exception:
                    logger.opt(exception=True).warning(
                        "持久化 X 推文 {} 媒体文件失败: {}", tweet.id, path
                    )
        if media_ref:
            saved_count += 1
            entries.append(
                {
                    "kind": item.kind,
                    "url": item.url,
                    "media_ref": media_ref,
                    "missing": False,
                }
            )
        else:
            missing_count += 1
            entries.append(
                {
                    "kind": item.kind,
                    "url": item.url,
                    "media_ref": None,
                    "missing": True,
                }
            )

    total = len(items)
    if missing_count == 0:
        return entries, MEDIA_STATUS_AVAILABLE, None
    if saved_count > 0:
        return (
            entries,
            MEDIA_STATUS_PARTIAL_MISSING,
            f"原帖 {missing_count}/{total} 项媒体未获取或已失效，放行时将按已保存正文和剩余媒体降级发送",
        )
    return (
        entries,
        MEDIA_STATUS_MISSING,
        f"原帖全部 {total} 项媒体未获取或已失效，放行时将按已保存正文与链接降级发送",
    )


def build_x_enqueue_request(
    *,
    username: str,
    tweet: TweetItem,
    enqueue_reason: str,
    targets: list[PlannedTarget],
    event_time: Optional[datetime],
    event_time_reliable: bool,
    observed_at: Optional[datetime],
    at_all_configured: bool,
    plan_fingerprint: str = "",
    base_plan_fingerprint: str = "",
    media_entries: Optional[list[dict[str, Any]]] = None,
    media_status: Optional[str] = None,
    media_note: Optional[str] = None,
) -> PushEnqueueRequest:
    """Build a PushEnqueueRequest preserving full tweet text, metadata, and media refs."""
    if media_entries is None or media_status is None:
        media_entries, media_status, media_note = persist_tweet_media_to_push_store(
            tweet
        )

    source_name = (tweet.name or "").strip() or username
    source_url = (
        tweet.url or ""
    ).strip() or f"https://x.com/{username}/status/{tweet.id}"
    payload: dict[str, Any] = {
        "snapshot_kind": "x_tweet",
        "tweet": tweet.to_snapshot_dict(),
        "media": media_entries,
        "at_all": at_all_configured,
        "plan_fingerprint": plan_fingerprint,
        "base_plan_fingerprint": base_plan_fingerprint,
    }
    return PushEnqueueRequest(
        platform=PLATFORM_X,
        source_plugin=PLUGIN_X_MONITOR,
        event_type=EVENT_TYPE_TWEET,
        source_key=str(username),
        source_name=source_name,
        event_id=str(tweet.id),
        event_time=event_time,
        event_time_reliable=bool(event_time_reliable and event_time is not None),
        observed_at=observed_at,
        enqueue_reason=enqueue_reason,
        summary=build_tweet_summary(tweet),
        source_url=source_url,
        media_status=media_status,
        media_note=media_note,
        payload=payload,
        at_all_configured=at_all_configured,
        targets=targets,
    )


def _file_uri_to_path(uri: str) -> Optional[Path]:
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return None
    parsed = urlparse(uri)
    raw_path = unquote(parsed.path or "")
    if not raw_path:
        return None
    return Path(raw_path)


def _localize_push_media_for_delivery(message: Message) -> Message:
    """Convert push_media file:// images to base64:// and stage videos in shared media dir.

    Ensures separated OneBot containers (NapCat/LLBot) can deliver queued media
    without mounting ``data/push_media`` directly.
    """
    shared_dir_cfg = ""
    try:
        shared_dir_cfg = str(
            get_config_service().get_snapshot().link_parser_shared_media_dir or ""
        ).strip()
    except Exception:
        shared_dir_cfg = ""

    localized = Message()
    for seg in message:
        file_val = seg.data.get("file") if isinstance(seg.data, dict) else None
        if seg.type == "image" and isinstance(file_val, str):
            path = _file_uri_to_path(file_val)
            if path is not None and path.is_file():
                try:
                    localized.append(MessageSegment.image(path.read_bytes()))
                    continue
                except Exception:
                    logger.opt(exception=True).warning(
                        "内联待发送 X 图片为 base64 失败，回退文件路径: {}", path
                    )
        elif seg.type == "video" and isinstance(file_val, str) and shared_dir_cfg:
            path = _file_uri_to_path(file_val)
            if path is not None and path.is_file():
                try:
                    shared_dir = ensure_shared_media_dir(shared_dir_cfg)
                    staged = shared_dir / f"push_{path.name}"
                    if (
                        not staged.is_file()
                        or staged.stat().st_size != path.stat().st_size
                    ):
                        tmp_staged = shared_dir / f".push_{path.name}.tmp"
                        shutil.copy2(path, tmp_staged)
                        tmp_staged.replace(staged)
                    chmod_shared_media_file(staged)
                    localized.append(MessageSegment.video(staged.resolve()))
                    continue
                except Exception:
                    logger.opt(exception=True).warning(
                        "拷贝待发送 X 视频到共享目录失败，回退原路径: {}", path
                    )
        localized.append(seg)
    return localized


class XPushHandler:
    """Implements PushPluginHandler for X tweet queue items."""

    def __init__(self, monitor: Optional["XMonitor"] = None) -> None:
        self._monitor = monitor

    def _active_config(self):
        if self._monitor is not None:
            return self._monitor.config
        from .config import Config

        return Config.from_service()

    def _active_sender(self):
        if self._monitor is not None and self._monitor.sender is not None:
            return self._monitor.sender
        from .sender import XSender

        return XSender(self._active_config().message_templates)

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        cfg = self._active_config()
        groups = set(cfg.x_monitor_mapping.get(source_key, []))
        users = set(cfg.x_monitor_user_mapping.get(source_key, []))
        return groups, users

    async def validate_before_release(
        self, item: "PushQueueItem"
    ) -> ReleaseValidationResult:
        """Historical X tweets remain releasable from saved snapshot even if deleted on X."""
        return ReleaseValidationResult(status="valid")

    async def prepare_message(
        self, item: "PushQueueItem", *, at_all: bool
    ) -> PreparedPushMessage:
        payload: dict[str, Any] = {}
        if item.payload_json:
            try:
                loaded = json.loads(item.payload_json)
                if isinstance(loaded, dict):
                    payload = loaded
            except json.JSONDecodeError:
                payload = {}

        sender = self._active_sender()
        tweet_data = payload.get("tweet")
        media_status: Optional[str] = None
        media_note: Optional[str] = None
        is_legacy_fallback = False

        if isinstance(tweet_data, dict):
            tweet = TweetItem.from_snapshot_dict(tweet_data)
            media_entries = payload.get("media") or []
            available_items: list[TweetMediaItem] = []
            missing_count = 0
            total_media = len(media_entries)
            for entry in media_entries:
                if not isinstance(entry, dict):
                    continue
                ref = entry.get("media_ref")
                path = resolve_media_path(ref) if isinstance(ref, str) else None
                if path is not None and path.is_file() and path.stat().st_size > 0:
                    kind = "video" if entry.get("kind") == "video" else "image"
                    available_items.append(
                        TweetMediaItem(
                            kind=kind,
                            url=str(entry.get("url") or ""),
                            file_path=path,
                        )
                    )
                else:
                    missing_count += 1
            tweet.media_items = available_items

            if total_media > 0 and missing_count > 0:
                if available_items:
                    media_status = MEDIA_STATUS_DEGRADED
                    media_note = f"历史推文 {missing_count}/{total_media} 项媒体已缺失，已按保存正文和剩余可用媒体降级发送"
                else:
                    media_status = MEDIA_STATUS_MISSING
                    media_note = f"历史推文全部 {total_media} 项媒体已缺失，已按保存正文与链接降级发送"
            elif total_media > 0:
                media_status = MEDIA_STATUS_AVAILABLE
                media_note = None

            message = _localize_push_media_for_delivery(
                sender.build_tweet_message(tweet)
            )
        else:
            # 旧版 XMonitorState.pending_* 迁移记录未保存正文：先尝试通过 X API 按 ID 补抓。
            refetched: Optional[TweetItem] = None
            if self._monitor is not None and self._monitor.client is not None:
                try:
                    refetched = await self._monitor.client.get_tweet_by_id(
                        item.event_id
                    )
                except Exception:
                    logger.opt(exception=True).warning(
                        "放行旧版 X 待重试记录 {} 时重新获取推文失败，将降级为链接提示",
                        item.event_id,
                    )
            if refetched is not None:
                from utils.x_api.download import (
                    cleanup_media_files,
                    materialize_tweet_media,
                )

                downloaded: list[Path] = []
                try:
                    if not refetched.media_items and refetched.media_urls:
                        refetched.media_items = [
                            TweetMediaItem(kind="image", url=u)
                            for u in refetched.media_urls
                        ]
                    if (
                        self._monitor is not None
                        and self._monitor.session is not None
                        and refetched.media_items
                    ):
                        media_dir = ensure_shared_media_dir(
                            get_config_service()
                            .get_snapshot()
                            .link_parser_shared_media_dir
                        )
                        downloaded = await materialize_tweet_media(
                            self._monitor.session, refetched, media_dir
                        )
                        for p in downloaded:
                            chmod_shared_media_file(p)
                    media_entries, media_status, media_note = (
                        persist_tweet_media_to_push_store(refetched)
                    )
                    durable_items: list[TweetMediaItem] = []
                    for entry in media_entries:
                        ref = entry.get("media_ref")
                        path = resolve_media_path(ref) if isinstance(ref, str) else None
                        if (
                            path is not None
                            and path.is_file()
                            and path.stat().st_size > 0
                        ):
                            kind = "video" if entry.get("kind") == "video" else "image"
                            durable_items.append(
                                TweetMediaItem(
                                    kind=kind,
                                    url=str(entry.get("url") or ""),
                                    file_path=path,
                                )
                            )
                    refetched.media_items = durable_items
                    message = _localize_push_media_for_delivery(
                        sender.build_tweet_message(refetched)
                    )
                finally:
                    cleanup_media_files(downloaded)
            else:
                url = (
                    item.source_url
                    or f"https://x.com/{item.source_key}/status/{item.event_id}"
                )
                fallback_text = f"@{item.source_key} 发布了历史推文（旧版待重试记录未保存正文）\n{url}"
                message = Message(fallback_text)
                media_status = MEDIA_STATUS_DEGRADED
                media_note = (
                    "旧版待重试记录未保存原推文正文与媒体，已按推文链接降级发送"
                )
                is_legacy_fallback = True

        batches = reply_batches(message) or ([message] if message else [])
        plan_fp = sender.plan_fingerprint(message, at_all_enabled=at_all)
        base_fp = sender.plan_fingerprint(message, at_all_enabled=False)
        at_all_fp = sender.plan_fingerprint(message, at_all_enabled=True)
        official_base_parts = len(convert_onebot_message(message))
        official_at_all_parts = (
            len(convert_onebot_message(Message(f"{X_AT_ALL_FALLBACK} ") + message))
            if at_all
            else official_base_parts
        )
        official_adds_prefix_part = official_at_all_parts > official_base_parts
        total_onebot = len(batches) + (1 if at_all else 0)
        total_official = official_at_all_parts if at_all else official_base_parts
        prefix_channels = (
            frozenset({CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ})
            if official_adds_prefix_part
            else frozenset({CHANNEL_ONEBOT})
        )

        return PreparedPushMessage(
            payload={
                "message": message,
                "batches": batches,
                "plan_fingerprint": plan_fp,
                "base_plan_fingerprint": base_fp,
                "at_all_plan_fingerprint": at_all_fp,
                "saved_plan_fingerprint": str(payload.get("plan_fingerprint") or ""),
                "saved_base_fingerprint": str(
                    payload.get("base_plan_fingerprint") or ""
                ),
                "is_legacy_fallback": is_legacy_fallback,
                "official_base_parts": max(1, official_base_parts),
            },
            media_status=media_status,
            media_note=media_note,
            total_parts_by_channel={
                CHANNEL_ONEBOT: max(1, total_onebot),
                CHANNEL_OFFICIAL_QQ: max(1, total_official),
            },
            at_all_prefix_channels=prefix_channels,
        )

    async def send_to_target(
        self,
        item: "PushQueueItem",
        prepared: PreparedPushMessage,
        target: "PushQueueTarget",
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent: Callable[[int], Awaitable[None]],
        can_send: Callable[[], bool],
    ) -> TargetSendResult:
        sender = self._active_sender()
        data = prepared.payload
        batches: list[Message] = data["batches"]
        plan_fp: str = data["plan_fingerprint"]
        base_fp: str = data["base_plan_fingerprint"]
        saved_base_fp: str = data["saved_base_fingerprint"]
        is_legacy_fallback = bool(data.get("is_legacy_fallback", False))
        ch = target.channel or channel_for_target_id(target.target_id)
        if target.target_type == "group" and at_all:
            total_parts = prepared.total_parts_by_channel.get(ch, max(1, len(batches)))
        elif ch == CHANNEL_OFFICIAL_QQ:
            total_parts = int(data.get("official_base_parts") or 1)
        else:
            total_parts = max(1, len(batches))

        # 旧版待重试记录降级为单条链接提示时，允许从 0 重发而不因旧指纹死锁。
        if is_legacy_fallback and effective_start > 0:
            effective_start = 0

        # 若目标已确认发过中途分段，需确认模板/媒体结构未变化，避免错用旧续传下标。
        if effective_start > 0:
            expected_fp = (target.plan_fingerprint or "").strip()
            allowed_fps = {
                fp
                for fp in (plan_fp, base_fp, data.get("at_all_plan_fingerprint") or "")
                if fp
            }
            if saved_base_fp and saved_base_fp == base_fp:
                # 仅关闭 @全体 引起的指纹变化已在 effective_start 对齐。
                if data["saved_plan_fingerprint"]:
                    allowed_fps.add(data["saved_plan_fingerprint"])
            if expected_fp and expected_fp not in allowed_fps:
                return TargetSendResult(
                    success=False,
                    part_progress=target.part_progress,
                    total_parts=total_parts,
                    plan_fingerprint=expected_fp,
                    error=f"发送计划或模板已变更（{expected_fp} -> {plan_fp}），为避免错位未自动沿用旧分段下标",
                    actually_attempted=False,
                )

        last_part = effective_start

        async def _on_progress(_kind: str, _tid: str, next_val: int) -> None:
            nonlocal last_part
            resolved = (
                total_parts if next_val == COMPLETED_TARGET else max(0, int(next_val))
            )
            last_part = resolved
            await on_part_sent(resolved)

        if target.target_type == "group":
            td = await sender._send_group_batches(
                target.target_id,
                batches,
                start=effective_start,
                at_all_enabled=at_all,
                expected_fingerprint="",
                actual_fingerprint=plan_fp,
                on_progress=_on_progress,
                can_send=can_send,
            )
        else:
            td = await sender._send_user_batches(
                target.target_id,
                batches,
                start=effective_start,
                expected_fingerprint="",
                actual_fingerprint=base_fp,
                on_progress=_on_progress,
                can_send=can_send,
            )

        if td.success:
            return TargetSendResult(
                success=True,
                part_progress=max(last_part, total_parts),
                total_parts=total_parts,
                plan_fingerprint=plan_fp if target.target_type == "group" else base_fp,
            )

        err_raw = str(td.error or "")
        resume = parse_resume_from(err_raw)
        clean_err = (
            err_raw.split(":", 2)[-1] if err_raw.startswith("resume_from:") else err_raw
        )
        terminal = is_terminal_qq_error_text(clean_err)
        cancelled = "推送已取消" in clean_err or "目标已取消" in clean_err
        return TargetSendResult(
            success=False,
            terminal_rejected=terminal,
            part_progress=max(last_part, resume)
            if max(last_part, resume) > effective_start
            else None,
            total_parts=total_parts,
            plan_fingerprint=plan_fp if target.target_type == "group" else base_fp,
            error=clean_err or err_raw,
            actually_attempted=not cancelled,
        )
