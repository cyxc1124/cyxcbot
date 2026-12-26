"""Structured delivery results for monitor notification senders."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import List, Optional

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.log import logger

from shared.adapter.ids import is_numeric_qq_id, normalize_target_id
from shared.adapter.qq_errors import (
    LoggedQQApiError,
    QQDeliveryUncertainError,
    is_terminal_qq_error_text,
)
from shared.notify.pending_media import (
    MISSING_PENDING_MEDIA,
    externalize_segments,
    inline_segments,
)


class DeliveryCancelledError(RuntimeError):
    """监控投递目标在发送前已失效。"""


@dataclass(frozen=True)
class TargetDelivery:
    """Per-target send outcome."""

    target_type: str
    target_id: str
    success: bool
    error: Optional[str] = None

    @property
    def outcome(self) -> str | None:
        from shared.adapter.outbound import OneBotDeliveryUncertainError

        if self.success:
            return "sent"
        if (self.error or "").endswith(
            (QQDeliveryUncertainError.message, OneBotDeliveryUncertainError.message)
        ):
            return "uncertain"
        return "rejected" if is_terminal_qq_error_text(self.error) else None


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


def pending_outcomes(data: dict) -> dict[str, str]:
    """停在发送或回写中的旧尝试只能待核实，不能凭进度推断整条送达。"""
    results = dict(data.get("outcomes") or {})
    if attempt := data.get("in_flight"):
        results.setdefault(attempt, "uncertain")
    return results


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
    outcomes: dict[str, str] = field(default_factory=dict)
    in_flight: str | None = None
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
        if self.outcomes:
            data["outcomes"] = dict(self.outcomes)
        if self.in_flight:
            data["in_flight"] = self.in_flight
        if self.observed_at is not None:
            data["observed_at"] = self.observed_at
        if self.verified_event_time is not None:
            data.update(event_time=self.verified_event_time, event_time_reliable=True)
        return data

    @classmethod
    def from_data(cls, data: dict) -> "PendingDelivery":
        observed_at = pending_observed_at(data)
        outcomes = pending_outcomes(data)
        return cls(
            message=Message(
                MessageSegment(**segment)
                for segment in inline_segments(data["message"])
            ),
            groups=[
                g
                for g in data["groups"]
                if f"group:{normalize_target_id(g)}" not in outcomes
            ],
            users=[
                u
                for u in data["users"]
                if f"user:{normalize_target_id(u)}" not in outcomes
            ],
            outcomes=outcomes,
            at_all=data["at_all"],
            group_starts=data["group_starts"],
            user_starts=data["user_starts"],
            # 无来源的旧时间仍可用于重试计时，首次补写后沿用同一起点。
            created_at=valid_snapshot_time(data.get("created_at")) or time.time(),
            created_at_verified=observed_at is not None,
            observed_at=observed_at if "observed_at" in data else None,
            verified_event_time=pending_event_time(data),
        )


async def save_checkpoint(save: Awaitable[None]) -> None:
    """即使多次取消，也要等待已经开始的状态写入完成再退出。"""
    task = asyncio.ensure_future(save)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    task.result()
    if cancelled is not None:
        raise cancelled


@dataclass
class DeliveryJournal:
    """旧动态和直播共用当前快照，保存失败时中止发送，不交给协议层重试。"""

    pending: PendingDelivery
    persist: Callable[[], Awaitable[None]]

    async def save(self) -> None:
        await save_checkpoint(self.persist())

    def part_count(self, kind: str, target: str) -> int:
        from shared.adapter.outbound import convert_onebot_message

        message = self.pending.message
        if is_numeric_qq_id(target):
            return int(
                any(segment.type != MISSING_PENDING_MEDIA for segment in message)
            )
        parts = convert_onebot_message(message)
        if not any(part != MISSING_PENDING_MEDIA for part, _ in parts):
            return 0
        return len(parts) + int(kind == "group" and self.pending.at_all)

    async def settle(self, kind: str, target: str, outcome: str | None) -> None:
        pending = self.pending
        pending.in_flight = None
        if outcome is not None:
            canonical = normalize_target_id(target)
            pending.outcomes[f"{kind}:{canonical}"] = outcome
            field = f"{kind}s"
            remaining = [
                value
                for value in getattr(pending, field)
                if normalize_target_id(value) != canonical
            ]
            setattr(pending, field, remaining)
        await self.save()


async def send_pending_target(
    kind: str,
    target: str,
    submit: Callable[..., Awaitable[None]],
    *,
    journal: DeliveryJournal | None,
    on_part_sent: DeliveryProgressCallback | None,
) -> TargetDelivery | None:
    name = f"{kind}:{normalize_target_id(target)}"
    if journal is not None and name in journal.pending.outcomes:
        return None
    total = journal.part_count(kind, target) if journal else 0
    if journal is not None and not total:
        logger.warning("目标 {} 已无可投递正文，跳过本次通知", name)
        return None
    saving = False

    async def progress(next_part: int) -> None:
        nonlocal saving
        saving = True
        if journal is not None:
            starts = (
                journal.pending.group_starts
                if kind == "group"
                else journal.pending.user_starts
            )
            starts[target] = next_part
            # 末段回执和整条送达一并提交，后置钩子取消不能把已确认的消息变为未知。
            if next_part == total:
                await journal.settle(kind, target, "sent")
            else:
                await journal.save()
        if on_part_sent is not None:
            await on_part_sent(kind, target, next_part)
        saving = False

    try:
        if journal is not None:
            saving = True
            journal.pending.in_flight = name
            await journal.save()
            saving = False
        await submit(on_part_sent=progress)
        result = TargetDelivery(kind, target, True)
    except asyncio.CancelledError as exc:
        # 主动取消时保留分段进度。协议已知的停止决定随取消一并写入。
        if journal is not None and journal.pending.in_flight:
            await journal.settle(kind, target, getattr(exc, "outcome", None))
        raise
    except DeliveryCancelledError:
        if saving:
            raise
        result = None
    except Exception as exc:
        if saving:
            raise
        result = TargetDelivery(kind, target, False, str(exc))
        if result.outcome == "uncertain":
            logger.warning("目标 {} 送达待核实，已停止自动重试", name)
        elif not isinstance(exc, LoggedQQApiError):
            logger.opt(exception=True).error("发送通知到 {} 失败", name)
    if journal is not None and journal.pending.in_flight:
        await journal.settle(kind, target, result.outcome if result else None)
    return result
