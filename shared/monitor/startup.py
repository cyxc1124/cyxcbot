"""Safe diagnostics for monitor startup and cleanup failures."""

from collections.abc import Callable
from inspect import isawaitable
from pathlib import Path
from typing import Literal

from nonebot.log import logger


def log_monitor_failure(
    message: str, exc: Exception, *, level: Literal["ERROR", "WARNING"] = "ERROR"
) -> None:
    # Web 日志入队后不会保留 traceback，先记录出错位置。原异常及其因果链可能包含凭据。
    name = type(exc).__name__
    tb = exc.__traceback__
    detail = RuntimeError(name).with_traceback(tb)
    location = ""
    if tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        location = f"（{code.co_name}，{Path(code.co_filename).name}:{tb.tb_lineno}）"
    logger.opt(exception=detail, depth=1).log(
        level, "{}: {}{}", message, name, location
    )


async def cleanup_monitor(*steps: tuple[str, Callable[[], object]]) -> bool:
    """按顺序释放独立资源。已自行记录失败的步骤返回 False，取消仍向外传播。"""
    complete = True
    for message, action in steps:
        try:
            result = action()
            if isawaitable(result):
                result = await result
            if result is False:
                complete = False
        except Exception as exc:
            complete = False
            log_monitor_failure(message, exc, level="WARNING")
    return complete
