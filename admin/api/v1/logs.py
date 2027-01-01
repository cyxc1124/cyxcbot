"""Live runtime log streaming for Web Admin."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from time import monotonic, time
from typing import Annotated, Any

from anyio import BrokenResourceError, CancelScope, move_on_after
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.routing import APIRoute
from fastapi.sse import EventSourceResponse
from nonebot.log import logger
from starlette.types import Message, Receive, Scope, Send

from admin.deps import (
    AdminUser,
    RequireSetup,
    get_admin_user,
    get_current_user,
    security,
)
from admin.schemas.logs import LogEntryResponse, RecentLogsResponse
from shared.logging.broadcast import (
    LEVEL_RANK,
    MAX_BUFFER_CATCH_UP_PASSES,
    MAX_HANDOFF_PASSES,
    MAX_HISTORY,
    LogBroadcastHub,
    LogEntry,
    get_log_hub,
)

_STREAM_AUTH_INTERVAL = 30.0
_STREAM_AUTH_TIMEOUT = 5.0

router = APIRouter(
    tags=["logs"],
    dependencies=[RequireSetup],
)


def _serialize(entries: list[LogEntry]) -> list[LogEntryResponse]:
    return [LogEntryResponse.model_validate(entry.to_dict()) for entry in entries]


def _catch_up_entries(
    hub: LogBroadcastHub,
    *,
    after_id: int,
    limit: int,
    min_level: str,
) -> list[LogEntry]:
    return [
        entry
        for entry in hub.recent(limit=limit, min_level=min_level)
        if entry.entry_id > after_id
    ]


@router.get("/logs/recent", response_model=RecentLogsResponse)
async def recent_logs(
    _: AdminUser,
    limit: int = Query(500, ge=1, le=2000),
    min_level: str = Query("DEBUG"),
):
    hub = get_log_hub()
    items = _serialize(hub.recent(limit=limit, min_level=min_level))
    return RecentLogsResponse(
        items=items,
        total_buffered=hub.history_size,
        log_session_id=hub.session_id,
    )


async def _stream_logs(min_level: str) -> AsyncGenerator[dict[str, Any]]:
    hub = get_log_hub()
    threshold = min_level.upper()
    # The hub assigns IDs and appends to history and subscriber queues under
    # the same lock. Both sources are ordered, even when levels skip IDs.
    last_id = 0

    # Replay before subscribing so a slow history download cannot fill the live queue.
    for _ in range(1 + MAX_BUFFER_CATCH_UP_PASSES):
        catch_up = _catch_up_entries(
            hub, after_id=last_id, limit=MAX_HISTORY, min_level=min_level
        )
        if not catch_up:
            break
        for entry in catch_up:
            last_id = entry.entry_id
            yield entry.to_dict()

    queue = hub.subscribe(min_level=min_level)
    try:
        for _ in range(MAX_HANDOFF_PASSES):
            catch_up = _catch_up_entries(
                hub, after_id=last_id, limit=MAX_HISTORY, min_level=min_level
            )
            progressed = False
            for entry in catch_up:
                if not hub.is_subscribed(queue):
                    return
                last_id = entry.entry_id
                yield entry.to_dict()
                progressed = True

            # Each yield can refill the queue. Only drain this pass's backlog.
            for _ in range(queue.qsize()):
                try:
                    entry = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if entry is None:
                    return
                if not _level_gte(entry.level, threshold):
                    continue
                if entry.entry_id <= last_id:
                    continue
                last_id = entry.entry_id
                yield entry.to_dict()
                progressed = True
            if not progressed:
                break

        # Worker callbacks may enqueue replayed entries after handoff returns.
        del catch_up
        while True:
            entry = await queue.get()
            if entry is None:
                return
            if not _level_gte(entry.level, threshold):
                continue
            if entry.entry_id <= last_id:
                continue
            last_id = entry.entry_id
            yield entry.to_dict()
    finally:
        hub.unsubscribe(queue)


async def _managed_log_stream(
    request: Request, min_level: str = Query(default="DEBUG")
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    stream = _stream_logs(min_level)
    try:
        yield stream
    except* BrokenResourceError:
        # shortcut: native SSE teardown races on disconnect; remove after FastAPI #15725 is fixed.
        if not await request.is_disconnected():
            raise
    finally:
        await stream.aclose()


async def _stream_expiration(request: Request, _: AdminUser) -> int:
    expires_at = getattr(request.state, "token_expires_at", None)
    if type(expires_at) is not int:
        raise HTTPException(status_code=401, detail="Invalid token expiration")
    return expires_at


async def _recheck_stream_admin(request: Request, remaining: float) -> bool:
    try:
        # Reuse the original request and the normal short-lived DB session.
        async with asyncio.timeout(min(remaining, _STREAM_AUTH_TIMEOUT)):
            user = await get_current_user(request, await security(request))
            await get_admin_user(request, user)
    except HTTPException:
        return False
    except Exception as exc:
        logger.warning("日志流复核管理员身份失败，已断开连接（{}）", type(exc).__name__)
        return False
    return True


class _LogStreamRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        # FastAPI buffers SSE records before the ASGI send. A blocked client
        # can suspend the generator, so protect the entire response instead.
        request = Request(scope)
        lock = asyncio.Lock()
        recheck_at = 0.0
        watcher = None

        async def valid_for() -> float:
            nonlocal recheck_at
            async with lock:
                if stream_scope.cancel_called:
                    return 0
                remaining = request.state.token_expires_at - time()
                until_check = recheck_at - monotonic()
                if remaining > 0 and until_check <= 0:
                    if await _recheck_stream_admin(request, remaining):
                        until_check = _STREAM_AUTH_INTERVAL
                        recheck_at = monotonic() + until_check
                        remaining = request.state.token_expires_at - time()
                    else:
                        remaining = 0
                if remaining <= 0:
                    stream_scope.cancel()
                    return 0
                return min(remaining, until_check)

        async def watch() -> None:
            while (delay := await valid_for()) > 0:
                await asyncio.sleep(delay)

        async def guarded_send(message: Message) -> None:
            nonlocal recheck_at, watcher
            if message["type"] == "http.response.start" and message["status"] == 200:
                recheck_at = monotonic() + _STREAM_AUTH_INTERVAL
                watcher = asyncio.create_task(watch())
            elif watcher is not None and message.get("body"):
                # Check prefetched entries too, even when send never blocks.
                if await valid_for() <= 0:
                    return
            await send(message)

        try:
            with CancelScope() as stream_scope:
                await super().handle(scope, receive, guarded_send)
        finally:
            if watcher is not None:
                watcher.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(watcher, return_exceptions=True)
        if stream_scope.cancel_called:
            # Best effort only: the connection itself can still be stalled.
            with move_on_after(0.1):
                try:
                    await send(
                        {"type": "http.response.body", "body": b"", "more_body": False}
                    )
                except OSError:
                    pass


async def stream_logs(
    _: Annotated[int, Depends(_stream_expiration)],
    stream: Annotated[AsyncIterator[dict[str, Any]], Depends(_managed_log_stream)],
) -> AsyncIterator[dict[str, Any]]:
    async for entry in stream:
        yield entry


router.add_api_route(
    "/logs/stream",
    stream_logs,
    methods=["GET"],
    response_class=EventSourceResponse,
    route_class_override=_LogStreamRoute,
)


def _level_gte(level: str, minimum: str) -> bool:
    return LEVEL_RANK.get(level.upper(), 20) >= LEVEL_RANK.get(minimum.upper(), 20)
