"""Capture loguru logs into a ring buffer and fan-out to WebSocket subscribers."""

from __future__ import annotations

import asyncio
import heapq
import logging
import re
import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any

from shared.logging.inbound import is_ignored_event, is_matcher_dispatch
from shared.logging.queued import QueuedSinkGuard

# Per-tier ring capacity. INFO+ and DEBUG are stored separately so monitor
# DEBUG floods cannot starve the default Web /logs INFO view.
MAX_HISTORY = 2000

# Per-subscriber queue size; slow clients drop instead of blocking producers
SUBSCRIBER_QUEUE_SIZE = 256

# Cap replay loops so sustained DEBUG cannot spin forever pre-subscribe.
MAX_BUFFER_CATCH_UP_PASSES = 5
MAX_HANDOFF_PASSES = 5

LEVEL_RANK = {
    "TRACE": 5,
    "DEBUG": 10,
    "INFO": 20,
    "SUCCESS": 25,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}
_INFO_RANK = LEVEL_RANK["INFO"]

# nonebot.message.handle_event SUCCESS dump, with or without color tags:
# "<m>OneBot V11 123</m> | [message.group.normal]: Message ..."
_ADAPTER_EVENT_DUMP_RE = re.compile(r"^(?:<m>)?[^<\n]+(?:</m>)? \| \[[\w.]+\]: ")


@dataclass(frozen=True)
class LogEntry:
    session_id: str
    entry_id: int
    ts: str
    level: str
    logger: str
    message: str

    def to_dict(self) -> dict[str, str | int]:
        return asdict(self)

    @classmethod
    def from_loguru_record(cls, record: dict[str, Any]) -> LogEntry:
        time_value = record["time"]
        if isinstance(time_value, datetime):
            ts = time_value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        else:
            ts = str(time_value)
        return cls(
            session_id="",
            entry_id=0,
            ts=ts,
            level=str(record["level"].name),
            logger=str(record["name"]),
            message=_web_message(record),
        )


_EXCEPTION_REASONS = {
    TimeoutError: "操作超时",
    ConnectionError: "连接失败",
    PermissionError: "权限不足",
    FileNotFoundError: "文件不存在",
    ValueError: "数据无效",
    KeyError: "缺少所需字段",
    TypeError: "类型不匹配",
}


def _web_message(record: dict[str, Any]) -> str:
    message = str(record["message"])
    exc_type = getattr(record.get("exception"), "type", None)
    if exc_type is None:
        return message

    # Queued records lose the traceback. Use the logging site and static
    # descriptions only, as exception values can contain credentials or SQL.
    name = exc_type.__name__
    details = [name if name.isidentifier() and len(name) <= 80 else "Exception"]
    for base in exc_type.__mro__:
        if base in _EXCEPTION_REASONS:
            details.append(_EXCEPTION_REASONS[base])
            break
    filename = _source_path(record).rsplit("/", 1)[-1]
    if filename and record.get("line"):
        details.append(f"{filename}:{record['line']}")
    return f"{message} [{' · '.join(details)}]"


def _level_rank(level: str) -> int:
    return LEVEL_RANK.get(level.upper(), 20)


@dataclass
class _Subscriber:
    threshold: int
    loop: asyncio.AbstractEventLoop
    pending: deque[LogEntry | None] = field(default_factory=deque)


class LogBroadcastHub:
    """Thread-safe hub storing recent logs and broadcasting to asyncio subscribers."""

    def __init__(self, max_history: int = MAX_HISTORY) -> None:
        self._max_history = max_history
        # Split tiers: default Web view is INFO; DEBUG must not evict it.
        self._info_history: deque[LogEntry] = deque(maxlen=max_history)
        self._debug_history: deque[LogEntry] = deque(maxlen=max_history)
        # Filter before enqueue so DEBUG flood cannot
        # fill INFO subscribers' 256-slot queues.
        self._subscribers: dict[asyncio.Queue[LogEntry | None], _Subscriber] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self._session_id = uuid.uuid4().hex

    @property
    def session_id(self) -> str:
        return self._session_id

    def publish(self, entry: LogEntry) -> None:
        with self._lock:
            self._seq += 1
            entry = replace(entry, session_id=self._session_id, entry_id=self._seq)
            entry_rank = _level_rank(entry.level)
            if entry_rank >= _INFO_RANK:
                self._info_history.append(entry)
            else:
                self._debug_history.append(entry)
            dead: list[asyncio.Queue[LogEntry | None]] = []
            for queue, subscriber in self._subscribers.items():
                if subscriber.loop.is_closed():
                    dead.append(queue)
                    continue
                if entry_rank < subscriber.threshold:
                    continue
                pending = subscriber.pending
                if not pending:
                    try:
                        subscriber.loop.call_soon_threadsafe(self._flush, queue)
                    except RuntimeError:
                        dead.append(queue)
                        continue
                elif pending[0] is None:
                    continue
                # Bound worker handoff too, rather than scheduling one callback per log.
                if len(pending) >= SUBSCRIBER_QUEUE_SIZE:
                    pending.clear()
                    pending.append(None)
                else:
                    pending.append(entry)
            for queue in dead:
                self._subscribers.pop(queue, None)

    def _flush(self, queue: asyncio.Queue[LogEntry | None]) -> None:
        with self._lock:
            subscriber = self._subscribers.get(queue)
            if subscriber is None:
                return
            while subscriber.pending:
                entry = subscriber.pending.popleft()
                if entry is not None:
                    try:
                        queue.put_nowait(entry)
                        continue
                    except asyncio.QueueFull:
                        pass
                self._subscribers.pop(queue, None)
                # Drop backlog so None is next; otherwise a slow stream
                # may never reach the sentinel. Ring buffer still has history.
                while True:
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                queue.put_nowait(None)
                return

    def recent(self, *, limit: int = 500, min_level: str = "DEBUG") -> list[LogEntry]:
        threshold = _level_rank(min_level)
        with self._lock:
            if threshold >= _INFO_RANK:
                items = [
                    item
                    for item in self._info_history
                    if _level_rank(item.level) >= threshold
                ]
            else:
                # Both deques are append-ordered by monotonic entry_id.
                items = list(
                    heapq.merge(
                        self._debug_history,
                        self._info_history,
                        key=lambda item: item.entry_id,
                    )
                )
                items = [item for item in items if _level_rank(item.level) >= threshold]
        if limit <= 0:
            return items
        return items[-limit:]

    def subscribe(self, *, min_level: str = "DEBUG") -> asyncio.Queue[LogEntry | None]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[LogEntry | None] = asyncio.Queue(
            maxsize=SUBSCRIBER_QUEUE_SIZE
        )
        with self._lock:
            self._subscribers[queue] = _Subscriber(_level_rank(min_level), loop)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[LogEntry | None]) -> None:
        with self._lock:
            self._subscribers.pop(queue, None)

    def is_subscribed(self, queue: asyncio.Queue[LogEntry | None]) -> bool:
        with self._lock:
            return queue in self._subscribers

    @property
    def history_size(self) -> int:
        with self._lock:
            return len(self._info_history) + len(self._debug_history)


_hub: LogBroadcastHub | None = None
_installed = False


def get_log_hub() -> LogBroadcastHub:
    global _hub
    if _hub is None:
        _hub = LogBroadcastHub()
    return _hub


def _level_name(record: dict[str, Any]) -> str:
    level = record["level"]
    return str(getattr(level, "name", level))


def _source_path(record: dict[str, Any]) -> str:
    file_info = record.get("file")
    path = getattr(file_info, "path", "") if file_info is not None else ""
    return str(path).replace("\\", "/")


def web_broadcast_filter(record: dict[str, Any]) -> bool:
    """Keep framework event and dispatch noise out of the Web ring buffer."""
    if record.get("name") not in (
        "nonebot",
        "nonebot.message",
        "nonebot.internal.matcher.matcher",
    ):
        return True
    message = str(record["message"])
    level = _level_name(record)
    if level in ("INFO", "DEBUG") and (
        is_matcher_dispatch(message) or is_ignored_event(message)
    ):
        return False
    if level == "SUCCESS" and (
        _source_path(record).endswith("/nonebot/message.py")
        or _ADAPTER_EVENT_DUMP_RE.match(message)
    ):
        return False
    return True


def _loguru_sink(message: Any) -> None:
    entry = LogEntry.from_loguru_record(message.record)
    get_log_hub().publish(entry)


UVICORN_SERVICE_LOGGER_NAMES = ("uvicorn", "uvicorn.error", "uvicorn.asgi")
UVICORN_ACCESS_LOGGER_NAME = "uvicorn.access"


def bridge_uvicorn_loggers() -> None:
    """Route uvicorn service loggers through the root LoguruHandler.

    Uvicorn's default ``LOGGING_CONFIG`` installs StreamHandlers and sets
    ``propagate=False`` on its logger tree, so records never reach the bridge
    installed in ``bot.py``. Call after ``uvicorn.Config(..., log_config=None)``.

    ``uvicorn.access`` is silenced here; pair with ``access_log=False`` on
    ``uvicorn.Config`` so HTTP request lines do not flood Web /logs.
    """
    for name in UVICORN_SERVICE_LOGGER_NAMES:
        std_logger = logging.getLogger(name)
        std_logger.handlers.clear()
        std_logger.propagate = True

    access_logger = logging.getLogger(UVICORN_ACCESS_LOGGER_NAME)
    access_logger.handlers.clear()
    access_logger.propagate = False


def install_log_broadcast() -> None:
    """Register loguru sink for Web Admin /logs (idempotent).

    Stdlib logs (e.g. uvicorn) reach this sink via LoguruHandler in bot.py.
    Uvicorn must use ``log_config=None`` plus ``bridge_uvicorn_loggers()`` so its
    loggers propagate to root; do not attach separate stdlib handlers here.

    Matcher dispatch stays out of the Web buffer even at DEBUG.
    """
    global _installed
    if _installed:
        return
    _installed = True
    get_log_hub()

    guard = QueuedSinkGuard("Web", web_broadcast_filter, web_message=_web_message)
    guard.add(
        _loguru_sink,
        format="{message}",
        level="DEBUG",
        diagnose=False,
    )
