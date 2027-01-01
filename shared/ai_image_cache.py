"""Coordinate cache changes between Web Admin and the detector in this process."""

import asyncio
from contextlib import asynccontextmanager

write_lock = asyncio.Lock()
generation = 0


def invalidate_pending_writes() -> None:
    global generation
    generation += 1


@asynccontextmanager
async def settings_write(values: dict[str, str]):
    """A disable commit must revoke older detections even if reloads coalesce."""
    if values.get("ai_image_cache_enabled") != "false":
        yield
        return
    async with write_lock:
        yield
        # 持久化失败时不撤销原任务，提交成功后再释放写锁。
        invalidate_pending_writes()
