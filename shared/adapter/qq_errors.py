"""QQ 官方发消息错误码。文档列出的码只记一条日志，不打堆栈。

级别：info 是平台正常拒绝（权限、过期、禁言、去重）；warning 是内容、配置或可稍后重试的失败。
"""

from __future__ import annotations

from nonebot.adapters.qq.exception import ApiNotAvailable
from nonebot.log import logger

# 群聊与单聊共用同一套级别。两边都有的码只登记一次。
# https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html
# https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html
_INFO = {
    304064: "订阅消息未授权",
    304103: "消息 ID 已过期",
    40034005: "回复消息已过期",
    40034026: "事件 ID 已过期",
    40034027: "该事件不支持回复",
    40034105: "主动消息无权限",
    40034122: "召回消息已达区间上限",
    40034128: "被动回复时间或次数超限",
    40054002: "机器人被禁言",
    40054004: "无好友关系",
    40054005: "消息被去重",
    40054010: "不允许发送 URL",
    40054013: "用户拒收消息",
}
_WARNING = {
    50059: "输入类型错误",
    22006: "消息类型与内容不匹配",
    304004: "无 ARK 模板权限",
    304036: "无 Markdown 模板权限",
    304061: "消息内容无效",
    304062: "订阅按钮数量达到上限",
    304080: "文件信息无效",
    305007: "键盘样式参数错误",
    340067: "获取机器人信息失败",
    340069: "消息类型无效",
    40034004: "富媒体转存失败",
    40034006: "消息内容违规",
    40034008: "Markdown 参数有空值",
    40034009: "Markdown 参数有换行符",
    40034010: "模板参数含有 Markdown 语法",
    40034011: "无效的 Markdown 内容",
    40034024: "msg_id 无效或越权",
    40034025: "event_id 无效",
    40034029: "内联键盘超限",
    40034100: "主动消息超过频控",
    40034101: "机器人不是群成员",
    40034106: "消息不支持该指令类型",
    40034108: "指令参数超长",
    40034109: "指令参数解析失败",
    40034123: "不支持召回消息",
    40034124: "Markdown 参数错误",
    40034127: "无 Markdown 模板权限",
    40054003: "机器人不是群成员",
    40054006: "验证好友关系失败",
    40054007: "消息长度超限",
    40054016: "机器人已下线",
    40054018: "消息过长或异常",
    50055001: "消息发送异常，可稍后重试",
    50055002: "消息发送异常，可稍后重试",
    50055006: "ARK 消息发送异常，可稍后重试",
}

# 当前通知的权限、关系、内容或参数拒绝，原样重试无法解决。
# 独立于日志级别；频控、离线、转存/服务端异常及未知码仍可重试。
_TERMINAL = {
    50059,
    22006,
    304004,
    304036,
    304061,
    304062,
    304064,
    304103,
    305007,
    340069,
    40034005,
    40034006,
    40034008,
    40034009,
    40034010,
    40034011,
    40034024,
    40034025,
    40034026,
    40034027,
    40034029,
    40034101,
    40034105,
    40034106,
    40034108,
    40034109,
    40034122,
    40034123,
    40034124,
    40034127,
    40034128,
    40054002,
    40054003,
    40054004,
    40054005,
    40054007,
    40054010,
    40054013,
    40054018,
}


class LoggedQQApiError(Exception):
    """文档中的官方接口错误。日志已经记过，调用方不要再打堆栈。"""

    def __init__(
        self, code: int | None, message: str = "", *, status_code: int | None = None
    ):
        self.code = code
        self.status_code = status_code
        # 兼容旧调用的 message 参数，但异常和旧监控的持久化错误文本都不能带平台原文。
        self.api_message = self._safe_message()
        # 旧监控根据首个数字决定是否停止重试。频控不能误报为正文中的终止码。
        super().__init__(f"{status_code or code} {self.api_message}")

    def _safe_message(self) -> str:
        if self.status_code in (401, 429):
            reason = (
                "官方 QQ 频控"
                if self.status_code == 429
                else _WARNING.get(self.code, "官方 QQ 鉴权失败")
            )
            return reason + (f"（业务码 {self.code}）" if self.code is not None else "")
        return _INFO.get(self.code) or _WARNING.get(self.code) or "官方 QQ 消息发送失败"


class QQPreparationThrottledError(LoggedQQApiError):
    """鉴权或上传受限。这些接口的混合业务码不能证明正文被去重或拒收。"""

    def _safe_message(self) -> str:
        return "官方 QQ 鉴权或上传频控"


class QQDeliveryUncertainError(RuntimeError):
    """旧监控只保留错误文本。明确区分未知结果与成功，并阻止自动重放。"""

    message = "官方 QQ 送达待核实，已停止自动重试"

    def __init__(self, code: int | None = None):
        self.code = code
        prefix = f"{code} " if code in _TERMINAL else ""
        super().__init__(prefix + self.message)


def qq_api_code(exc: object) -> int | None:
    # QQ SDK 对非对象 JSON 也会尝试调用 body.get()。
    body = exc if isinstance(exc, dict) else getattr(exc, "body", None)
    if body is not None and not isinstance(body, dict):
        return None
    code = getattr(exc, "code", None)
    if code is None and body is not None:
        code = body.get("code")
    if type(code) is int:
        return code
    if isinstance(code, str) and len(code) <= 10 and code.isdecimal():
        return int(code)
    return None


def is_terminal_qq_code(code: int | None) -> bool:
    return code in _TERMINAL


def can_switch_qq_account(code: int | None) -> bool:
    """权限或关系仅对当前账号失效时允许切换，拒收、去重和内容限制不能靠换号处理。"""
    return code in {
        304004,
        304036,
        40034101,
        40034105,
        40034127,
        40054002,
        40054003,
        40054004,
    }


def is_qq_throttled(exc: BaseException) -> bool:
    if isinstance(exc, QQPreparationThrottledError):
        return True
    code = qq_api_code(exc)
    # 即使 HTTP 同时报告频控，明确的去重和拒收也不再重发。
    return code == 40034100 or (
        getattr(exc, "status_code", None) == 429 and code not in {40054005, 40054013}
    )


def has_qq_message_id(receipt: object) -> bool:
    mid = (
        receipt.get("id") if isinstance(receipt, dict) else getattr(receipt, "id", None)
    )
    return isinstance(mid, str) and bool(mid.strip())


def is_qq_send_rejection(exc: BaseException) -> bool:
    """仅明确拒绝消息的回执允许解除在途登记。网关错误即使带业务码也待核实。"""
    if isinstance(exc, (QQDeliveryUncertainError, QQPreparationThrottledError)):
        return False
    if has_qq_message_id(getattr(exc, "body", None)) or has_qq_message_id(exc):
        return False
    if isinstance(exc, ApiNotAvailable):
        # SDK 会把 404 和 405 转成不带 HTTP 状态的异常。
        return True
    status = getattr(exc, "status_code", None)
    if status is not None:
        return status in {400, 401, 403, 404, 405, 413, 415, 422, 429}
    # 自定义协议实现可能只提供 QQ 业务码。
    code = qq_api_code(exc)
    return code in _TERMINAL or code in {304080, 40034004, 40034100, 40054016}


def is_terminal_qq_error_text(error: str | None) -> bool:
    """判断当前通知是否应终止重试，不按日志级别推断。"""
    if error == QQDeliveryUncertainError.message:
        return True
    try:
        code = int((error or "").split(maxsplit=1)[0])
    except ValueError, IndexError:
        return False
    return is_terminal_qq_code(code)


def note_qq_api_error(exc: BaseException, *, target: str) -> LoggedQQApiError | None:
    if isinstance(exc, LoggedQQApiError):
        return exc
    code = qq_api_code(exc)
    status = getattr(exc, "status_code", None)
    if (status == 429 and is_qq_throttled(exc)) or (
        status == 401 and not is_terminal_qq_code(code)
    ):
        noted = LoggedQQApiError(code, status_code=status)
        logger.warning(
            "官方消息未发出 {}：HTTP {}，{}", target, status, noted.api_message
        )
        return noted
    if code not in _INFO and code not in _WARNING:
        return None
    noted = LoggedQQApiError(code)
    log = logger.info if code in _INFO else logger.warning
    log("官方消息未发出 {}：{}（{}）", target, noted.api_message, code)
    return noted
