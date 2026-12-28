"""Contracts shared by monitor adapters and delivery workers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol

from shared.db.models import (
    PushQueueItem,
    PushQueueTarget,
)
from shared.push.types import (
    CHANNEL_OFFICIAL_QQ,
)


@dataclass(frozen=True)
class ReleaseValidationResult:
    """Result of plugin-level validity re-check before releasing a queued item."""

    status: Literal["valid", "expired", "unverifiable"]
    reason: str = ""


@dataclass
class PreparedPushMessage:
    """Plugin-prepared payload ready to send across targets of one queue item."""

    payload: Any
    media_status: Optional[str] = None
    media_note: Optional[str] = None
    # Positive body count per routed channel, excluding recipient-specific prefixes.
    total_parts_by_channel: dict[str, int] = field(default_factory=dict)
    # Only fingerprints the renderer can map to this exact ordering may resume.
    fingerprint: str = ""
    frozen_segments: bool = False
    compatible_fingerprints: frozenset[str] = frozenset()
    at_all_prefix_channels: frozenset[str] = field(
        default_factory=lambda: frozenset({CHANNEL_OFFICIAL_QQ})
    )

    def body_fingerprint(self) -> str:
        import hashlib
        import json

        if self.fingerprint:
            return self.fingerprint
        if len(self.compatible_fingerprints) == 1:
            return next(iter(self.compatible_fingerprints))
        serialized = json.dumps(
            self.payload, default=str, sort_keys=True, ensure_ascii=False
        )
        return hashlib.sha256(serialized.encode()).hexdigest()


@dataclass(frozen=True)
class TargetSendResult:
    """Outcome returned by a plugin handler after attempting delivery to one target."""

    success: bool
    terminal_rejected: bool = False
    part_progress: Optional[int] = None
    total_parts: Optional[int] = None
    plan_fingerprint: Optional[str] = None
    error: Optional[str] = None
    actually_attempted: bool = True


class PushPluginHandler(Protocol):
    """Contract implemented by each monitor plugin to participate in manual release."""

    async def get_active_targets(self, source_key: str) -> tuple[set[str], set[str]]:
        """Return currently subscribed ``(group_ids, user_ids)`` for *source_key*."""

    async def validate_before_release(
        self, item: PushQueueItem
    ) -> ReleaseValidationResult:
        """Re-verify whether *item* is still valid to send (e.g., pinned / live state)."""

    async def prepare_message(
        self, item: PushQueueItem, *, at_all: bool
    ) -> PreparedPushMessage:
        """Prepare message content from saved snapshot (or lazy render/screenshot)."""

    async def send_to_target(
        self,
        item: PushQueueItem,
        prepared: PreparedPushMessage,
        target: PushQueueTarget,
        *,
        at_all: bool,
        effective_start: int,
        on_part_sent: Callable[[int], Awaitable[None]],
        can_send: Callable[[], bool],
    ) -> TargetSendResult:
        """Deliver prepared message to *target*, resuming at *effective_start*."""


def resolve_effective_start(
    target: PushQueueTarget, *, at_all: bool
) -> tuple[int, bool]:
    """Compute safe resume part index when manual release changes ``@all`` state.

    When an earlier online attempt had ``at_all=True`` (inserting an ``@all``
    prefix as part 0) and confirmed ``part_progress >= 1``, manual release with
    ``at_all=False`` omits part 0, so remaining parts shift by ``-1``.
    Returns ``(effective_start, dropped_prefix_shift)``.
    """
    raw = max(0, int(target.part_progress or 0))
    if raw == 0:
        return 0, False
    if target.target_type == "group" and target.had_at_all_prefix and not at_all:
        return max(0, raw - 1), True
    return raw, False
