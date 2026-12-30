"""Pydantic schemas for unified push management API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
)

from shared.push.settings import (
    DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED,
    DEFAULT_PUSH_TARGET_INTERVAL_SECONDS,
    MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    MAX_PUSH_TARGET_INTERVAL_SECONDS,
    MIN_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    MIN_PUSH_TARGET_INTERVAL_SECONDS,
)


class PushChannelStatusResponse(BaseModel):
    channel: str
    available: bool
    epoch: int
    unavailable_since: Optional[datetime] = None
    recovered_at: Optional[datetime] = None
    last_seen_available_at: Optional[datetime] = None


class PushSummaryResponse(BaseModel):
    """Lightweight backlog count for Dashboard alert modal and queue header."""

    pending_count: int
    active_batches: int = 0
    by_platform: dict[str, int] = Field(default_factory=dict)
    by_event_type: dict[str, int] = Field(default_factory=dict)
    channels: dict[str, PushChannelStatusResponse] = Field(default_factory=dict)


class PushQueueTargetResponse(BaseModel):
    """Read-only delivery target state and segment progress."""

    id: int
    channel: str
    target_type: str
    target_id: str
    status: str
    owner_batch_id: int | None = None
    channel_available: bool
    part_progress: int = 0
    total_parts: Optional[int] = None
    last_error: Optional[str] = None
    sent_at: Optional[datetime] = None


class PushTargetCountsResponse(BaseModel):
    total: int = 0
    pending: int = 0
    uncertain: int = 0
    sending: int = 0
    sent: int = 0
    failed: int = 0
    rejected: int = 0
    unsubscribed: int = 0
    skipped: int = 0


class PushQueueItemResponse(BaseModel):
    handler_available: bool
    id: int
    platform: str
    source_plugin: str
    event_type: str
    source_key: str
    source_name: str
    event_id: str
    event_time: Optional[datetime] = None
    event_time_reliable: bool = True
    observed_at: datetime
    enqueue_reason: str
    status: str
    status_reason: Optional[str] = None
    last_outcome: Optional[str] = None
    last_attempt_at: Optional[datetime] = None
    summary: str
    tweet_text: str | None = None
    source_url: str
    media_status: str
    media_note: Optional[str] = None
    release_blocked_reason: str | None = None
    at_all_configured: bool = False
    current_batch_id: Optional[int] = None
    version: int = 1
    progress_version: int = 0
    created_at: datetime
    updated_at: datetime
    target_counts: PushTargetCountsResponse
    targets: list[PushQueueTargetResponse] = Field(default_factory=list)


class PushQueueListResponse(BaseModel):
    items: list[PushQueueItemResponse] = Field(default_factory=list)
    total: int
    pending_total: int
    page: int
    page_size: int


class PushAttemptResponse(BaseModel):
    batch_id: int
    channel: str
    target_type: str
    target_id: str
    part_key: str
    status: str
    updated_at: datetime


class PushQueueDetailResponse(PushQueueItemResponse):
    delivery_attempts: list[PushAttemptResponse] = Field(default_factory=list)
    records: list["PushDeliveryRecordResponse"] = Field(default_factory=list)


PositiveItemId = Annotated[StrictInt, Field(ge=1, le=9_223_372_036_854_775_807)]


class PushSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: PositiveItemId
    version: PositiveItemId


class PushActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[PushSelection] = Field(min_length=1, max_length=200)

    command_id: str | None = Field(
        default=None, min_length=1, max_length=96, pattern=r"^[A-Za-z0-9_-]+$"
    )

    @field_validator("items")
    @classmethod
    def unique_items(cls, items: list[PushSelection]) -> list[PushSelection]:
        if len({item.id for item in items}) != len(items):
            raise ValueError("同一消息只能选择一次")
        return items

    @property
    def expected_versions(self) -> dict[int, int]:
        return {item.id: item.version for item in self.items}


class PushReleaseRequest(PushActionRequest):
    expected_interval_seconds: StrictInt | None = Field(
        default=None,
        ge=MIN_PUSH_TARGET_INTERVAL_SECONDS,
        le=MAX_PUSH_TARGET_INTERVAL_SECONDS,
    )
    allow_uncertain: StrictBool = False
    at_all: StrictBool = False


class PushIgnoreRequest(PushActionRequest):
    reason: str = Field(default="", max_length=300)


class PushItemActionResultResponse(BaseModel):
    item_id: int
    status: Literal["accepted", "ignored", "conflict", "not_found", "expired"]
    message: str
    current_status: Optional[str] = None


class PushBatchResponse(BaseModel):
    execution_phase: Literal["queued", "running", "recovering", "stopping", "finished"]
    id: int
    status: str
    created_by: str
    total_items: int
    completed_items: int
    failed_items: int
    aborted_items: int
    interval_seconds: int
    at_all: bool
    abort_requested: bool
    error: Optional[str] = None
    created_at: datetime
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    updated_at: datetime


class PushBatchListResponse(BaseModel):
    items: list[PushBatchResponse] = Field(default_factory=list)
    next_before_id: int | None = None


class PushReleaseResponse(BaseModel):
    batch: Optional[PushBatchResponse] = None
    accepted_ids: list[int] = Field(default_factory=list)
    results: list[PushItemActionResultResponse] = Field(default_factory=list)
    interval_seconds: int
    at_all: bool


class PushIgnoreResponse(BaseModel):
    ignored_ids: list[int] = Field(default_factory=list)
    results: list[PushItemActionResultResponse] = Field(default_factory=list)


class PushBatchAbortResponse(BaseModel):
    batch: PushBatchResponse
    pending_count: int


class PushRecordTargetResponse(BaseModel):
    channel: str = Field(pattern=r"\S")
    target_type: str = Field(pattern=r"\S")
    target_id: str = Field(pattern=r"\S")
    status: str = Field(pattern=r"\S")
    part_progress: int = Field(default=0, ge=0)
    total_parts: Optional[int] = Field(default=None, ge=0)
    error: Optional[str] = None


class PushDeliveryRecordResponse(BaseModel):
    id: int
    queue_item_id: Optional[int] = None
    batch_id: Optional[int] = None
    trigger_mode: str
    action: str
    outcome: str
    platform: str
    source_plugin: str
    event_type: str
    source_key: str
    source_name: str
    event_id: str
    event_time: Optional[datetime] = None
    summary: str
    source_url: str
    actor: str
    target_total: int
    target_succeeded: int
    target_failed: int
    target_rejected: int
    target_skipped: int
    targets: list[PushRecordTargetResponse] = Field(default_factory=list)
    targets_incomplete: bool = False
    reason: Optional[str] = None
    created_at: datetime
    queue_item_status: Optional[str] = None
    queue_item_version: int | None = None
    can_re_release: bool = False
    re_release_blocked_reason: str | None = None


class PushRecordListResponse(BaseModel):
    items: list[PushDeliveryRecordResponse] = Field(default_factory=list)
    total: int
    page: int
    page_size: int


class PushSettingsValues(BaseModel):
    push_target_interval_seconds: int = DEFAULT_PUSH_TARGET_INTERVAL_SECONDS
    push_auto_rate_limit_enabled: bool = DEFAULT_PUSH_AUTO_RATE_LIMIT_ENABLED
    dynamic_online_push_timeout_minutes: int = (
        DEFAULT_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES
    )


class PushSettingsResponse(PushSettingsValues):
    release_interval_seconds: int
    auto_interval_seconds: int
    online_timeout_minutes: int
    push_version: int
    push_effective_version: int | None
    push_effective: PushSettingsValues
    push_synced: bool
    push_applied: bool | None = None
    command_id: str | None = None
    command_version: int | None = None
    replayed: bool = False


class PushSettingsCancelResponse(PushSettingsResponse):
    cancelled: bool


class PushSettingsFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    push_target_interval_seconds: Optional[StrictInt] = Field(
        default=None,
        ge=MIN_PUSH_TARGET_INTERVAL_SECONDS,
        le=MAX_PUSH_TARGET_INTERVAL_SECONDS,
    )
    push_auto_rate_limit_enabled: Optional[StrictBool] = None
    dynamic_online_push_timeout_minutes: Optional[StrictInt] = Field(
        default=None,
        ge=MIN_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
        le=MAX_DYNAMIC_ONLINE_PUSH_TIMEOUT_MINUTES,
    )


SettingsCommandId = Annotated[
    str, Field(min_length=1, max_length=96, pattern=r"^[A-Za-z0-9_-]+$")
]


class PushSettingsUpdateRequest(PushSettingsFields):
    expected: PushSettingsFields | None = None
    expected_version: StrictInt | None = Field(default=None, ge=0)
    command_id: SettingsCommandId | None = None


class PushSettingsCancelRequest(PushSettingsUpdateRequest):
    command_id: SettingsCommandId
