"""Consistent projection of saved policy, applied callbacks and approval limits."""

from __future__ import annotations

from fastapi import HTTPException

from admin.schemas.push import PushSettingsUpdateRequest
from shared.config.service import ConfigService
from shared.push.command_store import CommandConflict, PolicyCommand
from shared.push.policy import FIELDS, stricter_timeout


async def get_push_settings(service: ConfigService) -> dict:
    for _ in range(3):
        saved = await service.read_push_policy()
        # A later COMMIT can be observed while the read transaction closes.
        # Never combine an older value with restrictions from a newer version.
        if saved.version < service.push_observed_version:
            continue
        service.observe_push_policy(saved)
        version = service.push_effective_version
        effective = service.push_effective
        return {
            **saved.values(),
            "push_version": saved.version,
            "push_effective_version": version,
            "push_effective": effective,
            "release_interval_seconds": max(
                saved.release_interval(effective), service.pending_release_interval
            ),
            "auto_interval_seconds": max(
                saved.auto_interval, service.push_auto_interval
            ),
            "online_timeout_minutes": stricter_timeout(
                saved.dynamic_online_push_timeout_minutes, service.push_active_timeout
            ),
            "push_synced": saved.version == version and saved.values() == effective,
        }
    raise HTTPException(status_code=503, detail="推送策略正在更新，请重新读取")


async def update_push_settings(
    service: ConfigService, body: PushSettingsUpdateRequest, actor: str, *, cancel=False
) -> dict:
    changes = body.model_dump(include=set(FIELDS), exclude_none=True)
    expected = body.expected.model_dump(exclude_none=True) if body.expected else None
    if not changes:
        raise HTTPException(status_code=400, detail="请提供要保存的推送设置")
    if expected is not None and expected.keys() != changes.keys():
        raise HTTPException(
            status_code=400, detail="请仅提供本次修改的全部推送字段的原值"
        )
    command = PolicyCommand(
        actor, body.command_id, expected, body.expected_version, cancel
    )
    try:
        receipt, replayed = await service.set_settings(
            {k: str(v).lower() for k, v in changes.items()}, push_command=command
        )
    except CommandConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    version = receipt.get("version")
    if not cancel and version is None:
        raise HTTPException(
            status_code=409,
            detail=receipt.get("rejected", "该保存请求已撤销，请重新确认"),
            headers={"X-Cyxcbot-Error-Code": "push_settings_rejected"},
        )
    current = await get_push_settings(service) if replayed or cancel else None
    if current is None or (
        not cancel and current["push_version"] == version and not current["push_synced"]
    ):
        try:
            await service.reload()
        except Exception:
            raise HTTPException(
                status_code=503, detail="设置已保存，热重载失败，请核实后重试"
            ) from None
        current = await get_push_settings(service)
    current.update(
        command_id=body.command_id,
        command_version=version,
        replayed=replayed,
        push_applied=version is not None
        and current["push_synced"]
        and all(current[k] == v for k, v in changes.items()),
    )
    if cancel:
        current["cancelled"] = version is None
    return current
