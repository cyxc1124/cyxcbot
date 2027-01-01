"""Send OneBot Message via OneBot V11 or official QQ Bot."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from asyncio import CancelledError, TaskGroup, timeout
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.onebot.store import ResultStore
from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter
from nonebot.adapters.onebot.v11 import Bot as OneBot
from nonebot.adapters.onebot.v11.exception import ActionFailed as OneBotActionFailed
from nonebot.adapters.onebot.v11.exception import (
    ApiNotAvailable as OneBotApiNotAvailable,
)
from nonebot.adapters.onebot.v11.exception import NetworkError as OneBotNetworkError
from nonebot.adapters.onebot.v11.message import Message
from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq.exception import ActionFailed as QQActionFailed
from nonebot.adapters.qq.exception import NetworkError as QQNetworkError
from nonebot.adapters.qq.exception import UnauthorizedException
from nonebot.drivers import HTTPClientMixin, Request, Response
from nonebot.exception import MockApiException
from nonebot.log import logger

from shared.adapter.bots import (
    is_official_qq_bot,
    iter_official_bots,
    iter_onebot_bots,
    onebot_push_available,
)
from shared.adapter.ids import is_numeric_qq_id, normalize_target_id
from shared.adapter.inbound import (
    event_msg_id,
    group_id_of,
    is_group_event,
    user_id_of,
)
from shared.adapter.qq_errors import (
    LoggedQQApiError,
    QQDeliveryUncertainError,
    QQPreparationThrottledError,
    can_switch_qq_account,
    has_qq_message_id,
    is_qq_send_rejection,
    is_qq_throttled,
    is_terminal_qq_code,
    note_qq_api_error,
    qq_api_code,
)
from shared.notify.at_all import DYNAMIC_AT_ALL_FALLBACK, resolve_at_all_prefix
from shared.notify.delivery import DeliveryCancelledError
from shared.notify.pending_media import MISSING_PENDING_MEDIA

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_OFFICIAL_MIN_INTERVAL = 3.0
_CALLED_HOOK_TIMEOUT = 1.0
_ROLE_QUERY_TIMEOUT = 3.0
_PUSH_REQUEST_TIMEOUT = 15.0
_PUSH_UPLOAD_TIMEOUT = 60.0
_QQ_NETWORK_ERRORS = (
    TimeoutError,
    ConnectionError,
    httpx.TransportError,
    QQNetworkError,
)
_OFFICIAL_STARTED_AT = time.monotonic()
OFFICIAL_REPLY_LIMIT = 5
OFFICIAL_C2C_REPLY_LIMIT = 4
_official_locks: dict[str, asyncio.Lock] = {}
_official_last_sent: dict[str, float] = {}
PartProgressCallback = Callable[[int], Awaitable[None]]


class RequireReceipt:
    """原监控的活动检查，要求真实回执，不申请推送队列的发送许可。"""

    def __init__(self, active: Callable[[], bool] | None):
        self.active = active

    def __call__(self) -> bool:
        return self.active is None or self.active()


class DeliveryInterrupted(CancelledError):
    """后置钩子被取消时，向旧监控交回已经收到的协议结果。"""

    def __init__(self, outcome: str | None) -> None:
        super().__init__()
        self.outcome = outcome


class OneBotDeliveryUncertainError(RuntimeError):
    message = "OneBot 送达待核实"

    def __init__(self):
        super().__init__(self.message)


class OfficialReplyLimitError(RuntimeError):
    """本条官方群/C2C 消息的被动回复预算已用完。"""


def official_reply_remaining(event: Any) -> int:
    limit = OFFICIAL_REPLY_LIMIT if is_group_event(event) else OFFICIAL_C2C_REPLY_LIMIT
    sequence = max(0, int(getattr(event, "_reply_seq", 0)))
    accepted = getattr(event, "_official_reply_count", sequence)
    previous_sequence = getattr(event, "_official_reply_last_seq", sequence)
    return max(0, limit - accepted - max(0, sequence - previous_sequence))


def _remember_official_reply(
    event: Any, remaining: int, sequence: int, *, accepted: bool
) -> None:
    current = max(0, int(getattr(event, "_reply_seq", 0)))
    # SDK 序号包括失败尝试；已知拒绝不占预算，SDK 外部回复保守计入。
    extra = max(1, current - sequence) if accepted else max(0, current - sequence - 1)
    limit = OFFICIAL_REPLY_LIMIT if is_group_event(event) else OFFICIAL_C2C_REPLY_LIMIT
    event._official_reply_count = limit - remaining + extra
    event._official_reply_last_seq = current


def _official_session(target: str, group: bool) -> str:
    return target if group else f"c2c:{target}"


def _official_lock(target_id: str) -> asyncio.Lock:
    lock = _official_locks.get(target_id)
    if lock is None:
        lock = asyncio.Lock()
        _official_locks[target_id] = lock
    return lock


def strip_urls(text: str) -> str:
    cleaned = _URL_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def truncate_text(text: str, limit: int = 2000) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def convert_onebot_message(message: Message) -> list[tuple[str, Any]]:
    """Flatten OneBot Message into official send parts. Drops @all."""
    parts: list[tuple[str, Any]] = []
    text_buf: list[str] = []

    def flush_text() -> None:
        if not text_buf:
            return
        blob = "".join(text_buf)
        if blob.strip():
            parts.append(("text", blob))
        text_buf.clear()

    for seg in message:
        kind = getattr(seg, "type", "")
        data = getattr(seg, "data", {}) or {}
        if kind == "text":
            text_buf.append(str(data.get("text", "")))
            continue
        if kind == "at":
            qq = str(data.get("qq", ""))
            if qq == "all":
                continue
            text_buf.append(f"@{qq}")
            continue
        if kind in {"image", "video"}:
            flush_text()
            file_val = data.get("file") or data.get("url") or data.get("path")
            raw = getattr(seg, "data", {})
            # bytes images land as file=... or we stored them via MessageSegment.image(bytes)
            content = raw.get("file")
            parts.append((kind, content if content is not None else file_val))
            continue
        if kind == "file":
            flush_text()
            parts.append(("file", data.get("file") or data.get("path")))
        if kind == MISSING_PENDING_MEDIA:
            flush_text()
            parts.append((MISSING_PENDING_MEDIA, None))
    flush_text()
    return parts


async def _materialize_media(value: Any) -> bytes | Path | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, Path):
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("base64://"):
        return base64.b64decode(text.removeprefix("base64://"), validate=True)
    if text.startswith("file://"):
        parsed = urlparse(text)
        return Path(unquote(parsed.path))
    if text.startswith("http://") or text.startswith("https://"):
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            resp = await client.get(text)
            resp.raise_for_status()
            return resp.content
    path = Path(text)
    if path.exists():
        return path
    return None


async def _to_official_segment(kind: str, value: Any):
    from nonebot.adapters.qq import MessageSegment

    if kind == "text":
        return MessageSegment.text(truncate_text(str(value)))
    media = await _materialize_media(value)
    if media is None:
        raise ValueError("官方 Bot 媒体内容为空或文件不存在")
    if isinstance(media, Path):
        data: bytes | Path = media
        name = media.name
    else:
        data = media
        name = "image.jpg" if kind == "image" else "video.mp4"
    if kind == "video":
        return MessageSegment.file_video(data, file_name=name)
    return MessageSegment.file_image(data, file_name=name)


async def _before_part(can_send: Callable[[], bool] | None) -> None:
    if can_send is None:
        return
    reserve = getattr(can_send, "before_part", None)
    if not can_send() or (reserve is not None and not await reserve()):
        raise DeliveryCancelledError("推送目标已取消")


def _same_api_route(params: dict, data: dict) -> bool:
    # 前置钩子可以修改正文，但不能更换接收人、分片地址或让上传直接发消息。
    missing = object()
    for key in (
        "group_id",
        "user_id",
        "group_openid",
        "openid",
        "presigned_url",
        "srv_send_msg",
    ):
        before, after = params.get(key, missing), data.get(key, missing)
        if type(before) is not type(after) or before != after:
            return False
    return True


class _PushHooks:
    """一次托管投递的钩子。由 SDK 执行前置钩子，回执处理完才通知后置钩子。"""

    def __init__(self, bot: Any, guard: Any) -> None:
        self.bot = bot
        self.guard = guard
        self.pending: list[Callable[[], Awaitable[None]]] = []

    async def _calling(self, hook, _, api, data):
        call = partial(hook, self.bot, api, data)
        wait = getattr(self.guard, "wait_for_calling_hook", None)
        await (wait(call) if wait else call())

    def _record(self, hooks, exc, api, data, result):
        # 外层还会用原异常判定限流及是否允许切换账号。
        if exc is not None:
            try:
                exc = deepcopy(exc)
            except Exception:
                exc = RuntimeError(str(exc))
        self.pending.extend(
            partial(hook, self.bot, exc, api, data, result) for hook in hooks
        )

    async def invoke(self, post, api: str, params: dict[str, Any]) -> Any:
        called = False
        hook_data = params

        async def submit(_, api, **data):
            nonlocal called, hook_data
            called = True
            hook_data = data
            if not _same_api_route(params, data):
                raise DeliveryCancelledError("调用钩子更改了推送目标或上传参数")
            return await post(api, **data)

        # 在 SDK 返回结果与回执交接之间保持同步路径，避免停机取消钩子任务。
        called_hooks = tuple(self.bot._called_api_hook)
        calling = {partial(self._calling, h) for h in self.bot._calling_api_hook}
        if isinstance(self.bot, OneBot):
            if calling or self.bot._called_api_hook:
                # Message 段可能与同一快照的其他接收人共用。
                params["message"] = deepcopy(params["message"])
            if calling:
                await self.guard.release_network()
        view = SimpleNamespace(
            adapter=SimpleNamespace(_call_api=submit),
            _calling_api_hook=calling,
            _called_api_hook=set(),
        )
        try:
            result = await BaseBot.call_api(view, api, **params)
        except Exception as exc:
            if called_hooks:
                self._record(called_hooks, exc, api, hook_data, None)
            raise
        if called_hooks:
            self._record(called_hooks, None, api, hook_data, result)
        if not called:
            raise DeliveryCancelledError("调用钩子阻止了消息提交")
        return result

    async def notify(self) -> None:
        if not self.pending:
            return
        pending, self.pending = self.pending, []
        await self.guard.release_network()

        async def run():
            async with TaskGroup() as group:
                for hook in pending:
                    group.create_task(hook())

        try:
            async with timeout(_CALLED_HOOK_TIMEOUT):
                await self.guard.wait_for_calling_hook(run)
        except* MockApiException:
            pass
        except* TimeoutError:
            logger.warning("推送后置钩子超时，已停止等待")
        except* Exception:
            logger.opt(exception=True).warning("推送后置钩子运行失败")


def _onebot_explicit_rejection(result: dict) -> bool:
    data = result.get("data")
    code = result.get("retcode")
    return (
        result.get("status") == "failed"
        and type(code) is int
        and code not in (0, 1)
        and (not isinstance(data, dict) or data.get("message_id") is None)
    )


def _onebot_push_bots(guard):
    bound = getattr(guard, "retry_account", None)
    return [
        bot
        for bot in iter_onebot_bots()
        if onebot_push_available(bot)
        and (bound is None or (bound and getattr(bot, "self_id", None) == bound))
    ]


def _onebot_may_fallback(guard, bot, exc, *, group: bool) -> bool:
    if getattr(guard, "in_flight", False):
        return False
    bind = getattr(guard, "bind_retry_account", None)
    if bind is None:
        return True
    # retcode 100 is shared by ordinary failures and membership errors.
    # A definite rejection alone does not authorize a second account.
    if isinstance(exc, OneBotActionFailed):
        info = exc.info
        reason = str(
            info.get("wording") or info.get("message") or info.get("msg") or ""
        ).strip()
        relationship = (
            {"本账号不是群成员", "机器人不是群成员", "不在该群中", "机器人不在该群中"}
            if group
            else {"不是好友", "对方不是好友", "对方不是你的好友", "该用户不是好友"}
        )
        if (
            _onebot_explicit_rejection(info)
            and info["retcode"] in (100, 1200)
            and reason in relationship
        ):
            return getattr(guard, "retry_account", None) is None and guard.can_retry()
        bind(getattr(bot, "self_id", None))
        return False
    return not getattr(guard, "handed_off", False)


def _validate_onebot_envelope(result: Any) -> None:
    # The SDK strips the envelope. Check it before an async or contradictory
    # response can look like a successful message number in the returned data.
    if isinstance(result, dict) and (
        _onebot_explicit_rejection(result)
        or (result.get("status") == "ok" and result.get("retcode", 0) in (0, "0"))
    ):
        return
    raise OneBotDeliveryUncertainError()


def _confirmed_onebot_receipt(receipt: Any) -> bool:
    # SDK 对异步受理同样返回 data。只认可实际的消息号，部分实现使用有符号 int32。
    if (
        isinstance(receipt, dict)
        and receipt.get("status", "ok") == "ok"
        and receipt.get("retcode", 0) in (0, "0")
    ):
        mid = receipt.get("message_id")
        if isinstance(mid, str) and re.fullmatch(r"-?[0-9]+", mid):
            return bool(mid.lstrip("-0"))
        return type(mid) is int and mid != 0
    return False


class _OneBotHttpReceipt(HTTPClientMixin):
    def __init__(self, driver: HTTPClientMixin, take: Callable[[], None]):
        self.driver = driver
        self.take = take

    @property
    def type(self):
        return self.driver.type

    def get_session(self, *args, **kwargs):
        return self.driver.get_session(*args, **kwargs)

    def stream_request(self, *args, **kwargs):
        return self.driver.stream_request(*args, **kwargs)

    async def request(self, setup: Request) -> Response:
        # WS 断开且未配置 API 根地址时，SDK 会拼出相对路径 None/<api>。
        if setup.url.scheme not in {"http", "https"} or not setup.url.host:
            raise OneBotApiNotAvailable
        self.take()
        response = await self.driver.request(setup)
        if 200 <= response.status_code < 300 and response.content:
            _validate_onebot_envelope(json.loads(response.content))
        return response


class _OneBotEcho:
    """SDK fetch 退出前仍能查到已取消或已完成的等待对象，忽略迟到或重复的回显。"""

    def __init__(self, future: asyncio.Future) -> None:
        self._future = future

    def __getattr__(self, name: str) -> Any:
        return getattr(self._future, name)

    def set_result(self, result: dict[str, Any]) -> None:
        if not self._future.done():
            self._future.set_result(result)


class _OneBotPostAdapter:
    """单次推送使用的 SDK 视图。调用钩子和其他消息仍使用在线 Bot。"""

    def __init__(self, bot: OneBot, guard: Any) -> None:
        self.bot = bot
        self.guard = guard
        self.submitted = False
        self.self_id = bot.self_id
        self.adapter = bot.adapter
        self.native = (
            getattr(self.adapter._call_api, "__func__", None) is OneBotAdapter._call_api
        )
        self.socket = (
            self.adapter.connections.get(self.self_id) if self.native else None
        )
        self.driver = getattr(self.adapter, "driver", None)

    def _check_connection(self) -> None:
        if (
            self.bot.self_id != self.self_id
            or self.bot.adapter is not self.adapter
            or self.adapter.connections.get(self.self_id) is not self.socket
            or getattr(self.socket, "closed", False)
            or (self.socket is None and self.adapter.driver is not self.driver)
            or not onebot_push_available(self.bot)
            or not any(bot is self.bot for bot in iter_onebot_bots())
        ):
            raise OneBotApiNotAvailable

    def _take(self) -> None:
        if self.native:
            self._check_connection()
        if not self.guard.take_permit():
            raise DeliveryCancelledError("发送许可已失效")
        self.submitted = True

    async def get_group_member_info(self, **params):
        # 角色查询与正文共用连接和回显保护，查询不占用正文的发送许可。
        async def query(_, api, **data):
            if self.socket is not None:
                return await self._websocket(api, data, self._check_connection)
            return await self._http(api, data, self._check_connection)

        return await _legacy_call_api(self.bot, query, "get_group_member_info", params)

    async def _websocket(self, api, data, handoff: Callable[[], None]):
        adapter = self.adapter
        store = adapter._result_store
        waiter = reply = None
        seq = store.get_seq()

        def received() -> bool:
            # 正文回执一旦到达就要结算。角色查询仍可取消，不能吞掉超时或停发。
            return (
                api != "get_group_member_info"
                and reply is not None
                and reply.done()
                and not reply.cancelled()
                and reply.exception() is None
            )

        async def send(frame):
            nonlocal waiter, reply
            if isinstance(store, ResultStore):
                # SDK 在 fetch 入口登记 echo。发送前保留该 Future，避免同轮取消
                # 或超时清理掉已收到的回执，此时 fetch 任务可能尚未恢复。
                waiter = asyncio.create_task(
                    store.fetch(seq, data.get("_timeout", adapter.config.api_timeout)),
                    eager_start=True,
                )
                futures = getattr(store, "_futures", {})
                reply = futures.get(seq, waiter)
                if seq in futures:
                    # 只替换本次 echo 的交付入口，登记、超时与移除仍由 SDK fetch 负责。
                    futures[seq] = _OneBotEcho(reply)
            handoff()
            try:
                await self.socket.send(frame)
            except Exception, asyncio.CancelledError:
                if not received():
                    raise

        async def fetch(number, wait):
            if waiter is None:
                result = await store.fetch(number, wait)
            else:
                try:
                    result = await asyncio.shield(waiter)
                except asyncio.CancelledError, TimeoutError:
                    if not received():
                        raise
                    result = reply.result()
            _validate_onebot_envelope(result)
            return result

        view = SimpleNamespace(
            connections={self.self_id: SimpleNamespace(send=send)},
            config=adapter.config,
            _result_store=SimpleNamespace(get_seq=lambda: seq, fetch=fetch),
        )
        try:
            return await OneBotAdapter._call_api(view, self.bot, api, **data)
        finally:
            if waiter is not None:
                if not waiter.done():
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                elif not waiter.cancelled():
                    waiter.exception()

    async def _http(self, api, data, handoff):
        if not isinstance(self.driver, HTTPClientMixin):
            raise OneBotApiNotAvailable
        view = SimpleNamespace(
            connections={},
            config=self.adapter.config,
            onebot_config=self.adapter.onebot_config,
            driver=_OneBotHttpReceipt(self.driver, handoff),
        )
        return await OneBotAdapter._call_api(view, self.bot, api, **data)

    async def post(self, api, **data):
        try:
            await _before_part(self.guard)
            adapter = self.adapter
            if not self.native:
                self._take()
                async with timeout(_PUSH_REQUEST_TIMEOUT):
                    return await adapter._call_api(self.bot, api, **data)
            if self.socket is not None:
                async with timeout(_PUSH_REQUEST_TIMEOUT):
                    return await self._websocket(api, data, self._take)
            async with timeout(_PUSH_REQUEST_TIMEOUT):
                return await self._http(api, data, self._take)
        finally:
            if not self.submitted and self.guard.in_flight:
                await self.guard.not_sent()


class _ApiCallSkippedError(RuntimeError):
    """前置钩子阻止提交。旧监控保留目标，下轮再试。"""


async def _legacy_call_api(bot, post, api: str, params: dict):
    """保留 SDK 钩子，但旧监控只使用实际协议调用的结果。"""
    owner = bot._bot if isinstance(bot, _QQPostBot) else bot
    calling = owner._calling_api_hook | bot._calling_api_hook
    called = owner._called_api_hook | bot._called_api_hook
    if not calling and not called:
        return await post(bot, api, **params)
    if isinstance(bot, OneBot) and "message" in params:
        # 前后置钩子都可能原地改动消息段，不能污染其他目标或下一次重试。
        params = {**params, "message": deepcopy(params["message"])}
    invoked = False

    async def submit(_, api, **data):
        nonlocal invoked
        invoked = True
        if not _same_api_route(params, data):
            raise _ApiCallSkippedError("调用钩子更改了推送目标或上传参数")
        return await post(bot, api, **data)

    async def before(hook, _, api, data):
        await hook(owner, api, data)

    async def after(hook, _, exc, api, data, result):
        # 后置钩子可替换返回值或原地修改异常。两者均不能改变已收到的回执。
        if exc is not None:
            try:
                exc = deepcopy(exc)
            except Exception:
                exc = RuntimeError(str(exc))
        try:
            await hook(owner, exc, api, data, deepcopy(result))
        except* MockApiException:
            pass

    view = SimpleNamespace(
        adapter=SimpleNamespace(_call_api=submit),
        _calling_api_hook={partial(before, hook) for hook in calling},
        _called_api_hook={partial(after, hook) for hook in called},
    )
    result = await BaseBot.call_api(view, api, **params)
    if not invoked:
        raise _ApiCallSkippedError("调用钩子阻止了消息提交")
    return result


async def _legacy_onebot_post(sender: _OneBotPostAdapter, api: str, params: dict):
    """Keep the native SDK hooks, but verify the envelope before the SDK strips it."""

    def handoff():
        if sender.native:
            sender._check_connection()
        if not sender.guard():
            raise DeliveryCancelledError("推送目标已取消")
        sender.submitted = True

    outcome = None

    async def submit(api, data):
        if not sender.native:
            handoff()
            return await sender.adapter._call_api(sender.bot, api, **data)
        if sender.socket is not None:
            return await sender._websocket(api, data, handoff)
        return await sender._http(api, data, handoff)

    async def post(_, api, **data):
        nonlocal outcome
        try:
            accepted = await submit(api, data)
        except Exception as exc:
            if sender.submitted and not (
                isinstance(exc, OneBotActionFailed)
                and _onebot_explicit_rejection(exc.info)
            ):
                outcome = "uncertain"
            raise
        else:
            outcome = "sent" if _confirmed_onebot_receipt(accepted) else "uncertain"
            return accepted

    try:
        return await _legacy_call_api(sender.bot, post, api, params)
    except CancelledError:
        if outcome is not None and isinstance(sender.guard, RequireReceipt):
            raise DeliveryInterrupted(outcome) from None
        raise
    except DeliveryCancelledError, OneBotActionFailed:
        raise
    except Exception as exc:
        if not sender.submitted and isinstance(exc.__cause__, DeliveryCancelledError):
            raise exc.__cause__ from None
        if sender.submitted:
            raise OneBotDeliveryUncertainError() from None
        raise


async def _send_onebot_part(
    can_send: Callable[[], bool] | None,
    bot: Any,
    api: str,
    hooks: _PushHooks,
    *,
    at_all_fallback: str | None = None,
    reminder_only: bool = False,
    **params: Any,
) -> None:
    send = getattr(bot, api)
    take = getattr(can_send, "take_permit", None)
    try:
        sender = None
        if (
            (take is not None or not hasattr(can_send, "before_part"))
            and isinstance(bot, OneBot)
            and isinstance(send, partial)
            and getattr(send.func, "__func__", None) is OneBot.call_api
            and send.func.__self__ is bot
            and send.args == (api,)
        ):
            if take is None and not isinstance(can_send, RequireReceipt):
                can_send = RequireReceipt(can_send)
            if not can_send():
                raise DeliveryCancelledError("推送目标已取消")
            sender = _OneBotPostAdapter(bot, can_send)
        if at_all_fallback is not None:
            prefix = await _onebot_prefix(
                sender if sender is not None and sender.native else bot,
                str(params["group_id"]),
                at_all_fallback,
                can_send,
            )
            params["message"] = prefix if reminder_only else prefix + params["message"]
        if sender is not None:
            if isinstance(can_send, RequireReceipt):
                receipt = await _legacy_onebot_post(sender, api, params)
            else:
                receipt = await hooks.invoke(sender.post, api, params)
        else:
            await _before_part(can_send)
            if take is not None and not take():
                await can_send.not_sent()
                raise DeliveryCancelledError("发送许可已失效")
            async with timeout(_PUSH_REQUEST_TIMEOUT if take is not None else None):
                receipt = await send(**params)
    except (TimeoutError, OneBotNetworkError) as exc:
        if isinstance(can_send, RequireReceipt):
            raise OneBotDeliveryUncertainError() from exc
        raise
    except OneBotActionFailed as exc:
        if isinstance(can_send, RequireReceipt) and not _onebot_explicit_rejection(
            exc.info
        ):
            raise OneBotDeliveryUncertainError() from exc
        if getattr(can_send, "in_flight", False) and _onebot_explicit_rejection(
            exc.info
        ):
            await can_send.not_sent(attempted=True)
        raise
    if not isinstance(can_send, RequireReceipt) and not getattr(
        can_send, "in_flight", False
    ):
        return
    if _confirmed_onebot_receipt(receipt):
        return
    if isinstance(can_send, RequireReceipt):
        raise OneBotDeliveryUncertainError()
    raise RuntimeError("OneBot 未返回有效消息号，送达待核实")


def _check_qq_receipt(receipt: Any) -> None:
    code = (
        receipt.get("code")
        if isinstance(receipt, dict)
        else getattr(receipt, "code", None)
    )
    if not has_qq_message_id(receipt) or code not in (None, 0, "0"):
        raise QQDeliveryUncertainError(qq_api_code(receipt))
    if isinstance(receipt, dict):
        timestamp = receipt.get("timestamp")
        if isinstance(timestamp, str) and not timestamp.strip():
            raise QQDeliveryUncertainError()


class _ExpiredUploadError(RuntimeError):
    """上传引用在实际提交前已到期，尚未向 QQ 发送消息。"""


class _OfficialAccountDisconnectedError(RuntimeError):
    """所选账号离线，旧监控仍须保留接收人。"""


class _OfficialPush(_PushHooks):
    """选定的官方账号和连接，跨分段、上传和 SDK 重鉴权保持不变。"""

    def __init__(self, bot: Any, guard: Any) -> None:
        super().__init__(bot, guard)
        self.throttled = False
        self.account = getattr(bot, "self_id", None)
        self.adapter = getattr(bot, "adapter", None)
        self.app_id = getattr(getattr(bot, "bot_info", None), "id", None)
        self.session = getattr(bot, "_session_id", None)

    def remember_throttle(self) -> None:
        # 先固定本段账号，后续等待回执落库或后置钩子时可能被取消。
        self.throttled = True
        bind = getattr(self.guard, "bind_retry_account", None)
        if bind is not None:
            bind(self.account)

    def require_connected(self, request: Request | None = None) -> None:
        if not self.connected(request):
            raise _OfficialAccountDisconnectedError("选定的官方机器人已离线或更换连接")

    def connected(self, request: Request | None) -> bool:
        if self.account is None and self.adapter is None:
            # 兼容没有 SDK 账号和连接的自定义发送函数。
            return True
        if request is not None and request.headers.get("X-Union-Appid") != self.app_id:
            return False
        return (
            getattr(self.bot, "self_id", None) == self.account
            and getattr(self.bot, "adapter", None) is self.adapter
            and getattr(getattr(self.bot, "bot_info", None), "id", None) == self.app_id
            and getattr(self.bot, "_session_id", None) == self.session
            and any(bot is self.bot for bot in iter_official_bots())
        )


async def _wait_official_interval(target: str, wait: Callable) -> float | None:
    # 目标限速与 QQ 会话间隔取更晚的截止时间，两者都不占用会话锁。
    last = _official_last_sent.get(target)
    delay = 0.0 if last is None else _OFFICIAL_MIN_INTERVAL - (time.monotonic() - last)
    if not await wait(delay=max(0.0, delay)):
        raise DeliveryCancelledError("推送目标已取消")
    return last


@asynccontextmanager
async def _official_request(
    target: str,
    can_send: Callable[[], bool] | None,
    expires_at: float | None,
    *,
    group: bool,
    selection: _OfficialPush | None,
    request: Request | None = None,
):
    """只在实际提交一段推送时与被动回复串行。"""
    wait = getattr(can_send, "wait_before_part", None)
    if wait is None:
        async with _official_reply_request(target, group, can_send, selection, request):
            yield
        return

    target = _official_session(target, group)
    lock = _official_lock(target)
    while True:
        last = await _wait_official_interval(target, wait)
        if expires_at is not None and can_send.monotonic() >= expires_at:
            raise _ExpiredUploadError("官方 Bot 媒体引用已过期")
        if lock.locked():
            if not await can_send.wait_for_lock(lock):
                raise DeliveryCancelledError("推送目标已取消")
            continue

        # 远程复核、订阅查询和在途登记都不能阻塞被动回复。
        await _before_part(can_send)
        submitted = False
        try:
            try:
                # 复核期间可能有命令抢先回复。只接受无需等待的锁。
                async with timeout(0):
                    await lock.acquire()
            except TimeoutError:
                continue
            try:
                if selection is None or not selection.connected(request):
                    raise DeliveryCancelledError("选定的官方机器人已离线或更换连接")
                take = (
                    getattr(can_send, "take_permit", None) or can_send.ready_to_submit
                )
                if (
                    _official_last_sent.get(target) != last
                    or (expires_at is not None and can_send.monotonic() >= expires_at)
                    or not take()
                ):
                    continue
                submitted = True
                _official_last_sent[target] = time.monotonic()
                yield
                return
            finally:
                lock.release()
        finally:
            # 未提交的预留要在锁外撤回，再按最新间隔和有效期重新判断。
            if not submitted:
                await can_send.not_sent()


class _QQPostAdapter:
    """单次投递的传输代理，不替换在线机器人的连接。"""

    def __init__(
        self,
        adapter: Any,
        can_send: Callable[[], bool] | None,
        slot: Callable | None,
        selection: _OfficialPush | None,
    ) -> None:
        self._adapter = adapter
        self._selection = selection
        self._can_send = can_send
        self._managed = hasattr(can_send, "wait_before_part")
        self._slot = slot
        self.submitted = False
        self.outcome: str | None = None
        self._response: Response | None = None
        self._preparation_failure: (
            QQPreparationThrottledError
            | _OfficialAccountDisconnectedError
            | DeliveryCancelledError
            | None
        ) = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    def _remember_failure(self, exc: BaseException) -> None:
        code = qq_api_code(exc)
        if not is_qq_send_rejection(exc):
            self.outcome = "uncertain"
        elif is_terminal_qq_code(code) and not is_qq_throttled(exc):
            self.outcome = "rejected"

    async def _call_api(self, bot, api, **data):
        # SDK 在调用后置钩子之前已经取得结果，取消钩子不能让监控丢失这份证据。
        try:
            result = await self._adapter._call_api(bot, api, **data)
        except CancelledError:
            # 退出发送时隙时会等协议时钟写入，此时 SDK 尚未解析已经到达的 HTTP 回执。
            if self._response is not None:
                reply = QQActionFailed(self._response)
                if 200 <= reply.status_code < 300 and reply.status_code not in {
                    201,
                    202,
                }:
                    try:
                        _check_qq_receipt(reply.body)
                    except QQDeliveryUncertainError:
                        self.outcome = "uncertain"
                    else:
                        self.outcome = "sent"
                else:
                    self._remember_failure(reply)
            raise
        except Exception as exc:
            # SDK 会把上传错误包装成网络异常，刷新凭据失败时甚至只重抛之前的 401。
            if self._preparation_failure is not None:
                raise self._preparation_failure from None
            if self.submitted:
                self._remember_failure(exc)
            raise
        if self.submitted:
            self.outcome = "sent" if has_qq_message_id(result) else "uncertain"
        return result

    async def _check_preparation(self, request: Request) -> None:
        if self._can_send is not None and not self._can_send():
            raise DeliveryCancelledError("推送目标已取消")
        before_upload = getattr(self._can_send, "before_upload", None)
        data_put = request.method == "PUT"
        if (
            self._slot is None
            and before_upload is not None
            and (data_put or request.url != self._adapter.get_auth_base())
        ):
            # 预签名地址不固定。每次 PUT（含重试）都可能实际传出媒体数据。
            await before_upload(
                revalidate=data_put
                or request.url.path.endswith(("/upload_prepare", "/files"))
            )
        if self._preparation_failure is not None:
            raise self._preparation_failure
        if self._selection is not None:
            self._selection.require_connected()

    async def request(self, request: Request) -> Response:
        if self._preparation_failure is not None:
            raise self._preparation_failure
        if request.method != "POST" or not request.url.path.endswith("/messages"):
            # SDK 会在刷新登录失败时重抛原来的 401。保留停发原因，避免误换账号。
            try:
                await self._check_preparation(request)
            except (DeliveryCancelledError, _OfficialAccountDisconnectedError) as exc:
                self._preparation_failure = exc
                raise
            async with timeout(_PUSH_UPLOAD_TIMEOUT if self._managed else None):
                response = await self._adapter.request(request)
            if self._selection is not None:
                # 在 SDK 自动刷新前保存频控，只向钩子和日志传状态码，不传鉴权响应。
                code = qq_api_code(QQActionFailed(response))
                if response.status_code == 429 or code == 40034100:
                    self._selection.remember_throttle()
                    self._preparation_failure = QQPreparationThrottledError(
                        code, status_code=response.status_code
                    )
                    logger.warning(
                        "官方 QQ 鉴权或上传频控，HTTP {}，业务码 {}",
                        response.status_code,
                        code,
                    )
                    raise self._preparation_failure
            return response
        if self._slot is None:
            raise DeliveryCancelledError("上传阶段不能提交消息")
        target = getattr(self._can_send, "target", None)
        if target is not None:
            scope = "groups" if target.target_type == "group" else "users"
            expected = self._adapter.get_api_base().joinpath(
                "v2", scope, target.target_id, "messages"
            )
            if request.url != expected:
                raise DeliveryCancelledError("官方 QQ 最终请求与推送目标不符")
        # SDK 可以在首次发送前等待就绪，也可能在明确拒绝后自行再次提交。
        async with self._slot(request=request):
            # Limit only the actual POST, never the queue, rate or permit waits.
            managed = self._managed
            if managed:
                request.timeout = _PUSH_REQUEST_TIMEOUT
            async with timeout(_PUSH_REQUEST_TIMEOUT if managed else None):
                self.submitted = True
                self._response = None
                response = await self._adapter.request(request)
                self._response = response
        # SDK 遇 401 会主动重发，遇 404/405 会丢弃响应体。先保留矛盾回执和频控证据。
        if response.status_code in {201, 202} or not 200 <= response.status_code < 300:
            failure = QQActionFailed(response)
            code = qq_api_code(failure)
            if has_qq_message_id(failure.body):
                raise QQDeliveryUncertainError(code)
            if (response.status_code in {404, 405} and code is not None) or (
                response.status_code == 401
                and (is_qq_throttled(failure) or is_terminal_qq_code(code))
            ):
                raise failure
        if response.status_code == 401:
            self.submitted = False
            if not self._managed and self._selection is not None:
                self._selection.require_connected()
            not_sent = getattr(self._can_send, "not_sent", None)
            if not_sent is not None:
                claim = getattr(self._can_send, "claim_reauth", None)
                if claim is None:
                    await not_sent(attempted=True)
                else:
                    reauth = claim()
                    await not_sent(attempted=True, reauth=reauth)
                    # SDK 收到 401 会主动刷新凭据并重发，整段只允许一次。
                    if not reauth:
                        raise UnauthorizedException(response)
                    if not await self._can_send.wait_before_part():
                        raise DeliveryCancelledError("推送目标已取消")
        return response


class _QQPostBot(QQBot):
    """SDK 的调用视图，只给本次发送使用独立的传输代理，其余状态沿用原实例。"""

    def __init__(
        self,
        bot: QQBot,
        can_send: Callable[[], bool] | None,
        slot: Callable | None,
        selection: _OfficialPush | None,
        *,
        passive: bool = False,
    ) -> None:
        object.__setattr__(self, "_bot", bot)
        object.__setattr__(self, "_passive", passive)
        hooks = selection if hasattr(can_send, "wait_before_part") else None
        object.__setattr__(self, "_hooks", hooks)
        object.__setattr__(
            self, "adapter", _QQPostAdapter(bot.adapter, can_send, slot, selection)
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._bot, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._bot, name, value)

    async def call_api(self, api: str, **data: Any) -> Any:
        if self._passive:
            return await super().call_api(api, **data)
        if self._hooks is None:
            return await _legacy_call_api(self, self.adapter._call_api, api, data)
        return await self._hooks.invoke(
            partial(self.adapter._call_api, self), api, data
        )

    async def _request(self, request: Request) -> Any:
        try:
            result = await super()._request(request)
        except QQNetworkError as exc:
            # SDK 会把传输层抛出的取消也包装成网络错误。
            if isinstance(
                exc.__cause__,
                (
                    DeliveryCancelledError,
                    _ExpiredUploadError,
                    _OfficialAccountDisconnectedError,
                    QQActionFailed,
                    QQDeliveryUncertainError,
                ),
            ):
                raise exc.__cause__ from None
            raise
        # SDK 的返回模型会丢弃 code，先核对原始消息响应。
        if request.method == "POST" and request.url.path.endswith("/messages"):
            _check_qq_receipt(result)
        return result


async def _send_official_push_media(
    bot: Any,
    kind: str,
    value: Any,
    *,
    group_id: str | None,
    user_id: str | None,
    msg_seq: int,
    can_send: Callable[[], bool],
    selection: _OfficialPush | None,
) -> Any:
    from nonebot.adapters.qq import Message
    from nonebot.adapters.qq.models import Media

    if not can_send():
        raise DeliveryCancelledError("推送目标已取消")
    target = {"group_openid": group_id} if group_id else {"openid": str(user_id)}
    params = None
    wait = getattr(can_send, "wait_before_part", None)
    for attempt in range(2):
        if wait is not None:
            if not can_send.claim_upload():
                raise _ExpiredUploadError("官方 Bot 媒体上传次数已达上限")
            await _wait_official_interval(
                _official_session(str(group_id or user_id), bool(group_id)), wait
            )
        async with can_send.upload_slot() if wait is not None else nullcontext():
            if params is None:
                segment = await _to_official_segment(kind, value)
                params = bot._extract_qq_media(Message(segment))
            if not can_send():
                raise DeliveryCancelledError("推送目标已取消")
            # SDK 的普通上传及分片上传都经本次调用的代理，自定义实现保持原绑定。
            method = "post_group_" if group_id else "post_c2c_"
            method += "upload" if "file_name" in params else "files"
            if getattr(type(bot), method) is getattr(QQBot, method):
                uploader = _QQPostBot(bot, can_send, None, selection)
            else:
                uploader = bot
                before_upload = getattr(can_send, "before_upload", None)
                if before_upload is not None:
                    await before_upload()
                if selection is not None:
                    selection.require_connected()
            uploaded = await getattr(uploader, method)(
                **target, srv_send_msg=False, **params
            )
        if not uploaded.file_info:
            raise ValueError("官方 Bot 上传未返回媒体标识")
        ttl = getattr(uploaded, "ttl", None)
        expires_at = (
            can_send.monotonic() + ttl if wait is not None and ttl is not None else None
        )
        media = Media(file_info=uploaded.file_info)
        try:
            async with _official_post_bot(
                bot, group_id, user_id, can_send, selection, expires_at=expires_at
            ) as sender:
                post = (
                    sender.post_group_messages if group_id else sender.post_c2c_messages
                )
                return await post(**target, msg_type=7, media=media, msg_seq=msg_seq)
        except _ExpiredUploadError:
            # SDK 重新鉴权、协议间隔或状态复核可能耗尽 TTL，只刷新一次。
            if attempt:
                raise


@asynccontextmanager
async def _official_post_bot(
    bot: Any,
    group_id: str | None,
    user_id: str | None,
    can_send: Callable[[], bool] | None,
    selection: _OfficialPush | None,
    *,
    expires_at: float | None = None,
    passive: bool = False,
):
    from nonebot.adapters.qq.utils import API

    slot = partial(
        _official_request,
        str(group_id or user_id),
        can_send,
        expires_at,
        group=bool(group_id),
        selection=selection,
    )
    # SDK 的 API 描述符会继续走 adapter.request，自定义直接提交则在此核验。
    if is_official_qq_bot(bot):
        api = type(bot).post_group_messages if group_id else type(bot).post_c2c_messages
        method = "send_to_group" if group_id else "send_to_c2c"
        native = (
            not passive or getattr(bot.send, "__func__", None) is QQBot.send
        ) and getattr(getattr(bot, method), "__func__", None) is getattr(QQBot, method)
        if isinstance(api, API) and (can_send is not None or native):
            if can_send is not None and not can_send():
                raise DeliveryCancelledError("推送目标已取消")
            sender = _QQPostBot(bot, can_send, slot, selection, passive=passive)
            try:
                yield sender
            except CancelledError:
                if (
                    not passive
                    and not hasattr(can_send, "wait_before_part")
                    and sender.adapter.outcome is not None
                ):
                    raise DeliveryInterrupted(sender.adapter.outcome) from None
                raise
            except DeliveryCancelledError, QQDeliveryUncertainError:
                raise
            except Exception as exc:
                # 登录、上传与 SDK 校验可能在交接前失败。仅实际 POST 后的未知
                # 结果需要阻止旧调用方换号或在下次轮询再次提交。
                if (
                    sender.adapter.submitted
                    and not passive
                    and not getattr(can_send, "in_flight", False)
                    and not is_qq_send_rejection(exc)
                ):
                    raise QQDeliveryUncertainError(qq_api_code(exc)) from None
                raise
            return
    managed = hasattr(can_send, "wait_before_part")
    async with slot(), timeout(_PUSH_REQUEST_TIMEOUT if managed else None):
        try:
            yield bot
        except Exception as exc:
            # 自定义实现也可能以普通异常携带 HTTP 状态和消息 ID。
            if (
                not managed
                and not passive
                and not is_qq_send_rejection(exc)
                and (
                    isinstance(exc, _QQ_NETWORK_ERRORS)
                    or isinstance(exc, QQActionFailed)
                    or getattr(exc, "status_code", None) is not None
                    or has_qq_message_id(exc)
                    or has_qq_message_id(getattr(exc, "body", None))
                )
            ):
                raise QQDeliveryUncertainError(qq_api_code(exc)) from None
            raise


async def _send_official_once(
    bot: Any,
    *,
    event: Any | None,
    group_id: str | None,
    user_id: str | None,
    kind: str,
    value: Any,
    msg_seq: int,
    can_send: Callable[[], bool] | None = None,
    selection: _OfficialPush | None = None,
) -> Any:
    from nonebot.adapters.qq import Message

    if (
        event is None
        and kind != "text"
        and can_send is not None
        and is_official_qq_bot(bot)
    ):
        return await _send_official_push_media(
            bot,
            kind,
            value,
            group_id=group_id,
            user_id=user_id,
            msg_seq=msg_seq,
            can_send=can_send,
            selection=selection,
        )
    segment = await _to_official_segment(kind, value)
    payload = Message(segment)
    async with _official_post_bot(
        bot, group_id, user_id, can_send, selection, passive=event is not None
    ) as sender:
        if event is not None:
            # 由 QQ 适配器递增 _reply_seq，重鉴权的第二次 POST 仍受同一时钟保护。
            return await sender.send(event, payload)
        if group_id:
            return await sender.send_to_group(
                group_openid=group_id, message=payload, msg_seq=msg_seq
            )
        return await sender.send_to_c2c(
            openid=str(user_id), message=payload, msg_seq=msg_seq
        )


@asynccontextmanager
async def _official_reply_request(
    target: str,
    group: bool,
    can_send: Callable[[], bool] | None,
    selection: _OfficialPush | None,
    request: Request | None,
):
    delay = await _official_reply_delay(target, group=group)
    if delay > 0:
        await asyncio.sleep(delay)
    await _before_part(can_send)
    if selection is not None:
        selection.require_connected(request)
    try:
        yield
    finally:
        # 超时或取消不能证明 QQ 未受理。只计实际调用，不计素材转换和检查。
        _official_last_sent[_official_session(target, group)] = time.monotonic()
        if _OFFICIAL_MIN_INTERVAL > 0:
            from shared.push.rate_limiter import get_target_rate_limiter

            await get_target_rate_limiter().record_official_reply(
                "group" if group else "user", target, _OFFICIAL_MIN_INTERVAL
            )


async def _official_reply_delay(target: str, *, group: bool) -> float:
    last = _official_last_sent.get(_official_session(target, group))
    if last is not None:
        return _OFFICIAL_MIN_INTERVAL - (time.monotonic() - last)

    # 旧进程的最后一次消息提交只可能影响新进程最初的协议间隔。
    deadline = _OFFICIAL_STARTED_AT + _OFFICIAL_MIN_INTERVAL
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0.0
    try:
        from shared.push.rate_limiter import get_target_rate_limiter

        async with timeout(remaining):
            delay = await get_target_rate_limiter().official_reply_delay(
                "group" if group else "user", target, _OFFICIAL_MIN_INTERVAL
            )
    except Exception:
        # 启动恢复期间数据库可能尚未就绪，仍须能回复命令。
        logger.debug("官方会话时钟暂不可读，等待启动保护间隔结束")
        delay = _OFFICIAL_MIN_INTERVAL
    return min(delay, max(0.0, deadline - time.monotonic()))


async def _send_official_parts(
    bot: Any,
    parts: list[tuple[str, Any]],
    *,
    event: Any | None = None,
    group_id: str | None = None,
    user_id: str | None = None,
    text_prefix: str = "",
    start: int = 0,
    on_part_sent: PartProgressCallback | None = None,
    can_send: Callable[[], bool] | None = None,
    alternatives: Collection[Any] = (),
    selection: _OfficialPush | None = None,
) -> None:
    from nonebot.adapters.qq.event import GuildMessageEvent

    if event is not None:
        if not event_msg_id(event):
            raise ValueError("官方 Bot 被动回复缺少消息 ID")
        group = is_group_event(event)
        target = group_id_of(event) if group else user_id_of(event)
        group_id, user_id = (target, None) if group else (None, target)
    else:
        group = bool(group_id)
        target = group_id or user_id
    if not target:
        raise ValueError("官方 Bot 发送目标为空")
    if not 0 <= start <= len(parts):
        raise ValueError("官方消息续传下标超出分段范围")
    managed = hasattr(can_send, "wait_before_part")
    if managed and selection is None:
        selection = _OfficialPush(bot, can_send)
    async with (
        nullcontext() if managed else _official_lock(_official_session(target, group))
    ):
        for index in range(start, len(parts)):
            if index != getattr(can_send, "next_part", index):
                raise DeliveryCancelledError("官方 QQ 分段与批准进度不符")
            kind, value = parts[index]
            if kind == MISSING_PENDING_MEDIA:
                if can_send is not None and not can_send():
                    raise DeliveryCancelledError("推送目标已取消")
                if on_part_sent is not None:
                    await on_part_sent(index + 1)
                continue
            if selection is not None:
                selection.throttled = False
            retries = 0
            send_value = value
            while True:
                limited = event is not None and not isinstance(event, GuildMessageEvent)
                remaining = (
                    official_reply_remaining(event) if limited else OFFICIAL_REPLY_LIMIT
                )
                sequence = getattr(event, "_reply_seq", 0)
                if limited and not remaining:
                    raise OfficialReplyLimitError("本条官方消息的被动回复次数已用完")
                try:
                    receipt = await _send_official_once(
                        bot,
                        event=event,
                        group_id=group_id,
                        user_id=user_id,
                        kind=kind,
                        value=send_value,
                        msg_seq=index + 1,
                        can_send=can_send,
                        selection=selection,
                    )
                    if (
                        getattr(can_send, "in_flight", False)
                        or isinstance(can_send, RequireReceipt)
                        or (event is None and isinstance(receipt, dict))
                    ):
                        _check_qq_receipt(receipt)
                    if limited:
                        _remember_official_reply(
                            event, remaining, sequence, accepted=True
                        )
                except DeliveryInterrupted as exc:
                    if exc.outcome == "sent":
                        if on_part_sent is not None:
                            await on_part_sent(index + 1)
                        # 已经回调的进度只落一次。只有无回调的末段才代表整条送达。
                        if on_part_sent is not None or index + 1 < len(parts):
                            exc.outcome = None
                    raise
                except QQDeliveryUncertainError:
                    raise
                except Exception as exc:
                    stripped = None
                    if kind == "text" and send_value == value:
                        stripped = strip_urls(value) or None
                        if event is not None:
                            stripped = stripped or "（链接已省略）"
                        elif (
                            index == 0
                            and text_prefix
                            and not strip_urls(value.removeprefix(text_prefix))
                        ):
                            # X 首段可能合并群提醒。只有正文回执才允许推进主动推送。
                            stripped = None
                    status = getattr(exc, "status_code", None)
                    code = qq_api_code(exc)
                    if is_qq_send_rejection(exc):
                        # Capture finality before awaiting local persistence. A
                        # shutdown can cancel the handler before its return.
                        # A 429 forbids switching accounts or rewriting content.
                        # An explicit duplicate or refusal still ends delivery.
                        throttled = is_qq_throttled(exc)
                        if throttled and selection is not None:
                            selection.remember_throttle()
                        terminal = is_terminal_qq_code(code) and not throttled
                        may_strip = (
                            code == 40054010
                            and stripped is not None
                            and stripped != send_value
                        )
                        final = terminal and (
                            status == 429
                            or not (
                                may_strip
                                or (alternatives and can_switch_qq_account(code))
                            )
                        )
                        if getattr(can_send, "in_flight", False):
                            remember = getattr(can_send, "remember_rejection", None)
                            remember_terminal = getattr(
                                can_send, "remember_terminal_rejection", None
                            )
                            if terminal and remember_terminal is not None:
                                remember = partial(
                                    remember_terminal, alternative=not final
                                )
                            if remember is not None and (code is not None or status):
                                remember(
                                    f"官方 QQ 拒绝发送（{code if code is not None else status}）"
                                )
                            await can_send.not_sent(attempted=True)
                        if not terminal and (
                            status == 401 or (managed and status == 429)
                        ):
                            # 托管推送需保留 HTTP 状态决定换号或原号重试，不能把
                            # 含响应体的异常带给执行器。低层非托管调用保留 SDK 401。
                            if managed:
                                noted = note_qq_api_error(exc, target=str(target))
                                if noted is not None:
                                    raise noted from None
                            raise
                        forbidden = not throttled and not final and code == 40054010
                    elif (
                        not managed
                        and status is None
                        and code is None
                        and not has_qq_message_id(exc)
                        and not has_qq_message_id(getattr(exc, "body", None))
                    ):
                        # 兼容只给出错误码的旧调用，不能按 URL 或追踪号中的数字重试。
                        forbidden = str(exc).strip() in {"40054010", "不允许发送URL"}
                        throttled = str(exc).strip() == "40034100"
                        if throttled and selection is not None:
                            selection.remember_throttle()
                    else:
                        raise
                    if limited and (forbidden or throttled):
                        _remember_official_reply(
                            event, remaining, sequence, accepted=False
                        )
                    if (
                        forbidden
                        and stripped is not None
                        and stripped != send_value
                        and (not managed or can_send.can_retry())
                    ):
                        logger.warning("官方 Bot 拒绝 URL，去掉链接后重试")
                        send_value = stripped
                        continue
                    if (
                        not managed
                        and throttled
                        and retries < 2
                        and not (status == 429 and isinstance(can_send, RequireReceipt))
                    ):
                        retries += 1
                        await asyncio.sleep(3 * retries)
                        # 原号掉线时保留频控回执，旧监控会将目标取消当作退订。
                        if selection is None or selection.connected(None):
                            continue
                    noted = note_qq_api_error(exc, target=str(target))
                    if noted is not None:
                        raise noted from None
                    raise
                else:
                    if on_part_sent is not None:
                        await on_part_sent(index + 1)
                    break
                finally:
                    if managed and selection is not None:
                        await selection.notify()


async def _send_official_to_target(
    parts: list[tuple[str, Any]],
    *,
    group_id: str | None = None,
    user_id: str | None = None,
    text_prefix: str = "",
    start: int = 0,
    on_part_sent: PartProgressCallback | None = None,
    can_send: Callable[[], bool] | None = None,
) -> None:
    alternatives: deque[Any] = deque()

    def refresh_accounts(current: _OfficialPush | None = None) -> None:
        alternatives.clear()
        bound = getattr(can_send, "retry_account", None)
        denied = getattr(can_send, "denied_accounts", ())
        bots = iter_official_bots()
        if current is None and not bots:
            raise RuntimeError("没有可用的官方机器人实例")
        for bot in bots:
            account = getattr(bot, "self_id", None)
            if current is not None and (
                bot is current.bot or (account and account == current.account)
            ):
                continue
            if bound is not None and (not bound or account != bound):
                continue
            if not account or account not in denied:
                alternatives.append(bot)

    refresh_accounts()
    next_part = start
    checkpoint_failed = False

    async def checkpoint(index: int) -> None:
        nonlocal next_part, checkpoint_failed
        next_part = index
        if on_part_sent is not None:
            try:
                await on_part_sent(index)
            except Exception:
                checkpoint_failed = True
                raise

        # 已确认的段会重置执行器的重试预算。下一段沿用原连接，但需重新
        # 纳入上一段因频控、账号拒绝或列表顺序而跳过的其他在线实例。
        if index < len(parts):
            refresh_accounts(selection)

    last_exc: Exception | None = None
    while alternatives:
        bot = alternatives.popleft()
        selection = _OfficialPush(bot, can_send)
        account = selection.account
        try:
            await _send_official_parts(
                bot,
                parts,
                group_id=group_id,
                user_id=user_id,
                text_prefix=text_prefix,
                start=next_part,
                on_part_sent=checkpoint,
                can_send=can_send,
                alternatives=alternatives,
                selection=selection,
            )
            return
        except DeliveryCancelledError, QQDeliveryUncertainError, _ApiCallSkippedError:
            raise
        except Exception as exc:
            if (
                checkpoint_failed
                or selection.throttled
                or getattr(can_send, "in_flight", False)
            ):
                raise
            status = getattr(exc, "status_code", None)
            code = qq_api_code(exc)
            # 交接后的网络故障已由在途登记或待核实回执拦截。
            setup_failed = (
                status is None and code is None and isinstance(exc, _QQ_NETWORK_ERRORS)
            )
            throttled = is_qq_throttled(exc)
            if not throttled and status == 401 and not is_terminal_qq_code(code):
                # SDK 重鉴权仍失败时，外层自动重试只能用其他账号。
                if account and hasattr(can_send, "denied_accounts"):
                    can_send.denied_accounts.add(account)
            elif throttled or not (setup_failed or can_switch_qq_account(code)):
                # 即使下一轮账号顺序改变，同段的临时失败和频控都只能重试原号。
                if (throttled or not is_terminal_qq_code(code)) and hasattr(
                    can_send, "bind_retry_account"
                ):
                    can_send.bind_retry_account(account)
                raise
            if hasattr(can_send, "can_retry") and not can_send.can_retry():
                raise
            last_exc = exc
    raise last_exc or RuntimeError("本段消息没有可用的已授权官方机器人")


async def _onebot_prefix(
    bot: OneBot, gid: str, fallback: str, can_send: Callable[[], bool] | None
) -> Message:
    resolve = partial(resolve_at_all_prefix, bot, gid, fallback=fallback)
    wait = getattr(can_send, "wait_for_role", None)
    try:
        # 排队和 SDK 前后置钩子共用查询时限。权限未知时只加文字提醒。
        async with timeout(_ROLE_QUERY_TIMEOUT):
            if wait is None:
                return await resolve(enabled=True)
            return await wait(partial(resolve, enabled=True))
    except TimeoutError:
        return await resolve(enabled=False)


def _check_push_route(can_send: Any, scope: str, address: str) -> None:
    target = getattr(can_send, "target", None)
    if target is None:
        return
    from shared.push.types import channel_for_target_id

    if (
        target.target_type != scope
        or target.target_id != normalize_target_id(address)
        or target.channel != channel_for_target_id(address)
    ):
        raise DeliveryCancelledError("推送接收人或通道与批准目标不符")


def _single_x_part(guard: Any, on_part_sent: PartProgressCallback | None) -> bool:
    return (
        on_part_sent is None
        and getattr(getattr(guard, "item", None), "source_plugin", None) == "x_monitor"
        and hasattr(guard, "confirm_onebot_segment")
    )


def _push_plan(
    guard: Any,
    start: int,
    at_all: bool,
    on_part_sent: PartProgressCallback | None,
    *,
    onebot: bool,
    body_parts: int,
) -> tuple[int, bool]:
    if not hasattr(guard, "next_part"):
        return start, at_all
    if onebot and _single_x_part(guard, on_part_sent):
        # X 的 OneBot 批次由来源逐段调用，提醒也独占一段。每次只发送当前段。
        return 0, bool(guard.next_part == 0 and guard.prefix and guard.at_all)
    # 整条调用必须使用已批准的进度和提醒选择。官方 QQ 的文字提醒单独占一段。
    expected = body_parts + int(not onebot and guard.prefix)
    if guard.total is not None and guard.total != expected:
        raise DeliveryCancelledError("消息分段数与批准计划不符")
    return guard.next_part, guard.at_all if onebot else guard.prefix


async def send_group(
    group_id: str,
    message: Message,
    *,
    at_all: bool = False,
    at_all_fallback: str = DYNAMIC_AT_ALL_FALLBACK,
    reminder_only: bool = False,
    text_prefix: str = "",
    start: int = 0,
    on_part_sent: PartProgressCallback | None = None,
    can_send: Callable[[], bool] | None = None,
) -> None:
    if hasattr(can_send, "track_requests"):
        can_send.track_requests()
    gid = str(group_id).strip()
    if not gid:
        raise RuntimeError("群 ID 为空")
    _check_push_route(can_send, "group", gid)
    if is_numeric_qq_id(gid):
        message = Message(
            segment for segment in message if segment.type != MISSING_PENDING_MEDIA
        )
        start, at_all = _push_plan(
            can_send,
            start,
            at_all,
            on_part_sent,
            onebot=True,
            body_parts=int(bool(message)),
        )
        if _single_x_part(can_send, on_part_sent) and reminder_only != at_all:
            raise DeliveryCancelledError("X 群提醒与批准的分段进度不符")
        if not message:
            return
        if start not in (0, 1):
            raise ValueError("OneBot 消息续传下标超出范围")
        if start == 1:
            return
        bots = _onebot_push_bots(can_send)
        if not bots:
            raise RuntimeError("没有可用的机器人实例")
        last_exc: Exception | None = None
        for bot in bots:
            hooks = _PushHooks(bot, can_send)
            try:
                await _send_onebot_part(
                    can_send,
                    bot,
                    "send_group_msg",
                    hooks,
                    group_id=int(gid),
                    message=message,
                    at_all_fallback=at_all_fallback if at_all else None,
                    reminder_only=reminder_only,
                )
            except DeliveryInterrupted as exc:
                if exc.outcome == "sent" and on_part_sent is not None:
                    await on_part_sent(1)
                raise
            except (
                DeliveryCancelledError,
                OneBotDeliveryUncertainError,
                _ApiCallSkippedError,
            ):
                raise
            except Exception as exc:
                if not _onebot_may_fallback(can_send, bot, exc, group=True):
                    raise
                last_exc = exc
                continue
            else:
                if on_part_sent is not None:
                    await on_part_sent(1)
                elif _single_x_part(can_send, on_part_sent):
                    await can_send.confirm_onebot_segment()
                return
            finally:
                await hooks.notify()
        raise last_exc or RuntimeError("发送群消息失败")

    parts = convert_onebot_message(message)
    start, at_all = _push_plan(
        can_send, start, at_all, on_part_sent, onebot=False, body_parts=len(parts)
    )
    if at_all:
        parts = [("text", at_all_fallback), *parts]
    if not parts:
        return
    await _send_official_to_target(
        parts,
        group_id=gid,
        text_prefix=text_prefix,
        start=start,
        on_part_sent=on_part_sent,
        can_send=can_send,
    )


async def send_user(
    user_id: str,
    message: Message,
    *,
    text_prefix: str = "",
    start: int = 0,
    on_part_sent: PartProgressCallback | None = None,
    can_send: Callable[[], bool] | None = None,
) -> None:
    if hasattr(can_send, "track_requests"):
        can_send.track_requests()
    uid = str(user_id).strip()
    if not uid:
        raise RuntimeError("用户 ID 为空")
    _check_push_route(can_send, "user", uid)
    if is_numeric_qq_id(uid):
        message = Message(
            segment for segment in message if segment.type != MISSING_PENDING_MEDIA
        )
        start, _ = _push_plan(
            can_send,
            start,
            False,
            on_part_sent,
            onebot=True,
            body_parts=int(bool(message)),
        )
        if not message:
            return
        if start not in (0, 1):
            raise ValueError("OneBot 消息续传下标超出范围")
        if start == 1:
            return
        bots = _onebot_push_bots(can_send)
        if not bots:
            raise RuntimeError("没有可用的机器人实例")
        last_exc: Exception | None = None
        for bot in bots:
            hooks = _PushHooks(bot, can_send)
            try:
                await _send_onebot_part(
                    can_send,
                    bot,
                    "send_private_msg",
                    hooks,
                    user_id=int(uid),
                    message=message,
                )
            except DeliveryInterrupted as exc:
                if exc.outcome == "sent" and on_part_sent is not None:
                    await on_part_sent(1)
                raise
            except (
                DeliveryCancelledError,
                OneBotDeliveryUncertainError,
                _ApiCallSkippedError,
            ):
                raise
            except Exception as exc:
                if not _onebot_may_fallback(can_send, bot, exc, group=False):
                    raise
                last_exc = exc
                continue
            else:
                if on_part_sent is not None:
                    await on_part_sent(1)
                elif _single_x_part(can_send, on_part_sent):
                    await can_send.confirm_onebot_segment()
                return
            finally:
                await hooks.notify()
        raise last_exc or RuntimeError("发送私聊失败")

    parts = convert_onebot_message(message)
    start, _ = _push_plan(
        can_send, start, False, on_part_sent, onebot=False, body_parts=len(parts)
    )
    if not parts:
        return
    await _send_official_to_target(
        parts,
        user_id=uid,
        text_prefix=text_prefix,
        start=start,
        on_part_sent=on_part_sent,
        can_send=can_send,
    )


def reply_error_summary(exc: Exception) -> str:
    """Describe a failed passive reply without copying the SDK response or classifying delivery."""
    reason = type(exc).__name__
    if isinstance(exc, QQActionFailed):
        reason += f" HTTP {exc.status_code}"
        if (code := qq_api_code(exc)) is not None:
            reason += f"（业务码 {code}）"
    return reason


def is_event_reply_confirmed(bot: Any, receipt: object) -> bool:
    """Check the passive reply only for reporting. A missing ID never authorizes a retry."""
    if is_official_qq_bot(bot):
        return isinstance(receipt, dict) and receipt.get("ok") is True
    return _confirmed_onebot_receipt(receipt)


async def send_event_message(bot: Any, event: Any, message: Message) -> Any:
    """Reply on the event's adapter. Official path converts OneBot Message."""
    if is_official_qq_bot(bot):
        parts = convert_onebot_message(message)
        if not parts:
            return None
        await _send_official_parts(bot, parts, event=event)
        return {"ok": True}
    if is_group_event(event):
        gid = group_id_of(event)
        return await bot.send_group_msg(
            group_id=int(gid) if gid else 0, message=message
        )
    uid = user_id_of(event)
    return await bot.send_private_msg(user_id=int(uid) if uid else 0, message=message)


async def send_event_text(bot: Any, event: Any, text: str) -> Any:
    if is_official_qq_bot(bot):
        return await send_event_message(bot, event, Message(text))
    return await bot.send(event, text)


async def send_matcher_reply(
    matcher: Any, bot: Any, event: Any, message: str | Message, *, finish: bool = True
) -> bool:
    """已记录官方拒绝时返回 False，让多步命令停止后续回复。"""
    if is_official_qq_bot(bot):
        try:
            if isinstance(message, str):
                await send_event_text(bot, event, message)
            else:
                await send_event_message(bot, event, message)
        except LoggedQQApiError:
            return False
        if finish:
            await matcher.finish()
    elif finish:
        await matcher.finish(message)
    else:
        await matcher.send(message)
    return True
