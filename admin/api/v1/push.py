"""Unified push management endpoints (queue, batches, records, settings)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Path, Query, Response
from fastapi.responses import JSONResponse

from admin.deps import AdminUser, RequireSetup
from admin.schemas.push import (
    PushBatchAbortResponse,
    PushBatchListResponse,
    PushBatchResponse,
    PushIgnoreRequest,
    PushIgnoreResponse,
    PushQueueDetailResponse,
    PushQueueListResponse,
    PushRecordListResponse,
    PushReleaseRequest,
    PushReleaseResponse,
    PushSettingsCancelRequest,
    PushSettingsCancelResponse,
    PushSettingsResponse,
    PushSettingsUpdateRequest,
    PushSummaryResponse,
)
from admin.services.push.commands import (
    abort_push_batch,
    ignore_push_items,
    release_push_items,
)
from admin.services.push.queries import (
    get_push_batch,
    get_push_queue_item,
    get_push_summary,
    list_push_batches,
    list_push_queue,
    list_push_records,
)
from admin.services.push.settings import (
    get_push_settings,
    update_push_settings,
)
from shared.config.service import get_config_service
from shared.push.approvals import IntervalConflict
from shared.push.command_store import CommandConflict
from shared.push.types import (
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    EVENT_TYPE_PINNED,
    EVENT_TYPE_TWEET,
    EVENT_TYPE_VIDEO,
    ensure_utc,
)

router = APIRouter(
    prefix="/push",
    tags=["push"],
    dependencies=[RequireSetup],
)

_MAX_INT64 = 9_223_372_036_854_775_807
_MAX_PAGE = 1_000_000
_VALID_EVENT_TYPES = frozenset(
    {
        EVENT_TYPE_DYNAMIC,
        EVENT_TYPE_VIDEO,
        EVENT_TYPE_PINNED,
        EVENT_TYPE_LIVE_START,
        EVENT_TYPE_LIVE_END,
        EVENT_TYPE_TWEET,
    }
)

ItemId = Path(ge=1, le=_MAX_INT64)
BatchId = Path(ge=1, le=_MAX_INT64)


def _split_event_types(raw: Optional[str]) -> Optional[list[str]]:
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return None
    invalid = [p for p in parts if p not in _VALID_EVENT_TYPES]
    if invalid:
        raise HTTPException(
            status_code=422, detail=f"无效的事件类型：{', '.join(invalid)}"
        )
    return parts


def _validate_time_range(
    start_time: Optional[datetime], end_time: Optional[datetime]
) -> None:
    if start_time is not None and end_time is not None:
        st = ensure_utc(start_time)
        et = ensure_utc(end_time)
        if st is not None and et is not None and st > et:
            raise HTTPException(status_code=400, detail="开始时间不能晚于结束时间")


@router.get("/summary", response_model=PushSummaryResponse)
async def push_summary(_: AdminUser):
    """Lightweight count of pending items awaiting admin decision (shared with Dashboard)."""
    data = await get_push_summary()
    return PushSummaryResponse(**data)


@router.get("/queue", response_model=PushQueueListResponse)
async def push_queue_list(
    _: AdminUser,
    status: Literal[
        "pending",
        "active",
        "queued",
        "sending",
        "completed",
        "ignored",
        "expired",
        "all",
    ] = Query("pending"),
    category: Optional[
        Literal["all", "bilibili_dynamic", "bilibili_live", "x_tweet"]
    ] = Query(None),
    platform: Optional[Literal["bilibili", "x"]] = Query(None),
    event_type: Optional[str] = Query(None),
    source_key: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    start_time: Optional[datetime] = Query(None),
    end_time: Optional[datetime] = Query(None),
    page: int = Query(1, ge=1, le=_MAX_PAGE),
    page_size: int = Query(20, ge=1, le=100),
):
    _validate_time_range(start_time, end_time)
    data = await list_push_queue(
        status=status,
        category=None if category == "all" else category,
        platform=platform,
        event_types=_split_event_types(event_type),
        source_key=source_key,
        search=q,
        start_time=start_time,
        end_time=end_time,
        page=page,
        page_size=page_size,
    )
    return PushQueueListResponse(**data)


@router.get("/queue/{item_id}", response_model=PushQueueDetailResponse)
async def push_queue_detail(_: AdminUser, item_id: int = ItemId):
    data = await get_push_queue_item(item_id)
    if data is None:
        raise HTTPException(status_code=404, detail="待发送消息不存在")
    return PushQueueDetailResponse(**data)


@router.post("/queue/release", response_model=PushReleaseResponse)
async def push_queue_release(body: PushReleaseRequest, admin: AdminUser):
    try:
        data = await release_push_items(
            body.expected_versions,
            expected_interval_seconds=body.expected_interval_seconds,
            actor=admin.username,
            at_all=body.at_all,
            command_id=body.command_id,
            allow_uncertain=body.allow_uncertain,
        )
    except IntervalConflict:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "同一目标发送间隔已变更，请刷新后重新确认放行",
                "code": "push_interval_conflict",
            },
        )
    except ValueError:
        raise HTTPException(
            status_code=409, detail="放行请求与原操作或当前状态不符，请刷新后重新确认"
        ) from None
    return PushReleaseResponse(**data)


@router.post("/queue/ignore", response_model=PushIgnoreResponse)
async def push_queue_ignore(body: PushIgnoreRequest, admin: AdminUser):
    try:
        data = await ignore_push_items(
            body.expected_versions,
            actor=admin.username,
            command_id=body.command_id,
            reason=body.reason,
        )
    except CommandConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PushIgnoreResponse(**data)


@router.get("/batches", response_model=PushBatchListResponse)
async def push_batches_list(
    _: AdminUser,
    status: Optional[
        Literal["running", "completed", "partial", "aborted", "failed"]
    ] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    before_id: int | None = Query(None, ge=1, le=_MAX_INT64),
):
    data = await list_push_batches(status=status, limit=limit, before_id=before_id)
    return PushBatchListResponse(**data)


@router.get("/batches/{batch_id}", response_model=PushBatchResponse)
async def push_batch_detail(_: AdminUser, batch_id: int = BatchId):
    data = await get_push_batch(batch_id)
    if data is None:
        raise HTTPException(status_code=404, detail="推送批次不存在")
    return PushBatchResponse(**data)


@router.post(
    "/batches/{batch_id}/abort",
    response_model=PushBatchAbortResponse,
    responses={
        202: {
            "model": PushBatchAbortResponse,
            "description": "正在中止，等待在途回执和结算",
        }
    },
)
async def push_batch_abort(
    admin: AdminUser, response: Response, batch_id: int = BatchId
):
    data = await abort_push_batch(batch_id, actor=admin.username)
    if data is None:
        raise HTTPException(status_code=404, detail="推送批次不存在")
    if data["batch"]["execution_phase"] == "stopping":
        response.status_code = 202
    return PushBatchAbortResponse(**data)


@router.get("/records", response_model=PushRecordListResponse)
async def push_records_list(
    _: AdminUser,
    trigger_mode: Optional[Literal["auto", "manual"]] = Query(None),
    outcome: Optional[
        Literal["success", "partial", "failed", "aborted", "ignored", "expired"]
    ] = Query(None),
    category: Optional[
        Literal["all", "bilibili_dynamic", "bilibili_live", "x_tweet"]
    ] = Query(None),
    platform: Optional[Literal["bilibili", "x"]] = Query(None),
    event_type: Optional[str] = Query(None),
    source_key: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    start_time: Optional[datetime] = Query(None),
    end_time: Optional[datetime] = Query(None),
    page: int = Query(1, ge=1, le=_MAX_PAGE),
    page_size: int = Query(20, ge=1, le=100),
):
    _validate_time_range(start_time, end_time)
    data = await list_push_records(
        trigger_mode=trigger_mode,
        outcome=outcome,
        category=None if category == "all" else category,
        platform=platform,
        event_types=_split_event_types(event_type),
        source_key=source_key,
        search=q,
        start_time=start_time,
        end_time=end_time,
        page=page,
        page_size=page_size,
    )
    return PushRecordListResponse(**data)


@router.get("/settings", response_model=PushSettingsResponse)
async def push_settings_get(_: AdminUser):
    return PushSettingsResponse(**await get_push_settings(get_config_service()))


@router.patch("/settings", response_model=PushSettingsResponse)
async def push_settings_update(body: PushSettingsUpdateRequest, admin: AdminUser):
    data = await update_push_settings(get_config_service(), body, admin.username)
    return PushSettingsResponse(**data)


@router.post("/settings/commands/cancel", response_model=PushSettingsCancelResponse)
async def push_settings_cancel(body: PushSettingsCancelRequest, admin: AdminUser):
    data = await update_push_settings(
        get_config_service(), body, admin.username, cancel=True
    )
    return PushSettingsCancelResponse(**data)
