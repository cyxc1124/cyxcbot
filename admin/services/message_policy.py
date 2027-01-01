"""Message allowlist edits when the OneBot roster is unavailable."""

from typing import TYPE_CHECKING, Literal

from fastapi import HTTPException

from shared.config.types import MessagePolicyConflict

if TYPE_CHECKING:
    from shared.config.service import ConfigService


def visible_message_policy_rows(rows: list[dict], fetch_status: str) -> list[dict]:
    return [
        row
        for row in rows
        if fetch_status != "offline" or row.get("source") == "official"
    ]


def ensure_message_policy_edit_allowed(
    *,
    fetch_status: str,
    rows: list[dict],
    id_key: str,
    current_restrict: bool,
    current_ids: list[str],
    restrict: bool,
    enabled_ids: list[str],
) -> None:
    if fetch_status == "ok":
        return
    changed_ids = set(current_ids) ^ set(enabled_ids)
    official_ids = {str(row[id_key]) for row in rows if row.get("source") == "official"}
    if (
        not current_restrict
        or restrict != current_restrict
        or not changed_ids <= official_ids
    ):
        raise HTTPException(
            status_code=503,
            detail="列表不完整，只能单独修改已发现的官方会话，不能修改其他会话或全部启用模式",
        )


async def save_message_access(
    svc: "ConfigService",
    scope: Literal["group", "private"],
    revision: int,
    updates: dict[str, str],
) -> None:
    try:
        await svc.set_settings(updates, message_revision=(scope, revision))
    except MessagePolicyConflict:
        await svc.reload()
        raise HTTPException(
            409, "消息权限已变更，未保存。请重新读取名单并核对后再操作。"
        ) from None
    await svc.reload()
