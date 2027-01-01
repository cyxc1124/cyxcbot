"""OneBot friend list and private message policy endpoints."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, status

from admin.deps import AdminUser, RequireSetup
from admin.schemas.private import (
    FriendInfo,
    FriendListResponse,
    PrivateMessagePolicyResponse,
    PrivateMessagePolicyUpdateRequest,
)
from admin.schemas.status_check import (
    PrivateStatusPolicyResponse,
    PrivateStatusPolicyUpdateRequest,
    StatusCheckDisplayOptions,
    StatusCheckDisplayUpdateRequest,
)
from admin.services.message_policy import (
    ensure_message_policy_edit_allowed,
    save_message_access,
    visible_message_policy_rows,
)
from admin.services.onebot_bridge import (
    get_friend_list,
    get_friend_list_with_availability,
    invalidate_user_list_cache,
)
from admin.services.status_policy import save_access, save_display
from shared.config.service import get_config_service
from shared.private_policy import (
    filter_enabled_user_ids_to_visible_users,
    is_private_message_enabled_from_snapshot,
)

router = APIRouter(
    prefix="/private",
    tags=["private"],
    dependencies=[RequireSetup],
)


def _friend_list_available(status: str) -> bool:
    return status == "ok"


def _normalized_user_ids(user_ids: list[str]) -> list[str]:
    return sorted({str(uid).strip() for uid in user_ids if str(uid).strip()})


@router.get("/friends", response_model=FriendListResponse)
async def list_friends(_: AdminUser):
    users = await get_friend_list()
    return FriendListResponse(friends=[FriendInfo(**user) for user in users])


@router.get("/message-policy", response_model=PrivateMessagePolicyResponse)
async def get_message_policy(_: AdminUser):
    snap = get_config_service().get_snapshot()
    invalidate_user_list_cache()
    users, fetch_status = await get_friend_list_with_availability()
    available = _friend_list_available(fetch_status)
    return PrivateMessagePolicyResponse(
        revision=snap.message_private_revision,
        restrict=snap.message_private_restrict,
        enabled_user_ids=snap.message_enabled_user_ids,
        users=[
            FriendInfo(**user)
            for user in visible_message_policy_rows(users, fetch_status)
        ],
        friend_list_available=available,
        onebot_list_status=fetch_status,
    )


@router.put("/message-policy", response_model=PrivateMessagePolicyResponse)
async def update_message_policy(
    body: PrivateMessagePolicyUpdateRequest,
    _: AdminUser,
):
    svc = get_config_service()
    invalidate_user_list_cache()
    users, fetch_status = await get_friend_list_with_availability()
    snap = svc.get_snapshot()
    enabled_ids = [
        str(uid).strip() for uid in body.enabled_user_ids if str(uid).strip()
    ]
    ensure_message_policy_edit_allowed(
        fetch_status=fetch_status,
        rows=users,
        id_key="user_id",
        current_restrict=snap.message_private_restrict,
        current_ids=snap.message_enabled_user_ids,
        restrict=body.restrict,
        enabled_ids=enabled_ids,
    )
    await save_message_access(
        svc,
        "private",
        body.revision,
        {
            "message_private_restrict": str(body.restrict).lower(),
            "message_enabled_user_ids": json.dumps(enabled_ids, ensure_ascii=False),
        },
    )
    invalidate_user_list_cache()

    snap = svc.get_snapshot()
    users, fetch_status = await get_friend_list_with_availability()
    return PrivateMessagePolicyResponse(
        revision=snap.message_private_revision,
        restrict=snap.message_private_restrict,
        enabled_user_ids=snap.message_enabled_user_ids,
        users=[
            FriendInfo(**user)
            for user in visible_message_policy_rows(users, fetch_status)
        ],
        friend_list_available=_friend_list_available(fetch_status),
        onebot_list_status=fetch_status,
    )


def _status_display_options(snap) -> StatusCheckDisplayOptions:
    return StatusCheckDisplayOptions(
        show_detailed=snap.status_check_show_detailed,
        show_uptime=snap.status_check_show_uptime,
        show_memory=snap.status_check_show_memory,
    )


def _message_enabled_users(snap, users: list[dict]) -> list[dict]:
    return [
        user
        for user in users
        if is_private_message_enabled_from_snapshot(str(user["user_id"]), snap)
    ]


def _ensure_private_message_enabled(user_id: str, snap) -> None:
    if not is_private_message_enabled_from_snapshot(user_id, snap):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该用户未启用好友消息，无法配置状态查询",
        )


def _status_policy_response(
    snap, users: list[dict], *, fetch_status: str
) -> PrivateStatusPolicyResponse:
    friend_list_available = _friend_list_available(fetch_status)
    return PrivateStatusPolicyResponse(
        revision=snap.status_check_private_revision,
        restrict=snap.status_check_private_restrict,
        enabled_user_ids=filter_enabled_user_ids_to_visible_users(
            snap.status_check_enabled_user_ids,
            users,
            friend_list_available=friend_list_available,
        ),
        users=[FriendInfo(**user) for user in users],
        display=_status_display_options(snap),
        friend_list_available=friend_list_available,
        onebot_list_status=fetch_status,
    )


@router.get("/status-policy", response_model=PrivateStatusPolicyResponse)
async def get_status_policy(_: AdminUser):
    snap = get_config_service().get_snapshot()
    invalidate_user_list_cache()
    friends, fetch_status = await get_friend_list_with_availability()
    users = _message_enabled_users(
        snap, visible_message_policy_rows(friends, fetch_status)
    )
    return _status_policy_response(snap, users, fetch_status=fetch_status)


@router.patch("/status-policy", response_model=PrivateStatusPolicyResponse)
async def update_status_display(
    body: StatusCheckDisplayUpdateRequest, admin: AdminUser
):
    await save_display(get_config_service(), body)
    return await get_status_policy(admin)


@router.put("/status-policy", response_model=PrivateStatusPolicyResponse)
async def update_status_policy(
    body: PrivateStatusPolicyUpdateRequest,
    admin: AdminUser,
):
    svc = get_config_service()
    snap = svc.get_snapshot()
    # 旧页面保存显示项时会附上整份名单。仅在授权未变时兼容这类请求。
    if (
        body.revision is None
        and body.display is not None
        and body.restrict == snap.status_check_private_restrict
        and _normalized_user_ids(body.enabled_user_ids)
        == _normalized_user_ids(snap.status_check_enabled_user_ids)
    ):
        return await update_status_display(body.display, admin)
    if body.revision != snap.status_check_private_revision:
        raise HTTPException(409, "状态查询权限版本不匹配，请刷新并核对最新权限")
    invalidate_user_list_cache()
    friends, fetch_status = await get_friend_list_with_availability()
    available = _friend_list_available(fetch_status)
    message_users = _message_enabled_users(
        snap, visible_message_policy_rows(friends, fetch_status)
    )
    body_enabled_ids = [
        str(uid).strip() for uid in body.enabled_user_ids if str(uid).strip()
    ]

    if not available:
        whitelist_changed = body.restrict != snap.status_check_private_restrict or (
            _normalized_user_ids(body_enabled_ids)
            != _normalized_user_ids(snap.status_check_enabled_user_ids)
        )
        if whitelist_changed:
            ensure_message_policy_edit_allowed(
                fetch_status=fetch_status,
                rows=message_users,
                id_key="user_id",
                current_restrict=snap.status_check_private_restrict,
                current_ids=snap.status_check_enabled_user_ids,
                restrict=body.restrict,
                enabled_ids=body_enabled_ids,
            )
        enabled_ids = (
            body_enabled_ids
            if whitelist_changed
            else list(snap.status_check_enabled_user_ids)
        )
        restrict = snap.status_check_private_restrict
    else:
        enabled_ids = body_enabled_ids
        restrict = body.restrict
        for user_id in enabled_ids:
            _ensure_private_message_enabled(user_id, snap)
        enabled_ids = filter_enabled_user_ids_to_visible_users(
            enabled_ids,
            message_users,
            friend_list_available=True,
        )

    updates: dict[str, str] = {
        "status_check_private_restrict": str(restrict).lower(),
        "status_check_enabled_user_ids": json.dumps(enabled_ids, ensure_ascii=False),
    }
    if body.display is not None:
        updates.update(body.display.settings())

    await save_access(svc, "private", body.revision, updates)
    return await get_status_policy(admin)
