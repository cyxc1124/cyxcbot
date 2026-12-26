"""Publish in-process wakeups only for durable work, including savepoint users."""

from collections.abc import Callable

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

_CALLBACKS = "push.after_commit"


def _committed(session: Session) -> None:
    current = session.get_nested_transaction() or session.get_transaction()
    callbacks = session.info.get(_CALLBACKS, {})
    work = callbacks.pop(current, ())
    if not work:
        return
    if current.parent is not None:
        callbacks.setdefault(current.parent, []).extend(work)
        return
    for callback in work:
        callback()


def _ended(session: Session, transaction: SessionTransaction) -> None:
    callbacks = session.info.get(_CALLBACKS)
    if callbacks is not None:
        callbacks.pop(transaction, None)
        if not callbacks:
            session.info.pop(_CALLBACKS)


def on_commit(db: AsyncSession, callback: Callable[[], None]) -> None:
    """The callback must be synchronous. Rollback discards only its own scope."""
    session = db.sync_session
    current = session.get_nested_transaction() or session.get_transaction()
    if current is None:
        raise RuntimeError("推送唤醒必须在事务内登记")
    if not event.contains(session, "after_commit", _committed):
        event.listen(session, "after_commit", _committed)
        event.listen(session, "after_transaction_end", _ended)
    session.info.setdefault(_CALLBACKS, {}).setdefault(current, []).append(callback)
