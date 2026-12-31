"""Persist status display options independently of versioned access policies."""

from typing import Literal

from fastapi import HTTPException

from admin.schemas.status_check import StatusCheckDisplayUpdateRequest
from shared.config.service import ConfigService
from shared.status_check_policy import StatusPolicyConflict


async def save_display(
    svc: ConfigService, display: StatusCheckDisplayUpdateRequest
) -> None:
    updates = display.settings()
    if not updates:
        raise HTTPException(422, "请选择要修改的状态回复内容")
    await svc.set_settings(updates)
    await svc.reload()


async def save_access(
    svc: ConfigService,
    scope: Literal["group", "private"],
    revision: int,
    updates: dict[str, str],
) -> None:
    try:
        await svc.set_settings(updates, status_revision=(scope, revision))
    except StatusPolicyConflict:
        await svc.reload()
        raise HTTPException(409, "状态查询权限已变更，请核对最新权限后重试") from None
    await svc.reload()
