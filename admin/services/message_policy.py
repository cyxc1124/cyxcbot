"""Guard message allowlist edits against changed or unavailable rosters."""

from fastapi import HTTPException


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
    expected_roster_ids: list[str] | None = None,
) -> None:
    if fetch_status == "ok":
        # 逐项开启最后一个会话时，不能把页面打开后才出现的群或好友一并放开。
        if expected_roster_ids is not None and (
            not rows or set(expected_roster_ids) != {str(row[id_key]) for row in rows}
        ):
            raise HTTPException(409, "会话名单已变化，未保存。请刷新页面核对后重试。")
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
