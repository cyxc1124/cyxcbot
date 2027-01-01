"""Connection status schemas."""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel

BilibiliConnectionStatusKind = Literal[
    "logged_in",
    "not_configured",
    "unreadable",
    "session_expired",
    "verify_failed",
]


class BilibiliConnectionStatus(BaseModel):
    status: BilibiliConnectionStatusKind
    configured: bool
    logged_in: bool
    username: Optional[str] = None
    uid: Optional[str] = None


class QqBotInfo(BaseModel):
    qq: str
    nickname: Optional[str] = None


class QqConnectionStatus(BaseModel):
    connected: bool
    bot_count: int
    bots: List[QqBotInfo]
    message: str


class OfficialQqConnectionStatus(BaseModel):
    configured: bool
    secret_unreadable: bool = False
    connected: bool
    app_id: str = ""
    is_sandbox: bool = False
    use_websocket: bool = False
    message: str


class BotConnectionsStatusResponse(BaseModel):
    qq: QqConnectionStatus
    official_qq: OfficialQqConnectionStatus


class ConnectionsStatusResponse(BotConnectionsStatusResponse):
    bilibili: BilibiliConnectionStatus
