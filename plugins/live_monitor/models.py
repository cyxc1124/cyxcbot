"""
B站直播监控数据模型
提供监控专用的状态类
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Callable, List, Optional

from shared.notify.delivery import PendingDelivery
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo

if TYPE_CHECKING:
    from .state_store import LiveHandoff

type HandoffFactory = Callable[[str, str, str, Callable[[], bool]], "LiveHandoff"]


@dataclass
class LiveRoomState:
    """直播间状态（用于监控）"""

    room_id: int
    room_info: Optional[RoomInfo] = None
    user_info: Optional[UserInfo] = None
    previous_status: LiveStatus = LiveStatus.PREPARING
    start_time: int = 0  # 记录的开播时间戳
    pending_start: bool = False
    pending_end: bool = False
    pending_start_groups: List[str] = field(default_factory=list)
    pending_start_users: List[str] = field(default_factory=list)
    pending_end_groups: List[str] = field(default_factory=list)
    pending_end_users: List[str] = field(default_factory=list)
    pending_start_delivery: Optional[PendingDelivery] = None
    pending_end_delivery: Optional[PendingDelivery] = None
    pending_start_observed_at: float | None = None
    pending_end_observed_at: float | None = None
    # 观测代数：状态变迁 confirm 时递增，用于丢弃并发路径上的过期 API 快照
    observation_epoch: int = 0
    # 最近一次开播快照，供离线后补发 pending start 使用
    last_live_room_info: Optional[RoomInfo] = None
    last_live_user_info: Optional[UserInfo] = None

    # 交接复核使用保存本场快照的状态库和场次编号。
    handoff_factory: HandoffFactory | None = field(
        default=None, repr=False, compare=False
    )

    def clear_pending_start(self) -> None:
        self.pending_start = False
        self.pending_start_groups = []
        self.pending_start_users = []
        self.pending_start_delivery = None
        self.pending_start_observed_at = None

    def clear_pending_end(self) -> None:
        self.pending_end = False
        self.pending_end_groups = []
        self.pending_end_users = []
        self.pending_end_delivery = None
        self.pending_end_observed_at = None

    def is_newer_live_stream(self, room_info: RoomInfo) -> bool:
        """判断 room_info 是否为比最近结束场次更新的一场开播。"""
        snap_start = int(getattr(room_info, "live_start_time", 0) or 0)
        if snap_start <= 0:
            return False
        prior = int(self.start_time or 0)
        if self.last_live_room_info is not None:
            prior = max(
                prior,
                int(getattr(self.last_live_room_info, "live_start_time", 0) or 0),
            )
        return snap_start > prior

    def detect_status_change(
        self, new_room_info: RoomInfo
    ) -> tuple[bool, bool, LiveStatus, int]:
        """
        检测状态变化，不修改 previous_status。
        返回: (是否开播, 是否关播, 新状态, 开播时间戳)
        """
        is_live_began = False
        is_live_ended = False

        old_status = self.previous_status
        new_status = new_room_info.live_status
        start_time = self.start_time

        if old_status != LiveStatus.LIVE and new_status == LiveStatus.LIVE:
            is_live_began = True
            start_time = new_room_info.live_start_time or int(
                datetime.now().timestamp()
            )
        elif old_status == LiveStatus.LIVE and new_status != LiveStatus.LIVE:
            is_live_ended = True

        return is_live_began, is_live_ended, new_status, start_time

    def sync_observed_status(
        self,
        new_room_info: RoomInfo,
        new_status: LiveStatus,
        *,
        new_user_info: Optional[UserInfo] = None,
        start_time: Optional[int] = None,
    ) -> None:
        """同步房间观测状态，与通知投递结果解耦。"""
        if self.previous_status != new_status:
            self.observation_epoch += 1
        self.previous_status = new_status
        self.room_info = new_room_info
        if new_user_info:
            self.user_info = new_user_info
        if start_time is not None:
            self.start_time = start_time
        if new_status == LiveStatus.LIVE:
            self.last_live_room_info = new_room_info
            self.last_live_user_info = new_user_info or self.user_info

    def update_status(
        self, new_room_info: RoomInfo, new_user_info: Optional[UserInfo] = None
    ) -> tuple[bool, bool]:
        """
        更新状态并返回状态变化
        返回: (是否开播, 是否关播)
        """
        is_live_began, is_live_ended, new_status, start_time = (
            self.detect_status_change(new_room_info)
        )
        self.sync_observed_status(
            new_room_info,
            new_status,
            new_user_info=new_user_info,
            start_time=start_time if is_live_began else None,
        )
        return is_live_began, is_live_ended

    def get_duration_seconds(self) -> int:
        """获取直播时长（秒）"""
        if self.start_time > 0:
            return int(datetime.now().timestamp()) - self.start_time
        return 0

    def format_duration(self) -> str:
        """格式化直播时长"""
        seconds = self.get_duration_seconds()
        if seconds <= 0:
            return ""

        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60

        if hours > 0:
            return f"{hours}小时{minutes}分钟{secs}秒"
        elif minutes > 0:
            return f"{minutes}分钟{secs}秒"
        else:
            return f"{secs}秒"
