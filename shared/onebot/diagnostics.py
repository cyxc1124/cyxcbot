"""Safe diagnostics for OneBot calls and link-parser receipts."""

from __future__ import annotations

import re
from collections.abc import Callable

from nonebot.adapters.onebot.v11.exception import ActionFailed


def _retcode(result: object) -> str:
    # OneBot 的错误文本、data 乃至 retcode 都可能是协议端回显的消息。
    code = result.get("retcode") if isinstance(result, dict) else None
    if type(code) is str and re.fullmatch(r"-?[0-9]{1,10}", code):
        code = int(code)
    if type(code) is int and -(2**31) <= code < 2**31:
        return str(code)
    return "unknown"


def api_error(exc: Exception) -> str:
    if isinstance(exc, ActionFailed):
        return f"ActionFailed retcode={_retcode(exc.info)}"
    return type(exc).__name__


def unconfirmed_segment(
    results: list[object] | None, is_success: Callable[[object], bool]
) -> str | None:
    """Use the caller's existing success check and describe the first failed part."""
    if not results:
        return "segments=0"
    for index, result in enumerate(results, 1):
        if not is_success(result):
            return f"segment={index}/{len(results)} retcode={_retcode(result)}"
    return None
