"""Keep routine NoneBot inbound activity out of operational logs."""

from __future__ import annotations

import asyncio
import logging
import sys
from hashlib import sha256
from typing import TYPE_CHECKING

from nonebot.exception import WebSocketClosed
from nonebot.log import logger
from websockets.exceptions import ConnectionClosed

if TYPE_CHECKING:
    from loguru import Record


_ONEBOT_REPLY_ERROR = "OneBot V11 | Error when getting message reply info:"

# 只处理 NoneBot 适配器内带原始事件、连接地址或校验异常的日志。
_ADAPTER_ERRORS = (
    _ONEBOT_REPLY_ERROR,
    "QQ | Error when getting message reply info:",
    "OneBot V11 | Bad url",
    "OneBot V11 | Error while setup websocket",
    "OneBot V11 | Event Parser Error",
    "OneBot V11 | Failed to parse event.",
    "OneBot V11 | Error while process data from websocket",
    "QQ | Failed to parse event",
    "QQ | Unknown payload from server",
    "QQ | Unknown payload type",
    "QQ | Error while parsing data from webhook",
    "QQ | Error while setup websocket",
    "QQ | Error while process data from websocket",
    "QQ | Error while receiving server hello event",
    "QQ | Failed to get gateway info.",
    "QQ | Failed to establish connection to QQ because of session start limit.",
    "QQ | Received unexpected payload while authenticating",
    "QQ | Received unexpected event while authenticating",
)


def _lifespan_failure() -> str:
    # Uvicorn 的 send() 只把异常文本传给 logger。同步过滤时仍能取得 ASGI
    # 事件类型和 Starlette 正在处理的异常，避免解析不可信的栈文本。
    phase = "生命周期"
    frame = sys._getframe(1)
    while frame is not None:
        if (
            frame.f_globals.get("__name__") == "uvicorn.lifespan.on"
            and frame.f_code.co_name == "send"
        ):
            match frame.f_locals.get("message"):
                case {"type": "lifespan.startup.failed"}:
                    phase = "启动"
                case {"type": "lifespan.shutdown.failed"}:
                    phase = "关停"
            break
        frame = frame.f_back

    summary = f"ASGI {phase}失败"
    exc = sys.exception()
    if exc is None:
        return summary
    summary += f" ({type(exc).__name__})"
    tb = exc.__traceback__
    if tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        filename = tb.tb_frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1]
        if filename.endswith(".py") and filename[:-3].isidentifier():
            summary += f" {filename}:{tb.tb_lineno}"
    return summary


def _keep_service_log(record: logging.LogRecord) -> bool:
    if (
        record.name == "uvicorn.error"
        and record.levelno >= logging.ERROR
        and record.funcName == "send"
        and record.pathname.replace("\\", "/").endswith("uvicorn/lifespan/on.py")
    ):
        record.msg = _lifespan_failure()
        record.args = ()
        record.exc_info = record.exc_text = None
        return True

    # Uvicorn 的连接状态行和 ASGI TRACE 都可能包含查询参数，不能改动请求本身。
    match record.name, record.msg, record.args:
        case (
            "uvicorn.error" | "websockets.server",
            "! invalid handshake"
            | "! invalid origin"
            | "! invalid method"
            | "! invalid protocol"
            | "! invalid upgrade"
            | "! request line too long"
            | "! header fields too large"
            | "! no valid HTTP request"
            | "opening handshake failed",
            _,
        ) if record.exc_info and record.exc_info[0]:
            # websockets 的握手异常及其异常链可能包含原始请求头。
            record.msg = f"{record.msg} ({record.exc_info[0].__name__})"
            record.args = ()
            record.exc_info = record.exc_text = None
        case (
            "uvicorn.error",
            '%s - "WebSocket %s" [accepted]'
            | '%s - "WebSocket %s" 403'
            | '%s - "WebSocket %s" %d',
            (client, str() as path, *status),
        ):
            record.args = (client, path.partition("?")[0], *status)
        case (
            "uvicorn.asgi",
            "%s [%d] Started scope=%s",
            (client, task, {"type": "websocket", "query_string": _} as scope),
        ):
            record.args = (client, task, {**scope, "query_string": b""})
    # websockets 用 < 和 > 标记双向握手头及数据帧，Uvicorn 复用 uvicorn.error。
    return record.levelno > logging.DEBUG or not str(record.msg).startswith(
        ("< ", "> ")
    )


_QQ_SEND_STAGES = {
    "QQ | Error while sending Identify event": "Identify",
    "QQ | Error while sending Resume event": "Resume",
    "QQ | Error while sending heartbeat, Ignored!": "心跳",
}
_shutting_down = False


async def mark_websocket_shutdown() -> None:
    global _shutting_down
    _shutting_down = True


def _forward_websocket_stopping() -> bool:
    if _shutting_down:
        return True
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    # QQ 凭据热切换只取消原连接任务，不影响其他账号。
    return bool(task and task.cancelling())


def is_ignored_event(message: str) -> bool:
    return message.startswith("Event ") and message.endswith(" is ignored")


def is_matcher_dispatch(message: str) -> bool:
    return message.startswith("Event will be handled by Matcher(") or (
        message.startswith("Matcher(") and message.endswith(" running complete")
    )


def _normalize_inbound(record: Record) -> None:
    source = record["name"]
    level = record["level"]
    message = record["message"]
    if source == "nonebot.utils" and level.name in ("DEBUG", "WARNING", "ERROR"):
        if message.startswith(
            ("OneBot V11 | WebSocket Connection to ", "QQ | WebSocket Connection to ")
        ) and message.endswith(" established"):
            record["message"] = (
                message.partition(" | ")[0] + " | WebSocket Connection established"
            )
            return
        stage = _QQ_SEND_STAGES.get(message)
        if stage or message in (
            "OneBot V11 | WebSocket Closed",
            "QQ | WebSocket Closed",
        ):
            exc = record["exception"]
            error = exc.value if exc else None
            record["exception"] = None
            # 1000 也可能是运行中被对端断开。只有本机停止连接时才降级。
            stopping = _forward_websocket_stopping()
            if stage and not isinstance(error, (WebSocketClosed, ConnectionClosed)):
                reason = exc.type.__name__ if exc else "unknown"
                record["message"] = f"QQ | WebSocket 发送{stage}失败（{reason}）"
                if not stopping:
                    return
                record["message"] += "，停止连接"
            else:
                # NoneBot 的接收端包装关闭异常，发送端可能直接抛出 websockets 原始异常。
                if isinstance(error, ConnectionClosed):
                    code = error.rcvd.code if error.rcvd else 1006
                else:
                    code = getattr(error, "code", None)
                if not isinstance(code, int) or not 1000 <= code <= 4999:
                    code = "unknown"
                else:
                    code = int(code)
                status = "停止连接" if stopping else "等待重连"
                adapter = message.partition(" | ")[0]
                phase = f"发送{stage}时" if stage else ""
                record["message"] = (
                    f"{adapter} | WebSocket {phase}断开（关闭码 {code}），{status}"
                )
            target = logger.level("DEBUG" if stopping else "WARNING")
            level.name, level.no, level.icon = target.name, target.no, target.icon
            return
        for prefix in _ADAPTER_ERRORS:
            if message.startswith(prefix):
                # Pydantic 校验异常的正文也会包含输入，不能交给输出端再次格式化。
                exc = record["exception"]
                error_type = exc.type if exc else None
                # OneBot 2.4.6 在 except 中只传入 repr(e)，此时还未异步入队。
                if (
                    prefix == _ONEBOT_REPLY_ERROR
                    and (current := sys.exception()) is not None
                ):
                    error_type = type(current)
                record["message"] = prefix + (
                    f" ({error_type.__name__})" if error_type else ""
                )
                record["exception"] = None
                return

    if level.name == "TRACE":
        if (
            source == "nonebot.internal.matcher.matcher"
            and " run with incoming args: " in message
        ):
            record["message"] = "Matcher 开始执行（已省略入参）"
        elif source == "nonebot.utils" and message.startswith(
            "QQ | Received payload: "
        ):
            record["message"] = "QQ 收到事件（已省略内容）"
        return

    if (
        source == "nonebot.message"
        and level.name == "SUCCESS"
        and record["function"] == "handle_event"
    ):
        record["message"] = "收到入站事件（已省略内容）"
        target = logger.level("TRACE")
    elif (
        source in ("nonebot.message", "nonebot.internal.matcher.matcher")
        and level.name == "INFO"
        and (
            is_matcher_dispatch(message)
            or (source == "nonebot.message" and is_ignored_event(message))
        )
    ):
        target = logger.level("DEBUG")
    else:
        return

    level.name, level.no, level.icon = target.name, target.no, target.icon


def _omit_qq_api_urls(record: Record) -> None:
    if record["name"] != "nonebot.utils":
        return
    message = record["message"]
    if message.startswith("QQ | QQ api base url:"):
        record["message"] = "QQ API 服务地址已省略"
    elif message.startswith("QQ | Called API "):
        # SDK 已将预签名地址拼入消息。格式变化时仍省略整段，只提取受控状态和跟踪摘要。
        record["message"] = "QQ API 响应（地址已省略）"
        status, _, trace = message.partition(" response ")[2].partition(
            " with trace id "
        )
        if len(status) == 3 and status.isascii() and status.isdigit() and trace:
            fingerprint = sha256(trace.encode(errors="replace")).hexdigest()[:12]
            record["message"] = f"QQ API 响应 HTTP {status} 跟踪摘要={fingerprint}"
    else:
        return
    record["exception"] = None


def _omit_qq_auth_error(record: Record) -> None:
    # Webhook 首次获取身份及主动发送时，SDK 异常会跨过适配器，由 ASGI 或业务层记录。
    exc = record["exception"]
    if not exc:
        return
    tb = exc.traceback
    while tb is not None:
        frame = tb.tb_frame
        if frame.f_globals.get("__name__") == "nonebot.adapters.qq.bot":
            stage = frame.f_code.co_name
            if stage in ("me", "get_access_token"):
                label = "身份查询" if stage == "me" else "鉴权"
                record["message"] = f"官方 QQ {label}失败 ({exc.type.__name__})"
                record["exception"] = None
                return
        tb = tb.tb_next


def install_inbound_log_policy() -> None:
    """Install once after nonebot.init(), independently of the Web and file sinks."""
    for name in (
        "websockets.client",
        "websockets.server",
        "uvicorn.error",
        "uvicorn.asgi",
    ):
        logging.getLogger(name).addFilter(_keep_service_log)

    # Loguru 只有一个全局 patcher。先按原始模块名识别，再让 NoneBot 缩短模块名。
    previous = logger._core.patcher

    def patch(record: Record) -> None:
        _normalize_inbound(record)
        _omit_qq_api_urls(record)
        _omit_qq_auth_error(record)
        if previous is not None:
            previous(record)

    logger.configure(patcher=patch)
