"""Helpers for summarizing periodic monitor check logs."""

from __future__ import annotations

from collections import Counter
from typing import List

from nonebot.log import logger

SUCCESS_HEARTBEAT_CYCLES = 10


class CheckFailure(Exception):
    """Known polling failure with a short, safe reason for the cycle summary."""


class CheckCycleLogger:
    """Accumulate per-target check results and emit one summary per cycle."""

    def __init__(self, label: str) -> None:
        self.label = label
        self._reasons: Counter[str] = Counter()
        self._checked = 0
        self._failures: List[str] = []
        self._success_cycles = 0
        self._deferred = 0

    def record_deferred(self) -> None:
        self._deferred += 1

    def record_success(self) -> None:
        self._checked += 1

    def record_failure(self, target_id: str) -> None:
        self._checked += 1
        self._failures.append(target_id)

    def record_error(self, target_id: str, exc: Exception) -> None:
        self.record_failure(target_id)
        if isinstance(exc, CheckFailure):
            self._reasons[str(exc)] += 1
            return
        logger.error(f"{self.label}检查 {target_id} 失败: {exc}")

    def _failure_details(self) -> str:
        if not self._reasons:
            return ", ".join(self._failures)
        reasons = "，".join(f"{reason} × {n}" for reason, n in self._reasons.items())
        samples = ", ".join(self._failures[:5])
        return f"{reasons}，失败目标示例 {samples}"

    @property
    def checked_count(self) -> int:
        return self._checked

    @property
    def failure_ids(self) -> List[str]:
        return list(self._failures)

    def emit_summary(self, *, log_success_at_info: bool = False) -> None:
        if not self._checked and not self._deferred:
            self.reset()
            return

        deferred = f"{self._deferred} 个目标已合并，待补查。" if self._deferred else ""
        if self._failures:
            logger.warning(
                f"{deferred}"
                f"{self.label}本轮检查完成: {self._checked} 个目标, "
                f"{len(self._failures)} 个失败 ({self._failure_details()})"
            )
            self._success_cycles = 0
        elif self._deferred:
            log = logger.info if log_success_at_info else logger.debug
            log("{}本轮检查，{} 个成功，{}", self.label, self._checked, deferred)
            self._success_cycles = 0
        else:
            if log_success_at_info:
                logger.info(
                    "{}本轮检查完成: {} 个目标, 全部成功",
                    self.label,
                    self._checked,
                )
            else:
                logger.debug(
                    "{}本轮检查完成: {} 个目标, 全部成功",
                    self.label,
                    self._checked,
                )
            self._success_cycles += 1
            if self._success_cycles % SUCCESS_HEARTBEAT_CYCLES == 0:
                logger.info(
                    f"{self.label}运行正常，已连续 {self._success_cycles} 轮检查全部成功"
                )
        self.reset()

    def reset(self) -> None:
        self._reasons.clear()
        self._checked = 0
        self._failures.clear()
        self._deferred = 0
