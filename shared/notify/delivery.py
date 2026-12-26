"""Structured delivery results for monitor notification senders."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import List, Optional

from nonebot.adapters.onebot.v11 import Message, MessageSegment

from shared.notify.pending_media import externalize_segments, inline_segments


class DeliveryCancelledError(RuntimeError):
    """监控投递目标在发送前已失效。"""


@dataclass(frozen=True)
class TargetDelivery:
    """Per-target send outcome."""

    target_type: str
    target_id: str
    success: bool
    error: Optional[str] = None


@dataclass
class DeliveryResult:
    """Aggregate send outcome for one notification attempt."""

    targets: List[TargetDelivery] = field(default_factory=list)

    @property
    def attempted(self) -> bool:
        return bool(self.targets)

    @property
    def all_succeeded(self) -> bool:
        return self.attempted and all(target.success for target in self.targets)

    @property
    def any_succeeded(self) -> bool:
        return any(target.success for target in self.targets)

    @property
    def all_failed(self) -> bool:
        return self.attempted and not self.any_succeeded

    def merge(self, other: DeliveryResult) -> DeliveryResult:
        return DeliveryResult(targets=[*self.targets, *other.targets])


def aggregate_by_target(result: DeliveryResult) -> DeliveryResult:
    """按配置目标聚合投递结果，任一 bot 成功即视为该目标成功。"""
    grouped: dict[tuple[str, str], list[TargetDelivery]] = {}
    for target in result.targets:
        key = (target.target_type, target.target_id)
        grouped.setdefault(key, []).append(target)

    aggregated: List[TargetDelivery] = []
    for (target_type, target_id), attempts in grouped.items():
        if any(attempt.success for attempt in attempts):
            aggregated.append(TargetDelivery(target_type, target_id, True))
            continue

        errors = [attempt.error for attempt in attempts if attempt.error]
        aggregated.append(
            TargetDelivery(
                target_type,
                target_id,
                False,
                errors[0] if errors else None,
            )
        )
    return DeliveryResult(targets=aggregated)


def empty_delivery_result() -> DeliveryResult:
    return DeliveryResult()


DeliveryProgressCallback = Callable[[str, str, int], Awaitable[None]]

# 目标持续投递失败超过该时长后放弃，否则失效的群/好友会让游标永远停在同一条通知上。
PENDING_DELIVERY_MAX_AGE_SECONDS = 6 * 3600


def valid_snapshot_time(value: object) -> float | None:
    if type(value) in (int, float) and 0 < value <= time.time():
        return value
    return None


def pending_event_time(data: dict) -> float | None:
    if data.get("event_time_reliable") is True:
        return valid_snapshot_time(data.get("event_time"))
    return None


def pending_observed_at(data: dict) -> float | None:
    # 旧版会把首次加载时间回写为 created_at，单凭该字段无法核实原观测。
    if data.get("created_at_verified") is True:
        created = valid_snapshot_time(data.get("created_at"))
        observed = valid_snapshot_time(data.get("observed_at", created))
        if created and observed and observed <= created:
            return observed
    return None


@dataclass(eq=False)
class DeliveryCapture:
    """本次采集开始时的收件人。异步准备期间热重载只能缩小这份名单。"""

    source: str
    groups: list[str]
    users: list[str]
    observed_at: float = field(default_factory=time.time)


def retain_recipients(
    delivery: DeliveryCapture | PendingDelivery, groups: list[str], users: list[str]
) -> None:
    delivery.groups = [gid for gid in delivery.groups if gid in groups]
    delivery.users = [uid for uid in delivery.users if uid in users]


@dataclass
class PendingDelivery:
    message: Message
    groups: list[str]
    users: list[str]
    at_all: bool = False
    group_starts: dict[str, int] = field(default_factory=dict)
    user_starts: dict[str, int] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    created_at_verified: bool = True
    observed_at: float | None = None
    verified_event_time: float | None = None
    _media_references: dict[str, tuple[str, float]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def expired(self, now: float | None = None) -> bool:
        return (now or time.time()) - self.created_at > PENDING_DELIVERY_MAX_AGE_SECONDS

    def to_data(self) -> dict:
        data = {
            "message": externalize_segments(
                [
                    {"type": segment.type, "data": segment.data}
                    for segment in self.message
                ],
                self._media_references,
            ),
            "groups": self.groups,
            "users": self.users,
            "at_all": self.at_all,
            "group_starts": self.group_starts,
            "user_starts": self.user_starts,
            "created_at": self.created_at,
            "created_at_verified": self.created_at_verified,
        }
        if self.observed_at is not None:
            data["observed_at"] = self.observed_at
        if self.verified_event_time is not None:
            data.update(event_time=self.verified_event_time, event_time_reliable=True)
        return data

    @classmethod
    def from_data(cls, data: dict) -> "PendingDelivery":
        observed_at = pending_observed_at(data)
        return cls(
            message=Message(
                MessageSegment(**segment)
                for segment in inline_segments(data["message"])
            ),
            groups=data["groups"],
            users=data["users"],
            at_all=data["at_all"],
            group_starts=data["group_starts"],
            user_starts=data["user_starts"],
            # 无来源的旧时间仍可用于重试计时，首次补写后沿用同一起点。
            created_at=valid_snapshot_time(data.get("created_at")) or time.time(),
            created_at_verified=observed_at is not None,
            observed_at=observed_at if "observed_at" in data else None,
            verified_event_time=pending_event_time(data),
        )
