"""Cancellation contract for short, local transaction handoffs."""

import asyncio
import sqlite3
from collections.abc import Coroutine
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
