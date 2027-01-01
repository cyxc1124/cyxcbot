"""Helpers for summarizing periodic monitor check logs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import List

from nonebot.log import logger

SUCCESS_HEARTBEAT_CYCLES = 10


@dataclass
class _PollDiagnostics:
    reason: str | None = None
    traceback: TracebackType | None = None
    closed: bool = False
    stale: bool = False


class StaleCheck(Exception):
    """The subscription, cursor or session no longer owns this poll."""


class PollFailureCollector:
    """Collect safe failure reasons across a single target's child tasks."""

    def __init__(self, name: str) -> None:
        self._current: ContextVar[_PollDiagnostics | None] = ContextVar(
            name, default=None
        )

    @contextmanager
    def collect(self) -> Iterator[_PollDiagnostics]:
        poll = _PollDiagnostics()
        with self._current.set(poll):
            try:
                yield poll
            finally:
                # A deferred check can inherit a context whose summary has closed.
                poll.closed = True

    def mark_stale(self) -> None:
        poll = self._current.get()
        if poll is not None and not poll.closed:
            poll.stale = True

    def record(self, reason: str, traceback: TracebackType | None = None) -> bool:
        poll = self._current.get()
        if poll is None or poll.closed:
            return False
        # An earlier internal error can be followed by a failed page request.
        if poll.traceback is None:
            poll.reason = reason
            poll.traceback = traceback
        return True


class CheckFailure(Exception):
    """Safe reason, with an optional traceback for unexpected internal errors."""

    def __init__(self, reason: str, traceback: TracebackType | None = None) -> None:
        super().__init__(reason)
        self.traceback = traceback
        self.location = ""

    @classmethod
    def internal(cls, name: str, tb: TracebackType | None) -> CheckFailure:
        # 内部请求的栈帧可包含响应对象。只提取出错位置，不保留原异常及其因果链。
        failure = cls(name)
        if tb is not None:
            while tb.tb_next is not None:
                tb = tb.tb_next
            code = tb.tb_frame.f_code
            failure.location = (
                f"{code.co_name}，{Path(code.co_filename).name}:{tb.tb_lineno}"
            )
        return failure


class CheckCycleLogger:
    """Accumulate per-target check results and emit one summary per cycle."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.generation = 0
        self._reasons: Counter[str] = Counter()
        self._checked = 0
        self._failures: List[str] = []
        self._success_cycles = 0
        self._deferred = 0
        self._logged_exception = False

    def record_deferred(self) -> None:
        self._deferred += 1

    def record_success(self) -> None:
        self._checked += 1

    def record_failure(self, target_id: str) -> None:
        self._checked += 1
        self._failures.append(target_id)

    def record_error(self, target_id: str, exc: BaseException) -> None:
        self.record_failure(target_id)
        if not isinstance(exc, CheckFailure):
            exc = CheckFailure.internal(type(exc).__name__, exc.__traceback__)
        self._reasons[str(exc)] += 1
        if self._logged_exception:
            return
        if exc.location:
            self._logged_exception = True
            logger.error(
                "{}检查 {} 异常: {}（{}）",
                self.label,
                target_id,
                str(exc),
                exc.location,
            )
        elif exc.traceback is not None:
            self._logged_exception = True
            detail = CheckFailure(str(exc)).with_traceback(exc.traceback)
            logger.opt(exception=detail).error(
                "{}检查 {} 异常: {}", self.label, target_id, str(exc)
            )

    def _failure_details(self) -> str:
        samples = ", ".join(self._failures[:5])
        if not self._reasons:
            return samples if len(self._failures) <= 5 else f"失败目标示例 {samples}"
        reasons = "，".join(f"{reason} × {n}" for reason, n in self._reasons.items())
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
        self.generation += 1
        self._reasons.clear()
        self._checked = 0
        self._failures.clear()
        self._deferred = 0
        self._logged_exception = False
