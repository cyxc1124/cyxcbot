"""Push management configuration constants and validation helpers."""

from __future__ import annotations

from datetime import datetime, timedelta

from shared.push.types import (
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_VIDEO,
    PLATFORM_BILIBILI,
    ensure_utc,
)

DEFAULT_PUSH_TARGET_INTERVAL_SECONDS = 15
MIN_PUSH_TARGET_INTERVAL_SECONDS = 1
MAX_PUSH_TARGET_INTERVAL_SECONDS = 3600

DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED = False

DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES = 0
MIN_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES = 0
MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES = 10080  # 7 days


def validate_push_target_interval(value: int) -> int:
    """Validate positive per-target interval in seconds (manual release always > 0)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("同一目标发送间隔必须为正整数（秒）")
    if not (
        MIN_PUSH_TARGET_INTERVAL_SECONDS <= value <= MAX_PUSH_TARGET_INTERVAL_SECONDS
    ):
        raise ValueError(
            f"同一目标发送间隔必须在 {MIN_PUSH_TARGET_INTERVAL_SECONDS}–"
            f"{MAX_PUSH_TARGET_INTERVAL_SECONDS} 秒之间"
        )
    return value


def validate_dynamic_online_push_timeout(value: int) -> int:
    """Validate online auto-push timeout for Bilibili dynamics in minutes (0 = off)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("B 站动态在线自动推送时限必须为非负整数（分钟）")
    if not (
        MIN_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES
        <= value
        <= MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES
    ):
        raise ValueError(
            f"B 站动态在线自动推送时限必须在 {MIN_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES}–"
            f"{MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES} 分钟之间"
        )
    return value


def is_dynamic_post(event) -> bool:
    return event.platform == PLATFORM_BILIBILI and event.event_type in (
        EVENT_TYPE_DYNAMIC,
        EVENT_TYPE_VIDEO,
    )


def online_timeout_reached(event, minutes: int, now: datetime) -> bool:
    """Only ordinary Bilibili posts and videos have an online delivery deadline."""
    if not minutes or not is_dynamic_post(event):
        return False
    published = ensure_utc(event.event_time)
    return published is None or now - published >= timedelta(minutes=minutes)
