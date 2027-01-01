"""Keep short-link failure summaries local to one platform and message."""

import socket
from collections import Counter

import aiohttp
from nonebot.log import logger


def report_short_link_failures(label: str, failures: Counter[str]) -> None:
    if not failures:
        return
    details = "、".join(
        f"{reason} {count} 次" for reason, count in failures.most_common(5)
    )
    logger.opt(depth=1).warning(
        "{}解析失败 {} 次（{}）", label, failures.total(), details
    )


def http_failure_reason(status: int) -> str | None:
    if type(status) is not int or not 100 <= status <= 599:
        return "HTTP 状态无效"
    return f"HTTP {status}" if status >= 400 else None


def request_failure_reason(exc: Exception) -> str:
    if isinstance(exc, (socket.gaierror, aiohttp.ClientConnectorDNSError)):
        return "DNS 解析失败"
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status:
        reason = http_failure_reason(exc.status)
        if reason:
            return reason
    name = type(exc).__name__
    if not name.isidentifier() or len(name) > 80:
        return "请求异常"
    return f"超时 {name}" if isinstance(exc, TimeoutError) else name
