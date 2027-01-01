"""X 推文消息发送模块。"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Union

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.bots import iter_onebot_bots as iter_onebot_bots
from shared.adapter.bots import messaging_bots
from shared.adapter.ids import is_numeric_qq_id
from shared.adapter.outbound import (
    DeliveryInterrupted,
    OneBotDeliveryUncertainError,
    RequireReceipt,
    convert_onebot_message,
    send_group,
    send_user,
)
from shared.adapter.qq_errors import LoggedQQApiError, QQDeliveryUncertainError
from shared.config.message_templates import XMessageTemplates
from shared.notify.at_all import X_AT_ALL_FALLBACK
from shared.notify.delivery import (
    DeliveryCancelledError,
    DeliveryProgressCallback,
    DeliveryResult,
    TargetDelivery,
    delivery_error_summary,
    empty_delivery_result,
)
from shared.notify.x_delivery import (
    CONFIRMED_TARGET,
    REJECTED_TARGET,
    UNKNOWN_TARGET,
    layout_fingerprint,
    render_tweet,
    reply_batches,
    saved_plan,
)
from shared.notify.x_delivery import (
    plan_fingerprint as _plan_fingerprint,
)
from utils.x_api import TweetItem
from utils.x_api.models import TweetMediaItem

from .delivery_retry import (
    normalize_batch_start,
    stopped_target,
)

SegmentPart = Union[MessageSegment, str]


def _matches_batch_plan(guard, start: int, bodies: int, prefix: bool) -> bool:
    # An X reminder occupies its own packet. It must never consume body:0.
    if not hasattr(guard, "next_part"):
        return True
    return (
        guard.next_part == start
        and guard.at_all == guard.prefix == prefix
        and guard.total == bodies + int(prefix)
        and bodies > 0
    )


async def _resume_fingerprint(
    batches: list[Message], at_all_enabled: bool, expected: str
) -> str:
    if saved_plan(expected).body:
        return await asyncio.to_thread(
            _plan_fingerprint, batches, at_all_enabled=at_all_enabled
        )
    return layout_fingerprint(batches, at_all_enabled=at_all_enabled)


async def _save_interrupted(
    exc: DeliveryInterrupted,
    progress: DeliveryProgressCallback | None,
    kind: str,
    target: str,
    sent: int,
    total: int,
) -> None:
    if progress is None:
        return
    if exc.outcome == "sent" and is_numeric_qq_id(target):
        # OneBot 每次提交一个批次。官方 QQ 的成功段已经由 on_part_sent 保存。
        marker = CONFIRMED_TARGET if sent + 1 == total else sent + 1
    elif exc.outcome == "uncertain":
        marker = UNKNOWN_TARGET - sent
    elif exc.outcome == "rejected":
        marker = REJECTED_TARGET
    else:
        return
    await progress(kind, target, marker)


class XSender:
    """X 推文发送器；进度回调以 CONFIRMED_TARGET 标记整个目标已完成。"""

    def __init__(self, templates: Optional[XMessageTemplates] = None):
        self.templates = templates or XMessageTemplates()

    def build_tweet_message(self, tweet: TweetItem) -> Message:
        """严格按模板顺序构建推文推送消息。

        媒体须已下载到本地（file_path）；远程 URL 交给 OneBot 直连常因无代理失败。
        """
        return render_tweet(tweet, self.templates.push, lambda: _media_parts(tweet))

    def plan_fingerprint(
        self,
        message: Message,
        *,
        at_all_enabled: bool = False,
    ) -> str:
        batches = reply_batches(message) or ([message] if message else [])
        return _plan_fingerprint(batches, at_all_enabled=at_all_enabled)

    async def send_to_groups(
        self,
        message: Message,
        group_ids: List[str],
        *,
        at_all_enabled: bool = False,
        start_by_target: Optional[Dict[str, int]] = None,
        expected_fingerprint: str = "",
        on_progress: DeliveryProgressCallback | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
    ) -> DeliveryResult:
        if not group_ids:
            return empty_delivery_result()

        batches = reply_batches(message)
        if not batches:
            return DeliveryResult(
                [
                    TargetDelivery("group", name, False, "没有可发送的推文正文")
                    for name in group_ids
                ]
            )
        expected_fp = (expected_fingerprint or "").strip()
        plan_fp = await _resume_fingerprint(batches, at_all_enabled, expected_fp)

        starts = start_by_target or {}
        if not messaging_bots():
            return DeliveryResult(
                targets=[
                    TargetDelivery(
                        "group",
                        group_id,
                        False,
                        f"resume_from:{max(0, int(starts.get(group_id, 0) or 0))}:"
                        f"没有可用的机器人实例",
                    )
                    for group_id in group_ids
                ]
            )

        targets: List[TargetDelivery] = []
        for group_id in group_ids:
            if is_target_active is not None and not is_target_active("group", group_id):
                continue
            start = max(0, int(starts.get(group_id, 0) or 0))
            result = await self._send_group_batches(
                group_id,
                batches,
                start=start,
                at_all_enabled=at_all_enabled,
                expected_fingerprint=expected_fp,
                actual_fingerprint=plan_fp,
                on_progress=on_progress,
                can_send=RequireReceipt(
                    lambda target=group_id: is_target_active("group", target)
                )
                if is_target_active is not None
                else RequireReceipt(None),
            )
            if not result.success and on_progress is not None:
                evidence = stopped_target(result.error)
                if evidence is not None:
                    await on_progress(result.target_type, result.target_id, evidence)
            targets.append(result)
        return DeliveryResult(targets=targets)

    async def _send_group_batches(
        self,
        group_id: str,
        batches: List[Message],
        *,
        start: int = 0,
        at_all_enabled: bool = False,
        expected_fingerprint: str = "",
        actual_fingerprint: str = "",
        on_progress: DeliveryProgressCallback | None = None,
        can_send: Callable[[], bool] | None = None,
    ) -> TargetDelivery:
        if is_numeric_qq_id(group_id) and not _matches_batch_plan(
            can_send, start, len(batches), at_all_enabled
        ):
            return TargetDelivery(
                "group", group_id, False, "分段或群提醒与批准计划不符"
            )
        managed_qq = not is_numeric_qq_id(group_id) and hasattr(can_send, "next_part")
        prefix = f"{X_AT_ALL_FALLBACK} " if at_all_enabled and not managed_qq else ""
        prepared = [Message(prefix), *batches] if prefix else batches
        if not is_numeric_qq_id(group_id):
            return await self._send_official_batches(
                group_id,
                "group",
                prepared,
                gateway_prefix=managed_qq and at_all_enabled,
                text_prefix=prefix,
                start=start,
                expected_fingerprint=expected_fingerprint,
                actual_fingerprint=actual_fingerprint,
                on_progress=on_progress,
                can_send=can_send,
            )
        ok, start, stale_error = normalize_batch_start(
            start,
            len(prepared),
            expected_fingerprint=expected_fingerprint,
            actual_fingerprint=actual_fingerprint,
        )
        if not ok:
            logger.warning(
                "群组 {} 续传计划失效（{}），保留 pending 待重试",
                group_id,
                stale_error,
            )
            return TargetDelivery("group", group_id, False, stale_error)
        sent = start
        try:
            for index in range(start, len(prepared)):
                if at_all_enabled and index == 0:
                    # 提醒独占一个批次。由发送该批次的账号查角色，续发正文无需再查。
                    await send_group(
                        group_id,
                        prepared[index],
                        at_all=True,
                        at_all_fallback=X_AT_ALL_FALLBACK,
                        reminder_only=True,
                        can_send=can_send,
                    )
                else:
                    await send_group(group_id, prepared[index], can_send=can_send)
                sent = index + 1
                if on_progress is not None:
                    await on_progress(
                        "group",
                        group_id,
                        CONFIRMED_TARGET if sent == len(prepared) else sent,
                    )
            logger.info("X 推文消息已发送到群组 {}", group_id)
            return TargetDelivery("group", group_id, True)
        except DeliveryInterrupted as exc:
            await _save_interrupted(
                exc, on_progress, "group", group_id, sent, len(prepared)
            )
            raise
        except (
            LoggedQQApiError,
            QQDeliveryUncertainError,
            OneBotDeliveryUncertainError,
            DeliveryCancelledError,
        ) as exc:
            return TargetDelivery("group", group_id, False, f"resume_from:{sent}:{exc}")
        except Exception as exc:
            reason = delivery_error_summary(exc)
            logger.error(
                "发送消息到群组 {} 失败（已发 {}/{}）：{}",
                group_id,
                sent,
                len(prepared),
                reason,
            )
            return TargetDelivery(
                "group", group_id, False, f"resume_from:{sent}:{reason}"
            )

    async def send_to_users(
        self,
        message: Message,
        user_ids: List[str],
        *,
        start_by_target: Optional[Dict[str, int]] = None,
        expected_fingerprint: str = "",
        at_all_enabled: bool = False,
        on_progress: DeliveryProgressCallback | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
    ) -> DeliveryResult:
        if not user_ids:
            return empty_delivery_result()

        batches = reply_batches(message)
        if not batches:
            return DeliveryResult(
                [
                    TargetDelivery("user", name, False, "没有可发送的推文正文")
                    for name in user_ids
                ]
            )
        expected_fp = (expected_fingerprint or "").strip()
        plan_fp = await _resume_fingerprint(batches, at_all_enabled, expected_fp)

        starts = start_by_target or {}
        if not messaging_bots():
            return DeliveryResult(
                targets=[
                    TargetDelivery(
                        "user",
                        user_id,
                        False,
                        f"resume_from:{max(0, int(starts.get(user_id, 0) or 0))}:"
                        f"没有可用的机器人实例",
                    )
                    for user_id in user_ids
                ]
            )

        targets: List[TargetDelivery] = []
        for user_id in user_ids:
            if is_target_active is not None and not is_target_active("user", user_id):
                continue
            start = max(0, int(starts.get(user_id, 0) or 0))
            result = await self._send_user_batches(
                user_id,
                batches,
                start=start,
                expected_fingerprint=expected_fp,
                actual_fingerprint=plan_fp,
                on_progress=on_progress,
                can_send=RequireReceipt(
                    lambda target=user_id: is_target_active("user", target)
                )
                if is_target_active is not None
                else RequireReceipt(None),
            )
            if not result.success and on_progress is not None:
                evidence = stopped_target(result.error)
                if evidence is not None:
                    await on_progress(result.target_type, result.target_id, evidence)
            targets.append(result)
        return DeliveryResult(targets=targets)

    async def _send_user_batches(
        self,
        user_id: str,
        batches: List[Message],
        *,
        start: int = 0,
        expected_fingerprint: str = "",
        actual_fingerprint: str = "",
        on_progress: DeliveryProgressCallback | None = None,
        can_send: Callable[[], bool] | None = None,
    ) -> TargetDelivery:
        if not is_numeric_qq_id(user_id):
            return await self._send_official_batches(
                user_id,
                "user",
                batches,
                start=start,
                expected_fingerprint=expected_fingerprint,
                actual_fingerprint=actual_fingerprint,
                on_progress=on_progress,
                can_send=can_send,
            )
        if not _matches_batch_plan(can_send, start, len(batches), False):
            return TargetDelivery("user", user_id, False, "分段与批准计划不符")
        ok, start, stale_error = normalize_batch_start(
            start,
            len(batches),
            expected_fingerprint=expected_fingerprint,
            actual_fingerprint=actual_fingerprint,
        )
        if not ok:
            logger.warning(
                "好友 {} 续传计划失效（{}），保留 pending 待重试",
                user_id,
                stale_error,
            )
            return TargetDelivery("user", user_id, False, stale_error)
        sent = start
        try:
            for index in range(start, len(batches)):
                await send_user(user_id, batches[index], can_send=can_send)
                sent = index + 1
                if on_progress is not None:
                    await on_progress(
                        "user",
                        user_id,
                        CONFIRMED_TARGET if sent == len(batches) else sent,
                    )
            logger.info("X 推文消息已发送到好友 {}", user_id)
            return TargetDelivery("user", user_id, True)
        except DeliveryInterrupted as exc:
            await _save_interrupted(
                exc, on_progress, "user", user_id, sent, len(batches)
            )
            raise
        except (
            LoggedQQApiError,
            QQDeliveryUncertainError,
            OneBotDeliveryUncertainError,
            DeliveryCancelledError,
        ) as exc:
            return TargetDelivery("user", user_id, False, f"resume_from:{sent}:{exc}")
        except Exception as exc:
            reason = delivery_error_summary(exc)
            logger.error(
                "发送消息到好友 {} 失败（已发 {}/{}）：{}",
                user_id,
                sent,
                len(batches),
                reason,
            )
            return TargetDelivery(
                "user", user_id, False, f"resume_from:{sent}:{reason}"
            )

    async def _send_official_batches(
        self,
        target_id: str,
        target_type: str,
        batches: List[Message],
        *,
        start: int,
        gateway_prefix: bool = False,
        expected_fingerprint: str,
        actual_fingerprint: str,
        on_progress: DeliveryProgressCallback | None,
        text_prefix: str = "",
        can_send: Callable[[], bool] | None = None,
    ) -> TargetDelivery:
        message = Message([segment for batch in batches for segment in batch])
        part_count = len(convert_onebot_message(message))
        if not part_count:
            return TargetDelivery(target_type, target_id, False, "没有可发送的推文正文")
        if not _matches_batch_plan(can_send, start, part_count, gateway_prefix):
            return TargetDelivery(
                target_type, target_id, False, "分段或群提醒与批准计划不符"
            )
        part_count += int(gateway_prefix)
        ok, start, error = normalize_batch_start(
            start,
            part_count,
            expected_fingerprint=expected_fingerprint,
            actual_fingerprint=actual_fingerprint,
        )
        if not ok:
            return TargetDelivery(target_type, target_id, False, error)
        sent = start

        async def checkpoint(next_part: int) -> None:
            nonlocal sent
            sent = next_part
            if on_progress is not None:
                await on_progress(
                    target_type,
                    target_id,
                    CONFIRMED_TARGET if next_part == part_count else next_part,
                )

        try:
            if start < part_count:
                send = send_group if target_type == "group" else send_user
                await send(
                    target_id,
                    message,
                    start=start,
                    **(
                        {"at_all_fallback": X_AT_ALL_FALLBACK} if gateway_prefix else {}
                    ),
                    text_prefix=text_prefix,
                    on_part_sent=checkpoint,
                    can_send=can_send,
                )
            logger.info("X 推文消息已发送到官方会话 {}", target_id)
            return TargetDelivery(target_type, target_id, True)
        except DeliveryInterrupted as exc:
            await _save_interrupted(
                exc, on_progress, target_type, target_id, sent, part_count
            )
            raise
        except (
            LoggedQQApiError,
            QQDeliveryUncertainError,
            OneBotDeliveryUncertainError,
            DeliveryCancelledError,
        ) as exc:
            return TargetDelivery(
                target_type, target_id, False, f"resume_from:{sent}:{exc}"
            )
        except Exception as exc:
            reason = delivery_error_summary(exc)
            logger.error(
                "发送 X 消息到官方会话 {} 失败（已发 {}/{}）：{}",
                target_id,
                sent,
                part_count,
                reason,
            )
            return TargetDelivery(
                target_type, target_id, False, f"resume_from:{sent}:{reason}"
            )

    async def send_message(
        self,
        message: Message,
        group_ids: List[str],
        user_ids: List[str],
        *,
        at_all_enabled: bool = False,
        group_starts: Optional[Dict[str, int]] = None,
        user_starts: Optional[Dict[str, int]] = None,
        expected_fingerprint: str = "",
        on_progress: DeliveryProgressCallback | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
    ) -> DeliveryResult:
        group_result = await self.send_to_groups(
            message,
            group_ids,
            at_all_enabled=at_all_enabled,
            start_by_target=group_starts,
            expected_fingerprint=expected_fingerprint,
            on_progress=on_progress,
            is_target_active=is_target_active,
        )
        user_result = await self.send_to_users(
            message,
            user_ids,
            start_by_target=user_starts,
            expected_fingerprint=expected_fingerprint,
            at_all_enabled=at_all_enabled,
            on_progress=on_progress,
            is_target_active=is_target_active,
        )
        return group_result.merge(user_result)


def _video_parts(file_path: Path) -> Iterable[SegmentPart]:
    if not file_path.exists():
        return []
    try:
        if file_path.stat().st_size <= 0:
            logger.warning("X 推送视频文件为空: {}", file_path)
            return []
        return [MessageSegment.video(file_path.resolve())]
    except Exception:
        logger.opt(exception=True).warning("添加推文视频失败: {}", file_path)
        return []


def _image_parts(file_path: Path) -> Iterable[SegmentPart]:
    if not file_path.exists():
        return []
    try:
        if file_path.stat().st_size <= 0:
            logger.warning("X 推送图片文件为空: {}", file_path)
            return []
        return [MessageSegment.image(file_path.resolve())]
    except Exception:
        logger.opt(exception=True).warning("添加推文图片失败: {}", file_path)
        return []


def _media_parts(tweet: TweetItem) -> Iterable[SegmentPart]:
    items: list[TweetMediaItem] = list(tweet.media_items or [])
    if not items and tweet.media_urls:
        items = [TweetMediaItem(kind="image", url=u) for u in tweet.media_urls]

    parts: List[SegmentPart] = []
    for item in items:
        if item.file_path is None:
            continue
        if item.kind == "video":
            parts.extend(_video_parts(item.file_path))
        else:
            parts.extend(_image_parts(item.file_path))
    return parts
