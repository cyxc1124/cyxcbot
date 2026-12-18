"""Persistent media storage and lifecycle management for unified push queue items.

Unlike ``shared.notify.pending_media`` (which prunes ephemeral retry assets after
12 hours), push queue assets live in ``data/push_media`` and remain intact for as
long as any non-terminal ``PushQueueItem`` references them. Unreferenced files are
only pruned after terminal records are cleaned up.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from base64 import b64decode, b64encode
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from nonebot.log import logger

from shared.notify import pending_media
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push.types import (
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_MISSING,
    MEDIA_STATUS_NONE,
    MEDIA_STATUS_PARTIAL_MISSING,
)

PUSH_MEDIA_DIR = Path("data") / "push_media"
PUSH_MEDIA_PREFIX = "push-media://"

_BASE64_PREFIX = "base64://"
_PENDING_REF_PREFIX = "pending-media://"
# Strictly hex SHA-256 plus optional safe lowercase extension (.jpg/.png/.mp4/etc.)
_SAFE_NAME_RE = re.compile(r"^[0-9a-f]{64}(?:\.[a-z0-9]{1,8})?$")
_REF_IN_JSON_RE = re.compile(r"push-media://([0-9a-f]{64}(?:\.[a-z0-9]{1,8})?)")
_TMP_FILE_RE = re.compile(
    r"^[0-9a-f]{64}(?:\.[a-z0-9]{1,8})?(?:\.[0-9a-f]{8,16})?\.tmp$"
)


def _normalize_ext(ext: str | None) -> str:
    if not ext:
        return ""
    cleaned = ext.strip().lower()
    if not cleaned:
        return ""
    if not cleaned.startswith("."):
        cleaned = f".{cleaned}"
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", cleaned):
        return ""
    return cleaned


def ref_to_name(ref: str) -> str | None:
    """Validate a ``push-media://`` reference and return its safe basename."""
    if not isinstance(ref, str) or not ref.startswith(PUSH_MEDIA_PREFIX):
        return None
    name = ref[len(PUSH_MEDIA_PREFIX) :]
    if not _SAFE_NAME_RE.fullmatch(name):
        return None
    return name


def resolve_media_path(ref: str) -> Path | None:
    """Resolve a ``push-media://`` reference to an on-disk Path if safe and present."""
    name = ref_to_name(ref)
    if name is None:
        return None
    path = PUSH_MEDIA_DIR / name
    return path if path.is_file() else None


def store_bytes(raw: bytes, *, ext: str = "") -> str:
    """Persist bytes content-addressed under PUSH_MEDIA_DIR and return push-media ref."""
    digest = hashlib.sha256(raw).hexdigest()
    name = f"{digest}{_normalize_ext(ext)}"
    path = PUSH_MEDIA_DIR / name
    if path.is_file():
        try:
            os.utime(path)
        except OSError:
            pass
        return f"{PUSH_MEDIA_PREFIX}{name}"

    PUSH_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PUSH_MEDIA_DIR / f"{name}.{uuid.uuid4().hex[:12]}.tmp"
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return f"{PUSH_MEDIA_PREFIX}{name}"


def store_file(source_path: Path, *, ext: str | None = None) -> str:
    """Copy a local file into PUSH_MEDIA_DIR content-addressed and return its ref."""
    resolved_ext = _normalize_ext(ext if ext is not None else source_path.suffix)
    raw = source_path.read_bytes()
    return store_bytes(raw, ext=resolved_ext)


def promote_pending_segments(
    segments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Promote base64:// and pending-media:// segments into durable push-media:// refs.

    Returns ``(updated_segments, stored_refs, missing_refs)``. Missing files are
    replaced with ``MISSING_PENDING_MEDIA`` so Official QQ segment indices stay aligned.
    """
    updated: list[dict[str, Any]] = []
    stored_refs: list[str] = []
    missing_refs: list[str] = []

    for segment in segments:
        seg_type = segment.get("type")
        data = dict(segment.get("data") or {})
        file_val = data.get("file")

        if isinstance(file_val, str) and file_val.startswith(PUSH_MEDIA_PREFIX):
            if resolve_media_path(file_val) is not None:
                stored_refs.append(file_val)
                updated.append({"type": seg_type, "data": data})
            else:
                missing_refs.append(file_val)
                updated.append({"type": MISSING_PENDING_MEDIA, "data": {}})
            continue

        if isinstance(file_val, str) and file_val.startswith(_PENDING_REF_PREFIX):
            digest = file_val[len(_PENDING_REF_PREFIX) :]
            try:
                if not pending_media._REF_RE.match(digest):
                    raise ValueError("无效的 pending-media 引用")
                raw = pending_media._path_for(digest).read_bytes()
                ref = store_bytes(raw)
                stored_refs.append(ref)
                data["file"] = ref
                updated.append({"type": seg_type, "data": data})
            except OSError, ValueError:
                logger.warning("升级待发送媒体时文件已缺失，保留占位: {}", digest[:12])
                missing_refs.append(file_val)
                updated.append({"type": MISSING_PENDING_MEDIA, "data": {}})
            continue

        if isinstance(file_val, str) and file_val.startswith(_BASE64_PREFIX):
            try:
                raw = b64decode(file_val[len(_BASE64_PREFIX) :], validate=True)
                ref = store_bytes(raw)
                stored_refs.append(ref)
                data["file"] = ref
                updated.append({"type": seg_type, "data": data})
            except OSError, ValueError:
                logger.opt(exception=True).warning(
                    "持久化待发送 base64 媒体失败，保留原值"
                )
                updated.append({"type": seg_type, "data": data})
            continue

        if seg_type == MISSING_PENDING_MEDIA:
            missing_refs.append(MISSING_PENDING_MEDIA)
        updated.append({"type": seg_type, "data": data})

    return updated, stored_refs, missing_refs


def materialize_push_segments(
    segments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Restore ``push-media://`` and ``pending-media://`` references for sending.

    Returns ``(inlined_segments, missing_refs)``. Missing media turns into
    ``MISSING_PENDING_MEDIA`` placeholders so Official QQ resume indices remain valid.
    """
    result: list[dict[str, Any]] = []
    missing: list[str] = []

    for segment in segments:
        seg_type = segment.get("type")
        data = dict(segment.get("data") or {})
        file_val = data.get("file")

        if isinstance(file_val, str) and file_val.startswith(PUSH_MEDIA_PREFIX):
            path = resolve_media_path(file_val)
            if path is None:
                logger.warning("推送队列媒体文件缺失，将降级跳过该媒体段: {}", file_val)
                missing.append(file_val)
                result.append({"type": MISSING_PENDING_MEDIA, "data": {}})
                continue
            try:
                if seg_type == "video":
                    data["file"] = str(path.resolve())
                else:
                    raw = path.read_bytes()
                    data["file"] = _BASE64_PREFIX + b64encode(raw).decode()
                result.append({"type": seg_type, "data": data})
            except OSError:
                logger.warning("读取推送队列媒体文件失败，降级跳过: {}", file_val)
                missing.append(file_val)
                result.append({"type": MISSING_PENDING_MEDIA, "data": {}})
            continue

        if isinstance(file_val, str) and file_val.startswith(_PENDING_REF_PREFIX):
            inlined = pending_media.inline_segments([segment])[0]
            if inlined.get("type") == MISSING_PENDING_MEDIA:
                missing.append(file_val)
            result.append(inlined)
            continue

        if seg_type == MISSING_PENDING_MEDIA:
            missing.append(MISSING_PENDING_MEDIA)
        result.append({"type": seg_type, "data": data})

    return result, missing


def inspect_media_refs(refs: list[str]) -> tuple[str, str | None]:
    """Check whether all referenced push-media assets exist on disk."""
    if not refs:
        return MEDIA_STATUS_NONE, None
    missing = [ref for ref in refs if resolve_media_path(ref) is None]
    if not missing:
        return MEDIA_STATUS_AVAILABLE, None
    if len(missing) == len(refs):
        return (
            MEDIA_STATUS_MISSING,
            f"本地暂存媒体已缺失（共 {len(missing)} 项），放行时将尝试降级发送",
        )
    return (
        MEDIA_STATUS_PARTIAL_MISSING,
        f"部分本地暂存媒体缺失（缺失 {len(missing)}/{len(refs)} 项），放行时将跳过缺失项",
    )


def collect_referenced_media_names(payload_jsons: Iterable[str]) -> set[str]:
    """Extract all ``push-media://`` filenames referenced in queue item payloads."""
    referenced: set[str] = set()
    for payload in payload_jsons:
        if not payload:
            continue
        for match in _REF_IN_JSON_RE.finditer(payload):
            referenced.add(match.group(1))
    return referenced


def prune_unreferenced_media(
    referenced_names: set[str],
    *,
    min_age_seconds: float = 3600.0,
    now: float | None = None,
) -> int:
    """Remove unreferenced files in PUSH_MEDIA_DIR older than *min_age_seconds*."""
    if not PUSH_MEDIA_DIR.is_dir():
        return 0
    current = time.time() if now is None else now
    removed = 0
    try:
        for path in PUSH_MEDIA_DIR.iterdir():
            name = path.name
            if name in referenced_names:
                continue
            if not (_SAFE_NAME_RE.fullmatch(name) or _TMP_FILE_RE.fullmatch(name)):
                continue
            try:
                if current - path.stat().st_mtime < min_age_seconds:
                    continue
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
    except OSError:
        logger.opt(exception=True).warning("清理未引用的推送队列媒体文件失败")
    return removed
