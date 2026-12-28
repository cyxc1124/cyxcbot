"""Cancellation contract for short, local transaction handoffs."""

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import contextmanager
from typing import Any

from sqlalchemy.exc import OperationalError


def sqlite_contention(exc: Exception) -> bool:
    # Extended BUSY/LOCKED codes still have the same low byte.
    code = (
        getattr(exc.orig, "sqlite_errorcode", None)
        if isinstance(exc, OperationalError)
        else None
    )
    return isinstance(code, int) and (code & 0xFF) in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


async def retry_transaction[T](
    operation: Callable[[], Awaitable[T]],
    *,
    on_retry: Callable[[], Awaitable[None]] | None = None,
    retryable: Callable[[Exception], bool] | None = None,
) -> T:
    """Retry a local transaction only. The transport must never be inside this callback."""
    for delay in (0.05, 0.15):
        try:
            return await operation()
        except Exception as exc:
            if retryable is not None and not retryable(exc):
                raise
            if on_retry is not None:
                await on_retry()
            await asyncio.sleep(delay)
    return await operation()


async def finish_handoff[T](work: Coroutine[Any, Any, T]) -> T:
    """Delay cancellation until the short transaction handoff is complete."""
    task = asyncio.create_task(work)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = task.result()
    if cancelled is not None:
        raise cancelled
    return result


@contextmanager
def bounded_priority(acquired: asyncio.Lock):
    """Give an acquired turn to the next waiter after 50 ms, even if I/O stalls.

    This orders contenders only. Database transactions, submission checks and
    the network semaphore remain authoritative after the grace period.
    """
    owned = True

    def relinquish():
        nonlocal owned
        if owned:
            owned = False
            acquired.release()

    timer = asyncio.get_running_loop().call_later(0.05, relinquish)
    try:
        yield
    finally:
        timer.cancel()
        relinquish()
