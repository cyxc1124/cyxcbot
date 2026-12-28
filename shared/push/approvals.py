"""Approve immutable recipient plans and stage their single-use dispatch jobs."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.defaults import utcnow
from shared.db.models import PushBatch, PushDispatchJob
from shared.push import outbox
from shared.push.policy import read_policy
from shared.push.queue_store import PushQueueStore
from shared.push.roster import legacy_request
from shared.push.types import (
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_RUNNING,
    TRIGGER_MODE_AUTO,
    ItemActionResult,
    PushEnqueueRequest,
)


class IntervalConflict(ValueError):
    """The confirmed interval no longer matches the approval policy."""


@dataclass(frozen=True)
class ReleaseBatchResult:
    batch_id: int | None
    batch_status: str | None
    accepted_ids: list[int]
    results: list[ItemActionResult]
    interval_seconds: int
    at_all: bool
    ticket: str | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class StagedEvent:
    item_id: int
    batch_id: int | None
    interval_seconds: int
    at_all: bool
    auto_rate_limit_enabled: bool
    action: str
    ticket: str | None = field(default=None, compare=False, repr=False)
    committed: asyncio.Event = field(
        default_factory=asyncio.Event, compare=False, repr=False
    )


async def stage_event(
    store: PushQueueStore,
    request: PushEnqueueRequest,
    *,
    session: AsyncSession,
    run_id: str,
    auto_targets: set[tuple[str, str]],
    interval_seconds: int,
    auto_rate_limit_enabled: bool = False,
    auto_deadline_at: datetime | None = None,
    reopen_terminal: bool = False,
    epochs: dict[str, int],
    closing: Callable[[], bool],
) -> StagedEvent:
    """Join the cursor transaction. Re-ingestion never grants automatic approval."""
    recipients = set() if legacy_request(request) else auto_targets.copy()
    epochs = epochs.copy()
    out = await store.enqueue(request, session=session, reopen_terminal=reopen_terminal)
    event = StagedEvent(
        out.item_id,
        None,
        interval_seconds,
        request.at_all_configured,
        auto_rate_limit_enabled,
        out.action,
    )
    if out.action != "created" or not recipients or not epochs or closing():
        return event

    # A stop during selection must preserve the pending event and caller's cursor.
    async with session.begin_nested() as plan:
        batch = PushBatch(
            trigger_mode=TRIGGER_MODE_AUTO,
            created_by="system",
            total_items=1,
            interval_seconds=interval_seconds,
            at_all=event.at_all,
        )
        session.add(batch)
        await session.flush()
        accepted, _ = await store.claim_for_release(
            [out.item_id],
            batch_id=batch.id,
            session=session,
            epochs=epochs,
            recipients=recipients,
        )
        if not accepted or closing():
            await plan.rollback()
            return event
        ticket = outbox.stage_job(
            session,
            batch.id,
            run_id,
            auto_rate_limit_enabled=auto_rate_limit_enabled,
            auto_deadline_at=auto_deadline_at,
        )
        return replace(event, batch_id=batch.id, ticket=ticket)


def _closed_items(ids: list[int]) -> list[ItemActionResult]:
    return [
        ItemActionResult(i, "conflict", "系统正在关闭，本次未放行，请重启后重新确认")
        for i in ids
    ]


def closed_result(ids: list[int], interval: int, at_all: bool) -> ReleaseBatchResult:
    return ReleaseBatchResult(
        None,
        None,
        [],
        _closed_items(ids),
        interval,
        bool(at_all),
    )


async def _read_command(
    session: AsyncSession,
    key: str,
    signature: str,
    attempted: ReleaseBatchResult | None = None,
) -> ReleaseBatchResult | None:
    batch = await session.scalar(select(PushBatch).where(PushBatch.command_key == key))
    if batch is None:
        return None
    if batch.request_signature != signature:
        raise ValueError("同一操作标识不能用于不同的放行请求")
    data = json.loads(batch.result_json)
    if "interval_conflict" in data:
        raise IntervalConflict(data["interval_conflict"])
    accepted = data["accepted_ids"]
    ticket = None
    # Only the creator can recover its own handoff after an ambiguous COMMIT.
    if attempted and attempted.ticket and attempted.batch_id == batch.id:
        job = await session.get(PushDispatchJob, batch.id)
        if job and job.phase == outbox.READY and job.claim_token == attempted.ticket:
            ticket = attempted.ticket
    return ReleaseBatchResult(
        batch.id if accepted else None,
        batch.status if accepted else None,
        accepted,
        [ItemActionResult(**r) for r in data["results"]],
        batch.interval_seconds,
        batch.at_all,
        ticket,
    )


async def approve_release(
    store: PushQueueStore,
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    item_ids: list[int],
    *,
    run_id: str,
    actor: str = "admin",
    at_all: bool = False,
    interval_seconds: int | None = None,
    resolve_interval: Callable[[int | None], int],
    expected_versions: dict[int, int] | None = None,
    expected_interval_seconds: int | None = None,
    command_id: str | None = None,
    allow_uncertain: bool = False,
    handler_available: Callable[[str], bool] | None = None,
    epochs: dict[str, int],
    closing: Callable[[], bool],
) -> ReleaseBatchResult:
    """Commit one manual command. Replays read the stored decision without new rights."""
    ids = list(dict.fromkeys(int(i) for i in item_ids))
    if not ids or (closing() and not command_id):
        return closed_result(ids, resolve_interval(interval_seconds), at_all)

    epochs = epochs.copy()
    if expected_versions is not None:
        expected_versions = expected_versions.copy()
    key = signature = None
    if command_id:
        key = hashlib.sha256(json.dumps([actor, command_id]).encode()).hexdigest()
        parameters = [
            sorted(ids),
            expected_versions,
            at_all,
            interval_seconds,
            allow_uncertain,
        ]
        # Preserve the signature of commands issued before interval confirmation.
        if expected_interval_seconds is not None:
            parameters.append(expected_interval_seconds)
        signature = hashlib.sha256(
            json.dumps(parameters, sort_keys=True).encode()
        ).hexdigest()
        # Release the read snapshot before competing for the unique command key.
        async with session_factory() as session:
            prior = await _read_command(session, key, signature)
            if prior is not None:
                return prior

    attempted = None
    interval_conflict = None
    try:
        async with session_factory() as session, store.write_turn(session):
            if interval_seconds is None:
                from shared.config.service import get_config_service

                saved = await read_policy(session, lock=True)
                config = get_config_service()
                # This read can precede the settings writer's COMMIT reply,
                # even when the command itself is rejected or rolls back.
                config.observe_push_policy(saved)
                interval = max(
                    saved.release_interval(config.push_effective),
                    config.pending_release_interval,
                )
            else:
                interval = resolve_interval(interval_seconds)
            batch = PushBatch(
                command_key=key,
                request_signature=signature,
                created_by=actor or "admin",
                interval_seconds=interval,
                at_all=bool(at_all),
            )
            session.add(batch)
            # Resolve a racing retry by its unique key before comparing the new policy.
            await session.flush()
            ticket = None
            if (
                expected_interval_seconds is not None
                and expected_interval_seconds != interval
            ):
                interval_conflict = (
                    f"同一目标发送间隔已变更为 {interval} 秒，请重新确认放行"
                )
                if not key:
                    raise IntervalConflict(interval_conflict)
                accepted, results = [], []
            elif closing():
                accepted, results = [], _closed_items(ids)
            else:
                # The outer transaction keeps the unique command key even when
                # shutdown rolls back the recipients, their versions and the job.
                async with session.begin_nested() as plan:
                    accepted, results = await store.claim_for_release(
                        ids,
                        batch_id=batch.id,
                        session=session,
                        expected_versions=expected_versions,
                        epochs=epochs,
                        allow_uncertain=allow_uncertain,
                        handler_available=handler_available,
                    )
                    if accepted:
                        ticket = outbox.stage_job(session, batch.id, run_id)
                    await session.flush()
                    if closing():
                        await plan.rollback()
                        ticket = None
                        accepted, results = [], _closed_items(ids)
            batch.total_items = len(accepted)
            if key:
                decision = dict(
                    accepted_ids=accepted, results=[asdict(r) for r in results]
                )
                if interval_conflict:
                    decision["interval_conflict"] = interval_conflict
                batch.result_json = json.dumps(decision, ensure_ascii=False)
                if not accepted:
                    batch.trigger_mode = "command"
                    batch.status = BATCH_STATUS_COMPLETED
                    batch.finished_at = utcnow()
            elif not accepted:
                await session.delete(batch)
            attempted = ReleaseBatchResult(
                batch.id if accepted else None,
                BATCH_STATUS_RUNNING if accepted else None,
                accepted,
                results,
                interval,
                bool(at_all),
                ticket,
            )
            await session.commit()
    except Exception as error:
        # The key may belong to a concurrent writer, or our COMMIT reply was lost.
        # Never issue another approval while resolving an ambiguous outcome.
        if not key or (attempted is None and not isinstance(error, IntegrityError)):
            raise
        async with session_factory() as session:
            prior = await _read_command(session, key, signature, attempted)
            if prior is not None:
                return prior
        raise
    # An interval change ends this command even if the administrator later
    # restores the old setting. Report the conflict only after it is durable.
    if interval_conflict:
        raise IntervalConflict(interval_conflict)
    return attempted
