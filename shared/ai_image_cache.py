"""Coordinate cache changes between Web Admin and the detector in this process."""

import asyncio

write_lock = asyncio.Lock()
generation = 0


def invalidate_pending_writes() -> None:
    global generation
    generation += 1
