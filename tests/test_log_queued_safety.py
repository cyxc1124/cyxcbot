"""Exercise the installed Loguru workers, including their failure paths."""

from threading import Event
from unittest.mock import Mock

import pytest
from nonebot.log import default_filter, logger

from shared.logging import broadcast, file_sink, levels, queued


def _drain():
    logger.complete()
    # Failure summaries run outside Loguru's locks and use the other sinks.
    queued._diagnostics.submit(lambda: None).result(timeout=3)
    logger.complete()


@pytest.fixture
def channels(tmp_path, monkeypatch):
    # Another fixture may already have installed the global Web sink.
    _drain()
    monkeypatch.setattr(logger._core, "handlers", {})
    monkeypatch.setattr(logger._core, "min_level", logger._core.min_level)
    monkeypatch.setenv("LOG_FILE_PATH", str(tmp_path / "audit.log"))
    monkeypatch.setenv("LOG_FILE_ENABLED", "true")
    monkeypatch.setattr(file_sink, "_installed", False)
    monkeypatch.setattr(levels, "_file_level_no", levels._file_level_no)
    monkeypatch.setattr(broadcast, "_installed", False)
    hub = broadcast.LogBroadcastHub()
    monkeypatch.setattr(broadcast, "_hub", hub)
    monkeypatch.setattr(logger._core, "extra", {"nonebot_log_level": "CRITICAL"})
    terminal = []
    logger.add(terminal.append, level=0, filter=default_filter)
    try:
        broadcast.install_log_broadcast()
        before_file = set(logger._core.handlers)
        path = file_sink.install_file_log_sink(level="INFO")
        assert path is not None
        (handler_id,) = set(logger._core.handlers) - before_file
        _drain()
        yield logger._core.handlers[handler_id], path, hub, terminal
    finally:
        _drain()
        logger.remove()


@pytest.mark.parametrize("stage", ["enqueue", "write"])
def test_failures_respect_terminal_level_and_recover_once(
    channels, monkeypatch, capsys, stage
):
    handler, path, hub, terminal = channels
    clock = Mock(return_value=1.0)
    monkeypatch.setattr(queued, "monotonic", clock)
    with monkeypatch.context() as broken:
        if stage == "write":
            broken.setattr(
                handler._sink.sink, "write", Mock(side_effect=OSError("private-detail"))
            )
        else:
            put = handler._queue.put

            def fail_log(message):
                if message is True or message is None:
                    return put(message)
                raise TypeError("private-detail")

            broken.setattr(handler._queue, "put", fail_log)

        for _ in range(5):
            logger.info("private-info")
        _drain()
        messages = [e.message for e in hub.recent()]
        assert messages.count("private-info") == 5
        assert sum("文件日志输出失败" in m for m in messages) == 1
        clock.return_value += 60
        logger.info("private-info")
        _drain()

    logger.info("after-recovery")
    logger.info("still-working")
    _drain()
    history = hub.recent()
    failures = [e for e in history if "文件日志输出失败" in e.message]
    assert [e.level for e in failures] == ["WARNING", "WARNING"]
    assert "连续失败 6 次" in failures[-1].message
    (recovery,) = [e for e in history if "日志输出已恢复" in e.message]
    assert recovery.level == "INFO" and "6 次" in recovery.message
    assert all("private-detail" not in e.message for e in history)
    output = path.read_text(encoding="utf-8")
    assert "after-recovery" in output and "private-" not in output
    assert "日志输出失败" not in output
    assert terminal == []
    assert capsys.readouterr().err == ""


def test_local_exception_and_unpickleable_extras_keep_both_records(channels, capsys):
    _, path, hub, terminal = channels

    class PluginTimeout(TimeoutError):
        pass

    try:
        raise PluginTimeout("private-error-detail")
    except PluginTimeout:
        logger.bind(callback=lambda: None).opt(exception=True).error("plugin-failure")

    _drain()
    output = path.read_text(encoding="utf-8")
    assert "plugin-failure" in output and "PluginTimeout" in output
    (entry,) = [e for e in hub.recent() if "plugin-failure" in e.message]
    assert "PluginTimeout · 操作超时 · test_log_queued_safety.py:" in entry.message
    assert "private-error-detail" not in entry.message
    assert terminal == []
    assert capsys.readouterr().err == ""


def test_two_failed_workers_do_not_report_each_others_diagnostics(
    channels, monkeypatch, capsys
):
    handler, _, hub, terminal = channels
    logger.configure(extra={"nonebot_log_level": "WARNING"})
    monkeypatch.setattr(hub, "publish", Mock(side_effect=ValueError("private-detail")))
    monkeypatch.setattr(
        handler._sink.sink, "write", Mock(side_effect=OSError("private-detail"))
    )
    logger.info("private-info")
    _drain()
    _drain()
    assert len(terminal) == 2
    assert all("日志输出失败" in m and "private" not in m for m in terminal)
    assert capsys.readouterr().err == ""


def test_previous_backlog_cannot_confirm_recovery_after_queue_failure(
    channels, monkeypatch
):
    handler, _, hub, _ = channels
    entered, resume = Event(), Event()
    sink = handler._sink.sink
    write = sink.write

    def wait_for_failure(message):
        entered.set()
        assert resume.wait(timeout=2)
        write(message)

    with monkeypatch.context() as pause:
        pause.setattr(sink, "write", wait_for_failure)
        logger.info("in-flight")
        try:
            assert entered.wait(timeout=2)
            with monkeypatch.context() as broken:
                broken.setattr(handler._queue, "put", Mock(side_effect=OSError()))
                logger.info("lost")
        finally:
            resume.set()
        _drain()
        assert any("文件日志输出失败" in e.message for e in hub.recent())
        assert not any("文件日志输出已恢复" in e.message for e in hub.recent())
    logger.info("new")
    _drain()
    assert sum("文件日志输出已恢复" in e.message for e in hub.recent()) == 1
