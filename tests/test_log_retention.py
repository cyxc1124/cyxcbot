"""Startup and Loguru rotation must agree on retention and file ownership."""

from __future__ import annotations

import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from shared.logging import file_sink, levels


@pytest.fixture
def configured(monkeypatch, tmp_path):
    base = tmp_path / "audit.log"
    monkeypatch.setenv("LOG_FILE_ENABLED", "true")
    monkeypatch.setenv("LOG_FILE_PATH", str(base))
    monkeypatch.setenv("LOG_FILE_ROTATION", "10 MB")
    monkeypatch.setenv("LOG_FILE_RETENTION", "7 days")
    monkeypatch.setattr(file_sink, "_installed", False)
    monkeypatch.setattr(levels, "_file_level_no", levels._file_level_no)
    logger = file_sink.nb_logger
    before = set(logger._core.handlers)
    records = []
    logger.add(
        lambda line: records.append(line.record), level="WARNING", diagnose=False
    )
    try:
        yield base, records
    finally:
        for sink in set(logger._core.handlers) - before:
            logger.remove(sink)


def _old(path, days=8):
    path.write_text("old", encoding="utf-8")
    then = time.time() - 86400 * days
    os.utime(path, (then, then))
    return path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("30 days", timedelta(days=30)),
        ("30d", timedelta(days=30)),
        ("1 month", timedelta(seconds=2628000)),
        ("2 weeks, 3h", timedelta(weeks=2, hours=3)),
    ],
)
def test_loguru_duration_is_used_at_startup(configured, monkeypatch, raw, expected):
    base, _ = configured
    monkeypatch.setenv("LOG_FILE_RETENTION", raw)
    assert file_sink.parse_retention(raw) == expected
    kept = _old(base.parent / "audit.2025-01-01_00-00-00.999.log")
    expired = _old(base.parent / "audit.2025-01-02_00-00-00.999.log", 40)
    session = file_sink.install_file_log_sink(level="ERROR")
    assert session and kept.exists() and not expired.exists()


@pytest.mark.parametrize(
    ("key", "raw"),
    [
        ("LOG_FILE_RETENTION", "30 dayz"),
        ("LOG_FILE_RETENTION", "-1d"),
        ("LOG_FILE_RETENTION", "0d"),
        ("LOG_FILE_RETENTION", "bad-private-value"),
        ("LOG_FILE_ROTATION", "bad-private-value"),
        ("LOG_FILE_ROTATION", "0h"),
        ("LOG_FILE_ROTATION", "-1h"),
        ("LOG_FILE_ROTATION", "0 MB"),
        ("LOG_FILE_ROTATION", "1e500 MB"),
    ],
)
def test_invalid_option_leaves_history_and_legacy_file_alone(
    configured, monkeypatch, key, raw
):
    base, records = configured
    _old(base)
    _old(base.parent / "audit.2025-01-01_00-00-00.999.log")
    monkeypatch.setenv(key, raw)
    before = set(base.parent.iterdir())
    assert file_sink.install_file_log_sink() is None
    assert set(base.parent.iterdir()) == before
    (record,) = records
    assert key in record["message"]
    assert "private" not in record["message"]
    assert record["exception"] is None


@pytest.mark.parametrize(
    "rule", ["00:00", "monday at 02:00", "daily", "1.5 hours", "20 MiB"]
)
def test_loguru_rotation_rules_are_preserved(configured, monkeypatch, rule):
    _, records = configured
    monkeypatch.setenv("LOG_FILE_ROTATION", rule)
    assert file_sink.install_file_log_sink(level="ERROR")
    assert not records


def test_registration_failure_preserves_history(configured, monkeypatch):
    base, _ = configured
    _old(base)
    expired = _old(base.parent / "audit.2025-01-01_00-00-00.999.log")

    def fail(*args, **kwargs):
        raise OSError("private")

    monkeypatch.setattr(file_sink.nb_logger, "add", fail)
    assert file_sink.install_file_log_sink() is None
    assert expired.exists() and base.exists()


def test_prune_continues_and_summarizes_errors_once(configured, monkeypatch):
    base, records = configured
    failed = {
        _old(base.parent / "audit.2025-01-01_00-00-00.999.log"),
        _old(base.parent / "audit.2025-01-02_00-00-00.999.log"),
    }
    removed = _old(base.parent / "audit.2025-01-03_00-00-00.999.log")
    unrelated = _old(base.parent / "audit.access.log")
    symlink = base.parent / "audit.2025-01-04_00-00-00.999.log"
    symlink.symlink_to(unrelated)
    unlink = Path.unlink

    def deny(path, *args, **kwargs):
        if path in failed:
            raise PermissionError("private")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny)
    assert file_sink.install_file_log_sink()
    assert all(path.exists() for path in failed)
    assert not removed.exists()
    assert unrelated.exists() and symlink.is_symlink()
    (warning,) = records
    assert "PermissionError" in warning["message"] and "2" in warning["message"]
    assert not warning["exception"] and "private" not in warning["message"]


async def test_rollover_protects_copied_logs_and_applies_same_duration(
    configured, monkeypatch
):
    base, _ = configured
    monkeypatch.setenv("LOG_FILE_ROTATION", "100 B")
    monkeypatch.setenv("LOG_FILE_RETENTION", "30d")
    session = file_sink.install_file_log_sink(level="WARNING")
    assert session is not None
    prefix = session.stem
    backup = _old(base.parent / f"{prefix}.backup.log", 40)
    keep = _old(base.parent / f"{prefix}.2025-01-01_00-00-00_123456.log")
    expired = _old(base.parent / f"{prefix}.2025-01-02_00-00-00_123456.log", 40)
    duplicate = _old(base.parent / f"{prefix}.2025-01-02_00-00-00_123456.2.log", 40)
    file_sink.nb_logger.warning("x" * 150)
    await file_sink.nb_logger.complete()
    assert not expired.exists() and not duplicate.exists()
    assert keep.exists() and backup.exists()
    assert "x" * 150 in session.read_text(encoding="utf-8")


@pytest.mark.parametrize("template", ["cyxcbot.log", "audit"])
async def test_startup_prunes_real_rotated_names(configured, monkeypatch, template):
    base = configured[0].with_name(template)
    monkeypatch.setenv("LOG_FILE_PATH", str(base))
    monkeypatch.setenv("LOG_FILE_ROTATION", "100 B")
    session = file_sink.install_file_log_sink(level="ERROR")
    assert session
    logger = file_sink.nb_logger
    logger.error("r" * 200)
    await logger.complete()
    (rotated,) = set(base.parent.iterdir()) - {session}
    _old(rotated)
    backup = _old(rotated.with_name(rotated.name + ".backup"))
    assert (
        file_sink.prune_old_session_logs(
            base.parent, stem=base.stem, suffix=base.suffix, retention=timedelta(days=7)
        )
        == 1
    )
    assert not rotated.exists()
    assert session.exists() and backup.exists()


@pytest.mark.parametrize("template", ["cyxcbot.log", "audit"])
async def test_rotation_prune_failure_preserves_current_write(
    configured, monkeypatch, template
):
    base, records = configured
    base = base.with_name(template)
    monkeypatch.setenv("LOG_FILE_PATH", str(base))
    monkeypatch.setenv("LOG_FILE_ROTATION", "100 B")
    session = file_sink.install_file_log_sink(level="WARNING")
    assert session
    denied = _old(
        base.parent / f"{session.stem}.2025-01-01_00-00-00_123456{session.suffix}"
    )
    expired = _old(
        base.parent / f"{session.stem}.2025-01-02_00-00-00_123456{session.suffix}"
    )
    unlink = Path.unlink

    def deny(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("private")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny)
    times = iter([100, 110, 160])
    monkeypatch.setattr(file_sink, "monotonic", lambda: next(times))
    logger = file_sink.nb_logger
    for n in range(3):
        marker = f"rotation-{n}" + ("x" * 150)
        logger.warning(marker)
        await logger.complete()
        file_sink._cleanup_warnings.submit(lambda: None).result(timeout=3)
        await logger.complete()
        assert marker in session.read_text(encoding="utf-8")
    assert denied.exists() and not expired.exists()
    warnings = [r for r in records if "清理过期日志" in r["message"]]
    assert len(warnings) == 2
    for warning in warnings:
        assert "PermissionError" in warning["message"]
        assert "private" not in warning["message"] and warning["exception"] is None
    assert all("清理过期日志" not in path.read_text() for path in base.parent.iterdir())
