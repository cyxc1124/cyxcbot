"""Protect the two queued Loguru sinks without changing unrelated handlers."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

from nonebot.log import logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from loguru import Record


# Loguru handlers are not reentrant. Never call the logger while the producer
# or writer holds a handler lock, including during shutdown.
_diagnostics = ThreadPoolExecutor(max_workers=1, thread_name_prefix="log-diagnostic")


def _report(channel: str, level: str, message: str) -> None:
    logger.bind(_sink_diagnostic=channel).log(level, message)


class QueuedSinkGuard:
    def __init__(
        self,
        channel: str,
        accept: Callable[[Record], bool],
        *,
        web_message: Callable[[Record], str] | None = None,
    ):
        self.channel = channel
        self.accept = accept
        self.web_message = web_message
        self._ready = False
        self._lock = Lock()
        self._failures = 0
        self._last_warning = 0.0
        self._queue_epoch = 0

    def filter(self, record: Record) -> bool:
        return (
            self._ready
            and record["extra"].get("_sink_diagnostic") != self.channel
            and self.accept(record)
        )

    def add(self, sink, **options) -> None:
        handler_id = logger.add(
            sink, filter=self.filter, enqueue=True, catch=True, **options
        )
        # Loguru 0.8 has no public hook for queue failures. Even catch=False
        # prints the entire record on writer errors. Scope the hooks to this
        # handler and only open the filter once all three are in place.
        handler = logger._core.handlers.get(handler_id)
        if handler is None:
            return
        try:
            put = handler._queue.put

            def enqueue(message):
                if message is None or message is True:  # stop / complete
                    return put(message)
                record = message.record
                # Formatting has already run. The file only needs time for
                # rotation. Neither queue needs to pickle exceptions or extras.
                compact = {
                    "time": record["time"],
                    "_queue_epoch": self._queue_epoch,
                    "extra": {
                        "_sink_diagnostic": record["extra"].get("_sink_diagnostic")
                    },
                }
                if self.web_message is not None:
                    text = self.web_message(record)
                    compact.update(
                        message=text, level=record["level"], name=record["name"]
                    )
                    message = type(message)(text)
                message.record = compact
                put(message)

            handler._error_interceptor.print = self._failed
            handler._queue.put = enqueue
            handler._sink = _ObservedSink(handler._sink, self)
        except Exception:
            logger.remove(handler_id)
            raise
        self._ready = True

    def _notify(self, level: str, message: str) -> None:
        try:
            _diagnostics.submit(_report, self.channel, level, message)
        except RuntimeError:
            # The interpreter can stop the executor before Loguru finalizes.
            pass

    def _failed(self, record=None, *, exception=None) -> None:
        if record and record["extra"].get("_sink_diagnostic"):
            return
        with self._lock:
            if record is not None and "_queue_epoch" not in record:
                # An earlier queued write cannot confirm a failed enqueue has recovered.
                self._queue_epoch += 1
            self._failures += 1
            now = monotonic()
            if self._failures > 1 and now - self._last_warning < 60:
                return
            self._last_warning = now
            reason = type(
                exception if exception is not None else sys.exception()
            ).__name__
            if not reason.isidentifier() or len(reason) > 80:
                reason = "Exception"
            self._notify(
                "WARNING",
                f"{self.channel}日志输出失败（{reason}），连续失败 {self._failures} 次",
            )

    def recovered(self, epoch: int) -> None:
        with self._lock:
            if self._failures and epoch == self._queue_epoch:
                self._notify(
                    "INFO",
                    f"{self.channel}日志输出已恢复，此前连续失败 {self._failures} 次",
                )
                self._failures = 0


class _ObservedSink:
    def __init__(self, sink, guard: QueuedSinkGuard):
        self.sink = sink
        self.guard = guard

    def write(self, message) -> None:
        self.sink.write(message)
        if not message.record["extra"].get("_sink_diagnostic"):
            self.guard.recovered(message.record["_queue_epoch"])

    def stop(self) -> None:
        self.sink.stop()

    def tasks_to_complete(self):
        return self.sink.tasks_to_complete()
