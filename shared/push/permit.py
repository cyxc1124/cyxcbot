"""Single-event-loop submission fence shared by database writers and transports.

Capture before reading eligibility. A concurrent change retires the captured
generation *before* its first write and bars new checks until the outer
transaction finishes. A rollback also requires a fresh read. Neither a
transaction nor a lock is held while waiting for a protocol receipt.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from weakref import WeakValueDictionary

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

type _Scope = tuple[object, ...]
_PENDING = "push.pending_invalidations"


class _Fence:
    def __init__(self):
        self.generation = 0
        self.writers = 0
        self.open = asyncio.Event()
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
    if transaction.parent is not None:
        return
    for gate in session.info.pop(_PENDING, ()):
        gate.writers -= 1
        if gate.writers == 0:
            gate.open.set()


def invalidate(
    db: AsyncSession,
    *,
    batch_id: int | None = None,
    item_id: int | None = None,
    target_pk: int | None = None,
    membership: tuple[str, str, str] | None = None,
    source: tuple[str, str] | None = None,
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
        ("policy", True if policy else None),
    ):
        if value is None:
            continue
        gate = _fence((name, value))
        if gate not in pending:
            pending.add(gate)
            gate.generation += 1
            gate.writers += 1
            gate.open.clear()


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


class SubmissionPermit:
    """One reservation, one transport entry. No await between take() and send."""

    def __init__(self, batch_id, item, target, attempt_id, *, watch_policy):
        source = item.source_plugin, item.source_key
        member = (*source, f"{target.target_type}:{target.target_id}")
        scopes = [
            ("source", source),
            ("membership", member),
            ("item", item.id),
            ("target", target.id),
            ("batch", batch_id),
        ]
        if watch_policy:
            scopes.append(("policy", True))
        self._gates = tuple(_fence(scope) for scope in scopes)
        self._generation = None
        self._attempt_id = attempt_id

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

    def valid(self, attempt_id: int | None) -> bool:
        return (
            attempt_id is not None
            and attempt_id == self._attempt_id
            and self._generation == tuple(gate.generation for gate in self._gates)
        )

    def take(self, attempt_id: int | None) -> bool:
        if not self.valid(attempt_id):
            return False
        self._attempt_id = None
        return True
