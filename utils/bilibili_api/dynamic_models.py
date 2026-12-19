"""
动态数据模型
定义动态相关的核心数据结构
"""

from datetime import datetime, timedelta, timezone
from typing import List


class DynamicItem:
    """动态项数据类"""

    # 与 dynamic_api._map_dynamic_type 一致：DYNAMIC_TYPE_ARTICLE → 64
    TYPE_ARTICLE = 64

    def __init__(
        self,
        dynamic_id: int,
        uid: int,
        name: str,
        timestamp: int | float | str,
        dynamic_type: int,
        title: str = "",
        content: str = "",
        body_text: str = "",
        images: List[str] = None,
        author_type: str = "",
        is_pinned: bool = False,
        live_room_id: int | None = None,
        avatar: str = "",
        forward_text: str = "",
        stats: dict[str, int] | None = None,
        timestamp_reliable: bool = True,
    ):
        self.forward_text = forward_text
        self.avatar = avatar
        self.stats = stats or {}
        self.id = dynamic_id
        self.uid = uid
        self.name = name
        self.timestamp = int(timestamp) if isinstance(timestamp, str) else timestamp
        self.timestamp_reliable = bool(timestamp_reliable)
        self.type = dynamic_type
        self.title = title
        self.content = content
        self.body_text = body_text
        self.images = images or []
        self.author_type = author_type  # 作者类型
        self.is_pinned = is_pinned  # 是否为置顶动态
        self.live_room_id = live_room_id
        self.url = f"https://t.bilibili.com/{dynamic_id}"

    def to_snapshot_dict(self) -> dict:
        """Serialize dynamic fields needed for deferred screenshot/card or fallback send."""
        return {
            "id": self.id,
            "uid": self.uid,
            "name": self.name,
            "timestamp": self.timestamp,
            "timestamp_reliable": self.timestamp_reliable,
            "type": self.type,
            "title": self.title,
            "content": self.content,
            "body_text": self.body_text,
            "images": list(self.images),
            "author_type": self.author_type,
            "is_pinned": self.is_pinned,
            "live_room_id": self.live_room_id,
            "avatar": self.avatar,
            "forward_text": self.forward_text,
            "stats": dict(self.stats),
            "url": self.url,
        }

    @classmethod
    def from_snapshot_dict(cls, data: dict) -> "DynamicItem":
        """Reconstruct a DynamicItem from a persisted push queue snapshot."""
        item = cls(
            dynamic_id=int(data["id"]),
            uid=int(data.get("uid", 0)),
            name=str(data.get("name", "")),
            timestamp=data.get("timestamp", 0),
            dynamic_type=int(data.get("type", 0)),
            title=str(data.get("title", "")),
            content=str(data.get("content", "")),
            body_text=str(data.get("body_text", "")),
            images=list(data.get("images") or []),
            author_type=str(data.get("author_type", "")),
            is_pinned=bool(data.get("is_pinned", False)),
            live_room_id=data.get("live_room_id"),
            avatar=str(data.get("avatar", "")),
            forward_text=str(data.get("forward_text", "")),
            stats=dict(data.get("stats") or {}),
            timestamp_reliable=bool(data.get("timestamp_reliable", True)),
        )
        if data.get("url"):
            item.url = str(data["url"])
        return item

    @property
    def is_article(self) -> bool:
        """是否为专栏（DYNAMIC_TYPE_ARTICLE）。"""
        return self.type == self.TYPE_ARTICLE

    def format_beijing_time(self) -> str:
        """格式化北京时间为字符串"""
        if not self.timestamp_reliable:
            return "发布时间未知"
        beijing_time = datetime.fromtimestamp(
            self.timestamp, timezone(timedelta(hours=8))
        )
        # 格式化为易读的字符串
        return beijing_time.strftime("%Y-%m-%d %H:%M:%S")

    def get_type_description(self) -> str:
        """获取动态类型描述"""
        # 如果是转发动态且内容已经包含转发信息，直接使用内容
        if self.type == 1 and self.content and self.content.startswith("转发了"):
            return self.content

        type_msg = {
            0: "发布了新动态",
            1: "转发了动态",
            2: "发布了新动态",
            4: "发布了新文字动态",
            8: "发布了新投稿视频",
            16: "发布了直播",
            32: "发布了新音频",
            64: "发布了新专栏",
            256: "发布了新音频",
            512: "发布了新番剧",
            1024: "发布了新影视",
            2048: "发布了新剧集",
        }
        return type_msg.get(self.type, "发布了新动态")
