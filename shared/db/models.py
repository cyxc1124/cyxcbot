"""Shared database models for cyxcbot Web Admin."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, query_expression, relationship

from .base import Model
from .defaults import utcnow


class User(Model):
    """Local admin user."""

    __tablename__ = "shared_db_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


SETUP_COMPLETED_KEY = "__setup_completed__"


class SystemSetting(Model):
    """Key-value system settings stored in DB."""

    __tablename__ = "shared_db_systemsetting"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class DynamicTarget(Model):
    """UP主 dynamic monitor target."""

    __tablename__ = "shared_db_dynamictarget"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uid: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    at_all: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    groups: Mapped[list["DynamicTargetGroup"]] = relationship(
        back_populates="target", cascade="all, delete-orphan"
    )
    users: Mapped[list["DynamicTargetUser"]] = relationship(
        back_populates="target", cascade="all, delete-orphan"
    )


class DynamicTargetGroup(Model):
    """Group mapping for a dynamic target."""

    __tablename__ = "shared_db_dynamictargetgroup"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dynamic_target_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_dynamictarget.id", ondelete="CASCADE"), nullable=False
    )
    group_id: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped["DynamicTarget"] = relationship(back_populates="groups")

    __table_args__ = (
        UniqueConstraint(
            "dynamic_target_id", "group_id", name="uq_dynamic_target_group"
        ),
    )


class DynamicTargetUser(Model):
    """Friend mapping for a dynamic target."""

    __tablename__ = "shared_db_dynamictargetuser"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dynamic_target_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_dynamictarget.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped["DynamicTarget"] = relationship(back_populates="users")

    __table_args__ = (
        UniqueConstraint("dynamic_target_id", "user_id", name="uq_dynamic_target_user"),
    )


class LiveTarget(Model):
    """Bilibili live room monitor target."""

    __tablename__ = "shared_db_livetarget"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    at_all: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    groups: Mapped[list["LiveTargetGroup"]] = relationship(
        back_populates="target", cascade="all, delete-orphan"
    )
    users: Mapped[list["LiveTargetUser"]] = relationship(
        back_populates="target", cascade="all, delete-orphan"
    )


class LiveTargetGroup(Model):
    """Group mapping for a live target."""

    __tablename__ = "shared_db_livetargetgroup"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    live_target_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_livetarget.id", ondelete="CASCADE"), nullable=False
    )
    group_id: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped["LiveTarget"] = relationship(back_populates="groups")

    __table_args__ = (
        UniqueConstraint("live_target_id", "group_id", name="uq_live_target_group"),
    )


class LiveTargetUser(Model):
    """Friend mapping for a live target."""

    __tablename__ = "shared_db_livetargetuser"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    live_target_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_livetarget.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped["LiveTarget"] = relationship(back_populates="users")

    __table_args__ = (
        UniqueConstraint("live_target_id", "user_id", name="uq_live_target_user"),
    )


class DynamicMonitorState(Model):
    """Persisted runtime state for dynamic monitor per UID."""

    __tablename__ = "shared_db_dynamicmonitorstate"

    uid: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_dynamic_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), default=0, nullable=False
    )
    initialized: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pin_origins: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True))
    pinned_queue_item_id: Mapped[Optional[int]] = mapped_column(Integer)
    pinned_dynamic_id: Mapped[Optional[int]] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), nullable=True
    )
    pending_deliveries: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class LiveMonitorState(Model):
    """Persisted runtime state for live monitor per room."""

    __tablename__ = "shared_db_livemonitorstate"

    room_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    previous_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    start_time: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    streamer_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    pending_notifications: Mapped[str] = mapped_column(
        Text, default="{}", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class XTarget(Model):
    """X (Twitter) monitor target."""

    __tablename__ = "shared_db_xtarget"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    user_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    at_all: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    groups: Mapped[list["XTargetGroup"]] = relationship(
        back_populates="target", cascade="all, delete-orphan"
    )
    users: Mapped[list["XTargetUser"]] = relationship(
        back_populates="target", cascade="all, delete-orphan"
    )


class XTargetGroup(Model):
    """Group mapping for an X target."""

    __tablename__ = "shared_db_xtargetgroup"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    x_target_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_xtarget.id", ondelete="CASCADE"), nullable=False
    )
    group_id: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped["XTarget"] = relationship(back_populates="groups")

    __table_args__ = (
        UniqueConstraint("x_target_id", "group_id", name="uq_x_target_group"),
    )


class XTargetUser(Model):
    """Friend mapping for an X target."""

    __tablename__ = "shared_db_xtargetuser"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    x_target_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_xtarget.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped["XTarget"] = relationship(back_populates="users")

    __table_args__ = (
        UniqueConstraint("x_target_id", "user_id", name="uq_x_target_user"),
    )


class DynamicTimelineCapture(Model):
    """Durable snapshots from an incomplete Bilibili timeline scan."""

    __tablename__ = "shared_db_dynamictimelinecapture"

    uid: Mapped[str] = mapped_column(String(32), primary_key=True)
    dynamic_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)


class XTimelineCapture(Model):
    """A page already fetched before the rest of the timeline has been collected."""

    __tablename__ = "shared_db_xtimelinecapture"

    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    tweet_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)


class XMonitorState(Model):
    """Persisted runtime state for X monitor per username."""

    __tablename__ = "shared_db_xmonitorstate"

    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_tweet_id: Mapped[str] = mapped_column(String(32), default="0", nullable=False)
    initialized: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 部分投递失败时保留待重试目标（tweet_id#fingerprint），重启后避免对已成功目标重复推送
    pending_tweet_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    pending_group_ids: Mapped[str] = mapped_column(Text, default="", nullable=False)
    pending_user_ids: Mapped[str] = mapped_column(Text, default="", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class LinkParserGroupPolicy(Model):
    """Per-group override for Bilibili link parser."""

    __tablename__ = "shared_db_linkparsergrouppolicy"

    group_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    video_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    live_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    dynamic_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    send_video_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class LinkParserUserPolicy(Model):
    """Per-user override for Bilibili link parser."""

    __tablename__ = "shared_db_linkparseruserpolicy"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    video_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    live_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    dynamic_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    send_video_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class DouyinLinkParserGroupPolicy(Model):
    """Per-group override for Douyin link parser."""

    __tablename__ = "shared_db_douyinlinkparsergrouppolicy"

    group_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class DouyinLinkParserUserPolicy(Model):
    """Per-user override for Douyin link parser."""

    __tablename__ = "shared_db_douyinlinkparseruserpolicy"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class XLinkParserGroupPolicy(Model):
    """Per-group override for X link parser."""

    __tablename__ = "shared_db_xlinkparsergrouppolicy"

    group_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class XLinkParserUserPolicy(Model):
    """Per-user override for X link parser."""

    __tablename__ = "shared_db_xlinkparseruserpolicy"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustRconBinding(Model):
    """Rust game server RCON endpoint bound to a chat trigger alias."""

    __tablename__ = "shared_db_rustrconbinding"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    alias: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=28016)
    password_encrypted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    allowed_users: Mapped[list["RustRconBindingAllowedUser"]] = relationship(
        back_populates="binding", cascade="all, delete-orphan"
    )
    custom_commands: Mapped[list["RustRconCustomCommand"]] = relationship(
        back_populates="binding", cascade="all, delete-orphan"
    )


class RustRconBindingAllowedUser(Model):
    """QQ users allowed to trigger a Rust RCON binding."""

    __tablename__ = "shared_db_rustrconbindingalloweduser"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    binding_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_rustrconbinding.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(String(32), nullable=False)

    binding: Mapped["RustRconBinding"] = relationship(back_populates="allowed_users")

    __table_args__ = (
        UniqueConstraint("binding_id", "user_id", name="uq_rust_rcon_binding_user"),
    )


class RustRconCustomCommand(Model):
    """Admin-defined chat shortcut that expands to an RCON command template."""

    __tablename__ = "shared_db_rustrconcustomcommand"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    template: Mapped[str] = mapped_column(String(512), nullable=False)
    binding_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_rustrconbinding.id", ondelete="CASCADE"),
        nullable=False,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    binding: Mapped["RustRconBinding"] = relationship(back_populates="custom_commands")
    allowed_users: Mapped[list["RustRconCustomCommandAllowedUser"]] = relationship(
        back_populates="command", cascade="all, delete-orphan"
    )


class RustRconCustomCommandAllowedUser(Model):
    """QQ users allowed to trigger a Rust RCON custom command."""

    __tablename__ = "shared_db_rustrconcustomcommandalloweduser"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    command_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_rustrconcustomcommand.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(String(32), nullable=False)

    command: Mapped["RustRconCustomCommand"] = relationship(
        back_populates="allowed_users"
    )

    __table_args__ = (
        UniqueConstraint(
            "command_id", "user_id", name="uq_rust_rcon_custom_command_user"
        ),
    )


class RustRconGroupPolicy(Model):
    """Per-group override for Rust RCON commands."""

    __tablename__ = "shared_db_rustrcongrouppolicy"

    group_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustRconUserPolicy(Model):
    """Per-user override for Rust RCON commands."""

    __tablename__ = "shared_db_rustrconuserpolicy"

    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustSteamBinding(Model):
    """QQ user to SteamID64 binding for Rust community features."""

    __tablename__ = "shared_db_ruststeambinding"

    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    steam_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustPlayerPoints(Model):
    """Per-group points balance for a QQ user."""

    __tablename__ = "shared_db_rustplayerpoints"

    group_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustShopItem(Model):
    """Redeemable shop item for Rust player points."""

    __tablename__ = "shared_db_rustshopitem"
    __table_args__ = (
        Index(
            "uq_rust_shop_enabled_name",
            "name",
            unique=True,
            postgresql_where=text("enabled IS TRUE"),
            sqlite_where=text("enabled = 1"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    item_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    points_cost: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustShopRedemption(Model):
    """One delivery decision per OneBot message, independent of mutable bindings."""

    __tablename__ = "shared_db_rustshopredemption"

    bot_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    steam_id: Mapped[str] = mapped_column(String(20), nullable=False)
    binding_id: Mapped[int] = mapped_column(Integer, nullable=False)
    binding_alias: Mapped[str] = mapped_column(String(32), nullable=False)
    item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    item_name: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    total_cost: Mapped[int] = mapped_column(Integer, nullable=False)
    remaining_points: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default=""
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class RustSteamBindBonusAwarded(Model):
    """One-time Steam bind bonus per QQ user and per SteamID (survives unbind)."""

    __tablename__ = "shared_db_ruststeambindbonusawarded"
    __table_args__ = (
        UniqueConstraint("steam_id", name="uq_rust_steam_bind_bonus_steam_id"),
    )

    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    steam_id: Mapped[str] = mapped_column(String(20), nullable=False)
    group_id: Mapped[str] = mapped_column(String(32), nullable=False)
    points: Mapped[int] = mapped_column(Integer, nullable=False)
    awarded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class RustCheckInRecord(Model):
    """Daily group check-in record."""

    __tablename__ = "shared_db_rustcheckinrecord"

    group_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    check_in_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    points_earned: Mapped[int] = mapped_column(Integer, nullable=False)
    online_bonus_earned: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class OfficialQQSession(Model):
    """Cached official QQ group / C2C session (openid, not numeric QQ)."""

    __tablename__ = "shared_db_officialqqsession"

    openid: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class GroupSpecialTitleUsage(Model):
    """Daily usage counter for group special title self-service."""

    __tablename__ = "shared_db_groupspecialtitleusage"

    group_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    usage_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class AiImageCache(Model):
    """AI 图片检测结果缓存：按图片原始字节的 SHA-256 复用结果，管理员可修改或删除。"""

    __tablename__ = "shared_db_aiimagecache"
    # SQLite 默认会复用删除后的最大 ID；旧页面按 ID 修改时不能改到另一张图。
    __table_args__ = (
        Index("ix_aiimagecache_edited_used_id", "edited_at", "used_at", "id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # 缩小后的 JPEG，只用于管理面板查看，不保存原图。
    preview: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    result: Mapped[str] = mapped_column(Text, nullable=False)
    # 产生结果时的检测配置；配置变化后未修改的结果会重新检测。
    config_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    hit_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    # 管理员修改结果的时间；修改过的结果始终沿用，也不会被自动清理。
    edited_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PushChannelState(Model):
    """按实际推送通道（onebot / official_qq）持久化可用性与恢复时间。"""

    __tablename__ = "shared_db_pushchannelstate"

    channel: Mapped[str] = mapped_column(String(32), primary_key=True)
    epoch: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    available: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    unavailable_since: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recovered_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_seen_available_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class PushCommand(Model):
    """忽略与策略更新的首次决定，独立于队列正文和目标保留。"""

    __tablename__ = "shared_db_pushcommand"

    command_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_signature: Mapped[str] = mapped_column(String(64), nullable=False)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class PushBatch(Model):
    """管理员人工放行批次状态与进度。"""

    __tablename__ = "shared_db_pushbatch"
    __table_args__ = (
        Index("ix_pushbatch_status_created", "status", "created_at"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False)
    trigger_mode: Mapped[str] = mapped_column(
        String(16), default="manual", server_default="manual", nullable=False
    )
    command_key: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, index=True
    )
    request_signature: Mapped[Optional[str]] = mapped_column(String(64))
    result_json: Mapped[Optional[str]] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    total_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completed_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    aborted_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, default=15, nullable=False)
    at_all: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    abort_requested: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class PushDispatchJob(Model):
    """每个可执行批次的唯一任务及其执行权。"""

    __tablename__ = "shared_db_pushdispatchjob"
    __table_args__ = (
        Index("ix_pushdispatchjob_phase_run_batch", "phase", "run_id", "batch_id"),
        Index("ix_pushdispatchjob_phase_expires", "phase", "expires_at"),
    )

    batch_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_pushbatch.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(
        String(16), default="ready", server_default="ready", nullable=False
    )
    owner_id: Mapped[Optional[str]] = mapped_column(String(64))
    claim_token: Mapped[Optional[str]] = mapped_column(String(64))
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    auto_deadline_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    auto_rate_limit_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class PushTargetClock(Model):
    """Most recent contact with a recipient, shared across sources and restarts."""

    __tablename__ = "shared_db_pushtargetclock"

    channel: Mapped[str] = mapped_column(String(32), primary_key=True)
    target_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    target_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    manual_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PushSubscriptionState(Model):
    """Per-source subscription identities. An empty map retires the whole source."""

    __tablename__ = "shared_db_pushsubscriptionstate"

    source_plugin: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    members: Mapped[Optional[dict[str, str]]] = mapped_column(JSON(none_as_null=True))
    joined_at: Mapped[Optional[dict[str, str]]] = mapped_column(JSON(none_as_null=True))


class PushQueueItem(Model):
    """跨监控插件的统一待发送消息记录。"""

    __tablename__ = "shared_db_pushqueueitem"
    __table_args__ = (
        Index("ix_pushqueueitem_status_event_time_id", "status", "event_time", "id"),
        Index(
            "ix_pushqueueitem_platform_event_status",
            "platform",
            "event_type",
            "status",
        ),
        Index(
            "ix_pushqueueitem_source_status",
            "source_plugin",
            "source_key",
            "status",
        ),
        Index("ix_pushqueueitem_status_resolved", "status", "resolved_at"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    source_plugin: Mapped[str] = mapped_column(String(32), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_key: Mapped[str] = mapped_column(String(128), nullable=False)
    source_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_time: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    event_time_reliable: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    enqueue_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    media_status: Mapped[str] = mapped_column(
        String(32), default="none", nullable=False
    )
    media_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    at_all_configured: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    current_batch_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("shared_db_pushbatch.id", ondelete="SET NULL"),
        nullable=True,
    )
    status_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_outcome: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recipients_retired: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    targets: Mapped[list["PushQueueTarget"]] = relationship(
        back_populates="item",
        cascade="all, delete-orphan",
        order_by="PushQueueTarget.id",
    )


class PushQueueTarget(Model):
    """单条待发送消息的原计划接收目标与分段投递进度。"""

    __tablename__ = "shared_db_pushqueuetarget"
    __table_args__ = (
        UniqueConstraint(
            "item_id",
            "target_type",
            "target_id",
            name="uq_pushqueuetarget_item_target",
        ),
        Index("ix_pushqueuetarget_item_status", "item_id", "status"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("shared_db_pushqueueitem.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    subscription_id: Mapped[str] = mapped_column(
        String(32), default="", server_default="", nullable=False
    )
    owner_batch_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    in_flight_part: Mapped[Optional[int]] = mapped_column(Integer)
    part_progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_parts: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    plan_fingerprint: Mapped[str] = mapped_column(
        String(128), default="", nullable=False
    )
    had_at_all_prefix: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    pin_body_fact: Mapped[Optional[str]] = query_expression()
    execution_phase: Mapped[Optional[str]] = query_expression()
    progress_version: Mapped[Optional[int]] = query_expression()
    submission_deadline: Mapped[Optional[datetime]] = query_expression()
    item: Mapped["PushQueueItem"] = relationship(back_populates="targets")


class PushPlanTarget(Model):
    """一次授权的固定成员。投递进度保存在目标行，不能从后来加入的目标扩展名单。"""

    __tablename__ = "shared_db_pushplantarget"
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("shared_db_pushbatch.id", ondelete="CASCADE"), primary_key=True
    )
    target_pk: Mapped[int] = mapped_column(
        ForeignKey("shared_db_pushqueuetarget.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    start_part: Mapped[int] = mapped_column(Integer, nullable=False)
    failure_recorded: Mapped[Optional[bool]] = mapped_column(Boolean, default=False)
    failure_reason: Mapped[Optional[str]] = mapped_column(Text)
    terminal_rejected: Mapped[Optional[bool]] = mapped_column(Boolean)
    stop_reason: Mapped[Optional[str]] = mapped_column(String(64))
    stopped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    approved_version: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_fingerprint: Mapped[str] = mapped_column(
        String(128), nullable=False, default=""
    )


class PushAttempt(Model):
    """记录目标的每一次分段提交，提醒前缀与正文分别留痕。"""

    __tablename__ = "shared_db_pushattempt"
    __table_args__ = (
        Index("ix_pushattempt_target_part_id", "target_pk", "part_key", "id"),
        Index("ix_pushattempt_batch_status", "batch_id", "status"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_pk: Mapped[int] = mapped_column(
        ForeignKey("shared_db_pushqueuetarget.id", ondelete="CASCADE"), nullable=False
    )
    batch_id: Mapped[int] = mapped_column(Integer, nullable=False)
    claim_token: Mapped[Optional[str]] = mapped_column(String(64))
    part_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class PushDecision(Model):
    """保留事件及原订阅的处理决定，清理消息正文时不删除。"""

    __tablename__ = "shared_db_pushdecision"
    __table_args__ = (
        UniqueConstraint(
            "event_key",
            "target_key",
            "subscription_id",
            "decision",
            name="uq_pushdecision_event_target_subscription_decision",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    target_key: Mapped[str] = mapped_column(String(160), nullable=False)
    subscription_id: Mapped[str] = mapped_column(
        String(32), default="", server_default=text("''"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class PushDeliveryRecord(Model):
    """推送发送与人工处理记录（自动推送 / 人工补发 / 忽略 / 失效）。"""

    __tablename__ = "shared_db_pushdeliveryrecord"
    __table_args__ = (
        Index("uq_pushdeliveryrecord_execution_key", "execution_key", unique=True),
        Index("ix_pushdeliveryrecord_item_batch", "queue_item_id", "batch_id"),
        Index("ix_pushdeliveryrecord_created_id", "created_at", "id"),
        Index(
            "ix_pushdeliveryrecord_mode_outcome_created",
            "trigger_mode",
            "outcome",
            "created_at",
        ),
        Index(
            "ix_pushdeliveryrecord_platform_created",
            "platform",
            "created_at",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    queue_item_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("shared_db_pushqueueitem.id", ondelete="SET NULL"),
        nullable=True,
    )
    batch_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("shared_db_pushbatch.id", ondelete="SET NULL"),
        nullable=True,
    )
    trigger_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    execution_key: Mapped[Optional[str]] = mapped_column(String(64))
    counted_as_aborted: Mapped[Optional[bool]] = mapped_column(Boolean)
    queue_item_version: Mapped[Optional[int]] = query_expression()
    has_available_target: Mapped[Optional[bool]] = query_expression()
    pending_payload: Mapped[Optional[str]] = query_expression()
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    source_plugin: Mapped[str] = mapped_column(String(32), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_key: Mapped[str] = mapped_column(String(128), nullable=False)
    source_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_time: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    actor: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    target_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    target_succeeded: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    target_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    target_rejected: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    target_skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    targets_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
