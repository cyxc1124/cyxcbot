"""Settings endpoints."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException

from admin.deps import AdminUser, RequireSetup
from admin.schemas.push import PushSettingsUpdateRequest
from admin.schemas.settings import (
    CookieTestResultResponse,
    SettingsResponse,
    SettingsUpdateRequest,
)
from admin.services.connection_status import (
    bilibili_status_message,
    get_bilibili_connection_status,
)
from admin.services.monitor_bridge import x_monitor_session_pending
from admin.services.push.settings import get_push_settings, update_push_settings
from shared.adapter.ids import is_qq_user_id
from shared.config.message_templates import MESSAGE_TEMPLATE_KEYS
from shared.config.proxies import FEATURE_PROXY_KEYS
from shared.config.service import PermissionListConflict, get_config_service
from shared.security.crypto import encrypt_value

router = APIRouter(
    prefix="/settings",
    tags=["settings"],
    dependencies=[RequireSetup],
)


def _settings_response(svc, push: dict) -> SettingsResponse:
    return SettingsResponse(
        **{**svc.settings_for_api(), **push},
        x_monitor_session_pending=x_monitor_session_pending(svc.get_snapshot()),
    )


@router.get("", response_model=SettingsResponse)
async def get_settings(_: AdminUser):
    svc = get_config_service()
    push = await get_push_settings(svc)
    return _settings_response(svc, push)


@router.post("/x-monitor/reapply", response_model=SettingsResponse)
async def reapply_x_monitor(admin: AdminUser):
    """Reload the persisted configuration without accepting a stale proxy selection."""
    await get_config_service().reload()
    return await get_settings(admin)


@router.patch("", response_model=SettingsResponse)
async def update_settings(body: SettingsUpdateRequest, admin: AdminUser):
    svc = get_config_service()
    push_fields = set(PushSettingsUpdateRequest.model_fields)
    if body.model_fields_set & push_fields:
        if body.model_fields_set - push_fields:
            raise HTTPException(
                status_code=422, detail="请将推送设置与其他设置分开保存"
            )
        push = await update_push_settings(svc, body, admin.username)
        return _settings_response(svc, push)
    updates: dict[str, str] = {}

    for key in ("log_level", "log_file_level"):
        value = getattr(body, key)
        if value is not None:
            updates[key] = value

    if body.dynamic_monitor_interval is not None:
        updates["dynamic_monitor_interval"] = str(body.dynamic_monitor_interval)
    if body.dynamic_monitor_use_stagger is not None:
        updates["dynamic_monitor_use_stagger"] = str(
            body.dynamic_monitor_use_stagger
        ).lower()
    if body.dynamic_enable_screenshot is not None:
        updates["dynamic_enable_screenshot"] = str(
            body.dynamic_enable_screenshot
        ).lower()
    if body.dynamic_image_mode is not None:
        updates["dynamic_image_mode"] = body.dynamic_image_mode
    if body.dynamic_card_color_source is not None:
        updates["dynamic_card_color_source"] = body.dynamic_card_color_source
    for key in MESSAGE_TEMPLATE_KEYS:
        value = getattr(body, key, None)
        if value is not None:
            updates[key] = value.strip()[:500]
    if body.live_monitor_interval is not None:
        updates["live_monitor_interval"] = str(body.live_monitor_interval)
    if body.live_monitor_include_info is not None:
        updates["live_monitor_include_info"] = str(
            body.live_monitor_include_info
        ).lower()
    if body.live_monitor_use_websocket is not None:
        updates["live_monitor_use_websocket"] = str(
            body.live_monitor_use_websocket
        ).lower()
    if body.x_monitor_interval is not None:
        updates["x_monitor_interval"] = str(body.x_monitor_interval)
    if body.x_monitor_use_stagger is not None:
        updates["x_monitor_use_stagger"] = str(body.x_monitor_use_stagger).lower()
    if body.x_api_bearer is not None:
        bearer = body.x_api_bearer.strip()
        updates["x_api_bearer_encrypted"] = encrypt_value(bearer) if bearer else ""
    if body.ai_image_openai_api_key is not None:
        key = body.ai_image_openai_api_key.strip()
        if any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise HTTPException(
                status_code=400, detail="OpenAI API Key 不得含空白或非 ASCII 字符"
            )
        updates["ai_image_openai_api_key_encrypted"] = encrypt_value(key) if key else ""
    for key in (
        "ai_image_local_c2pa_enabled",
        "ai_image_openai_c2pa_enabled",
        "ai_image_openai_synthid_enabled",
        "ai_image_cache_enabled",
        "ai_image_vision_enabled",
    ):
        value = getattr(body, key)
        if value is not None:
            updates[key] = str(value).lower()
    if body.ai_image_cache_max_entries is not None:
        updates["ai_image_cache_max_entries"] = str(body.ai_image_cache_max_entries)
    for key in FEATURE_PROXY_KEYS:
        proxy_id = getattr(body, key)
        if proxy_id is not None:
            updates[key] = proxy_id.strip()
    permission_revisions = {}
    for key in ("status_check_allowed_qq", "nonebot_superusers"):
        values = getattr(body, key)
        if values is not None:
            cleaned = list(
                dict.fromkeys(item.strip() for item in values if item.strip())
            )
            if not all(is_qq_user_id(item) for item in cleaned):
                raise HTTPException(
                    status_code=400, detail="用户 ID 须为 QQ 号或 8–64 位官方 openid"
                )
            updates[key] = json.dumps(cleaned, ensure_ascii=False)
            permission_revisions[key] = getattr(body, f"{key}_revision")
    # 保留嵌套字段的缺省与显式取值之别，合并留到写事务取得最新配置之后。
    command_patch = body.model_dump(
        include={"command_aliases", "command_extra_prefixes"},
        exclude_unset=True,
        exclude_none=True,
    )
    if body.official_qq_app_id is not None:
        updates["official_qq_app_id"] = body.official_qq_app_id.strip()
    if body.official_qq_app_secret is not None:
        secret = body.official_qq_app_secret.strip()
        updates["official_qq_app_secret_encrypted"] = (
            encrypt_value(secret) if secret else ""
        )
    if body.official_qq_is_sandbox is not None:
        if body.official_qq_is_sandbox:
            raise HTTPException(
                status_code=400, detail="官方 QQ 已统一 API，不再支持沙箱环境开关"
            )
        updates["official_qq_is_sandbox"] = "false"
    if body.official_qq_use_websocket is not None:
        updates["official_qq_use_websocket"] = str(
            body.official_qq_use_websocket
        ).lower()
    if body.link_parser_shared_media_dir is not None:
        raw = body.link_parser_shared_media_dir.strip()
        if "\x00" in raw:
            raise HTTPException(status_code=400, detail="共享媒体目录路径无效")
        updates["link_parser_shared_media_dir"] = raw

    if updates or command_patch:
        try:
            await svc.set_settings_with_proxy_check(
                updates,
                command_patch=command_patch,
                permission_revisions=permission_revisions,
            )
        except PermissionListConflict:
            await svc.reload()
            raise HTTPException(409, "权限名单已变化，请重新读取后核对") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        await svc.reload()

    return await get_settings(admin)


@router.post("/test-cookie", response_model=CookieTestResultResponse)
async def test_cookie(_: AdminUser):
    status = await get_bilibili_connection_status()
    return CookieTestResultResponse(
        success=bool(status.get("logged_in")),
        message=bilibili_status_message(status),
        status=str(status.get("status") or ""),
        username=status.get("username"),
        uid=status.get("uid"),
    )
