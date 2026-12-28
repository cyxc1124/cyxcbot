"""Reserve a command and store its decision in the same write transaction."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import PushCommand
from shared.push.policy import Policy


class CommandConflict(ValueError):
    """The client reused a command identifier with different parameters."""


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def reserve_command(
    session: AsyncSession,
    *,
    action: str,
    actor: str,
    command_id: str | None,
    payload: dict,
) -> PushCommand | None:
    """Return the prior result, or reserve an identifier for the caller to fill."""
    if command_id is None:
        return None
    key = _digest([action, actor, command_id])
    signature = _digest(payload)
    insert = (
        sqlite_insert
        if session.get_bind(mapper=PushCommand).dialect.name == "sqlite"
        else pg_insert
    )
    # The unique insert waits for a concurrent writer's commit or rollback.
    inserted = await session.scalar(
        insert(PushCommand)
        .values(command_key=key, request_signature=signature, result=None)
        .on_conflict_do_nothing(index_elements=["command_key"])
        .returning(PushCommand)
    )
    if inserted is not None:
        return inserted
    prior = await session.get(PushCommand, key)
    if prior is None or prior.result is None:
        raise CommandConflict("无法核实原操作结果，请刷新后重新确认")
    if prior.request_signature != signature:
        raise CommandConflict("同一操作标识不能用于不同的请求")
    return prior


@dataclass(frozen=True)
class PolicyCommand:
    """Deduplicate policy decisions under the same version lock as approval."""

    actor: str
    command_id: str | None
    expected: dict[str, int | bool] | None
    expected_version: int | None
    cancel: bool = False

    async def decide(
        self, session: AsyncSession, current: Policy, changes: dict[str, str]
    ) -> tuple[dict, bool]:
        entry = await reserve_command(
            session,
            action="settings",
            actor=self.actor,
            command_id=self.command_id,
            payload={
                "changes": changes,
                "expected": self.expected,
                "version": self.expected_version,
            },
        )
        if entry is not None and entry.result is not None:
            return entry.result, True
        if self.cancel:
            result = {"cancelled": True}
        elif (
            self.expected_version is not None
            and self.expected_version != current.version
        ):
            result = {"rejected": "推送设置版本已变化，请刷新后重新确认"}
        elif self.expected and any(
            current.values()[key] != value for key, value in self.expected.items()
        ):
            result = {"rejected": "所修改的推送设置已变化，请刷新后重新确认"}
        else:
            result = {"version": current.version + 1}
        if entry is not None:
            entry.result = result
        return result, False
