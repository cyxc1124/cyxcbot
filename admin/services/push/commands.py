"""Manual release, ignore and abort commands. Clients cannot choose recipients."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from admin.services.push.queries import get_push_abort_status, get_push_batch
from shared.push import get_push_dispatcher
from shared.push.command_store import reserve_command


async def release_push_items(
    expected_versions: dict[int, int],
    *,
    actor: str,
    expected_interval_seconds: int | None = None,
    at_all: bool = False,
    command_id: str | None = None,
    allow_uncertain: bool = False,
) -> dict[str, Any]:
    result = await get_push_dispatcher().release_items(
        list(expected_versions),
        expected_versions=expected_versions,
        expected_interval_seconds=expected_interval_seconds,
        actor=actor,
        at_all=at_all,
        command_id=command_id,
        allow_uncertain=allow_uncertain,
        require_handler=True,
    )
    # The original decision is immutable. Delivery may have advanced on replay.
    return {
        "batch": await get_push_batch(result.batch_id) if result.batch_id else None,
        "accepted_ids": result.accepted_ids,
        "results": [asdict(row) for row in result.results],
        "interval_seconds": result.interval_seconds,
        "at_all": result.at_all,
    }


async def ignore_push_items(
    expected_versions: dict[int, int],
    *,
    actor: str,
    command_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    dispatcher = get_push_dispatcher()
    reason = reason.strip()
    async with dispatcher.session() as db, dispatcher.store.worker_transaction(db):
        command = await reserve_command(
            db,
            action="ignore",
            actor=actor,
            command_id=command_id,
            payload={"items": expected_versions, "reason": reason},
        )
        if command is not None and command.result is not None:
            return command.result
        ignored_ids, results = await dispatcher.store.ignore_items(
            list(expected_versions),
            expected_versions=expected_versions,
            actor=actor,
            reason=reason,
            session=db,
        )
        decision = {
            "ignored_ids": ignored_ids,
            "results": [asdict(row) for row in results],
        }
        if command is not None:
            command.result = decision
        return decision


async def abort_push_batch(batch_id: int, *, actor: str) -> dict[str, Any] | None:
    if await get_push_batch(batch_id) is None:
        return None
    await get_push_dispatcher().abort_batch(
        batch_id, actor=actor, wait_for_completion=False
    )
    return await get_push_abort_status(batch_id)
