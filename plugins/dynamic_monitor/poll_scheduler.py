"""动态监控 APScheduler 轮询任务注册。"""

from typing import Callable

from apscheduler.jobstores.base import JobLookupError
from nonebot.log import logger
from nonebot_plugin_apscheduler import scheduler

from shared.monitor.startup import log_monitor_failure

DYNAMIC_MONITOR_JOB_ID = "dynamic_monitor_check"


def register_poll_job(
    *,
    use_stagger_poll: bool,
    uid_count: int,
    monitor_interval: int,
    stagger_callback: Callable,
    batch_callback: Callable,
    schedule: dict,
) -> None:
    """注册或替换动态监控轮询定时任务。"""
    if use_stagger_poll:
        tick = schedule["tick_interval_seconds"]
        callback = stagger_callback
        mode_label = "分散检查"
    else:
        tick = monitor_interval
        callback = batch_callback
        mode_label = "批量检查"

    scheduler.add_job(
        callback,
        "interval",
        seconds=tick,
        id=DYNAMIC_MONITOR_JOB_ID,
        replace_existing=True,
        max_instances=1,
        misfire_grace_time=60,
    )
    logger.info(
        "动态监控调度({}): {} 个UP主, "
        "定时 {:.1f}秒, "
        "每人周期约 {:.0f}秒, "
        "峰值约 {:.2f} 次/秒",
        mode_label,
        uid_count,
        tick,
        schedule["per_target_cycle_seconds"],
        schedule["requests_per_second_peak"],
    )
    if schedule.get("warning"):
        logger.warning(schedule["warning"])


def remove_poll_job() -> bool:
    """移除动态监控轮询定时任务。"""
    try:
        scheduler.remove_job(DYNAMIC_MONITOR_JOB_ID)
        logger.info("动态监控定时任务已从调度器移除")
    except JobLookupError:
        # 启动失败时轮询任务可能尚未注册。
        return True
    except Exception as exc:
        log_monitor_failure("移除动态监控定时任务失败", exc, level="WARNING")
        return False
    return True
