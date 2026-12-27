"""
直播通知消息发送模块
负责构建和发送直播开播/关播通知消息
参考 stream_notify 的推送方式实现
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from typing import Iterable, List, Optional, Union

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.bots import messaging_bots
from shared.adapter.ids import normalize_target_id
from shared.adapter.outbound import send_group, send_user
from shared.config.message_templates import LiveMessageTemplates
from shared.notify.at_all import LIVE_AT_ALL_FALLBACK
from shared.notify.delivery import (
    DeliveryCancelledError,
    DeliveryJournal,
    DeliveryProgressCallback,
    DeliveryResult,
    PendingDelivery,
    TargetDelivery,
    empty_delivery_result,
    pending_start,
    send_pending_target,
)
from shared.notify.message_template import build_message_from_template, safe_text
from utils.bilibili_api import RoomInfo, UserInfo

from .card_generator import PrefetchImages
from .models import HandoffFactory

SegmentPart = Union[MessageSegment, str]


async def _submit_live(
    send,
    target,
    message,
    *,
    kind,
    pending,
    handoff_factory,
    status,
    can_send,
    on_part_sent,
    **kwargs,
):
    starts = pending.group_starts if kind == "group" else pending.user_starts
    check = (
        handoff_factory(status, kind, target, can_send)
        if handoff_factory is not None and can_send is not None
        else None
    )

    async def checkpoint(next_part):
        await on_part_sent(next_part)
        # 每段回写也会令旧许可失效，下一段须重新读库。
        if check is not None and pending.in_flight:
            await check.refresh()

    for _ in range(2):
        if check is not None:
            await check.refresh()
        permitted = check or can_send
        if permitted is not None and not permitted():
            raise DeliveryCancelledError("直播提醒已停止")
        try:
            return await send(
                target,
                message,
                start=pending_start(starts, target),
                can_send=permitted,
                on_part_sent=checkpoint,
                **kwargs,
            )
        except DeliveryCancelledError:
            if check is None or check.guard.unchanged():
                raise
            # 前置钩子可能提交或回滚了同号变动。只有明确未交接的分段能重试。
    raise RuntimeError("直播订阅持续变化，稍后重试")


class LiveNotificationSender:
    """直播通知发送器"""

    def __init__(
        self,
        include_room_info: bool = True,
        templates: Optional[LiveMessageTemplates] = None,
    ):
        self.include_room_info = include_room_info
        self.templates = templates or LiveMessageTemplates()

    def template_uses_card(self, status: str) -> bool:
        """模板是否包含 {card} 占位符。"""
        template = self.templates.start if status == "start" else self.templates.end
        return "{card}" in template

    def build_start_message(
        self,
        streamer_name: str,
        room_info: Optional[RoomInfo],
        card_image: Optional[bytes] = None,
        *,
        at_all_enabled: bool = False,
        can_at_all: bool = False,
    ) -> Message:
        """严格按模板顺序构建开播通知消息。"""
        message = Message()

        if at_all_enabled:
            if can_at_all:
                message.append(MessageSegment.at("all"))
            else:
                message.append(safe_text(LIVE_AT_ALL_FALLBACK))
            message.append(safe_text(" "))

        text_variables = self._start_text_variables(streamer_name, room_info)

        def card_parts() -> Iterable[SegmentPart]:
            if not card_image:
                return []
            try:
                return [MessageSegment.image(card_image)]
            except Exception as exc:
                logger.warning("添加卡片图片到消息失败: {}", exc)
                return []

        def cover_parts() -> Iterable[SegmentPart]:
            if card_image or not room_info or not room_info.cover:
                return []
            try:
                return [MessageSegment.image(room_info.cover)]
            except Exception as exc:
                logger.warning("添加直播封面失败: {}", exc)
                return []

        body = build_message_from_template(
            self.templates.start,
            text_variables,
            {"card": card_parts, "cover": cover_parts},
        )
        return message + body

    def build_end_message(
        self,
        streamer_name: str,
        card_image: Optional[bytes] = None,
        duration_seconds: int = 0,
    ) -> Message:
        """严格按模板顺序构建下播通知消息。"""
        duration_str = (
            self._format_duration(duration_seconds) if duration_seconds > 0 else ""
        )
        text_variables = {
            "streamer_name": streamer_name,
            "duration": duration_str,
        }

        def card_parts() -> Iterable[SegmentPart]:
            if not card_image:
                return []
            try:
                return [MessageSegment.image(card_image)]
            except Exception as exc:
                logger.warning("添加下播卡片图片到消息失败: {}", exc)
                return []

        return build_message_from_template(
            self.templates.end,
            text_variables,
            {"card": card_parts},
        )

    def _start_text_variables(
        self,
        streamer_name: str,
        room_info: Optional[RoomInfo],
    ) -> dict[str, str]:
        variables = {"streamer_name": streamer_name, "title": "", "time": "", "url": ""}
        if not self.include_room_info or not room_info:
            return variables

        variables["title"] = room_info.title
        variables["url"] = room_info.get_live_url()
        if room_info.live_start_time > 0:
            start_time = datetime.fromtimestamp(room_info.live_start_time)
            variables["time"] = start_time.strftime("%Y-%m-%d %H:%M:%S")
        return variables

    def _format_duration(self, seconds: int) -> str:
        if seconds <= 0:
            return ""

        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60

        if hours > 0:
            return f"{hours}小时{minutes}分钟{secs}秒"
        if minutes > 0:
            return f"{minutes}分钟{secs}秒"
        return f"{secs}秒"

    async def _try_generate_card(
        self,
        streamer_name: str,
        user_info: Optional[UserInfo],
        room_info: Optional[RoomInfo],
        prefetched_images: Optional[PrefetchImages] = None,
    ) -> Optional[bytes]:
        """尝试生成开播卡片图片，失败返回 None（触发降级）"""
        try:
            from .card_generator import generate_live_start_card

            return await generate_live_start_card(
                streamer_name=streamer_name,
                user_info=user_info,
                room_info=room_info,
                prefetched_images=prefetched_images,
            )
        except Exception:
            logger.opt(exception=True).error("生成开播卡片失败，将降级为纯文本通知")
            return None

    async def _try_generate_end_card(
        self,
        streamer_name: str,
        user_info: Optional[UserInfo],
        room_info: Optional[RoomInfo],
        duration_seconds: int = 0,
        prefetched_images: Optional[PrefetchImages] = None,
    ) -> Optional[bytes]:
        """尝试生成下播卡片图片，失败返回 None（触发降级）"""
        try:
            from .card_generator import generate_live_end_card

            return await generate_live_end_card(
                streamer_name=streamer_name,
                user_info=user_info,
                room_info=room_info,
                duration_seconds=duration_seconds,
                prefetched_images=prefetched_images,
            )
        except Exception:
            logger.opt(exception=True).error("生成下播卡片失败，将降级为纯文本通知")
            return None

    async def _generate_card_if_needed(
        self,
        status: str,
        streamer_name: str,
        user_info: Optional[UserInfo],
        room_info: Optional[RoomInfo],
        duration_seconds: int,
        prefetched_images: Optional[PrefetchImages],
    ) -> Optional[bytes]:
        if not self.template_uses_card(status):
            return None

        if status == "start":
            return await self._try_generate_card(
                streamer_name, user_info, room_info, prefetched_images
            )
        return await self._try_generate_end_card(
            streamer_name,
            user_info,
            room_info,
            duration_seconds,
            prefetched_images,
        )

    async def _send_group_message(
        self,
        group_id: str,
        message: Message,
        status: str,
        *,
        pending: PendingDelivery,
        on_part_sent: DeliveryProgressCallback,
        journal: DeliveryJournal | None,
        handoff_factory: HandoffFactory | None = None,
        can_send: Callable[[], bool] | None = None,
    ) -> TargetDelivery | None:
        return await send_pending_target(
            "group",
            group_id,
            partial(
                _submit_live,
                send_group,
                group_id,
                message,
                at_all=pending.at_all,
                at_all_fallback=LIVE_AT_ALL_FALLBACK,
                kind="group",
                pending=pending,
                handoff_factory=handoff_factory,
                status=status,
                can_send=can_send,
            ),
            journal=journal,
            on_part_sent=on_part_sent,
        )

    async def _send_private_message(
        self,
        user_id: str,
        message: Message,
        status: str,
        *,
        pending: PendingDelivery,
        on_part_sent: DeliveryProgressCallback,
        journal: DeliveryJournal | None,
        handoff_factory: HandoffFactory | None = None,
        can_send: Callable[[], bool] | None = None,
    ) -> TargetDelivery | None:
        return await send_pending_target(
            "user",
            user_id,
            partial(
                _submit_live,
                send_user,
                user_id,
                message,
                kind="user",
                pending=pending,
                handoff_factory=handoff_factory,
                status=status,
                can_send=can_send,
            ),
            journal=journal,
            on_part_sent=on_part_sent,
        )

    async def send_notification(
        self,
        status: str,
        streamer_name: str,
        room_info: Optional[RoomInfo],
        target_groups: List[str],
        target_users: Optional[List[str]] = None,
        user_info: Optional[UserInfo] = None,
        duration_seconds: int = 0,
        at_all_enabled: bool = False,
        prefetched_images: Optional[PrefetchImages] = None,
        pending: PendingDelivery | None = None,
        on_prepared: Callable[[PendingDelivery], Awaitable[None]] | None = None,
        on_part_sent: DeliveryProgressCallback | None = None,
        persist: Callable[[], Awaitable[None]] | None = None,
        is_target_active: Callable[[str, str], bool] | None = None,
        handoff_factory: HandoffFactory | None = None,
    ) -> DeliveryResult:
        """沿目标协议发送开播/下播通知，续传复用已准备的消息。"""
        target_users = target_users or []
        if not target_groups and not target_users:
            return empty_delivery_result()
        if pending is None:
            card = await self._generate_card_if_needed(
                status,
                streamer_name,
                user_info,
                room_info,
                duration_seconds,
                prefetched_images,
            )
            if status == "start":
                message = self.build_start_message(
                    streamer_name=streamer_name, room_info=room_info, card_image=card
                )
            else:
                message = self.build_end_message(
                    streamer_name=streamer_name,
                    duration_seconds=duration_seconds,
                    card_image=card,
                )
            pending = PendingDelivery(
                message,
                list(target_groups),
                list(target_users),
                at_all=at_all_enabled and status == "start",
            )
        else:
            pending.groups = [gid for gid in pending.groups if gid in target_groups]
            pending.users = [uid for uid in pending.users if uid in target_users]
        if on_prepared is not None:
            await on_prepared(pending)
        if not messaging_bots():
            return DeliveryResult(
                targets=[
                    TargetDelivery(kind, target, False, "没有可用的机器人实例")
                    for kind, ids in (
                        ("group", pending.groups),
                        ("user", pending.users),
                    )
                    for target in ids
                    if is_target_active is None or is_target_active(kind, target)
                ]
            )

        async def checkpoint(kind: str, target: str, next_part: int) -> None:
            starts = pending.group_starts if kind == "group" else pending.user_starts
            starts[normalize_target_id(target)] = next_part
            if on_part_sent is not None:
                await on_part_sent(kind, target, next_part)

        journal = DeliveryJournal(pending, persist) if persist else None
        targets = []
        for group in pending.groups:
            if is_target_active is not None and not is_target_active("group", group):
                continue
            result = await self._send_group_message(
                group,
                pending.message,
                status,
                pending=pending,
                on_part_sent=checkpoint,
                journal=journal,
                handoff_factory=handoff_factory,
                can_send=partial(is_target_active, "group", group)
                if is_target_active
                else None,
            )
            if result is not None:
                targets.append(result)
        for user in pending.users:
            if is_target_active is not None and not is_target_active("user", user):
                continue
            result = await self._send_private_message(
                user,
                pending.message,
                status,
                pending=pending,
                on_part_sent=checkpoint,
                journal=journal,
                handoff_factory=handoff_factory,
                can_send=partial(is_target_active, "user", user)
                if is_target_active
                else None,
            )
            if result is not None:
                targets.append(result)
        return DeliveryResult(targets=targets)


notification_sender: Optional[LiveNotificationSender] = None


def get_sender(
    include_room_info: bool = True,
    templates: Optional[LiveMessageTemplates] = None,
) -> LiveNotificationSender:
    """获取或创建发送器实例"""
    global notification_sender
    if notification_sender is None:
        notification_sender = LiveNotificationSender(
            include_room_info=include_room_info,
            templates=templates,
        )
    return notification_sender
