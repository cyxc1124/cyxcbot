"""Structured delivery results for monitor notification senders."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import List, Optional

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.exception import ActionFailed as OneBotActionFailed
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
from shared.onebot.diagnostics import api_error


def delivery_error_summary(exc: Exception) -> str:
    """回执判定后生成可记录的原因，保留旧投递器识别停止状态所需的标记。"""
    from shared.adapter.outbound import (
        OneBotDeliveryUncertainError,
        reply_error_summary,
    )

    if isinstance(
        exc, (LoggedQQApiError, QQDeliveryUncertainError, OneBotDeliveryUncertainError)
    ):
        return str(exc)
    if isinstance(exc, OneBotActionFailed):
        return api_error(exc)
    return reply_error_summary(exc)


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
    """按目标合并旧止发记录。保留明确拒收，互相矛盾的回执不能确认送达。"""
    results: dict[str, str] = {}

    def record(name: str, outcome: str) -> None:
        kind, _, raw = name.partition(":")
        target = normalize_target_id(raw)
        if kind not in ("group", "user") or not target:
            return
        key = f"{kind}:{target}"
        previous = results.get(key)
        if "rejected" in (previous, outcome):
            results[key] = "rejected"
        elif outcome == "sent" and previous in (None, "sent"):
            results[key] = "sent"
        else:
            results[key] = "uncertain"

    for name, outcome in (data.get("outcomes") or {}).items():
        record(name, outcome)
    if attempt := data.get("in_flight"):
        record(attempt, "uncertain")

    message = None
    totals = {}
    for kind in ("group", "user"):
        starts = data.get(f"{kind}_starts") or {}
        if not starts:
            continue
        progress = {}
        recipients = {normalize_target_id(v) for v in data.get(f"{kind}s") or []}
        for raw, value in starts.items():
            offset = int(value or 0)
            if not offset:
                continue
            target = normalize_target_id(raw)
            name = f"{kind}:{target}"
            if target not in recipients and name not in results:
                continue
            if progress.setdefault(target, offset) != offset:
                record(name, "uncertain")
            if results.get(name) != "sent" or not data.get("message"):
                continue
            # 分段确认必须与原快照末段一致。独立的整条回执没有游标，不依赖此检查。
            layout = kind, is_numeric_qq_id(target)
            if layout not in totals:
                if message is None:
                    message = Message(MessageSegment(**s) for s in data["message"])
                totals[layout] = pending_part_count(
                    message, kind, target, at_all=bool(data.get("at_all")), start=0
                )
            if totals[layout] and offset != totals[layout]:
                record(name, "uncertain")
    return results


def load_pending_starts(data: dict, key: str) -> dict[str, int]:
    progress = {}
    for raw, offset in (data.get(key) or {}).items():
        target = normalize_target_id(raw)
        progress[target] = max(progress.get(target, 0), int(offset or 0))
    return progress


def pending_start(starts: dict[str, int] | None, target: str) -> int:
    if not starts:
        return 0
    return max(starts.get(normalize_target_id(target), 0), starts.get(target, 0))


def pending_part_count(
    message: Message, kind: str, target: str, *, at_all: bool, start: int
) -> int:
    """返回原分段总数。游标之后没有可发送正文时返回零，缺失媒体占位不作回执。"""
    from shared.adapter.outbound import convert_onebot_message

    if is_numeric_qq_id(target):
        return int(
            not start
            and any(segment.type != MISSING_PENDING_MEDIA for segment in message)
        )
    prefix = int(kind == "group" and at_all)
    parts = convert_onebot_message(message)
    remaining = parts[max(0, start - prefix) :]
    if not any(part != MISSING_PENDING_MEDIA for part, _ in remaining):
        return 0
    return len(parts) + prefix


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
            group_starts=load_pending_starts(data, "group_starts"),
            user_starts=load_pending_starts(data, "user_starts"),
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
    canonical = normalize_target_id(target)
    name = f"{kind}:{canonical}"

    def unconfirmed() -> TargetDelivery:
        from shared.adapter.outbound import OneBotDeliveryUncertainError

        logger.warning("目标 {} 缺少正文末段回执，已停止自动重试", name)
        error = (
            OneBotDeliveryUncertainError
            if is_numeric_qq_id(target)
            else QQDeliveryUncertainError
        )
        return TargetDelivery(kind, target, False, error.message)

    total = 0
    if journal is not None:
        pending = journal.pending
        if name in pending.outcomes:
            return None
        starts = pending.group_starts if kind == "group" else pending.user_starts
        start = pending_start(starts, target)
        total = pending_part_count(
            pending.message, kind, target, at_all=pending.at_all, start=start
        )
        if not total:
            if start:
                await journal.settle(kind, target, "uncertain")
                return unconfirmed()
            logger.warning("目标 {} 已无可投递正文，跳过本次通知", name)
            return None
    saving = False
    confirmed = False

    async def progress(next_part: int) -> None:
        nonlocal saving, confirmed
        saving = True
        confirmed = journal is None or next_part == total
        if journal is not None:
            starts[canonical] = next_part
            # 末段回执和整条送达一并提交，后置钩子取消不能把已确认的消息变为未知。
            if confirmed:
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
        result = TargetDelivery(kind, target, True) if confirmed else unconfirmed()
    except asyncio.CancelledError as exc:
        # 主动取消时保留分段进度。协议已知的停止决定随取消一并写入。
        if journal is not None and journal.pending.in_flight:
            outcome = getattr(exc, "outcome", None)
            await journal.settle(
                kind, target, "uncertain" if outcome == "sent" else outcome
            )
        raise
    except DeliveryCancelledError:
        if saving:
            raise
        result = None
    except Exception as exc:
        if saving:
            raise
        result = TargetDelivery(kind, target, False, delivery_error_summary(exc))
        if result.outcome == "uncertain":
            logger.warning("目标 {} 送达待核实，已停止自动重试", name)
        elif not isinstance(exc, LoggedQQApiError):
            logger.error("发送通知到 {} 失败：{}", name, result.error)
    if journal is not None and journal.pending.in_flight:
        await journal.settle(kind, target, result.outcome if result else None)
    return result
