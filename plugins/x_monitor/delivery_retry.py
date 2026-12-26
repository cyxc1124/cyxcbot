"""Helpers for partial X notification delivery retries."""

from __future__ import annotations

from shared.adapter.outbound import OneBotDeliveryUncertainError
from shared.adapter.qq_errors import QQDeliveryUncertainError, is_terminal_qq_error_text
from shared.notify.delivery import DeliveryResult
from shared.notify.x_delivery import (
    COMPLETED_TARGET as COMPLETED_TARGET,
)
from shared.notify.x_delivery import (
    CONFIRMED_TARGET,
    QUEUED_TARGET,
    REJECTED_TARGET,
    UNKNOWN_TARGET,
)
from shared.notify.x_delivery import (
    ROSTER_PREFIX as ROSTER_PREFIX,
)
from shared.notify.x_delivery import (
    batch_plan_fingerprint as batch_plan_fingerprint,
)

# 老解析器跳过 @ 起始的空 ID 项。保留 @done 作为降级时的禁发决定。
_EVIDENCE = {
    CONFIRMED_TARGET: "confirmed",
    REJECTED_TARGET: "rejected",
    QUEUED_TARGET: "queued",
    UNKNOWN_TARGET: "unknown",
}
_VALUES = {label: value for value, label in _EVIDENCE.items()}


def stopped_target(error: str | None) -> int | None:
    text = str(error or "")
    if text.startswith("resume_from:"):
        text = text.split(":", 2)[-1]
    if (
        text.endswith(QQDeliveryUncertainError.message)
        or text == OneBotDeliveryUncertainError.message
    ):
        # 在旧的 (id, int) 接口上保留未知发生前的已确认段数。
        return UNKNOWN_TARGET - parse_resume_from(error)
    if is_terminal_qq_error_text(text):
        return REJECTED_TARGET
    return None


def failed_target_ids(delivery: DeliveryResult) -> tuple[list[str], list[str]]:
    """Backward-compatible: failed target ids without resume offsets."""
    groups, users = failed_targets_with_resume(delivery)
    return [gid for gid, _ in groups], [uid for uid, _ in users]


def failed_targets_with_resume(
    delivery: DeliveryResult,
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Failed targets with batch resume index (0 = from start)."""
    groups: list[tuple[str, int]] = []
    users: list[tuple[str, int]] = []
    for target in delivery.targets:
        if target.success or stopped_target(target.error) is not None:
            continue
        resume = parse_resume_from(target.error)
        item = (target.target_id, resume)
        if target.target_type == "group":
            groups.append(item)
        elif target.target_type == "user":
            users.append(item)
    return groups, users


def parse_resume_from(error: str | None) -> int:
    raw = str(error or "")
    if not raw.startswith("resume_from:"):
        return 0
    rest = raw.split(":", 2)
    if len(rest) < 2:
        return 0
    try:
        return max(0, int(rest[1]))
    except ValueError:
        return 0


def normalize_batch_start(
    start: int,
    batch_count: int,
    *,
    expected_fingerprint: str = "",
    actual_fingerprint: str = "",
) -> tuple[bool, int, str | None]:
    """校验续传下标 / 投递计划指纹。

    返回 (可以发送, 起始下标, 失败时的 error)。
    """
    try:
        start = max(0, int(start))
    except TypeError, ValueError:
        start = 0
    expected = (expected_fingerprint or "").strip()
    actual = (actual_fingerprint or "").strip()
    if expected and actual and expected != actual:
        return (
            False,
            0,
            f"resume_from:0:stale_plan:{expected}->{actual}",
        )
    if batch_count <= 0:
        return True, 0, None
    if start > 0 and start >= batch_count:
        if start == batch_count and expected and actual and expected == actual:
            return True, start, None
        return (
            False,
            0,
            f"resume_from:0:stale_batches:{start}/{batch_count}",
        )
    return True, start, None


def encode_pending_tweet_ref(tweet_id: str, fingerprint: str = "") -> str:
    tid = str(tweet_id or "").strip()
    fp = str(fingerprint or "").strip().replace("#", "")
    if not tid:
        return ""
    if not fp:
        return tid
    return f"{tid}#{fp}"


def decode_pending_tweet_ref(raw: str | None) -> tuple[str, str]:
    s = str(raw or "").strip()
    if not s:
        return "", ""
    if "#" in s:
        tid, _, fp = s.partition("#")
        return tid.strip(), fp.strip()
    return s, ""


def encode_pending_ids(ids: list[str]) -> str:
    return ",".join(id_ for id_ in ids if id_)


def decode_pending_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part for part in str(raw).split(",") if part]


def encode_pending_targets(targets: list[tuple[str, int]]) -> str:
    parts: list[str] = []
    for target_id, start in targets:
        tid = str(target_id or "").strip()
        if not tid:
            continue
        try:
            idx = int(start)
        except TypeError, ValueError:
            idx = 0
        if idx < 0:
            parts.append(f"{tid}@done")
            if idx != COMPLETED_TARGET:
                marker = _EVIDENCE[max(idx, UNKNOWN_TARGET)]
                offset = f":{UNKNOWN_TARGET - idx}" if idx < UNKNOWN_TARGET else ""
                parts.append(f"@{marker}:{tid}{offset}")
        else:
            parts.append(f"{tid}@{idx}" if idx else tid)
    return ",".join(parts)


def decode_pending_targets(raw: str | None) -> list[tuple[str, int]]:
    result: list[tuple[str, int]] = []
    parts = decode_pending_ids(raw)
    for index, part in enumerate(parts):
        tid, _, value = part.partition("@")
        tid = tid.strip()
        if not tid:
            continue
        if value == "done":
            offset = COMPLETED_TARGET
            # 仅识别紧随本目标的附加证据，孤立或损坏的标记不能补出成功。
            if index + 1 < len(parts) and parts[index + 1].startswith("@"):
                marker, _, rest = parts[index + 1][1:].partition(":")
                target, sep, progress = rest.partition(":")
                if target == tid and marker in _VALUES:
                    if not sep:
                        offset = _VALUES[marker]
                    elif (
                        marker == "unknown"
                        and progress.isdecimal()
                        and len(progress) <= 9
                    ):
                        offset = UNKNOWN_TARGET - int(progress)
        else:
            try:
                offset = max(0, int(value or 0))
            except ValueError:
                offset = 0
        result.append((tid, offset))
    return result
