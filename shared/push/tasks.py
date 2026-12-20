"""Cancellation contract for short, local transaction handoffs."""

import asyncio
from collections.abc import Coroutine
from typing import Any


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
