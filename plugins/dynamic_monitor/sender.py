"""
动态消息发送模块
负责构建和发送动态通知消息
"""

import asyncio
from collections.abc import Callable
from functools import partial
from typing import Any, Iterable, List, Optional, Union

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.outbound import send_group, send_user
from shared.adapter.qq_errors import LoggedQQApiError
from shared.config.message_templates import DynamicMessageTemplates
from shared.notify.delivery import (
    DeliveryCancelledError,
    DeliveryProgressCallback,
    DeliveryResult,
    TargetDelivery,
    empty_delivery_result,
)
from shared.notify.message_template import build_message_from_template
from shared.push.settings import DEFAULT_PUSH_TARGET_INTERVAL_SECONDS
from shared.push.types import channel_for_target_id
from utils.bilibili_api import DynamicItem

SegmentPart = Union[MessageSegment, str]


class DynamicSender:
    """动态消息发送器"""

    def __init__(self, templates: Optional[DynamicMessageTemplates] = None):
        self.templates = templates or DynamicMessageTemplates()

    def build_dynamic_message(
        self,
        dynamic: DynamicItem,
        screenshot_image: Optional[bytes] = None,
        is_pinned: bool = False,
        is_query: bool = False,
        query_type: str = "",
        include_dynamic_media: bool = False,
    ) -> Message:
        """严格按模板顺序构建动态推送消息。"""
        template = self._resolve_template(is_pinned, is_query, query_type)
        text_variables = {
            "name": dynamic.name,
            "type_desc": dynamic.get_type_description(),
            "time": dynamic.format_beijing_time(),
            "url": dynamic.url,
            "dynamic_id": str(dynamic.id),
            "uid": str(dynamic.uid),
        }

        def media_parts() -> Iterable[SegmentPart]:
            if include_dynamic_media:
                parts: List[SegmentPart] = []
                if dynamic.forward_text:
                    parts.append(f"{dynamic.forward_text}\n")
                if dynamic.body_text:
                    parts.append(f"{dynamic.body_text}\n")
                for image_url in dynamic.images:
                    try:
                        parts.append(MessageSegment.image(image_url))
                    except Exception:
                        logger.opt(exception=True).warning(
                            "添加动态图片失败: {}", image_url
                        )
                return parts

            if screenshot_image:
                try:
                    return [MessageSegment.image(screenshot_image)]
                except Exception:
                    logger.opt(exception=True).warning("添加动态截图失败")
            return []

        return build_message_from_template(
            template,
            text_variables,
            {"media": media_parts},
        )

    def _resolve_template(
        self, is_pinned: bool, is_query: bool, query_type: str
    ) -> str:
        if is_query:
            if query_type == "latest":
                return self.templates.query_latest
            if query_type == "pinned":
                return self.templates.query_pinned
            return self.templates.push
        if is_pinned:
            return self.templates.pinned
        return self.templates.push

    async def _send_one_group(
        self,
        message: Message,
        group_id: str,
        *,
        at_all_enabled: bool,
        start: int,
        on_part_sent: DeliveryProgressCallback | None,
        is_target_active: Callable[[str, str], bool] | None,
        rate_limiter: Any = None,
        interval_seconds: int = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
        auto_rate_limit_enabled: bool = False,
    ) -> Optional[TargetDelivery]:
        if is_target_active is not None and not is_target_active("group", group_id):
            return None

        async def _do_send() -> Optional[TargetDelivery]:
            try:
                await send_group(
                    group_id,
                    message,
                    at_all=at_all_enabled,
                    start=start,
                    on_part_sent=partial(on_part_sent, "group", group_id)
                    if on_part_sent
                    else None,
                    can_send=(lambda target=group_id: is_target_active("group", target))
                    if is_target_active is not None
                    else None,
                )
                logger.info("动态消息已发送到群组 {}", group_id)
                return TargetDelivery("group", group_id, True)
            except DeliveryCancelledError:
                return None
            except LoggedQQApiError as exc:
                return TargetDelivery("group", group_id, False, str(exc))
            except Exception as exc:
                logger.opt(exception=True).error("发送消息到群组 {} 失败", group_id)
                return TargetDelivery("group", group_id, False, str(exc))

        if rate_limiter is None:
            return await _do_send()

        async with rate_limiter.acquire_slot(
            channel_for_target_id(group_id),
            "group",
            group_id,
            mode="auto",
            interval_seconds=interval_seconds,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
        ) as lease:
            if is_target_active is not None and not is_target_active("group", group_id):
                return None
            result = await _do_send()
            if result is not None and result.success:
                lease.mark_sent()
            return result

    async def _send_one_user(
        self,
        message: Message,
        user_id: str,
        *,
        start: int,
        on_part_sent: DeliveryProgressCallback | None,
        is_target_active: Callable[[str, str], bool] | None,
        rate_limiter: Any = None,
        interval_seconds: int = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
        auto_rate_limit_enabled: bool = False,
    ) -> Optional[TargetDelivery]:
        if is_target_active is not None and not is_target_active("user", user_id):
            return None

        async def _do_send() -> Optional[TargetDelivery]:
            try:
                await send_user(
                    user_id,
                    message,
                    start=start,
                    on_part_sent=partial(on_part_sent, "user", user_id)
                    if on_part_sent
                    else None,
                    can_send=(lambda target=user_id: is_target_active("user", target))
                    if is_target_active is not None
                    else None,
                )
                logger.info("动态消息已发送到好友 {}", user_id)
                return TargetDelivery("user", user_id, True)
            except DeliveryCancelledError:
                return None
            except LoggedQQApiError as exc:
                return TargetDelivery("user", user_id, False, str(exc))
            except Exception as exc:
                logger.opt(exception=True).error("发送消息到好友 {} 失败", user_id)
                return TargetDelivery("user", user_id, False, str(exc))

        if rate_limiter is None:
            return await _do_send()

        async with rate_limiter.acquire_slot(
            channel_for_target_id(user_id),
            "user",
            user_id,
            mode="auto",
            interval_seconds=interval_seconds,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
        ) as lease:
            if is_target_active is not None and not is_target_active("user", user_id):
                return None
            result = await _do_send()
            if result is not None and result.success:
                lease.mark_sent()
            return result

    async def send_to_groups(
        self,
        message: Message,
        group_ids: List[str],
        *,
        at_all_enabled: bool = False,
        starts: dict[str, int] | None = None,
        on_part_sent: DeliveryProgressCallback | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
        rate_limiter: Any = None,
        interval_seconds: int = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
        auto_rate_limit_enabled: bool = False,
    ) -> DeliveryResult:
        """发送消息到多个群组，返回结构化投递结果。"""
        if not group_ids:
            return empty_delivery_result()

        if rate_limiter is not None and len(group_ids) > 1:
            results = await asyncio.gather(
                *(
                    self._send_one_group(
                        message,
                        gid,
                        at_all_enabled=at_all_enabled,
                        start=(starts or {}).get(gid, 0),
                        on_part_sent=on_part_sent,
                        is_target_active=is_target_active,
                        rate_limiter=rate_limiter,
                        interval_seconds=interval_seconds,
                        auto_rate_limit_enabled=auto_rate_limit_enabled,
                    )
                    for gid in group_ids
                )
            )
            return DeliveryResult(targets=[r for r in results if r is not None])

        targets: List[TargetDelivery] = []
        for group_id in group_ids:
            res = await self._send_one_group(
                message,
                group_id,
                at_all_enabled=at_all_enabled,
                start=(starts or {}).get(group_id, 0),
                on_part_sent=on_part_sent,
                is_target_active=is_target_active,
                rate_limiter=rate_limiter,
                interval_seconds=interval_seconds,
                auto_rate_limit_enabled=auto_rate_limit_enabled,
            )
            if res is not None:
                targets.append(res)
        return DeliveryResult(targets=targets)

    async def send_to_users(
        self,
        message: Message,
        user_ids: List[str],
        *,
        starts: dict[str, int] | None = None,
        on_part_sent: DeliveryProgressCallback | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
        rate_limiter: Any = None,
        interval_seconds: int = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
        auto_rate_limit_enabled: bool = False,
    ) -> DeliveryResult:
        """发送消息到多个好友，返回结构化投递结果。"""
        if not user_ids:
            return empty_delivery_result()

        if rate_limiter is not None and len(user_ids) > 1:
            results = await asyncio.gather(
                *(
                    self._send_one_user(
                        message,
                        uid,
                        start=(starts or {}).get(uid, 0),
                        on_part_sent=on_part_sent,
                        is_target_active=is_target_active,
                        rate_limiter=rate_limiter,
                        interval_seconds=interval_seconds,
                        auto_rate_limit_enabled=auto_rate_limit_enabled,
                    )
                    for uid in user_ids
                )
            )
            return DeliveryResult(targets=[r for r in results if r is not None])

        targets: List[TargetDelivery] = []
        for user_id in user_ids:
            res = await self._send_one_user(
                message,
                user_id,
                start=(starts or {}).get(user_id, 0),
                on_part_sent=on_part_sent,
                is_target_active=is_target_active,
                rate_limiter=rate_limiter,
                interval_seconds=interval_seconds,
                auto_rate_limit_enabled=auto_rate_limit_enabled,
            )
            if res is not None:
                targets.append(res)
        return DeliveryResult(targets=targets)

    async def send_message(
        self,
        message: Message,
        group_ids: List[str],
        user_ids: List[str],
        *,
        at_all_enabled: bool = False,
        group_starts: dict[str, int] | None = None,
        user_starts: dict[str, int] | None = None,
        on_part_sent: DeliveryProgressCallback | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
        rate_limiter: Any = None,
        interval_seconds: int = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
        auto_rate_limit_enabled: bool = False,
    ) -> DeliveryResult:
        """向群组与好友发送同一条消息，并合并投递结果。"""
        if rate_limiter is not None and group_ids and user_ids:
            group_result, user_result = await asyncio.gather(
                self.send_to_groups(
                    message,
                    group_ids,
                    at_all_enabled=at_all_enabled,
                    starts=group_starts,
                    on_part_sent=on_part_sent,
                    is_target_active=is_target_active,
                    rate_limiter=rate_limiter,
                    interval_seconds=interval_seconds,
                    auto_rate_limit_enabled=auto_rate_limit_enabled,
                ),
                self.send_to_users(
                    message,
                    user_ids,
                    starts=user_starts,
                    on_part_sent=on_part_sent,
                    is_target_active=is_target_active,
                    rate_limiter=rate_limiter,
                    interval_seconds=interval_seconds,
                    auto_rate_limit_enabled=auto_rate_limit_enabled,
                ),
            )
            return group_result.merge(user_result)

        group_result = await self.send_to_groups(
            message,
            group_ids,
            at_all_enabled=at_all_enabled,
            starts=group_starts,
            on_part_sent=on_part_sent,
            is_target_active=is_target_active,
            rate_limiter=rate_limiter,
            interval_seconds=interval_seconds,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
        )
        user_result = await self.send_to_users(
            message,
            user_ids,
            starts=user_starts,
            on_part_sent=on_part_sent,
            is_target_active=is_target_active,
            rate_limiter=rate_limiter,
            interval_seconds=interval_seconds,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
        )
        return group_result.merge(user_result)
