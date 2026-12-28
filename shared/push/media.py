"""Persistent media storage and lifecycle management for unified push queue items.

Unlike ``shared.notify.pending_media`` (which prunes ephemeral retry assets after
12 hours), push queue assets live in ``data/push_media`` and remain intact for as
long as any non-terminal ``PushQueueItem`` references them. Unreferenced files are
only pruned after terminal records are cleaned up.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
import weakref
from base64 import b64decode, b64encode, urlsafe_b64encode
from collections import Counter
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any, NamedTuple

from nonebot.adapters.onebot.v11.message import Message
from nonebot.log import logger
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from shared.notify import pending_media
from shared.notify.pending_media import MISSING_PENDING_MEDIA
from shared.push.types import (
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_DEGRADED,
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
    r"^(?:\.[0-9a-f]{32}|[0-9a-f]{64}(?:\.[a-z0-9]{1,8})?(?:\.[0-9a-f]{8,16})?)\.tmp$"
)

_HELD_MEDIA = "push.held_media"
_media_lock = RLock()
_holds: Counter[str] = Counter()
_scans: dict[int, set[str]] = {}


def _release(names: set[str]) -> None:
    with _media_lock:
        for name in names:
            _holds[name] -= 1
            if not _holds[name]:
                del _holds[name]


class _PreparedMediaList(list):
    """A prepared request can outlive the task that validated its files."""

    def __init__(self):
        super().__init__()
        self.names: set[str] = set()
        # Also release abandoned preparations that never reached a transaction.
        self.release = weakref.finalize(self, _release, self.names)

    def hold(self, name: str) -> None:
        if name not in self.names:
            with _media_lock:
                _holds[name] += 1
            self.names.add(name)


def _transaction_ended(session: Session, transaction) -> None:
    if transaction.parent is not None:
        return
    names = session.info.pop(_HELD_MEDIA, set())
    # A scan already in progress may have seen the database before COMMIT.
    # A concurrent rollback merely delays pruning until the next scan.
    with _media_lock:
        for referenced in _scans.values():
            referenced.update(names)
    _release(names)


def _snapshot_names(payload: dict | list) -> set[str]:
    if isinstance(payload, list):
        payload = {"segments": payload}
    return {name for ref in _snapshot_refs(payload or {}) if (name := ref_to_name(ref))}


@contextmanager
def hold_snapshot_media(payload: dict):
    """Keep the request readable between a rolled-back writer and its next retry."""
    names = _snapshot_names(payload)
    if not names:
        yield
        return
    with _media_lock:
        _holds.update(names)
    try:
        yield
    finally:
        _release(names)


def retain_snapshot_media(
    db: AsyncSession,
    payload: dict | list,
    payload_json: str | None = None,
) -> None:
    """Transfer preparation holds to the outer writer, including across savepoints."""
    prepared = (
        (payload.get("segments"), payload.get("media_items"))
        if isinstance(payload, dict)
        else (payload,)
    )
    names = (
        collect_referenced_media_names([payload_json])
        if payload_json is not None
        else _snapshot_names(payload)
    )
    if names:
        session = db.sync_session
        if not session.in_transaction():
            session.begin()
        if not event.contains(session, "after_transaction_end", _transaction_ended):
            event.listen(session, "after_transaction_end", _transaction_ended)
        held = session.info.setdefault(_HELD_MEDIA, set())
        with _media_lock:
            _holds.update(names - held)
            held.update(names)
    for items in prepared:
        if isinstance(items, _PreparedMediaList):
            items.release()


@contextmanager
def media_reference_scan():
    """Include transactions ending while the committed payloads are streamed."""
    referenced = set()
    with _media_lock:
        _scans[id(referenced)] = referenced
    try:
        yield referenced
    finally:
        with _media_lock:
            _scans.pop(id(referenced))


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


def _matches_digest(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest() == path.stem
    except OSError:
        return False


def _read_verified(path: Path) -> bytes:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != path.stem:
        raise ValueError("媒体内容与引用不符")
    return raw


def _read_pending(ref: str) -> bytes:
    digest = ref.removeprefix(_PENDING_REF_PREFIX)
    if not pending_media._REF_RE.fullmatch(digest):
        raise ValueError("无效的 pending-media 引用")
    return _read_verified(pending_media._path_for(digest))


def resolve_media_path(ref: str) -> Path | None:
    """Resolve a safe ``push-media://`` name only if its content matches the reference."""
    name = ref_to_name(ref)
    if name is None:
        return None
    path = PUSH_MEDIA_DIR / name
    return path if _matches_digest(path) else None


def store_bytes(
    raw: bytes, *, ext: str = "", _prepared: _PreparedMediaList | None = None
) -> str:
    """Persist bytes content-addressed under PUSH_MEDIA_DIR and return push-media ref."""
    digest = hashlib.sha256(raw).hexdigest()
    name = f"{digest}{_normalize_ext(ext)}"
    if _prepared is not None:
        _prepared.hold(name)
    path = PUSH_MEDIA_DIR / name
    if _matches_digest(path):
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
    PUSH_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PUSH_MEDIA_DIR / f".{uuid.uuid4().hex}.tmp"
    digest = hashlib.sha256()
    try:
        with source_path.open("rb") as source, tmp.open("xb") as dest:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                dest.write(chunk)
        name = f"{digest.hexdigest()}{resolved_ext}"
        final = PUSH_MEDIA_DIR / name
        if _matches_digest(final):
            os.utime(final)
        else:
            os.replace(tmp, final)
        return f"{PUSH_MEDIA_PREFIX}{name}"
    finally:
        tmp.unlink(missing_ok=True)


def promote_pending_segments(
    segments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Promote base64:// and pending-media:// segments into durable push-media:// refs.

    Returns ``(updated_segments, stored_refs, missing_refs)``. Missing files are
    replaced with ``MISSING_PENDING_MEDIA`` so Official QQ segment indices stay aligned.
    """
    updated = _PreparedMediaList()
    stored_refs: list[str] = []
    missing_refs: list[str] = []

    for segment in segments:
        seg_type = segment.get("type")
        data = dict(segment.get("data") or {})
        file_val = data.get("file")

        if isinstance(file_val, str) and file_val.startswith(PUSH_MEDIA_PREFIX):
            if name := ref_to_name(file_val):
                updated.hold(name)
            if resolve_media_path(file_val) is not None:
                stored_refs.append(file_val)
                updated.append({"type": seg_type, "data": data})
            else:
                missing_refs.append(file_val)
                updated.append({"type": MISSING_PENDING_MEDIA, "data": {}})
            continue

        if isinstance(file_val, str) and file_val.startswith(_PENDING_REF_PREFIX):
            try:
                raw = _read_pending(file_val)
            except FileNotFoundError, ValueError:
                logger.warning("升级待发送媒体时文件缺失或损坏，保留占位")
                missing_refs.append(file_val)
                updated.append({"type": MISSING_PENDING_MEDIA, "data": {}})
                continue
            try:
                ref = store_bytes(raw, _prepared=updated)
            except OSError:
                # 旧媒体按时间清理，不能把新目录写入失败记作旧文件丢失。
                logger.opt(exception=True).warning("迁移媒体写入失败，保留内联快照")
                data["file"] = _BASE64_PREFIX + b64encode(raw).decode("ascii")
            else:
                stored_refs.append(ref)
                data["file"] = ref
            updated.append({"type": seg_type, "data": data})
            continue

        if isinstance(file_val, str) and file_val.startswith(_BASE64_PREFIX):
            try:
                raw = b64decode(file_val[len(_BASE64_PREFIX) :], validate=True)
                ref = store_bytes(raw, _prepared=updated)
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

        if isinstance(file_val, str) and file_val.startswith(
            (PUSH_MEDIA_PREFIX, _PENDING_REF_PREFIX)
        ):
            try:
                if file_val.startswith(_PENDING_REF_PREFIX):
                    data["file"] = (
                        _BASE64_PREFIX + b64encode(_read_pending(file_val)).decode()
                    )
                elif seg_type == "video":
                    path = resolve_media_path(file_val)
                    if path is None:
                        raise ValueError("视频缺失或损坏")
                    data["file"] = str(path.resolve())
                else:
                    name = ref_to_name(file_val)
                    if name is None:
                        raise ValueError("无效的 push-media 引用")
                    raw = _read_verified(PUSH_MEDIA_DIR / name)
                    data["file"] = _BASE64_PREFIX + b64encode(raw).decode()
                result.append({"type": seg_type, "data": data})
            except OSError, ValueError:
                logger.warning("推送队列媒体文件缺失或损坏，保留占位")
                missing.append(file_val)
                result.append({"type": MISSING_PENDING_MEDIA, "data": {}})
            continue

        if seg_type == MISSING_PENDING_MEDIA:
            missing.append(MISSING_PENDING_MEDIA)
        result.append({"type": seg_type, "data": data})

    return result, missing


def _has_body(kind: str | None, data: dict[str, Any]) -> bool:
    if not kind or kind == MISSING_PENDING_MEDIA or not isinstance(data, dict):
        return False
    if kind == "text":
        return bool(str(data.get("text") or "").strip())
    return kind != "at" or data.get("qq") != "all"


def only_missing_media(
    segments: list[dict[str, Any]], verified: dict[str, bool] | None = None
) -> bool:
    """Treat broken local references exactly like materialized placeholders."""
    missing = False
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        kind = segment.get("type")
        data = segment.get("data") or {}
        ref = data.get("file") if isinstance(data, dict) else None
        if kind == MISSING_PENDING_MEDIA or (
            verified and isinstance(ref, str) and verified.get(ref) is False
        ):
            missing = True
        elif _has_body(kind, data):
            return False
    return missing


EMPTY_MEDIA_NOTE = "快照中的媒体缺失或损坏，没有可发送的正文"


def empty_materialized_body(payload: Any) -> bool:
    return (
        isinstance(payload, Message)
        and any(seg.type == MISSING_PENDING_MEDIA for seg in payload)
        and not any(_has_body(seg.type, seg.data) for seg in payload)
    )


def _snapshot_token(snapshot: str, fingerprint: str) -> str:
    # Leave room in the 128-character plan field for the original omission digest.
    digest = hashlib.sha256(snapshot.encode())
    digest.update(b"\0")
    digest.update(fingerprint.encode())
    return urlsafe_b64encode(digest.digest()).decode()


def _omission_fingerprint(fingerprint: str, missing: list[int]) -> str:
    return "ob:" + hashlib.sha256(f"{fingerprint}:{missing}".encode()).hexdigest()


def onebot_body_fingerprint(
    payload: Any, fingerprint: str, *, snapshot: str | None = None, previous: str = ""
) -> str | None:
    """Keep both the exact omission pattern and its immutable source identity."""
    if not isinstance(payload, Message):
        return fingerprint
    missing = [
        i for i, segment in enumerate(payload) if segment.type == MISSING_PENDING_MEDIA
    ]
    if not missing:
        return fingerprint
    if not any(_has_body(seg.type, seg.data) for seg in payload):
        return None
    degraded = _omission_fingerprint(fingerprint, missing)
    # Unresolved plans written before source tokens still require the exact body.
    if not snapshot or previous == degraded:
        return degraded
    return degraded + ":" + _snapshot_token(snapshot, fingerprint)


def restored_onebot_body(
    payload: Message, fingerprint: str, snapshot: str, previous: str
) -> bool:
    """Only a complete restoration of the original segments may replace a degraded plan."""
    if not isinstance(payload, Message):
        return False
    try:
        segments = json.loads(snapshot)["segments"]
        if not isinstance(segments, list) or not segments:
            return False
        if not previous.endswith(":" + _snapshot_token(snapshot, fingerprint)):
            # A pre-token plan is provable if it hashed the entire stored snapshot
            # and omitted every local asset. Never guess subsets of missing files.
            if fingerprint != hashlib.sha256(snapshot.encode()).hexdigest():
                return False
            local = [
                i
                for i, segment in enumerate(segments)
                if str(segment.get("data", {}).get("file", "")).startswith(
                    (PUSH_MEDIA_PREFIX, _PENDING_REF_PREFIX)
                )
            ]
            if not local or previous != _omission_fingerprint(fingerprint, local):
                return False
        expected, missing = materialize_push_segments(segments)
    except ValueError, KeyError, TypeError, AttributeError, RecursionError:
        return False
    return not missing and expected == [
        {"type": part.type, "data": part.data} for part in payload
    ]


def inspect_media_refs(
    refs: list[str], *, verified: dict[str, bool] | None = None
) -> tuple[str, str | None]:
    """Verify local media, optionally sharing results within one page read."""
    if not refs:
        return MEDIA_STATUS_NONE, None
    if verified is None:
        verified = {}
    for ref in refs:
        if ref in verified:
            continue
        if ref.startswith(_PENDING_REF_PREFIX):
            digest = ref.removeprefix(_PENDING_REF_PREFIX)
            verified[ref] = bool(pending_media._REF_RE.fullmatch(digest)) and (
                _matches_digest(pending_media._path_for(digest))
            )
        else:
            verified[ref] = resolve_media_path(ref) is not None
    missing = [ref for ref in refs if not verified[ref]]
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


class SnapshotMedia(NamedTuple):
    status: str
    note: str | None
    release_blocked_reason: str | None = None


def _snapshot_refs(payload: dict) -> set[str]:
    refs = set()

    def add_ref(value):
        if isinstance(value, str) and value.startswith(
            (PUSH_MEDIA_PREFIX, _PENDING_REF_PREFIX)
        ):
            refs.add(value)

    if isinstance(stored := payload.get("media_refs"), list):
        for ref in stored:
            add_ref(ref)
    # 首次渲染写入的分段可能没有 media_refs。
    if isinstance(segments := payload.get("segments"), list):
        for segment in segments:
            if isinstance(segment, dict) and isinstance(
                data := segment.get("data"), dict
            ):
                add_ref(data.get("file"))
    if isinstance(attachments := payload.get("media_items"), list):
        for attachment in attachments:
            if isinstance(attachment, dict):
                for value in attachment.values():
                    add_ref(value)
            else:
                add_ref(attachment)
    return refs


def prepare_media_items(items: list[Any]) -> tuple[list[Any], str, str | None]:
    """Keep local X attachments alive from validation until the snapshot is written."""
    prepared = _PreparedMediaList()
    prepared.extend(dict(item) if isinstance(item, dict) else item for item in items)
    refs = _snapshot_refs({"media_items": prepared})
    if not refs:
        return prepared, MEDIA_STATUS_AVAILABLE, None
    for ref in refs:
        if name := ref_to_name(ref):
            prepared.hold(name)
    status, note = inspect_media_refs(list(refs))
    return prepared, status, note


def inspect_snapshot_media(
    payload_json: str,
    status: str,
    note: str | None,
    verified: dict[str, bool],
) -> SnapshotMedia:
    """Recheck local snapshot assets without treating message text as a file."""
    try:
        payload = json.loads(payload_json)
    except TypeError, ValueError, RecursionError:
        return SnapshotMedia(status, note)
    if not isinstance(payload, dict):
        return SnapshotMedia(status, note)

    refs = _snapshot_refs(payload)
    segments = payload.get("segments")
    current = inspect_media_refs(list(refs), verified=verified)
    if isinstance(segments, list) and only_missing_media(segments, verified):
        if only_missing_media(segments):
            reason = f"{EMPTY_MEDIA_NOTE}。仅保留占位，无法通过恢复文件补发"
        else:
            reason = f"{EMPTY_MEDIA_NOTE}。请恢复原始媒体并刷新后再核实放行"
        return SnapshotMedia(MEDIA_STATUS_MISSING, EMPTY_MEDIA_NOTE, reason)
    if not refs:
        return SnapshotMedia(status, note)
    # 历史快照已丢失的占位段不会因剩余文件校验成功而恢复。
    if current[0] == MEDIA_STATUS_AVAILABLE and status == MEDIA_STATUS_DEGRADED:
        return SnapshotMedia(status, note)
    return SnapshotMedia(*current)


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
                # Serialize the last check and unlink with preparation in a worker
                # thread. Digest verification itself runs outside this lock.
                with _media_lock:
                    if name in _holds or name in referenced_names:
                        continue
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    except OSError:
        logger.opt(exception=True).warning("清理未引用的推送队列媒体文件失败")
    return removed
