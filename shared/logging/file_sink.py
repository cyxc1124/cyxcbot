"""Persist NoneBot/loguru output to a session log file per process start."""

from __future__ import annotations

import math
import os
import re
import stat
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from nonebot.log import logger as nb_logger

from shared.logging.levels import (
    LogLevel,
    default_log_levels,
    file_log_filter,
    set_file_log_level,
)
from shared.logging.queued import QueuedSinkGuard

DEFAULT_LOG_FILE = "data/logs/cyxcbot.log"
DEFAULT_ROTATION = "10 MB"
DEFAULT_RETENTION = "7 days"
_FILE_LOG_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name} | {message}"
_SESSION_SECONDS = r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}"
_SESSION_TS = _SESSION_SECONDS + r"\.\d{3}"
_LOGURU_ROT_TS = r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d{6}(?:\.\d+)?"

_installed = False
_cleanup_warnings = ThreadPoolExecutor(max_workers=1, thread_name_prefix="log-cleanup")


def _env_bool(key: str, *, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "")


def resolve_log_file_path(path: str | None = None) -> Path:
    """Resolve the configured base log path; relative paths anchor to CWD."""
    raw = (path or os.getenv("LOG_FILE_PATH") or DEFAULT_LOG_FILE).strip()
    file_path = Path(raw)
    if not file_path.is_absolute():
        file_path = Path.cwd() / file_path
    return file_path


def parse_retention(raw: str) -> timedelta:
    """Use the same duration grammar as the installed Loguru file sink."""
    from loguru._string_parsers import parse_duration

    duration = parse_duration(raw)
    if duration is None or duration <= timedelta():
        raise ValueError("LOG_FILE_RETENTION")
    return duration


def _validate_rotation(raw: str) -> None:
    from loguru._string_parsers import parse_duration, parse_size

    # Loguru 接受非正时间间隔，但轮转时无法推进下一次截止时间。
    size = parse_size(raw)
    if size is not None:
        if size <= 0 or not math.isfinite(size):
            raise ValueError("LOG_FILE_ROTATION")
        return
    duration = parse_duration(raw)
    if (
        duration is not None
        and not timedelta() < duration <= datetime.max - datetime.now()
    ):
        raise ValueError("LOG_FILE_ROTATION")
    # 其余日历规则由下方 add 在清理历史之前校验。


def _session_timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d_%H-%M-%S") + f".{moment.microsecond // 1000:03d}"


def build_session_log_path(
    base_path: Path,
    *,
    started_at: datetime | None = None,
) -> Path:
    """Build ``{stem}.{YYYY-MM-DD_HH-MM-SS.mmm}{suffix}`` under the same directory."""
    moment = started_at or datetime.now()
    ts = _session_timestamp(moment)
    return base_path.parent / f"{base_path.stem}.{ts}{base_path.suffix}"


def _archive_legacy_active_log(base_path: Path) -> None:
    """Rename a legacy ``cyxcbot.log`` active file into a timestamped archive."""
    if base_path.is_symlink() or not base_path.is_file():
        return
    moment = datetime.fromtimestamp(base_path.stat().st_mtime)
    ts = _session_timestamp(moment)
    archived = base_path.parent / f"{base_path.stem}.archived-{ts}{base_path.suffix}"
    if archived.exists() or archived.is_symlink():
        now_ts = _session_timestamp(datetime.now())
        archived = (
            base_path.parent
            / f"{base_path.stem}.archived-{ts}-{now_ts}{base_path.suffix}"
        )
        if archived.exists() or archived.is_symlink():
            raise FileExistsError
    base_path.rename(archived)


def managed_log_name_pattern(stem: str, suffix: str) -> re.Pattern[str]:
    """Match only session / rotated / legacy-archive names produced by this sink."""
    # 模板没有扩展名时，Loguru 把毫秒部分视为扩展名，在毫秒之前插入切分时间。
    rotated = (
        rf"{_SESSION_TS}\.{_LOGURU_ROT_TS}"
        if suffix
        else rf"{_SESSION_SECONDS}\.{_LOGURU_ROT_TS}\.\d{{3}}"
    )
    return re.compile(
        rf"^{re.escape(stem)}\.(?:{_SESSION_TS}|{rotated}"
        rf"|archived-{_SESSION_TS}(?:-{_SESSION_TS})?){re.escape(suffix)}$"
    )


def _prune_files(
    paths: Callable[[], Iterable[Path]],
    matches: Callable[[str], bool],
    retention: timedelta,
    active: Path | None = None,
) -> tuple[int, Counter[str]]:
    cutoff = datetime.now().timestamp() - retention.total_seconds()
    removed = 0
    failures = Counter()
    try:
        for path in paths():
            if path == active or not matches(path.name):
                continue
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                    path.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                failures[type(exc).__name__] += 1
    except OSError as exc:
        failures[type(exc).__name__] += 1
    return removed, failures


def _warn_cleanup(removed: int, failures: Counter[str], rotating: bool) -> None:
    logger = nb_logger.bind(_sink_diagnostic="文件") if rotating else nb_logger
    logger.warning(
        "清理过期日志失败 {} 次，已删除 {} 个文件（{}）",
        failures.total(),
        removed,
        "、".join(f"{kind} × {count}" for kind, count in sorted(failures.items())),
    )


def _rotation_matcher(session: Path) -> Callable[[str], bool]:
    # 同名时 Loguru 插入切分时间。模板展开后若文件名改变，则直接保留原名。
    stem, suffix = re.escape(session.stem), re.escape(session.suffix)
    rotated = rf"\.{_LOGURU_ROT_TS}"
    if "{" not in session.name and "}" not in session.name:
        pattern = re.compile(stem + rotated + suffix)
        return lambda name: bool(pattern.fullmatch(name))

    token = re.fullmatch(r"[^{}]*(\{time(?::([^{}]*))?\})[^{}]*", session.name)
    formats = {
        "": "%Y-%m-%d_%H-%M-%S_%f",
        "YYYY-MM-DD": "%Y-%m-%d",
        "YYYYMMDD": "%Y%m%d",
        "YYYY-MM-DD_HH-mm-ss": "%Y-%m-%d_%H-%M-%S",
        "YYYY-MM-DD_HH-mm-ss_SSSSSS": "%Y-%m-%d_%H-%M-%S_%f",
    }
    fmt = formats.get(token[2] or "") if token else None
    if not token or not fmt:
        return lambda _: False

    # 只放宽模板的时间字段，会话时间戳和其余文本仍须逐字匹配。
    pattern = re.compile(
        rf"{stem}(?:{rotated})?{suffix}".replace(
            re.escape(token[1]), r"(?P<stamp>[0-9_-]{8,26})"
        )
    )

    def matches(name: str) -> bool:
        match = pattern.fullmatch(name)
        if not match:
            return False
        stamp = match["stamp"]
        try:
            return datetime.strptime(stamp, fmt).strftime(fmt) == stamp
        except ValueError:
            return False

    return matches


def _session_retention(
    session: Path, duration: timedelta
) -> Callable[[list[str]], None]:
    # Loguru 的通配符也会命中手工备份，只清理本次会话同目录下的切分文件。
    matches = _rotation_matcher(session)
    directory = Path(os.path.abspath(session.parent))
    last_warning: float | None = None

    def clean(files: list[str]) -> None:
        nonlocal last_warning

        def candidates():
            return (path for path in map(Path, files) if path.parent == directory)

        removed, failures = _prune_files(candidates, matches, duration)
        if not failures:
            return
        now = monotonic()
        if last_warning is not None and now - last_warning < 60:
            return
        last_warning = now
        # 轮转时 Loguru 持有写入锁，诊断须移出当前线程并避开文件通道。
        try:
            _cleanup_warnings.submit(_warn_cleanup, removed, failures, True)
        except RuntimeError:
            # 解释器关闭时线程池可能先于文件通道停止。
            pass

    return clean


def prune_old_session_logs(
    log_dir: Path,
    *,
    stem: str,
    suffix: str,
    retention: timedelta,
    active: Path | None = None,
) -> int:
    """Delete expired regular files owned by the file sink."""
    pattern = managed_log_name_pattern(stem, suffix)
    removed, failures = _prune_files(
        log_dir.iterdir, lambda name: bool(pattern.fullmatch(name)), retention, active
    )
    if failures:
        _warn_cleanup(removed, failures, False)
    return removed


def install_file_log_sink(*, level: LogLevel | None = None) -> Path | None:
    """Register a per-startup file sink on the NoneBot loguru logger (idempotent).

    Each process start writes to ``{stem}.{timestamp}{suffix}``; a legacy plain
    ``LOG_FILE_PATH`` file is renamed on first use. Within a session the active
    file rotates at ``LOG_FILE_ROTATION`` (default ``10 MB``). Old session files
    are pruned on startup according to ``LOG_FILE_RETENTION`` (default ``7 days``).
    """
    global _installed
    if _installed:
        return None
    _installed = True

    if not _env_bool("LOG_FILE_ENABLED", default=True):
        return None

    option = "LOG_FILE_RETENTION"
    try:
        retention_raw = (
            os.getenv("LOG_FILE_RETENTION", DEFAULT_RETENTION).strip()
            or DEFAULT_RETENTION
        )
        retention = parse_retention(retention_raw)
        option = "LOG_FILE_ROTATION"
        rotation = (
            os.getenv("LOG_FILE_ROTATION", DEFAULT_ROTATION).strip() or DEFAULT_ROTATION
        )
        _validate_rotation(rotation)
    except Exception as exc:
        nb_logger.warning(
            "{} 校验失败（{}），文件日志已跳过，保留现有日志",
            option,
            type(exc).__name__,
        )
        return None

    try:
        base_path = resolve_log_file_path()
        file_path = build_session_log_path(base_path)
        if level is None:
            _, level = default_log_levels()
        set_file_log_level(level)

        guard = QueuedSinkGuard("文件", file_log_filter)
        guard.add(
            str(file_path),
            format=_FILE_LOG_FORMAT,
            level=0,
            rotation=rotation,
            retention=_session_retention(file_path, retention),
            encoding="utf-8",
            diagnose=False,
        )
    except Exception as exc:
        nb_logger.warning(
            "文件日志注册失败（{}），请检查 LOG_FILE_ROTATION 和日志路径，保留现有日志",
            type(exc).__name__,
        )
        return None

    try:
        _archive_legacy_active_log(base_path)
    except OSError as exc:
        nb_logger.warning("归档旧版日志失败（{}）", type(exc).__name__)
    removed = prune_old_session_logs(
        base_path.parent,
        stem=base_path.stem,
        suffix=base_path.suffix,
        retention=retention,
        active=file_path,
    )
    nb_logger.info(
        "文件日志已启用: {} (level={}, rotation={}, retention={}, pruned={})",
        file_path,
        level.upper(),
        rotation,
        retention_raw,
        removed,
    )
    return file_path
