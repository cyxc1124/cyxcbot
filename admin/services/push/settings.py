"""Both settings APIs expose the committed policy and the process snapshot."""

from __future__ import annotations

from fastapi import HTTPException

from admin.schemas.push import PushSettingsUpdateRequest
from admin.schemas.settings import PushSettingsCancelRequest
from shared.config.service import ConfigService
from shared.push.command_store import CommandConflict
from shared.push.policy import FIELDS, PolicyConflict, PolicyUpdate


async def get_push_settings(
    service: ConfigService, *, include_commands: bool = False
) -> dict:
    version, effective = service.push_effective_version, service.push_effective
    interval_floor = service.pending_release_interval
    general = {}
    if include_commands:
        general = service.settings_for_api()
        saved, commands = await service.read_saved_admin_settings()
        general["command_saved"] = commands
    else:
        saved = await service.read_push_policy()
    # Both APIs must include restrictions committed during the SELECT.
    # An effective version later than the DB snapshot belongs to another read.
    latest = service.push_effective_version
    if latest is None or latest <= saved.version:
        version, effective = latest, service.push_effective
        interval_floor = service.pending_release_interval
    return {
        **general,
        **saved.values(),
        "push_version": saved.version,
        "push_effective_version": version,
        "push_effective": effective,
        "release_interval_seconds": max(
            saved.release_interval(effective), interval_floor
        ),
        "push_synced": saved.version == version and saved.values() == effective,
    }


def _policy_update(body: PushSettingsUpdateRequest, actor: str) -> PolicyUpdate:
    return PolicyUpdate(
        actor=actor,
        command_id=body.command_id,
        expected_version=body.expected_version,
        expected=body.expected.model_dump(exclude_none=True) if body.expected else None,
        # 部分别名按显式字段合并，省略 enabled 与传入默认值 true 含义不同。
        payload=body.model_dump(mode="json", exclude_none=True, exclude_unset=True)
        if body.command_id
        else {},
    )


async def cancel_push_settings(
    service: ConfigService, body: PushSettingsCancelRequest, actor: str
) -> dict:
    changes = body.model_dump(include=set(FIELDS), exclude_none=True)
    if not changes:
        raise HTTPException(status_code=400, detail="请提供原推送设置请求")
    command = _policy_update(body, actor)
    if command.expected is not None and command.expected.keys() != changes.keys():
        raise HTTPException(
            status_code=400, detail="请仅提供本次修改的全部推送字段的原值"
        )
    try:
        version, replayed = await service.cancel_push_command(command)
    except CommandConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    # Never run a reload or undo a committed command on a cancellation request.
    result = await get_push_settings(service)
    result.update(
        command_id=body.command_id,
        command_version=version,
        replayed=replayed,
        cancelled=version is None,
        push_applied=version is not None
        and result["push_synced"]
        and all(result[key] == value for key, value in changes.items()),
    )
    return result


async def update_push_settings(
    service: ConfigService,
    body: PushSettingsUpdateRequest,
    actor: str,
    *,
    other_settings: dict[str, str] | None = None,
    command_expected: dict | None = None,
    include_commands: bool = False,
) -> dict:
    changes = body.model_dump(include=set(FIELDS), exclude_none=True)
    updates = {
        **(other_settings or {}),
        **{k: str(v).lower() for k, v in changes.items()},
    }
    command = None
    if changes:
        command = _policy_update(body, actor)
    elif (
        body.expected is not None
        or body.expected_version is not None
        or body.command_id
    ):
        raise HTTPException(status_code=400, detail="请提供要保存的推送设置")
    if command_expected is not None and not updates.keys() & {
        "command_aliases",
        "command_extra_prefixes",
    }:
        raise HTTPException(status_code=400, detail="请同时提供要修改的命令字段")
    if not updates:
        return await get_push_settings(service, include_commands=include_commands)

    try:
        receipt = await service.set_settings_with_proxy_check(
            updates, push_command=command, command_expected=command_expected
        )
    except (PolicyConflict, CommandConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    # Retrying a committed command may finish a failed reload, never rewrite
    # or roll back changes made by another administrator in the meantime.
    if receipt and receipt.rejection:
        raise HTTPException(
            status_code=receipt.rejection_status,
            detail=receipt.rejection,
            headers={"X-Cyxcbot-Error-Code": "push_settings_rejected"},
        )
    result = None
    if receipt and receipt.replayed:
        result = await get_push_settings(service, include_commands=include_commands)
    if result is None or (
        not result["push_synced"] and result["push_version"] == receipt.version
    ):
        try:
            await service.reload()
        except Exception:
            raise HTTPException(
                status_code=503, detail="设置已写入数据库，热重载失败，请刷新后核实"
            ) from None
        result = await get_push_settings(service, include_commands=include_commands)
    if receipt:
        result.update(
            command_id=body.command_id,
            command_version=receipt.version,
            replayed=receipt.replayed,
            push_applied=result["push_synced"]
            and all(result[key] == value for key, value in changes.items()),
        )
    return result
