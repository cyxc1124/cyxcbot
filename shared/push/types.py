"""Core constants, enums, and value objects for the unified push queue."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from shared.adapter.ids import is_numeric_qq_id, normalize_target_id

CHANNEL_ONEBOT = "onebot"
CHANNEL_OFFICIAL_QQ = "official_qq"
KNOWN_CHANNELS = (CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ)

PLATFORM_BILIBILI = "bilibili"
PLATFORM_X = "x"

PLUGIN_DYNAMIC_MONITOR = "dynamic_monitor"
PLUGIN_LIVE_MONITOR = "live_monitor"
PLUGIN_X_MONITOR = "x_monitor"

EVENT_TYPE_DYNAMIC = "dynamic"
EVENT_TYPE_VIDEO = "video"
EVENT_TYPE_PINNED = "pinned"
EVENT_TYPE_LIVE_START = "live_start"
EVENT_TYPE_LIVE_END = "live_end"
EVENT_TYPE_TWEET = "tweet"

QUEUE_STATUS_PENDING = "pending"
QUEUE_STATUS_QUEUED = "queued"
QUEUE_STATUS_SENDING = "sending"
QUEUE_STATUS_COMPLETED = "completed"
QUEUE_STATUS_IGNORED = "ignored"
QUEUE_STATUS_EXPIRED = "expired"

ACTIVE_QUEUE_STATUSES = frozenset(
    {QUEUE_STATUS_PENDING, QUEUE_STATUS_QUEUED, QUEUE_STATUS_SENDING}
)
TERMINAL_QUEUE_STATUSES = frozenset(
    {QUEUE_STATUS_COMPLETED, QUEUE_STATUS_IGNORED, QUEUE_STATUS_EXPIRED}
)

TARGET_STATUS_PENDING = "pending"
TARGET_STATUS_SENT = "sent"
TARGET_STATUS_FAILED = "failed"
TARGET_STATUS_UNCERTAIN = "uncertain"
TARGET_STATUS_REJECTED = "rejected"
TARGET_STATUS_UNSUBSCRIBED = "unsubscribed"
TARGET_STATUS_SKIPPED = "skipped"

SENDABLE_TARGET_STATUSES = frozenset(
    {TARGET_STATUS_PENDING, TARGET_STATUS_FAILED, TARGET_STATUS_UNCERTAIN}
)
TERMINAL_TARGET_STATUSES = frozenset(
    {
        TARGET_STATUS_SENT,
        TARGET_STATUS_REJECTED,
        TARGET_STATUS_UNSUBSCRIBED,
        TARGET_STATUS_SKIPPED,
    }
)

BATCH_STATUS_RUNNING = "running"
BATCH_STATUS_COMPLETED = "completed"
BATCH_STATUS_PARTIAL = "partial"
BATCH_STATUS_ABORTED = "aborted"
BATCH_STATUS_FAILED = "failed"

REASON_OFFLINE_BACKLOG = "offline_backlog"
REASON_CHANNEL_OFFLINE = "channel_offline"
REASON_ONLINE_TIMEOUT = "online_timeout"
REASON_UNRELIABLE_EVENT_TIME = "unreliable_event_time"
REASON_LEGACY_PENDING = "legacy_pending"
REASON_PINNED_CHANGE_BACKLOG = "pinned_change_backlog"
REASON_LIVE_RECOVERY = "live_recovery"

MEDIA_STATUS_NONE = "none"
MEDIA_STATUS_AVAILABLE = "available"
MEDIA_STATUS_DEFERRED = "deferred"
MEDIA_STATUS_PARTIAL_MISSING = "partial_missing"
MEDIA_STATUS_MISSING = "missing"
MEDIA_STATUS_DEGRADED = "degraded"

TRIGGER_MODE_AUTO = "auto"
TRIGGER_MODE_MANUAL = "manual"

ACTION_PUSH = "push"
ACTION_RELEASE = "release"
ACTION_IGNORE = "ignore"
ACTION_EXPIRE = "expire"
ACTION_ABORT = "abort"

OUTCOME_SUCCESS = "success"
OUTCOME_PARTIAL = "partial"
OUTCOME_FAILED = "failed"
OUTCOME_ABORTED = "aborted"
OUTCOME_IGNORED = "ignored"
OUTCOME_EXPIRED = "expired"


def settled_batch_status(
    total: int, completed: int, aborted: int, *, interrupted: bool
) -> str:
    """Classify both live and replayed audits, including per-channel stops."""
    if total and completed == total:
        return BATCH_STATUS_COMPLETED
    if aborted or interrupted:
        return BATCH_STATUS_ABORTED
    return BATCH_STATUS_PARTIAL if completed else BATCH_STATUS_FAILED


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to timezone-aware UTC (SQLite reads back naive UTC)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def from_unix_timestamp(ts: int | float | None) -> datetime | None:
    """Convert a positive unix timestamp into a timezone-aware UTC datetime."""
    if ts is None:
        return None
    try:
        value = float(ts)
    except TypeError, ValueError:
        return None
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except OverflowError, OSError, ValueError:
        return None


def channel_for_target_id(target_id: str) -> str:
    """Determine which QQ delivery channel serves a target ID."""
    return CHANNEL_ONEBOT if is_numeric_qq_id(target_id) else CHANNEL_OFFICIAL_QQ


def dedupe_kind_for_event_type(event_type: str) -> str:
    """Map event types to deduplication namespaces.

    Normal dynamics and new video posts share the same Bilibili dynamic ID space,
    while pinned-change notifications remain independent (#152 / #463).
    """
    if event_type in (EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO):
        return EVENT_TYPE_DYNAMIC
    return event_type


def dedupe_key_for(
    platform: str,
    event_type: str,
    source_key: str,
    event_id: str,
) -> str:
    """Build deterministic deduplication key for a logical push event."""
    kind = dedupe_kind_for_event_type(event_type)
    return f"{platform}:{kind}:{str(source_key).strip()}:{str(event_id).strip()}"


@dataclass(frozen=True)
class ChannelAvailability:
    """Point-in-time availability and recovery boundary for one channel."""

    channel: str
    available: bool
    epoch: int = 0
    unavailable_since: Optional[datetime] = None
    recovered_at: Optional[datetime] = None
    last_seen_available_at: Optional[datetime] = None


@dataclass(frozen=True)
class DeliveryDecision:
    """Routing decision for one channel & event."""

    action: Literal["auto", "queue"]
    reason: str = ""


@dataclass(frozen=True)
class PlannedTarget:
    """One original planned recipient (with optional pre-confirmed progress)."""

    target_type: Literal["group", "user"]
    target_id: str
    channel: str = ""
    status: str = TARGET_STATUS_PENDING
    part_progress: int = 0
    total_parts: Optional[int] = None
    plan_fingerprint: str = ""
    had_at_all_prefix: bool = False
    last_error: Optional[str] = None
    sent_at: Optional[datetime] = None
    # Legacy confirmed recipient lists describe a whole delivery, not cursor 0.
    evidence_kind: Literal["cursor", "whole", "conflict"] = "cursor"

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_id", normalize_target_id(self.target_id))
        if self.channel and self.channel != channel_for_target_id(self.target_id):
            raise ValueError("推送通道与接收人 ID 不符")

    def resolved_channel(self) -> str:
        return channel_for_target_id(self.target_id)


@dataclass
class PushEnqueueRequest:
    """Payload for enqueuing or merging a message into the unified push queue."""

    platform: str
    source_plugin: str
    event_type: str
    source_key: str
    event_id: str
    enqueue_reason: str
    targets: list[PlannedTarget]
    source_name: str = ""
    event_time: Optional[datetime] = None
    event_time_reliable: bool = True
    observed_at: Optional[datetime] = None
    summary: str = ""
    source_url: str = ""
    media_status: str = MEDIA_STATUS_NONE
    media_note: Optional[str] = None
    payload: dict[str, Any] = field(default_factory=dict)
    at_all_configured: bool = False
    dedupe_key: Optional[str] = None
    subscription_scope: dict[str, str] | None = None
    # Monotone source cursor, captured before fetching this pin's content.
    pin_round: int | None = None
    # Classification survives display-reason changes and dataclass copies.
    imported_pending: bool = False

    def resolved_dedupe_key(self) -> str:
        if self.dedupe_key:
            return self.dedupe_key
        return dedupe_key_for(
            self.platform, self.event_type, self.source_key, self.event_id
        )


@dataclass(frozen=True)
class EnqueueOutcome:
    """Result of inserting/merging a PushEnqueueRequest."""

    action: Literal[
        "created",
        "merged",
        "ignored",
        "already_completed",
        "already_expired",
        "skipped",
    ]
    item_id: int
    dedupe_key: str
    added_targets: int = 0

    @property
    def accepted(self) -> bool:
        return self.action in ("created", "merged")


@dataclass(frozen=True)
class TargetRecordSnapshot:
    """Serializable snapshot of one target result in a PushDeliveryRecord."""

    channel: str
    target_type: str
    target_id: str
    status: str
    part_progress: int = 0
    total_parts: Optional[int] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "status": self.status,
            "part_progress": self.part_progress,
            "total_parts": self.total_parts,
            "error": self.error,
        }


@dataclass(frozen=True)
class DeliveryRecordInput:
    """Structured input for appending an audit row into PushDeliveryRecord."""

    trigger_mode: str
    action: str
    outcome: str
    platform: str
    source_plugin: str
    event_type: str
    source_key: str
    event_id: str
    source_name: str = ""
    event_time: Optional[datetime] = None
    summary: str = ""
    source_url: str = ""
    actor: str = "system"
    queue_item_id: Optional[int] = None
    batch_id: Optional[int] = None
    targets: tuple[TargetRecordSnapshot, ...] = ()
    reason: Optional[str] = None
    counted_as_aborted: bool | None = None


@dataclass(frozen=True)
class ItemActionResult:
    """Per-item outcome for bulk release/ignore operations."""

    item_id: int
    status: Literal["accepted", "ignored", "conflict", "not_found", "expired"]
    message: str
    current_status: Optional[str] = None
