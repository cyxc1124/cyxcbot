"""Keep each continuous subscription's pin baseline beyond queue retention."""

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import batched

from sqlalchemy import case, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, with_expression

from shared.adapter.ids import normalize_target_id
from shared.db.models import (
    DynamicMonitorState,
    PushAttempt,
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.permit import LocalReservation
from shared.push.types import (
    EVENT_TYPE_PINNED,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
)


@dataclass
class PendingPinChange:
    """A witnessed break remains binding until its replacement is committed."""

    previous: int
    cleared: bool = False
    anchor: int | None = None

    def matches(self, state: DynamicMonitorState) -> bool:
        return self.previous == state.pinned_dynamic_id and (
            self.anchor is None or self.anchor == state.pinned_queue_item_id
        )


@dataclass
class _PinRound:
    # Legacy baselines belonged to the individual payload, not its siblings.
    previous: dict[int, tuple[int | None, dict]] = field(default_factory=dict)
    targets: list[tuple[int, PushQueueTarget, LocalReservation | None]] = field(
        default_factory=list
    )


def _legacy_origins(raw: str | None) -> tuple[int | None, dict]:
    payload = json.loads(raw or "{}")
    legacy = payload.get("pin_origins") or {}
    overrides = {}
    for old_key, value in legacy.items():
        kind, _, recipient = old_key.partition(":")
        key = f"{kind}:{normalize_target_id(recipient)}"
        overrides[key] = legacy.get(key, value)
    return payload.get("previous_pinned_id"), overrides


async def _load_rounds(
    db: AsyncSession, keys: set[tuple[str, str]]
) -> dict[tuple[str, str], _PinRound]:
    if not keys:
        return {}
    item = PushQueueItem
    state = DynamicMonitorState
    rounds = {}
    owners = {}
    # Rotation archives every prior body of this event. Stream old payloads
    # only when the monitor had no per-recipient baselines of its own.
    rows = await db.stream(
        select(
            item.id,
            item.source_key,
            item.event_id,
            case((state.pin_origins.is_(None), item.payload_json)),
        )
        .outerjoin(state, state.uid == item.source_key)
        .where(
            item.source_plugin == PLUGIN_DYNAMIC_MONITOR,
            item.platform == PLATFORM_BILIBILI,
            item.event_type == EVENT_TYPE_PINNED,
            ~item.dedupe_key.startswith("archived:"),
            tuple_(item.source_key, item.event_id).in_(keys),
        )
        .order_by(item.id)
        .execution_options(yield_per=16)
    )
    try:
        async for pk, uid, event_id, payload in rows:
            owner = rounds.setdefault((uid, event_id), _PinRound())
            owner.previous[pk] = _legacy_origins(payload)
            owners[pk] = owner
    finally:
        await rows.close()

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
    reserved = aliased(PushAttempt)
    fact = case(
        (
            body.where(
                PushAttempt.status.in_(("confirmed", "unknown", "legacy_unknown"))
            ).exists(),
            "possible",
        ),
        (legacy_body, "possible"),
        (reserved.id.is_not(None), "reserved"),
        (attempt.exists(), "none"),
    )
    for ids in batched(owners, 400):
        targets = await db.execute(
            select(t, reserved.batch_id, reserved.claim_token, reserved.id)
            .outerjoin(
                reserved,
                (reserved.target_pk == t.id)
                & (reserved.status == "reserved")
                & reserved.part_key.startswith("body:"),
            )
            .where(t.item_id.in_(ids))
            .order_by(t.item_id, t.id)
            .options(with_expression(t.pin_body_fact, fact))
            .execution_options(populate_existing=True)
        )
        for target, batch, token, attempt_id in targets:
            reservation = (
                LocalReservation(batch, target.id, token, attempt_id) if token else None
            )
            owners[target.item_id].targets.append((target.item_id, target, reservation))
    return rounds


async def load_pin_facts(db: AsyncSession, items: Iterable[PushQueueItem]) -> None:
    """Attach the current round without expanding any snapshot's own audience."""
    pins = [
        item
        for item in items
        if item.event_type == EVENT_TYPE_PINNED
        and item.source_plugin == PLUGIN_DYNAMIC_MONITOR
        and item.platform == PLATFORM_BILIBILI
    ]
    rounds = await _load_rounds(db, {(item.source_key, item.event_id) for item in pins})
    for item in pins:
        item._pin_round = rounds.get((item.source_key, item.event_id), _PinRound())


def _has_pin_body(
    target: PushQueueTarget,
    include_in_flight: bool,
    reservation: LocalReservation | None,
) -> bool:
    if target.status == TARGET_STATUS_SENT:
        return True
    if target.pin_body_fact is not None:
        return target.pin_body_fact == "possible" or (
            include_in_flight
            and target.in_flight_part is not None
            and target.pin_body_fact == "reserved"
            # take_permit drops this proof synchronously at transport entry.
            # Missing proof (including after restart) remains ambiguous.
            and not (reservation and reservation.pending())
        )
    # Legacy receipts without per-part attempts.
    return (
        target.part_progress > int(bool(target.had_at_all_prefix))
        or target.status == TARGET_STATUS_UNCERTAIN
        or (include_in_flight and target.in_flight_part is not None)
    )


def _merge_origins(
    state: DynamicMonitorState, current: _PinRound, *, include_in_flight: bool
) -> dict[str, list]:
    origins = dict(state.pin_origins or {})
    for item_id, target, reservation in current.targets:
        key = f"{target.target_type}:{normalize_target_id(target.target_id)}"
        saved = origins.get(key)
        if saved and saved[0] != target.subscription_id:
            # A previous incarnation's receipt cannot replace a new baseline.
            continue
        if _has_pin_body(target, include_in_flight, reservation):
            origins[key] = [target.subscription_id, state.pinned_dynamic_id]
        elif key not in origins and state.pin_origins is None:
            default, overrides = current.previous[item_id]
            origins[key] = [
                target.subscription_id,
                int(overrides.get(key, default or state.pinned_dynamic_id)),
            ]
    return origins


def pin_origins_with_receipts(
    state: DynamicMonitorState,
    item: PushQueueItem | None,
    *,
    include_in_flight: bool = True,
) -> dict[str, list]:
    """Only a sent, partially sent or unconfirmed change replaces a target's baseline."""
    if (
        item is None
        or item.source_plugin != PLUGIN_DYNAMIC_MONITOR
        or getattr(item, "platform", None) not in (None, PLATFORM_BILIBILI)
        or item.event_type != EVENT_TYPE_PINNED
        or item.source_key != state.uid
        or item.event_id != str(state.pinned_dynamic_id)
        or (getattr(item, "dedupe_key", None) or "").startswith("archived:")
    ):
        return dict(state.pin_origins or {})
    current = getattr(item, "_pin_round", None)
    if current is None:
        # Detached legacy callers may only have one unprojected snapshot.
        if item.id != state.pinned_queue_item_id:
            return dict(state.pin_origins or {})
        raw = item.payload_json if state.pin_origins is None else None
        current = _PinRound(
            {item.id: _legacy_origins(raw)},
            [(item.id, target, None) for target in item.targets],
        )
    if item.id not in current.previous or (
        state.pinned_queue_item_id is not None
        and state.pinned_queue_item_id not in current.previous
    ):
        return dict(state.pin_origins or {})
    return _merge_origins(state, current, include_in_flight=include_in_flight)


async def remember_uncertain_pin(db: AsyncSession, item: PushQueueItem) -> None:
    """Ignoring an unconfirmed target changes its status to skipped; retain that fact."""
    state = await db.get(
        DynamicMonitorState,
        item.source_key,
        with_for_update=True,
        populate_existing=True,
    )
    if state is None or item.event_id != str(state.pinned_dynamic_id):
        return
    # Other authorized recipients can still finish normally after this decision.
    state.pin_origins = pin_origins_with_receipts(state, item, include_in_flight=False)


async def preserve_pin_origins(db: AsyncSession, item_ids: list[int]) -> None:
    """Fold current receipts and keep a surviving pointer across cleanup pages."""
    item = PushQueueItem
    monitor = DynamicMonitorState
    sources = select(item.source_key).where(
        item.id.in_(item_ids),
        item.source_plugin == PLUGIN_DYNAMIC_MONITOR,
        item.event_type == EVENT_TYPE_PINNED,
        item.platform == PLATFORM_BILIBILI,
        ~item.dedupe_key.startswith("archived:"),
    )
    states = (
        await db.scalars(
            select(monitor)
            .where(
                or_(
                    monitor.uid.in_(sources), monitor.pinned_queue_item_id.in_(item_ids)
                )
            )
            .order_by(monitor.uid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    removed = set(item_ids)
    rounds = await _load_rounds(
        db, {(state.uid, str(state.pinned_dynamic_id)) for state in states}
    )
    for state in states:
        current = rounds.get((state.uid, str(state.pinned_dynamic_id)))
        anchor = state.pinned_queue_item_id
        if (
            current
            and removed.intersection(current.previous)
            and (anchor is None or anchor in current.previous)
        ):
            state.pin_origins = _merge_origins(state, current, include_in_flight=False)
            if anchor in removed:
                state.pinned_queue_item_id = min(
                    current.previous.keys() - removed, default=None
                )
        elif anchor in removed:
            state.pinned_queue_item_id = None
    await db.flush()
