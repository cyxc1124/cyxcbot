"""
B站直播监控数据模型
提供监控专用的状态类
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Literal, Optional
from uuid import uuid4

from shared.notify.delivery import PendingDelivery
from utils.bilibili_api import LiveStatus, RoomInfo, UserInfo

SessionDecision = Literal["same", "new", "ended", "stale", "unknown"]


def assess_session(
    room: Optional[RoomInfo],
    *,
    was_live: bool,
    known_start: int,
    observed_at: int = 0,
    epoch_changed: bool = False,
    has_receipts: bool = False,
) -> SessionDecision:
    """迟到结果只有能证明更新的开播时间时才允许推进场次。"""
    if room is None or room.live_status not in (
        LiveStatus.LIVE,
        LiveStatus.PREPARING,
        LiveStatus.ROUND,
    ):
        return "unknown"
    live = room.live_status == LiveStatus.LIVE
    start = int(room.live_start_time or 0)
    if start > 0 and known_start > 0 and start < known_start:
        return "stale"
    if (
        live
        and start > (known_start or observed_at)
        and (known_start or observed_at or not was_live)
    ):
        return "new"
    if epoch_changed:
        return "stale"
    if not live:
        return "ended"
    if start <= 0:
        return "unknown" if was_live or has_receipts else "new"
    if was_live and not (known_start or observed_at) and has_receipts:
        return "unknown"
    if not was_live:
        return "stale"
    return "same"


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
    # 观测代数：状态变迁 confirm 时递增，用于丢弃并发路径上的过期 API 快照
    observation_epoch: int = 0
    # 只保留最近一次已确认的直播快照，避免被滞后的离线结果替换。
    last_live_room_info: Optional[RoomInfo] = None
    last_live_user_info: Optional[UserInfo] = None
    # 是否已从 DB 恢复过历史状态（用于区分首次订阅与重启/断线恢复）
    has_persisted_state: bool = False
    # 当前/最近直播场次标识与已送达台账
    session_id: str = ""
    # 零时间场次后补的真实开播时间不得晚于首次观测。
    session_observed_at: int = 0
    # 仅在本次进程有效。重启发现下播时一律待人工决定。
    live_epochs: dict[str, int] | None = None
    start_delivered_groups: List[str] = field(default_factory=list)
    start_delivered_users: List[str] = field(default_factory=list)
    end_delivered_groups: List[str] = field(default_factory=list)
    end_delivered_users: List[str] = field(default_factory=list)
    start_delivery_recorded: bool = False
    recovery_status: Optional[str] = None
    # 首次观察到当前场次下播的 Unix 时间戳，供下播重试判定离线积压边界
    end_observed_at: int = 0

    def make_session_id(self, start_time: int) -> str:
        return f"{self.room_id}:{int(start_time or 0)}"

    def begin_session(
        self, start_time: int, *, session_id: Optional[str] = None
    ) -> str:
        """进入一场新的直播场次时重置本场送达台账；同场次重复调用保持原台账。"""
        if session_id is not None:
            sid = session_id
        elif int(start_time or 0) > 0:
            sid = self.make_session_id(start_time)
        else:
            sid = f"{self.room_id}:0:{uuid4().hex[:8]}"
        if sid != self.session_id:
            self.clear_pending_start()
            self.clear_pending_end()
            if self.previous_status == LiveStatus.LIVE:
                # LIVE → LIVE 的换场在同步状态前就更新了起点，同样要撤销在途旧观测。
                self.observation_epoch += 1
            self.session_id = sid
            self.start_time = int(start_time or 0)
            self.session_observed_at = 0
            self.live_epochs = None
            self.start_delivered_groups = []
            self.start_delivered_users = []
            self.end_delivered_groups = []
            self.end_delivered_users = []
        self.start_delivery_recorded = True
        return sid

    def record_start_delivered(self, target_type: str, target_id: str) -> None:
        self.start_delivery_recorded = True
        bucket = (
            self.start_delivered_groups
            if target_type == "group"
            else self.start_delivered_users
        )
        if target_id not in bucket:
            bucket.append(target_id)

    def record_end_delivered(self, target_type: str, target_id: str) -> None:
        bucket = (
            self.end_delivered_groups
            if target_type == "group"
            else self.end_delivered_users
        )
        if target_id not in bucket:
            bucket.append(target_id)

    def clear_pending_start(self) -> None:
        self.pending_start = False
        self.pending_start_groups = []
        self.pending_start_users = []
        self.pending_start_delivery = None

    def clear_pending_end(self) -> None:
        self.pending_end = False
        self.pending_end_groups = []
        self.pending_end_users = []
        self.pending_end_delivery = None
        self.end_observed_at = 0

    @property
    def known_start(self) -> int:
        _, _, suffix = self.session_id.partition(":")
        return max(
            self.start_time,
            int(suffix) if suffix.isdigit() else 0,
            int(getattr(self.last_live_room_info, "live_start_time", 0) or 0),
        )

    def assess(self, room: Optional[RoomInfo], epoch: int) -> SessionDecision:
        return assess_session(
            room,
            was_live=self.previous_status == LiveStatus.LIVE,
            known_start=self.known_start,
            observed_at=self.session_observed_at,
            epoch_changed=epoch != self.observation_epoch,
            has_receipts=bool(
                self.start_delivered_groups or self.start_delivered_users
            ),
        )

    def detect_status_change(
        self, new_room_info: RoomInfo
    ) -> tuple[bool, bool, LiveStatus, int]:
        decision = self.assess(new_room_info, self.observation_epoch)
        if decision in ("unknown", "stale"):
            return False, False, self.previous_status, self.start_time
        return (
            decision == "new",
            decision == "ended" and self.previous_status == LiveStatus.LIVE,
            new_room_info.live_status,
            new_room_info.live_start_time if decision == "new" else self.start_time,
        )

    def sync_observed_status(
        self,
        new_room_info: RoomInfo,
        new_status: LiveStatus,
        *,
        new_user_info: Optional[UserInfo] = None,
        start_time: Optional[int] = None,
    ) -> None:
        """同步房间观测状态，与通知投递结果解耦。"""
        if self.previous_status != new_status or (
            new_status == LiveStatus.LIVE
            and start_time is not None
            and self.start_time != start_time
        ):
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
