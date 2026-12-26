"""Keep each continuous subscription's pin baseline beyond queue retention."""

import json
from collections.abc import Iterable

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, with_expression

from shared.adapter.ids import normalize_target_id
from shared.db.models import (
    DynamicMonitorState,
    PushAttempt,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.types import (
    EVENT_TYPE_PINNED,
    PLUGIN_DYNAMIC_MONITOR,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
)


async def load_pin_facts(db: AsyncSession, items: Iterable[PushQueueItem]) -> None:
    """Project the attempt log for each pin target before detaching or discarding it."""
    ids = [item.id for item in items if item.event_type == EVENT_TYPE_PINNED]
    if not ids:
        return
    t = PushQueueTarget
    attempt = select(PushAttempt.id).where(PushAttempt.target_pk == t.id)
    body = attempt.where(PushAttempt.part_key.startswith("body:"))
    # An imported cursor can predate the log, even after a later retry. Every
    # modern advance past body:0 has a corresponding confirmed or missing row.
    legacy_body = (
        t.part_progress > case((t.had_at_all_prefix, 1), else_=0)
    ) & ~attempt.where(PushAttempt.part_key == "body:0").exists()
    # An unknown body can require a later revert even without a confirmed
    # receipt. A live reservation is considered only by readers of the pin.
    fact = case(
        (
            body.where(
                PushAttempt.status.in_(("confirmed", "unknown", "legacy_unknown"))
            ).exists(),
            "possible",
        ),
        (legacy_body, "possible"),
        (body.where(PushAttempt.status == "reserved").exists(), "reserved"),
        (attempt.exists(), "none"),
    )
    await db.scalars(
        select(t)
        .where(t.item_id.in_(ids))
        .options(with_expression(t.pin_body_fact, fact))
        .execution_options(populate_existing=True)
    )


def _has_pin_body(target: PushQueueTarget, include_in_flight: bool) -> bool:
    if target.status == TARGET_STATUS_SENT:
        return True
    if target.pin_body_fact is not None:
        return target.pin_body_fact == "possible" or (
            include_in_flight
            and target.in_flight_part is not None
            and target.pin_body_fact == "reserved"
        )
    # Legacy receipts without per-part attempts.
    return (
        target.part_progress > int(bool(target.had_at_all_prefix))
        or target.status == TARGET_STATUS_UNCERTAIN
        or (include_in_flight and target.in_flight_part is not None)
    )


def pin_origins_with_receipts(
    state: DynamicMonitorState,
    item: PushQueueItem | None,
    *,
    include_in_flight: bool = True,
) -> dict[str, list]:
    """Only a sent, partially sent or unconfirmed change replaces a target's baseline."""
    origins = dict(state.pin_origins or {})
    if (
        item is None
        or state.pinned_queue_item_id != item.id
        or item.source_plugin != PLUGIN_DYNAMIC_MONITOR
        or item.event_type != EVENT_TYPE_PINNED
        or item.source_key != state.uid
        or item.event_id != str(state.pinned_dynamic_id)
    ):
        return origins
    # Upgrade from a queue which stored the baseline in the message only.
    payload = json.loads(item.payload_json or "{}") if state.pin_origins is None else {}
    default = payload.get("previous_pinned_id") or state.pinned_dynamic_id
    legacy = payload.get("pin_origins") or {}
    overrides = {}
    for old_key, value in legacy.items():
        kind, _, recipient = old_key.partition(":")
        key = f"{kind}:{normalize_target_id(recipient)}"
        overrides[key] = legacy.get(key, value)
    for target in item.targets:
        key = f"{target.target_type}:{normalize_target_id(target.target_id)}"
        saved = origins.get(key)
        if saved and saved[0] != target.subscription_id:
            # A previous incarnation's receipt cannot replace a new baseline.
            continue
        if _has_pin_body(target, include_in_flight):
            origins[key] = [target.subscription_id, state.pinned_dynamic_id]
        elif key not in origins:
            origins[key] = [
                target.subscription_id,
                int(overrides.get(key, default)),
            ]
    return origins


async def remember_uncertain_pin(db: AsyncSession, item: PushQueueItem) -> None:
    """Ignoring an unconfirmed target changes its status to skipped; retain that fact."""
    state = await db.get(DynamicMonitorState, item.source_key, with_for_update=True)
    if state is None or state.pinned_queue_item_id != item.id:
        return
    # Other authorized recipients can still finish normally after this decision.
    state.pin_origins = pin_origins_with_receipts(state, item, include_in_flight=False)


async def preserve_pin_origins(db: AsyncSession, item_ids: list[int]) -> None:
    """Fold the latest pin's delivery facts into monitor state before deletion."""
    states = {
        row.pinned_queue_item_id: row
        for row in await db.scalars(
            select(DynamicMonitorState)
            .where(DynamicMonitorState.pinned_queue_item_id.in_(item_ids))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    # The payload can include large inline media. Keep only a small page alive.
    ids = list(states)
    for start in range(0, len(ids), 16):
        items = (
            await db.scalars(
                select(PushQueueItem)
                .where(PushQueueItem.id.in_(ids[start : start + 16]))
                .options(selectinload(PushQueueItem.targets))
                .execution_options(populate_existing=True)
            )
        ).all()
        await load_pin_facts(db, items)
        for item in items:
            state = states[item.id]
            state.pin_origins = pin_origins_with_receipts(state, item)
            state.pinned_queue_item_id = None
        await db.flush()
