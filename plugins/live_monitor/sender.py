"""
直播通知消息发送模块
负责构建和发送直播开播/关播通知消息
参考 stream_notify 的推送方式实现
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Iterable, Optional, Union

from nonebot.adapters.onebot.v11.message import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.bots import messaging_bots
from shared.adapter.outbound import send_group, send_user
from shared.config.message_templates import LiveMessageTemplates
from shared.notify.at_all import LIVE_AT_ALL_FALLBACK
from shared.notify.delivery import (
    DeliveryCancelledError,
)
from shared.notify.message_template import build_message_from_template, safe_text
from utils.bilibili_api import RoomInfo, UserInfo

from .card_generator import PrefetchImages

SegmentPart = Union[MessageSegment, str]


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

    async def send_to_target(
        self,
        target_type: str,
        target_id: str,
        message: Message,
        *,
        at_all: bool,
        start: int,
        on_part_sent: Callable[[int], Awaitable[None]],
        can_send: Callable[[], bool],
    ) -> None:
        """只执行当前目标的协议调用。"""
        if not messaging_bots():
            raise DeliveryCancelledError("没有可用的机器人实例")
        if target_type == "group":
            await send_group(
                target_id,
                message,
                at_all=at_all,
                at_all_fallback=LIVE_AT_ALL_FALLBACK,
                start=start,
                on_part_sent=on_part_sent,
                can_send=can_send,
            )
        else:
            await send_user(
                target_id,
                message,
                start=start,
                on_part_sent=on_part_sent,
                can_send=can_send,
            )
