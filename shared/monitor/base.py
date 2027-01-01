"""Shared polling / delivery plumbing for dynamic, live and X monitors."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from nonebot.log import logger

from shared.monitor.background_task import spawn_background_task
from shared.monitor.check_cycle import (
    CheckCycleLogger,
    PollFailureCollector,
    StaleCheck,
)
from shared.monitor.concurrency import run_with_concurrency


class PollingMonitorMixin:
    """分散 / 批量 / 手动检查的公共实现。

    子类需设置 ``_monitor_label``，并实现 ``_target_ids`` 与 ``_check_target``
    （拉取失败返回 False，合并待补查返回 None）；``__init__`` 中需创建 ``is_running``、``last_check_at`` 与
    ``_cycle_logger``。
    """

    _monitor_label = ""

    is_running: bool
    last_check_at: Optional[str]
    _cycle_logger: CheckCycleLogger

    def _target_ids(self) -> List[str]:
        raise NotImplementedError

    async def _check_target(self, target_id: str) -> bool | None:
        raise NotImplementedError

    def _poll_guard(self, target_id: str) -> Callable[[], bool]:
        """Capture the target identity to recheck when a scheduled result is reported."""
        return lambda: self.is_running

    def _touch_last_check_at(self) -> None:
        self.last_check_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    async def _check_all_targets(self) -> None:
        """批量检查全部目标，由 APScheduler 调用。"""
        if not self.is_running:
            logger.debug("监控已停止，跳过本次检查")
            return

        target_ids = self._target_ids()
        if not target_ids:
            return

        try:
            guards = [self._poll_guard(key) for key in target_ids]
            results = await run_with_concurrency(target_ids, self._check_target)
            # 停机时在途请求可能以 False 结束，不能把整轮取消统计为故障。
            if not self.is_running:
                self._cycle_logger.reset()
                return
            # 某个请求先返回后，等待同批其他请求期间仍可能被退订。
            current = False
            for target_id, ok, valid in zip(target_ids, results, guards):
                if isinstance(ok, StaleCheck) or not valid():
                    continue
                current = True
                if isinstance(ok, BaseException):
                    self._cycle_logger.record_error(target_id, ok)
                elif ok is None:
                    self._cycle_logger.record_deferred()
                elif ok is False:
                    self._cycle_logger.record_failure(target_id)
                else:
                    self._cycle_logger.record_success()

            if not current:
                return
            if self._cycle_logger.checked_count:
                self._touch_last_check_at()
            self._cycle_logger.emit_summary()
        except Exception:
            logger.opt(exception=True).error("{}检查出错", self._monitor_label)

    async def run_manual_check(
        self, target_ids: Optional[List[str]] = None
    ) -> Dict[str, List[str]]:
        """检查指定或全部目标（手动触发时使用）。"""
        if not self.is_running:
            logger.debug("监控已停止，跳过本次检查")
            return {"checked": [], "failed": []}

        ids = target_ids if target_ids is not None else self._target_ids()
        cycle = CheckCycleLogger(f"{self._monitor_label}（手动）")
        checked: List[str] = []
        failed: List[str] = []
        deferred: List[str] = []

        try:
            results = await run_with_concurrency(ids, self._check_target)
            for target_id, ok in zip(ids, results):
                if isinstance(ok, StaleCheck):
                    # 手动调用仍按未完成返回，但不把过期观测纳入故障汇总。
                    failed.append(target_id)
                elif isinstance(ok, BaseException):
                    if self.is_running:
                        cycle.record_error(target_id, ok)
                    failed.append(target_id)
                elif ok is None:
                    cycle.record_deferred()
                    deferred.append(target_id)
                elif ok is False:
                    cycle.record_failure(target_id)
                    failed.append(target_id)
                else:
                    cycle.record_success()
                    checked.append(target_id)

            # 即使监控刚刚停止，仍向调用方返回各目标的实际结果。
            if self.is_running:
                if cycle.checked_count:
                    self._touch_last_check_at()
                cycle.emit_summary(log_success_at_info=True)
        except Exception:
            logger.opt(exception=True).error("{}检查出错", self._monitor_label)

        outcome = {"checked": checked, "failed": failed}
        if deferred:
            outcome["deferred"] = deferred
        return outcome


class StaggeredPollingMixin(PollingMonitorMixin):
    """在批量检查之外支持分散检查（每次 tick 只查一个目标）。

    ``__init__`` 中还需创建 ``_stagger_index``。
    """

    _stagger_index: int

    async def _check_next_target(self) -> None:
        """分散检查：每次 tick 只检查下一个目标，由 APScheduler 调用。"""
        if not self.is_running:
            logger.debug("监控已停止，跳过本次检查")
            return

        target_ids = self._target_ids()
        if not target_ids:
            return

        if self._stagger_index >= len(target_ids):
            self._stagger_index = 0

        target_id = target_ids[self._stagger_index]
        self._stagger_index = (self._stagger_index + 1) % len(target_ids)
        cycle_completed = self._stagger_index == 0
        generation = self._cycle_logger.generation
        valid = self._poll_guard(target_id)

        try:
            ok = await self._check_target(target_id)
        except Exception as exc:
            ok = exc

        if not self.is_running:
            self._cycle_logger.reset()
            return
        # 重载可能已经重置分散检查并开始了新一轮。
        if self._cycle_logger.generation != generation:
            return
        if not isinstance(ok, StaleCheck) and valid():
            if isinstance(ok, BaseException):
                self._cycle_logger.record_error(target_id, ok)
            elif ok is None:
                self._cycle_logger.record_deferred()
            elif ok is False:
                self._cycle_logger.record_failure(target_id)
            else:
                self._cycle_logger.record_success()
                if not cycle_completed:
                    self._touch_last_check_at()

        # 末目标过期时仍须结算本轮此前完成的有效检查。
        if cycle_completed:
            if self._cycle_logger.checked_count:
                self._touch_last_check_at()
            self._cycle_logger.emit_summary()


@dataclass
class _TargetDeliveryCheck:
    check: Callable[[str], Awaitable[bool]]
    fetching: bool = True
    deliveries: int = 0
    again: bool = False


class DeliveryGuardMixin:
    """check generation 防过期 + 后台投递任务管理（动态 / X 监控共用）。

    子类需实现 ``_is_active_target``，并在 ``__init__`` 中创建 ``_check_generation``
    与 ``_delivery_tasks``。
    """

    _delivery_task_name = "投递"
    _recheck_failures: PollFailureCollector | None = None

    is_running: bool
    _check_generation: Dict[str, int]
    _delivery_tasks: set[asyncio.Task]

    def _is_active_target(self, target_id: str) -> bool:
        raise NotImplementedError

    def _bump_check_generation(self, target_id: str) -> None:
        self._check_generation[target_id] = self._check_generation.get(target_id, 0) + 1

    def _check_still_valid(self, target_id: str, check_generation: int) -> bool:
        """fetch 后的异步阶段是否仍对应当前 generation（停用/重启用后应视为过期）。"""
        return self._is_active_target(target_id) and (
            self._check_generation.get(target_id, 0) == check_generation
        )

    def __init__(self) -> None:
        self._target_delivery_checks: dict[tuple[str, int], _TargetDeliveryCheck] = {}

    async def _coalesce_delivery_check(
        self, target_id: str, check: Callable[[str], Awaitable[bool]]
    ) -> bool | None:
        key = (target_id, self._check_generation.get(target_id, 0))
        current = self._target_delivery_checks.get(key)
        if current is not None:
            current.again = True
            return None

        current = self._target_delivery_checks[key] = _TargetDeliveryCheck(check)
        try:
            return await check(target_id)
        finally:
            current.fetching = False
            self._finish_delivery_check(key, current)

    def _finish_delivery_check(
        self, key: tuple[str, int], current: _TargetDeliveryCheck
    ) -> None:
        if current.fetching or current.deliveries:
            return
        del self._target_delivery_checks[key]
        if current.again and self.is_running and self._check_still_valid(*key):
            self._spawn_delivery_task(
                self._recheck(key, current.check),
                name=f"{self._monitor_label}补查 {key[0]}",
            )

    def _recheck_guard(self, key: tuple[str, int]) -> Callable[[], bool]:
        return lambda: self.is_running and self._check_still_valid(*key)

    async def _recheck(
        self, key: tuple[str, int], check: Callable[[str], Awaitable[bool]]
    ) -> None:
        active = self._recheck_guard(key)
        if not active():
            return
        with (
            self._recheck_failures.collect()
            if self._recheck_failures
            else nullcontext()
        ) as poll:
            result = await self._coalesce_delivery_check(key[0], check)
        if result is None or not active() or (poll and poll.stale):
            return
        self._touch_last_check_at()
        if result:
            logger.debug("{}补查 {} 成功", self._monitor_label, key[0])
        elif poll and poll.reason:
            logger.warning(
                "{}补查 {} 失败: {}", self._monitor_label, key[0], poll.reason
            )
        else:
            logger.warning("{}补查 {} 失败", self._monitor_label, key[0])

    def _spawn_delivery_task(
        self, coro, *, name: str | None = None, target: tuple[str, int] | None = None
    ) -> None:
        task = spawn_background_task(
            name or self._delivery_task_name, coro, tasks=self._delivery_tasks
        )
        current = (
            self._target_delivery_checks.get(target) if target is not None else None
        )
        if current is not None:
            current.deliveries += 1

            def release(_task: asyncio.Task) -> None:
                current.deliveries -= 1
                self._finish_delivery_check(target, current)

            task.add_done_callback(release)

    async def _drain_pending_deliveries(self) -> None:
        """等待所有后台投递任务完成。"""
        while self._delivery_tasks:
            tasks = self._delivery_tasks.copy()
            await asyncio.gather(*tasks, return_exceptions=True)
            # gather on completed tasks can return before their done callbacks.
            # Retire this snapshot without losing tasks spawned during the wait.
            self._delivery_tasks.difference_update(tasks)
