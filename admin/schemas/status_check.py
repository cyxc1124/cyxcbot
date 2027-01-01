"""Status check policy API schemas."""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from admin.schemas.groups import GroupInfo
from admin.schemas.private import FriendInfo


class StatusCheckDisplayOptions(BaseModel):
    show_detailed: bool
    show_uptime: bool
    show_memory: bool


class StatusCheckDisplayUpdateRequest(BaseModel, extra="forbid"):
    show_detailed: bool = True
    show_uptime: bool = True
    show_memory: bool = True

    def settings(self) -> dict[str, str]:
        return {
            f"status_check_{key}": str(value).lower()
            for key, value in self.model_dump(exclude_unset=True).items()
        }


class GroupStatusPolicyResponse(BaseModel):
    revision: int
    restrict: bool
    enabled_group_ids: List[str]
    groups: List[GroupInfo]
    display: StatusCheckDisplayOptions
    group_list_available: bool = True
    onebot_list_status: Optional[Literal["ok", "offline", "incomplete"]] = None


class GroupStatusPolicyUpdateRequest(BaseModel):
    revision: int | None = Field(default=None, ge=0)
    restrict: bool
    enabled_group_ids: List[str] = []
    display: Optional[StatusCheckDisplayUpdateRequest] = None


class PrivateStatusPolicyResponse(BaseModel):
    revision: int
    restrict: bool
    enabled_user_ids: List[str]
    users: List[FriendInfo]
    display: StatusCheckDisplayOptions
    friend_list_available: bool = True
    onebot_list_status: Optional[Literal["ok", "offline", "incomplete"]] = None


class PrivateStatusPolicyUpdateRequest(BaseModel):
    revision: int | None = Field(default=None, ge=0)
    restrict: bool
    enabled_user_ids: List[str] = []
    display: Optional[StatusCheckDisplayUpdateRequest] = None
