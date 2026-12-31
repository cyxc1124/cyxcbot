"""Web history and live delivery share one safe, useful exception summary."""

import asyncio
import re
from types import SimpleNamespace

from nonebot.log import logger

from shared.logging.broadcast import LogBroadcastHub, LogEntry


async def test_queued_exception_has_same_safe_summary_in_history_and_stream():
    hub = LogBroadcastHub()
    queue = hub.subscribe()
    sink = logger.add(
        lambda msg: hub.publish(LogEntry.from_loguru_record(msg.record)),
        filter=lambda record: record["extra"].get("summary_test", False),
        enqueue=True,
        diagnose=False,
    )
    try:
        try:
            raise TimeoutError("synthetic sensitive value")
        except TimeoutError:
            logger.bind(summary_test=True).opt(exception=True).error("模拟监控失败")

        live = await asyncio.wait_for(queue.get(), timeout=2)
        assert live is not None
        assert hub.recent() == [live]
        assert re.fullmatch(
            r"模拟监控失败 \[TimeoutError · 操作超时 · test_web_log_exceptions\.py:\d+\]",
            live.to_dict()["message"],
        )
    finally:
        logger.remove(sink)
        hub.unsubscribe(queue)


def test_unknown_exception_omits_detail_and_windows_directory():
    record = {
        "time": "2026-12-31 12:00:00.000",
        "level": SimpleNamespace(name="ERROR"),
        "name": "test",
        "message": "调用失败",
        "file": SimpleNamespace(path=r"C:\private\bot\client.py"),
        "line": 12,
        "exception": SimpleNamespace(
            type=RuntimeError, value=RuntimeError("synthetic sensitive value")
        ),
    }
    assert (
        LogEntry.from_loguru_record(record).message
        == "调用失败 [RuntimeError · client.py:12]"
    )
    record["exception"] = None
    assert LogEntry.from_loguru_record(record).message == "调用失败"
