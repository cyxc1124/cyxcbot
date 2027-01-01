"""
B站弹幕 WebSocket 客户端
用于实时监控直播间开播/关播状态
参考 blrec 的 DanmakuClient 实现
"""

import asyncio
import json
import struct
import zlib
from contextlib import suppress
from enum import Enum, IntEnum
from ipaddress import IPv6Address
from time import monotonic
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import aiohttp
import brotli
from nonebot.log import logger

from utils.bilibili_api import wbi


class WS(IntEnum):
    """WebSocket 协议常量"""

    OP_HEARTBEAT = 2
    OP_HEARTBEAT_REPLY = 3
    OP_MESSAGE = 5
    OP_USER_AUTHENTICATION = 7
    OP_CONNECT_SUCCESS = 8
    PACKAGE_HEADER_TOTAL_LENGTH = 16
    BODY_PROTOCOL_VERSION_NORMAL = 0
    BODY_PROTOCOL_VERSION_DEFLATE = 2
    BODY_PROTOCOL_VERSION_BROTLI = 3
    HEADER_DEFAULT_VERSION = 1
    HEADER_DEFAULT_SEQUENCE = 1
    AUTH_OK = 0
    AUTH_TOKEN_ERROR = -101


class DanmakuCommand(Enum):
    """弹幕命令类型"""

    LIVE = "LIVE"  # 开播
    PREPARING = "PREPARING"  # 准备中/关播
    ROOM_CHANGE = "ROOM_CHANGE"  # 房间信息变更
    DANMU_MSG = "DANMU_MSG"  # 弹幕消息
    SEND_GIFT = "SEND_GIFT"  # 礼物
    GUARD_BUY = "GUARD_BUY"  # 大航海
    SUPER_CHAT_MESSAGE = "SUPER_CHAT_MESSAGE"  # SC


class Frame:
    """WebSocket 数据帧编解码"""

    HEADER_FORMAT = ">IHHII"

    @staticmethod
    def encode(op: int, msg: str) -> bytes:
        """编码消息帧"""
        body = msg.encode()
        header_length = WS.PACKAGE_HEADER_TOTAL_LENGTH
        packet_length = header_length + len(body)
        ver = WS.HEADER_DEFAULT_VERSION
        seq = WS.HEADER_DEFAULT_SEQUENCE

        header = struct.pack(
            Frame.HEADER_FORMAT,
            packet_length,
            header_length,
            ver,
            op,
            seq,
        )
        return header + body

    @staticmethod
    def decode(data: bytes) -> Tuple[int, Union[int, str, List[str]]]:
        """解码消息帧"""
        plen, hlen, ver, op, _ = struct.unpack_from(Frame.HEADER_FORMAT, data, 0)
        body = data[hlen:]

        if op == WS.OP_MESSAGE:
            # 解压消息体
            if ver == WS.BODY_PROTOCOL_VERSION_BROTLI:
                data = brotli.decompress(body)
            elif ver == WS.BODY_PROTOCOL_VERSION_DEFLATE:
                data = zlib.decompress(body)
            elif ver == WS.BODY_PROTOCOL_VERSION_NORMAL:
                pass
            else:
                raise NotImplementedError(f"不支持的协议版本: {ver}")

            # 解析多条消息
            msg_list = []
            offset = 0
            while offset < len(data):
                plen, hlen, ver, op, _ = struct.unpack_from(
                    Frame.HEADER_FORMAT, data, offset
                )
                body = data[hlen + offset : plen + offset]
                msg = body.decode("utf8")
                msg_list.append(msg)
                offset += plen

            return op, msg_list
        elif op == WS.OP_HEARTBEAT_REPLY:
            online_count = struct.unpack(">I", body)[0]
            return op, online_count
        elif op == WS.OP_CONNECT_SUCCESS:
            auth_result = body.decode()
            return op, auth_result
        else:
            raise ValueError(f"未知操作类型: {op}")


# 重连退避（秒）：首次 3s，失败后 10 → 20 → 40 → 60 封顶。
RECONNECT_BASE_DELAY = 3
RECONNECT_FAILURE_DELAY = 10
RECONNECT_MAX_DELAY = 60
RECONNECT_WARNING_INTERVAL = 60

# 默认弹幕服务器信息
DEFAULT_DANMU_INFO: Dict[str, Any] = {
    "token": "",
    "host_list": [
        {
            "host": "broadcastlv.chat.bilibili.com",
            "port": 2243,
            "wss_port": 443,
            "ws_port": 2244,
        }
    ],
}


def _usable_danmu_host(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    host, port = item.get("host"), item.get("wss_port")
    if isinstance(port, str) and len(port) <= 5 and port.isascii() and port.isdigit():
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535 or not isinstance(host, str):
        return False
    if host.startswith("[") and host.endswith("]"):
        try:
            IPv6Address(host[1:-1])
        except ValueError:
            return False
        return True
    return all(
        1 <= len(label) <= 63
        and not label.startswith("-")
        and not label.endswith("-")
        and label.replace("-", "").isalnum()
        for label in host.removesuffix(".").split(".")
    )


class _HandshakeFailure(ConnectionError):
    """Safe to report without carrying upstream responses or addresses."""

    def __init__(self, message: str, *, stage: str = ""):
        super().__init__(message)
        self.stage = stage


class DanmakuClient:
    """B站弹幕 WebSocket 客户端"""

    HEARTBEAT_INTERVAL = 30  # 心跳间隔（秒）

    def __init__(
        self,
        session: aiohttp.ClientSession,
        room_id: int,
        cookie: Optional[str] = None,
        on_live: Optional[Callable[[], asyncio.Future]] = None,
        on_preparing: Optional[Callable[[Optional[int]], asyncio.Future]] = None,
        on_room_change: Optional[Callable[[dict], asyncio.Future]] = None,
    ):
        self.session = session
        self.room_id = room_id
        self.cookie = cookie

        # 回调函数
        self.on_live = on_live
        self.on_preparing = on_preparing
        self.on_room_change = on_room_change

        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._danmu_info: Dict[str, Any] = DEFAULT_DANMU_INFO
        self._host_index = 0
        self._running = False
        self._startup_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._message_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._reconnect_warnings: dict[str, tuple[int, float]] | None = None

        # 从 cookie 提取 uid 和 buvid
        self._uid = self._extract_uid_from_cookie(cookie) if cookie else 0
        self._buvid = self._extract_buvid_from_cookie(cookie) if cookie else ""

    @staticmethod
    def _extract_uid_from_cookie(cookie: str) -> int:
        """从 cookie 中提取 uid"""
        try:
            for item in cookie.split(";"):
                item = item.strip()
                if item.startswith("DedeUserID="):
                    return int(item.split("=")[1])
        except ValueError, IndexError:
            pass
        return 0

    @staticmethod
    def _extract_buvid_from_cookie(cookie: str) -> str:
        """从 cookie 中提取 buvid"""
        try:
            for item in cookie.split(";"):
                item = item.strip()
                if item.startswith("buvid3="):
                    return item.split("=", 1)[1]
        except IndexError:
            pass
        return ""

    def _get_headers(self) -> Dict[str, str]:
        """获取请求头"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Connection": "Upgrade",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    async def _ensure_buvid(self) -> None:
        """扫码登录 Cookie 可能缺少设备标识，获取 token 前补齐并保持一致。"""
        if self._buvid or not self.cookie:
            return

        async with self.session.get(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers=self._get_headers(),
            timeout=10,
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()

        buvid = (data.get("data") or {}).get("b_3")
        if (
            data.get("code") != 0
            or not isinstance(buvid, str)
            or not buvid.strip()
            or any(char in buvid for char in ";\r\n")
        ):
            raise ConnectionError(f"房间 {self.room_id} 获取弹幕 buvid 失败")

        parts = [
            item.strip()
            for item in self.cookie.split(";")
            if item.strip() and not item.strip().startswith("buvid3=")
        ]
        self.cookie = "; ".join([*parts, f"buvid3={buvid}"])
        self._buvid = buvid
        logger.debug("房间 {} 已补齐弹幕 buvid", self.room_id)

    async def start(self) -> None:
        """启动弹幕客户端"""
        if self._running:
            return

        self._running = True
        logger.info("正在启动房间 {} 的弹幕客户端...", self.room_id)
        logger.debug(
            "房间 {} Cookie已配置: {}, BUVID已配置: {}",
            self.room_id,
            bool(self.cookie),
            bool(self._buvid),
        )

        async def open_connection() -> None:
            await self._update_danmu_info()
            await self._connect()

        # 独立取消旧身份的握手，避免把逐个启动其他房间的任务一起取消。
        self._startup_task = asyncio.create_task(open_connection())
        try:
            await self._startup_task
            if not self._running:
                return
            logger.info("房间 {} 弹幕客户端已启动", self.room_id)
        except asyncio.CancelledError:
            if not self._running and not asyncio.current_task().cancelling():
                return
            raise
        except Exception as exc:
            # 由启动或热重载的调用方统一记录一次，避免重复输出握手异常链。
            self._running = False
            if isinstance(exc, _HandshakeFailure):
                raise
            raise _HandshakeFailure(f"弹幕握手异常: {type(exc).__name__}") from None
        finally:
            self._startup_task = None

    async def stop(self) -> None:
        """停止弹幕客户端"""
        if not self._running:
            return

        logger.info("正在停止房间 {} 的弹幕客户端...", self.room_id)
        self._running = False

        # 取消任务
        if self._startup_task and not self._startup_task.done():
            self._startup_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._startup_task

        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._heartbeat_task

        if self._message_task:
            self._message_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._message_task

        if self._reconnect_task:
            self._reconnect_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reconnect_task
            self._reconnect_task = None

        # 关闭 WebSocket
        if self._ws and not self._ws.closed:
            await self._ws.close()

        logger.info("房间 {} 弹幕客户端已停止", self.room_id)

    async def _update_danmu_info(self) -> None:
        """获取弹幕服务器信息（带 WBI 签名）"""
        try:
            await self._ensure_buvid()
        except Exception as exc:
            raise _HandshakeFailure(
                f"房间 {self.room_id} 获取弹幕 buvid 失败: {type(exc).__name__}"
            ) from None
        try:
            base_url = (
                "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo"
            )
            params = {
                "id": self.room_id,
                "type": 0,
            }
            headers = self._get_headers()
            if self.cookie:
                # token 接口由 SESSDATA 识别账号，附带 DedeUserID 可能触发 -352。
                headers["Cookie"] = "; ".join(
                    item.strip()
                    for item in self.cookie.split(";")
                    if item.strip() and not item.strip().startswith("DedeUserID=")
                )

            logger.debug("房间 {} 正在获取弹幕服务器信息...", self.room_id)

            # 使用 WBI 签名
            signed_query = await wbi.sign_params(self.session, params, self.cookie)

            if signed_query:
                url = f"{base_url}?{signed_query}"
                logger.debug("房间 {} 使用WBI签名请求", self.room_id)
            else:
                # 降级：不使用签名
                url = base_url
                logger.debug("房间 {} 无法获取WBI签名，尝试无签名请求", self.room_id)

            # 如果使用了签名，不再传 params（已经在 URL 中）
            if signed_query:
                async with self.session.get(url, headers=headers, timeout=10) as resp:
                    await self._handle_danmu_info_response(resp)
            else:
                async with self.session.get(
                    url, params=params, headers=headers, timeout=10
                ) as resp:
                    await self._handle_danmu_info_response(resp)

        except Exception as exc:
            self._log_info_fallback(type(exc).__name__)

    def _log_info_fallback(self, reason: str) -> None:
        hosts = self._danmu_info.get("host_list", DEFAULT_DANMU_INFO["host_list"])
        if hosts is DEFAULT_DANMU_INFO["host_list"]:
            source = "尝试默认服务器"
        elif hosts:
            source = "尝试缓存服务器"
        else:
            source = "没有可用服务器"
        self._warn_reconnect(
            "服务器信息", f"获取弹幕服务器信息失败（{reason}），{source}"
        )

    async def _handle_danmu_info_response(self, resp: aiohttp.ClientResponse) -> None:
        """处理弹幕服务器信息响应"""
        if resp.status != 200:
            self._log_info_fallback(f"HTTP {resp.status}")
            return

        data = await resp.json()
        code = data.get("code") if isinstance(data, dict) else None
        if type(code) is not int or code != 0:
            self._log_info_fallback(
                f"API code={code}" if type(code) is int else "响应无效"
            )
            return
        info = data.get("data")
        if not isinstance(info, dict):
            self._log_info_fallback("服务器信息无效")
            return

        token = info.get("token")
        if not isinstance(token, str) or not token.strip():
            self._log_info_fallback("弹幕凭据缺失或无效")
            return

        hosts = info.get("host_list")
        usable = (
            [item for item in hosts if _usable_danmu_host(item)]
            if isinstance(hosts, list)
            else []
        )
        if not usable:
            # 凭据有时效。只刷新凭据，保留同一客户端的服务器列表或沿用默认地址。
            self._danmu_info = {**self._danmu_info, "token": token}
            self._log_info_fallback("未返回可用服务器")
            return

        self._danmu_info = {**info, "host_list": usable}
        logger.debug(
            "房间 {} 获取弹幕服务器信息成功，服务器数量: {}",
            self.room_id,
            len(usable),
        )

    async def _connect(self) -> None:
        """连接 WebSocket，单个服务器失败仅用于诊断，整轮失败由调用方报告。"""
        host_list = self._danmu_info.get("host_list", DEFAULT_DANMU_INFO["host_list"])
        reason = "没有可用服务器"
        stage = "连接"
        for retry in range(len(host_list)):
            stage = "连接"
            try:
                host_info = host_list[self._host_index % len(host_list)]
                url = f"wss://{host_info['host']}:{host_info['wss_port']}/sub"
                self._ws = await self.session.ws_connect(
                    url, timeout=10, headers=self._get_headers(), heartbeat=30.0
                )
                stage = "发送认证"
                await self._send_auth()
                stage = "接收认证响应"
                msg = await self._ws.receive(timeout=10)
                if msg.type == aiohttp.WSMsgType.BINARY:
                    stage = "解码认证响应"
                    op, result = Frame.decode(msg.data)
                    if op != WS.OP_CONNECT_SUCCESS:
                        reason = f"非预期响应 op={op}"
                    else:
                        code = json.loads(result).get("code")
                        if type(code) is int and code == WS.AUTH_OK:
                            logger.debug(
                                "房间 {} 认证成功，启动心跳和消息循环", self.room_id
                            )
                            self._heartbeat_task = asyncio.create_task(
                                self._heartbeat_loop()
                            )
                            self._message_task = asyncio.create_task(
                                self._message_loop()
                            )
                            return
                        reason = (
                            f"认证失败 code={code}"
                            if type(code) is int
                            else "认证响应无效"
                        )
                elif msg.type == aiohttp.WSMsgType.CLOSED:
                    reason = "服务器关闭连接"
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    reason = f"WebSocket 错误 {type(msg.data).__name__}"
                else:
                    reason = "非预期响应类型"
            except Exception as exc:
                reason = f"{stage}异常 {type(exc).__name__}"

            logger.debug(
                "房间 {} 弹幕服务器第 {} 次尝试失败: {}",
                self.room_id,
                retry + 1,
                reason,
            )
            self._host_index += 1
            if self._ws:
                with suppress(Exception):
                    await self._ws.close()

        raise _HandshakeFailure(
            f"房间 {self.room_id} 无法连接到弹幕服务器（已尝试 {len(host_list)} 个服务器，{reason}）",
            stage="连接" if stage == "连接" else "认证",
        )

    async def _send_auth(self) -> None:
        """发送认证信息"""
        token = self._danmu_info.get("token", "")
        auth_data = {
            "uid": self._uid,
            "roomid": self.room_id,
            "protover": WS.BODY_PROTOCOL_VERSION_BROTLI,
            "buvid": self._buvid,
            "platform": "web",
            "type": 2,
            "key": token,
        }

        # 打印认证参数（隐藏敏感信息）
        logger.debug(
            "房间 {} 认证参数: buvid已配置={}, token已配置={}",
            self.room_id,
            bool(self._buvid),
            bool(token),
        )

        data = Frame.encode(WS.OP_USER_AUTHENTICATION, json.dumps(auth_data))
        logger.debug("房间 {} 发送认证数据，大小: {} bytes", self.room_id, len(data))
        await self._ws.send_bytes(data)

    async def _heartbeat_loop(self) -> None:
        """心跳循环"""
        heartbeat_data = Frame.encode(WS.OP_HEARTBEAT, "")

        while self._running:
            try:
                await self._ws.send_bytes(heartbeat_data)
                await asyncio.sleep(self.HEARTBEAT_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.schedule_reconnect(f"心跳发送失败: {type(e).__name__}")
                break

    async def _message_loop(self) -> None:
        """消息接收循环"""
        while self._running:
            try:
                msg = await self._ws.receive(timeout=self.HEARTBEAT_INTERVAL * 2)

                if msg.type == aiohttp.WSMsgType.BINARY:
                    await self._handle_message(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    self.schedule_reconnect("WebSocket 连接断开")
                    break

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.schedule_reconnect(f"消息接收异常: {type(e).__name__}")
                break

    async def _handle_message(self, data: bytes) -> None:
        """处理收到的消息"""
        try:
            op, msg = Frame.decode(data)

            if op == WS.OP_MESSAGE:
                for m in msg:
                    try:
                        msg_data = json.loads(m)
                        await self._dispatch_command(msg_data)
                    except json.JSONDecodeError:
                        pass
            elif op == WS.OP_HEARTBEAT_REPLY:
                # 心跳回复，包含在线人数
                pass

        except Exception as e:
            logger.debug("房间 {} 消息处理异常: {}", self.room_id, type(e).__name__)

    async def _dispatch_command(self, msg: dict) -> None:
        """分发命令"""
        cmd = msg.get("cmd", "")

        # 处理开播命令
        if cmd == DanmakuCommand.LIVE.value:
            logger.debug("房间 {} 收到开播信号 (LIVE)", self.room_id)
            if self.on_live:
                try:
                    await self.on_live()
                except Exception:
                    logger.opt(exception=True).error(
                        "房间 {} 开播回调执行失败", self.room_id
                    )

        # 处理关播命令
        elif cmd == DanmakuCommand.PREPARING.value:
            # round=1 表示轮播
            round_status = msg.get("round", 0)
            logger.debug(
                "房间 {} 收到关播信号 (PREPARING, round={})",
                self.room_id,
                round_status,
            )
            if self.on_preparing:
                try:
                    await self.on_preparing(round_status)
                except Exception:
                    logger.opt(exception=True).error(
                        "房间 {} 关播回调执行失败", self.room_id
                    )

        # 处理房间信息变更
        elif cmd == DanmakuCommand.ROOM_CHANGE.value:
            logger.debug("房间 {} 收到房间信息变更信号", self.room_id)
            if self.on_room_change:
                try:
                    await self.on_room_change(msg.get("data", {}))
                except Exception:
                    logger.opt(exception=True).error(
                        "房间 {} 房间变更回调执行失败", self.room_id
                    )

    def schedule_reconnect(self, reason: str = "WebSocket 连接断开") -> None:
        """调度重连；若已有未完成的重连任务则忽略。"""
        if not self._running:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect())
        logger.warning("房间 {} {}，已安排弹幕重连", self.room_id, reason)

    def _warn_reconnect(self, stage: str, reason: str) -> None:
        # 首次启动同样会走服务器信息回退，只有重连期间才需要按阶段汇总。
        if self._reconnect_warnings is None:
            logger.warning("房间 {} {}", self.room_id, reason)
            return
        count, last = self._reconnect_warnings.get(stage, (0, 0.0))
        count += 1
        now = monotonic()
        if count == 1 or now - last >= RECONNECT_WARNING_INTERVAL:
            last = now
            logger.warning(
                "房间 {} 弹幕重连，{}阶段累计失败 {} 次，最近原因: {}",
                self.room_id,
                stage,
                count,
                reason,
            )
        else:
            logger.debug("房间 {} 弹幕重连，{}阶段: {}", self.room_id, stage, reason)
        self._reconnect_warnings[stage] = count, last

    async def _cancel_io_tasks(self) -> None:
        """取消心跳与消息接收任务。"""
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None

        if self._message_task:
            self._message_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._message_task
            self._message_task = None

    async def _reconnect(self) -> None:
        """重新连接"""
        if not self._running:
            return

        delay = RECONNECT_BASE_DELAY
        attempts = 0
        self._reconnect_warnings = {}
        try:
            while self._running:
                logger.debug("房间 {} 正在重新连接...", self.room_id)

                await self._cancel_io_tasks()

                if self._ws and not self._ws.closed:
                    with suppress(Exception):
                        await self._ws.close()

                await asyncio.sleep(delay)
                if not self._running:
                    break

                attempts += 1
                stage = "刷新凭据"
                try:
                    # token 有时效；沿用 start() 时取到的旧 token 会让认证永久失败。
                    await self._update_danmu_info()
                    stage = "连接"
                    await self._connect()
                except Exception as e:
                    if not self._running:
                        break
                    if isinstance(e, _HandshakeFailure):
                        self._warn_reconnect(e.stage or stage, str(e))
                    else:
                        self._warn_reconnect(stage, type(e).__name__)
                    delay = min(
                        max(delay * 2, RECONNECT_FAILURE_DELAY), RECONNECT_MAX_DELAY
                    )
                else:
                    if self._running and not asyncio.current_task().cancelling():
                        logger.info(
                            "房间 {} 弹幕连接已恢复，共尝试 {} 次",
                            self.room_id,
                            attempts,
                        )
                    break
        finally:
            self._reconnect_warnings = None
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None
