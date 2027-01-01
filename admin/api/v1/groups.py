"""OneBot group list and message policy endpoints."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, status

from admin.deps import AdminUser, RequireSetup
from admin.schemas.group_special_title import (
    GroupSpecialTitleLimitUpdateRequest,
    GroupSpecialTitlePolicyResponse,
    GroupSpecialTitlePolicyUpdateRequest,
)
from admin.schemas.groups import (
    GroupInfo,
    GroupListResponse,
    GroupMessagePolicyResponse,
    GroupMessagePolicyUpdateRequest,
)
from admin.schemas.status_check import (
    GroupStatusPolicyResponse,
    GroupStatusPolicyUpdateRequest,
    StatusCheckDisplayOptions,
    StatusCheckDisplayUpdateRequest,
)
from admin.services.message_policy import (
    ensure_message_policy_edit_allowed,
    save_message_access,
    visible_message_policy_rows,
)
from admin.services.onebot_bridge import (
    get_group_list,
    get_group_list_with_status,
    get_onebot_groups,
)
from admin.services.status_policy import save_access, save_display
from shared.adapter.ids import is_numeric_qq_id, onebot_target_ids
from shared.config.service import get_config_service
from shared.group_policy import is_group_message_enabled_from_snapshot
from shared.group_special_title_policy import (
    filter_enabled_group_ids_to_visible_groups,
    special_title_policy_group_list_available,
)

router = APIRouter(
    prefix="/groups",
    tags=["groups"],
    dependencies=[RequireSetup],
)


def _group_list_available(status: str) -> bool:
    return status == "ok"


@router.get("", response_model=GroupListResponse)
async def list_groups(_: AdminUser):
    groups = await get_group_list()
    return GroupListResponse(groups=[GroupInfo(**g) for g in groups])


@router.get("/message-policy", response_model=GroupMessagePolicyResponse)
async def get_message_policy(_: AdminUser):
    snap = get_config_service().get_snapshot()
    groups, fetch_status = await get_group_list_with_status()
    available = _group_list_available(fetch_status)
    return GroupMessagePolicyResponse(
        revision=snap.message_group_revision,
        restrict=snap.message_group_restrict,
        enabled_group_ids=snap.message_enabled_group_ids,
        groups=[
            GroupInfo(**g) for g in visible_message_policy_rows(groups, fetch_status)
        ],
        group_list_available=available,
        onebot_list_status=fetch_status,
    )


@router.put("/message-policy", response_model=GroupMessagePolicyResponse)
async def update_message_policy(
    body: GroupMessagePolicyUpdateRequest,
    _: AdminUser,
):
    svc = get_config_service()
    groups, fetch_status = await get_group_list_with_status()
    snap = svc.get_snapshot()
    enabled_ids = [
        str(gid).strip() for gid in body.enabled_group_ids if str(gid).strip()
    ]
    ensure_message_policy_edit_allowed(
        fetch_status=fetch_status,
        rows=groups,
        id_key="group_id",
        current_restrict=snap.message_group_restrict,
        current_ids=snap.message_enabled_group_ids,
        restrict=body.restrict,
        enabled_ids=enabled_ids,
    )
    await save_message_access(
        svc,
        "group",
        body.revision,
        {
            "message_group_restrict": str(body.restrict).lower(),
            "message_enabled_group_ids": json.dumps(enabled_ids, ensure_ascii=False),
        },
    )

    snap = svc.get_snapshot()
    groups, fetch_status = await get_group_list_with_status()
    return GroupMessagePolicyResponse(
        revision=snap.message_group_revision,
        restrict=snap.message_group_restrict,
        enabled_group_ids=snap.message_enabled_group_ids,
        groups=[
            GroupInfo(**g) for g in visible_message_policy_rows(groups, fetch_status)
        ],
        group_list_available=_group_list_available(fetch_status),
        onebot_list_status=fetch_status,
    )


def _status_display_options(snap) -> StatusCheckDisplayOptions:
    return StatusCheckDisplayOptions(
        show_detailed=snap.status_check_show_detailed,
        show_uptime=snap.status_check_show_uptime,
        show_memory=snap.status_check_show_memory,
    )


def _message_enabled_groups(snap, groups: list[dict]) -> list[dict]:
    return [
        group
        for group in groups
        if is_group_message_enabled_from_snapshot(str(group["group_id"]), snap)
    ]


def _ensure_group_message_enabled(group_id: str, snap) -> None:
    if not is_group_message_enabled_from_snapshot(group_id, snap):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该群未启用群消息，无法配置状态查询",
        )


def _normalized_group_ids(group_ids: list[str]) -> list[str]:
    return sorted({str(gid).strip() for gid in group_ids if str(gid).strip()})


def _special_title_policy_response(
    snap,
    groups: list[dict],
    *,
    group_list_available: bool,
) -> GroupSpecialTitlePolicyResponse:
    return GroupSpecialTitlePolicyResponse(
        restrict=snap.group_special_title_restrict,
        enabled_group_ids=filter_enabled_group_ids_to_visible_groups(
            onebot_target_ids(snap.group_special_title_enabled_group_ids),
            groups,
            group_list_available=group_list_available,
        ),
        groups=[GroupInfo(**{**g, "source": "onebot"}) for g in groups],
        daily_limit=snap.group_special_title_daily_limit,
        group_list_available=group_list_available,
    )


def _status_policy_response(
    snap, groups: list[dict], *, fetch_status: str
) -> GroupStatusPolicyResponse:
    group_list_available = _group_list_available(fetch_status)
    return GroupStatusPolicyResponse(
        revision=snap.status_check_group_revision,
        restrict=snap.status_check_group_restrict,
        enabled_group_ids=filter_enabled_group_ids_to_visible_groups(
            snap.status_check_enabled_group_ids,
            groups,
            group_list_available=group_list_available,
        ),
        groups=[GroupInfo(**g) for g in groups],
        display=_status_display_options(snap),
        group_list_available=group_list_available,
        onebot_list_status=fetch_status,
    )


@router.get("/status-policy", response_model=GroupStatusPolicyResponse)
async def get_status_policy(_: AdminUser):
    snap = get_config_service().get_snapshot()
    raw_groups, fetch_status = await get_group_list_with_status()
    groups = _message_enabled_groups(
        snap, visible_message_policy_rows(raw_groups, fetch_status)
    )
    return _status_policy_response(snap, groups, fetch_status=fetch_status)


@router.patch("/status-policy", response_model=GroupStatusPolicyResponse)
async def update_status_display(
    body: StatusCheckDisplayUpdateRequest, admin: AdminUser
):
    await save_display(get_config_service(), body)
    return await get_status_policy(admin)


@router.put("/status-policy", response_model=GroupStatusPolicyResponse)
async def update_status_policy(
    body: GroupStatusPolicyUpdateRequest,
    admin: AdminUser,
):
    svc = get_config_service()
    snap = svc.get_snapshot()
    # 旧页面保存显示项时会附上整份名单。仅在授权未变时兼容这类请求。
    if (
        body.revision is None
        and body.display is not None
        and body.restrict == snap.status_check_group_restrict
        and _normalized_group_ids(body.enabled_group_ids)
        == _normalized_group_ids(snap.status_check_enabled_group_ids)
    ):
        return await update_status_display(body.display, admin)
    if body.revision != snap.status_check_group_revision:
        raise HTTPException(409, "状态查询权限版本不匹配，请刷新并核对最新权限")
    raw_groups, fetch_status = await get_group_list_with_status()
    available = _group_list_available(fetch_status)
    message_groups = _message_enabled_groups(
        snap, visible_message_policy_rows(raw_groups, fetch_status)
    )
    body_enabled_ids = [
        str(gid).strip() for gid in body.enabled_group_ids if str(gid).strip()
    ]

    if not available:
        whitelist_changed = body.restrict != snap.status_check_group_restrict or (
            _normalized_group_ids(body_enabled_ids)
            != _normalized_group_ids(snap.status_check_enabled_group_ids)
        )
        if whitelist_changed:
            ensure_message_policy_edit_allowed(
                fetch_status=fetch_status,
                rows=message_groups,
                id_key="group_id",
                current_restrict=snap.status_check_group_restrict,
                current_ids=snap.status_check_enabled_group_ids,
                restrict=body.restrict,
                enabled_ids=body_enabled_ids,
            )
        enabled_ids = (
            body_enabled_ids
            if whitelist_changed
            else list(snap.status_check_enabled_group_ids)
        )
        restrict = snap.status_check_group_restrict
    else:
        enabled_ids = body_enabled_ids
        restrict = body.restrict
        for group_id in enabled_ids:
            _ensure_group_message_enabled(group_id, snap)
        enabled_ids = filter_enabled_group_ids_to_visible_groups(
            enabled_ids,
            message_groups,
            group_list_available=True,
        )

    updates: dict[str, str] = {
        "status_check_group_restrict": str(restrict).lower(),
        "status_check_enabled_group_ids": json.dumps(enabled_ids, ensure_ascii=False),
    }
    if body.display is not None:
        updates.update(body.display.settings())

    await save_access(svc, "group", body.revision, updates)
    return await get_status_policy(admin)


@router.get("/special-title-policy", response_model=GroupSpecialTitlePolicyResponse)
async def get_special_title_policy(_: AdminUser):
    raw_groups, fetch_status = await get_onebot_groups()
    snap = get_config_service().get_snapshot()
    group_list_available = special_title_policy_group_list_available(
        _group_list_available(fetch_status), raw_groups, snap
    )
    groups = _message_enabled_groups(snap, raw_groups)
    return _special_title_policy_response(
        snap,
        groups,
        group_list_available=group_list_available,
    )


@router.patch("/special-title-policy", response_model=GroupSpecialTitlePolicyResponse)
async def update_special_title_limit(
    body: GroupSpecialTitleLimitUpdateRequest, admin: AdminUser
):
    svc = get_config_service()
    await svc.set_settings({"group_special_title_daily_limit": str(body.daily_limit)})
    await svc.reload()
    return await get_special_title_policy(admin)


@router.put("/special-title-policy", response_model=GroupSpecialTitlePolicyResponse)
async def update_special_title_policy(
    body: GroupSpecialTitlePolicyUpdateRequest,
    admin: AdminUser,
):
    enabled_ids = [
        str(gid).strip() for gid in body.enabled_group_ids if str(gid).strip()
    ]
    if any(not is_numeric_qq_id(gid) for gid in enabled_ids):
        raise HTTPException(400, "群头衔仅支持 OneBot 群，不支持官方 QQ 群")

    current = await get_special_title_policy(admin)
    svc = get_config_service()
    # 旧页面保存上限时回传可见名单。显式保存权限须比对完整名单，包括关闭群消息的群。
    previous_ids = (
        current.enabled_group_ids
        if body.daily_limit is not None
        else svc.get_snapshot().group_special_title_enabled_group_ids
    )
    whitelist_changed = body.restrict != current.restrict or (
        _normalized_group_ids(enabled_ids) != _normalized_group_ids(previous_ids)
    )

    updates: dict[str, str] = {}
    if whitelist_changed:
        if not current.group_list_available:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="群列表不完整，暂不可修改群头衔白名单",
            )
        visible = {group.group_id for group in current.groups}
        if not set(enabled_ids) <= visible:
            raise HTTPException(400, "群头衔仅支持已启用群消息的 OneBot 群")
        updates["group_special_title_restrict"] = str(body.restrict).lower()
        updates["group_special_title_enabled_group_ids"] = json.dumps(
            enabled_ids, ensure_ascii=False
        )
    if body.daily_limit is not None:
        updates["group_special_title_daily_limit"] = str(body.daily_limit)

    if not updates:
        return current
    await svc.set_settings(updates)
    await svc.reload()
    return await get_special_title_policy(admin)
