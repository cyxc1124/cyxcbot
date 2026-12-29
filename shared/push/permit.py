"""Single-event-loop submission fence shared by database writers and transports.

Capture before reading eligibility. A concurrent change retires the captured
generation *before* its first write and bars new checks until the outer
transaction finishes. A rollback also requires a fresh read. Neither a
transaction nor a lock is held while waiting for a protocol receipt.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from contextlib import contextmanager
from typing import NamedTuple
from weakref import WeakValueDictionary

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from shared.adapter.ids import live_room_number
from shared.push.types import (
    EVENT_TYPE_PINNED,
    PLUGIN_DYNAMIC_MONITOR,
    PLUGIN_LIVE_MONITOR,
    dedupe_kind_for_event_type,
)

type _Scope = tuple[object, ...]
_PENDING = "push.pending_invalidations"
_RETIRED = "push.retired_reservations"


class _Fence:
    def __init__(self):
        self.generation = 0
        self.writers = 0
        self.open = asyncio.Event()
        self.open.set()
        self.expiry_turn: asyncio.Lock | None = None

    def close(self):
        self.generation += 1
        self.hold()

    def hold(self):
        self.writers += 1
        self.open.clear()

    def release(self):
        self.writers -= 1
        if self.writers == 0:
            self.open.set()


# Permits and open transactions are the only strong owners. Retiring a queue
# item does not leave a permanent in-memory table of its targets.
_fences: WeakValueDictionary[_Scope, _Fence] = WeakValueDictionary()


def _fence(scope: _Scope) -> _Fence:
    key = (asyncio.get_running_loop(), *scope)
    gate = _fences.get(key)
    if gate is None:
        gate = _Fence()
        _fences[key] = gate
    return gate


def _release(session: Session, transaction) -> None:
    retired = session.info.get(_RETIRED)
    if retired is not None:
        retired.pop(transaction, None)
        if not retired:
            session.info.pop(_RETIRED)
    if transaction.parent is not None:
        return
    for gate in session.info.pop(_PENDING, ()):
        gate.release()


def live_recipient(
    room: str, event_type: str, event_id: str, member: str
) -> tuple[str, str, str, str]:
    """Aliases share stop evidence, never the subscription identity itself."""
    number = live_room_number(room)
    prefix, sep, suffix = event_id.partition(":")
    if number and sep and live_room_number(prefix) == number:
        event_id = f"{number}:{suffix}"
    return number or room, event_type, event_id, member


def _event_scope(item) -> _Scope:
    source, event = item.source_key, item.event_id
    kind = dedupe_kind_for_event_type(item.event_type)
    if item.source_plugin == PLUGIN_LIVE_MONITOR:
        source, kind, event, _ = live_recipient(source, kind, event, "")
    return (
        "event",
        item.source_plugin,
        item.platform,
        source,
        kind,
        event,
        getattr(item, "_pin_round_id", None),
    )


@contextmanager
def pending_abort(batch_id: int):
    """Retire permits before scheduling the abort transaction, even on rollback."""
    gate = _fence(("batch", batch_id))
    gate.close()
    try:
        yield
    finally:
        gate.release()


async def wait_pending_abort(batch_id: int) -> None:
    """Let a concurrent abort finish before opening a claim transaction."""
    gate = _fence(("batch", batch_id))
    while gate.writers:
        await gate.open.wait()


@contextmanager
def pending_pin_change(uid: str, previous: int):
    """Retire the observed pin before the poll can wait for a writer or a round ID."""
    gate = _fence(("pin", uid, str(previous)))
    gate.close()
    try:
        yield
    finally:
        gate.release()


@contextmanager
def pending_publications(proofs):
    """Pause protocol entry while comparing dates, retiring only changed events."""
    gates = {key: _fence(_event_scope(proof)) for key, proof in proofs.items()}
    for gate in gates.values():
        gate.hold()

    def retain_only(changed):
        for key in gates.keys() - changed:
            gates.pop(key).release()
        for gate in gates.values():
            gate.generation += 1

    try:
        yield retain_only
    except Exception, asyncio.CancelledError:
        # Even failure of the initial comparison requires a fresh check.
        for gate in gates.values():
            gate.generation += 1
        raise
    finally:
        for gate in gates.values():
            gate.release()


@contextmanager
def pending_expiry(item):
    """Fence every body at observation, before even scheduling the first SQL read."""
    gate = _fence(_event_scope(item))
    gate.close()
    if gate.expiry_turn is None:
        gate.expiry_turn = asyncio.Lock()
    try:
        # Concurrent observations must not commit a later stop before the first.
        yield gate.expiry_turn
    finally:
        gate.release()


def invalidate(
    db: AsyncSession,
    *,
    batch_id: int | None = None,
    item_id: int | None = None,
    target_pk: int | None = None,
    membership: tuple[str, str, str] | None = None,
    source: tuple[str, str] | None = None,
    live_room: str | None = None,
    live_member: tuple[str, str, str, str] | None = None,
    policy: bool = False,
) -> None:
    """Close just the affected scopes before issuing revocation SQL."""
    session = db.sync_session
    if not session.in_transaction():
        raise RuntimeError("撤销推送许可必须在事务内完成")
    if not event.contains(session, "after_transaction_end", _release):
        event.listen(session, "after_transaction_end", _release)
    pending = session.info.setdefault(_PENDING, set())
    for name, value in (
        ("batch", batch_id),
        ("item", item_id),
        ("target", target_pk),
        ("membership", membership),
        ("source", source),
        (
            "live_room",
            (live_room_number(live_room) or live_room) if live_room else None,
        ),
        ("live_member", live_member),
        ("policy", True if policy else None),
    ):
        if value is None:
            continue
        gate = _fence((name, value))
        if gate not in pending:
            pending.add(gate)
            gate.close()


def retry_policy_miss(operation):
    """Repeat only an empty result from a stale policy comparison.

    The called operation must close its own session and have no side effects on
    a miss. Do not replay successful writes, exceptions or transport calls.
    """
    from functools import wraps

    @wraps(operation)
    async def checked(*args, **kwargs):
        from shared.config.service import get_config_service

        service = get_config_service()
        while True:
            version = service.push_observed_version
            result = await operation(*args, **kwargs)
            if result:
                return result
            gate = _fence(("policy", True))
            while gate.writers:
                await gate.open.wait()
            if service.push_observed_version == version:
                return result

    return checked


async def read_current_policy[T](read: Callable[[], Awaitable[T]]) -> T:
    """Retry a stale read even when the concurrent COMMIT never gets an ACK."""
    gate = _fence(("policy", True))
    while True:
        while gate.writers:
            await gate.open.wait()
        generation = gate.generation
        result = await read()
        if generation == gate.generation:
            return result


class LocalReservation(NamedTuple):
    """Proof that this process still owns the handoff for one specific attempt."""

    batch_id: int
    target_pk: int
    claim_token: str
    attempt_id: int

    def remember(self) -> None:
        _unsubmitted.add(self)

    def forget(self) -> None:
        _unsubmitted.discard(self)

    def pending(self) -> bool:
        return self in _unsubmitted


# Independent of the worker's lifetime: cancellation can interrupt its cleanup.
# A new process has no such proof and must treat a reservation as ambiguous.
_unsubmitted: set[LocalReservation] = set()


def retire_reservations(db: AsyncSession, batch_ids: Collection[int] | None) -> None:
    pending = {r for r in _unsubmitted if batch_ids is None or r.batch_id in batch_ids}
    if not pending:
        return
    for bid in {r.batch_id for r in pending}:
        invalidate(db, batch_id=bid)

    session = db.sync_session
    if not event.contains(session, "after_commit", _retire_committed):
        event.listen(session, "after_commit", _retire_committed)
    transaction = session.get_nested_transaction() or session.get_transaction()
    session.info.setdefault(_RETIRED, {}).setdefault(transaction, set()).update(pending)


def _retire_committed(session: Session) -> None:
    # A savepoint can commit before the outer recovery rolls back. Discard
    # evidence only on the outer commit, never on later reuse of the session.
    transaction = session.get_nested_transaction() or session.get_transaction()
    retired = session.info.get(_RETIRED, {})
    pending = retired.get(transaction)
    if not pending:
        return
    if transaction.parent is not None:
        retired.setdefault(transaction.parent, set()).update(pending)
    else:
        _unsubmitted.difference_update(pending)


class SubmissionGuard:
    """Track eligibility changes while a sender reads committed state."""

    def __init__(self, scopes: Collection[_Scope]):
        self._gates = tuple(_fence(scope) for scope in scopes)
        self._generation = None

    @property
    def waiting(self) -> bool:
        return any(gate.writers for gate in self._gates)

    async def begin(self) -> None:
        """Start a new DB read only after competing writers have left."""
        while True:
            blocked = next((gate for gate in self._gates if gate.writers), None)
            if blocked is None:
                self._generation = tuple(gate.generation for gate in self._gates)
                return
            await blocked.open.wait()

    def unchanged(self) -> bool:
        return not self.waiting and self._generation == tuple(
            gate.generation for gate in self._gates
        )


def settlement_guard(batch_id: int, item) -> SubmissionGuard:
    """An observation closes the whole round, an abort only this batch."""
    scopes = [("batch", batch_id)]
    if item is not None:
        scopes.append(_event_scope(item))
    return SubmissionGuard(scopes)


class SubmissionPermit(SubmissionGuard):
    """One reservation, one transport entry. No await between take() and send."""

    def __init__(self, batch_id, item, target, attempt_id, *, watch_policy):
        source = item.source_plugin, item.source_key
        member = (*source, f"{target.target_type}:{target.target_id}")
        scopes = [
            ("source", source),
            ("membership", member),
            _event_scope(item),
            ("item", item.id),
            ("target", target.id),
            ("batch", batch_id),
        ]
        if (
            item.source_plugin == PLUGIN_DYNAMIC_MONITOR
            and item.event_type == EVENT_TYPE_PINNED
        ):
            scopes.append(("pin", item.source_key, item.event_id))
        if item.source_plugin == PLUGIN_LIVE_MONITOR:
            recipient = live_recipient(
                item.source_key, item.event_type, item.event_id, member[-1]
            )
            scopes.extend(
                (
                    ("live_room", recipient[0]),
                    ("live_member", recipient),
                    ("live_member", (*recipient[:3], "*")),
                )
            )
        if watch_policy:
            scopes.append(("policy", True))
        super().__init__(scopes)
        self._attempt_id = attempt_id

    def valid(self, attempt_id: int | None) -> bool:
        return (
            attempt_id is not None
            and attempt_id == self._attempt_id
            and self.unchanged()
        )

    def take(self, attempt_id: int | None) -> bool:
        if not self.valid(attempt_id):
            return False
        self._attempt_id = None
        return True
