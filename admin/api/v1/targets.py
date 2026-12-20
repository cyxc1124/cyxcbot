"""Dynamic, live and X target CRUD endpoints."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from nonebot_plugin_orm import get_session
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from admin.deps import AdminUser, RequireSetup
from admin.schemas.targets import (
    DynamicTargetCreate,
    DynamicTargetResponse,
    DynamicTargetUpdate,
    LiveTargetCreate,
    LiveTargetResponse,
    LiveTargetUpdate,
    XTargetCreate,
    XTargetResponse,
    XTargetUpdate,
)
from admin.services.target_metadata import (
    resolve_dynamic_target_name,
    resolve_live_streamer_name,
    resolve_live_target_name,
    resolve_missing_dynamic_target_names,
    resolve_missing_live_target_names,
    resolve_missing_x_target_names,
    resolve_up_name,
    resolve_x_target_name,
    resolve_x_user,
)
from shared.adapter.ids import live_room_number, normalize_target_id
from shared.config.service import get_config_service
from shared.db.defaults import utcnow
from shared.db.models import (
    DynamicTarget,
    DynamicTargetGroup,
    DynamicTargetUser,
    LiveTarget,
    LiveTargetGroup,
    LiveTargetUser,
    PushSubscriptionState,
    XTarget,
    XTargetGroup,
    XTargetUser,
)
from shared.monitor.background_task import spawn_background_task
from shared.push.live_sources import live_room_variants, live_sources
from shared.push.queue_store import get_push_queue_store
from shared.push.subscriptions import sync_live_starts, update_subscriptions
from shared.push.types import ensure_utc

router = APIRouter(
    tags=["targets"],
    dependencies=[RequireSetup],
)


def _dynamic_to_response(target: DynamicTarget) -> DynamicTargetResponse:
    return DynamicTargetResponse(
        id=target.id,
        uid=target.uid,
        name=target.name,
        enabled=target.enabled,
        at_all=target.at_all,
        group_ids=_normalize_group_ids([g.group_id for g in target.groups]),
        user_ids=_normalize_user_ids([u.user_id for u in target.users]),
        created_at=target.created_at,
        updated_at=target.updated_at,
    )


def _live_to_response(target: LiveTarget) -> LiveTargetResponse:
    return LiveTargetResponse(
        id=target.id,
        room_id=target.room_id,
        name=target.name,
        enabled=target.enabled,
        at_all=target.at_all,
        group_ids=_normalize_group_ids([g.group_id for g in target.groups]),
        user_ids=_normalize_user_ids([u.user_id for u in target.users]),
        created_at=target.created_at,
        updated_at=target.updated_at,
    )


def _x_to_response(target: XTarget) -> XTargetResponse:
    return XTargetResponse(
        id=target.id,
        username=target.username,
        name=target.name,
        x_user_id=target.user_id,
        enabled=target.enabled,
        at_all=target.at_all,
        group_ids=_normalize_group_ids([g.group_id for g in target.groups]),
        user_ids=_normalize_user_ids([u.user_id for u in target.users]),
        created_at=target.created_at,
        updated_at=target.updated_at,
    )


def _normalize_x_username(username: str) -> str:
    # 先 trim 再去 @，否则 " @Example" 会变成 "@example" 绕过唯一性
    return (username or "").strip().lstrip("@").strip().lower()


_X_HANDLE_RE = re.compile(r"^[a-z0-9_]{1,15}$")


def _parse_x_username(username: str) -> str:
    """Normalize and reject syntactically invalid X handles."""
    key = _normalize_x_username(username)
    if not key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="用户名不能为空"
        )
    if not _X_HANDLE_RE.fullmatch(key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的 X 用户名（1-15 位字母、数字或下划线）",
        )
    return key


def _x_target_by_username(username: str):
    """Case-insensitive lookup for existing X targets."""
    return select(XTarget).where(func.lower(XTarget.username) == username.lower())


@asynccontextmanager
async def _create_unique_target(session, lookup, detail: str):
    try:
        async with session.begin():
            if await session.scalar(lookup) is not None:
                raise HTTPException(status_code=409, detail=detail)
            yield
    except IntegrityError as exc:
        # 名称解析后的查重与 INSERT 仍可交错。回滚后确认同一来源已存在，
        # 避免将无关的完整性错误误报成重复订阅。
        async with session.begin():
            if await session.scalar(lookup) is None:
                raise
        raise HTTPException(status_code=409, detail=detail) from exc


def _normalize_ids(values: list[str]) -> list[str]:
    seen: set[str] = set()
    normalized: list[str] = []
    for value in values:
        item = normalize_target_id(value)
        if item and item not in seen:
            seen.add(item)
            normalized.append(item)
    return normalized


def _ensure_recipients(group_ids: list[str], user_ids: list[str]) -> None:
    if not group_ids and not user_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请至少选择一个群组或好友",
        )


def _normalize_group_ids(group_ids: list[str]) -> list[str]:
    return _normalize_ids(group_ids)


def _normalize_user_ids(user_ids: list[str]) -> list[str]:
    return _normalize_ids(user_ids)


def _require_stripped_id(value: str, *, empty_detail: str) -> str:
    """Strip identity fields before uniqueness / resolve / persist."""
    normalized = value.strip()
    if not normalized:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=empty_detail,
        )
    return normalized


def _normalized_recipients(
    group_ids: list[str], user_ids: list[str]
) -> tuple[list[str], list[str]]:
    """Normalize then require at least one recipient (issue #153)."""
    groups = _normalize_group_ids(group_ids)
    users = _normalize_user_ids(user_ids)
    _ensure_recipients(groups, users)
    return groups, users


async def _sync_groups_dynamic(
    session, target: DynamicTarget, group_ids: list[str]
) -> None:
    normalized = _normalize_group_ids(group_ids)
    for group in list(target.groups):
        await session.delete(group)
    await session.flush()
    target.groups = [DynamicTargetGroup(group_id=gid) for gid in normalized]


async def _sync_users_dynamic(
    session, target: DynamicTarget, user_ids: list[str]
) -> None:
    normalized = _normalize_user_ids(user_ids)
    for user in list(target.users):
        await session.delete(user)
    await session.flush()
    target.users = [DynamicTargetUser(user_id=uid) for uid in normalized]


async def _sync_groups_live(session, target: LiveTarget, group_ids: list[str]) -> None:
    normalized = _normalize_group_ids(group_ids)
    for group in list(target.groups):
        await session.delete(group)
    await session.flush()
    target.groups = [LiveTargetGroup(group_id=gid) for gid in normalized]


async def _sync_users_live(session, target: LiveTarget, user_ids: list[str]) -> None:
    normalized = _normalize_user_ids(user_ids)
    for user in list(target.users):
        await session.delete(user)
    await session.flush()
    target.users = [LiveTargetUser(user_id=uid) for uid in normalized]


async def _sync_groups_x(session, target: XTarget, group_ids: list[str]) -> None:
    normalized = _normalize_group_ids(group_ids)
    for group in list(target.groups):
        await session.delete(group)
    await session.flush()
    target.groups = [XTargetGroup(group_id=gid) for gid in normalized]


async def _sync_users_x(session, target: XTarget, user_ids: list[str]) -> None:
    normalized = _normalize_user_ids(user_ids)
    for user in list(target.users):
        await session.delete(user)
    await session.flush()
    target.users = [XTargetUser(user_id=uid) for uid in normalized]


def _expected_revision(
    created_at: datetime | None = None, updated_at: datetime | None = None
) -> tuple[datetime, datetime]:
    if created_at is None or updated_at is None:
        raise HTTPException(status_code=409, detail="缺少订阅版本，请刷新页面后重试")
    return ensure_utc(created_at), ensure_utc(updated_at)


TargetRevision = Annotated[
    tuple[datetime, datetime] | None, Depends(_expected_revision)
]


def _check_revision(target, revision: tuple[datetime, datetime] | None) -> None:
    if revision is not None and revision != (
        ensure_utc(target.created_at),
        ensure_utc(target.updated_at),
    ):
        raise HTTPException(status_code=409, detail="订阅已变更，请刷新页面后重试")


def _parse_live_room_id(value: str, current: str | None = None) -> str:
    room_id = _require_stripped_id(value, empty_detail="房间号不能为空")
    number = live_room_number(room_id)
    if number is None:
        raise HTTPException(status_code=400, detail="房间号必须为仅含 0-9 的正整数")
    # 队列、台账和订阅身份仍以原始字符串为键。
    if current is not None and live_room_number(current) == number:
        return current
    return room_id


async def _lock_live_rooms(session, *room_ids: str, creating: bool = False) -> None:
    # 唯一索引只保护原文。同一房号的旧别名共享订阅，跨房间编辑按固定顺序加锁。
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite" and creating:
        # 更新和删除已有映射时 _lock_target 已取得 SQLite 写锁。
        await session.execute(
            update(LiveTarget)
            .where(LiveTarget.room_id == room_ids[0])
            .values(updated_at=LiveTarget.updated_at)
            .execution_options(synchronize_session=False)
        )
    elif dialect == "postgresql":
        for number in sorted({live_room_number(key) or key for key in room_ids}):
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(f"live-room:{number}")))
            )


async def _check_live_room_available(session, room_id: str) -> None:
    existing = await session.scalar(
        select(LiveTarget.id).where(LiveTarget.room_id.in_(live_room_variants(room_id)))
    )
    if existing is not None:
        raise HTTPException(status_code=409, detail="Room already exists")


async def _lock_target(session, model, target_id: int) -> None:
    """Serialize changes to the source key, recipients and outstanding plans."""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite ignores SELECT FOR UPDATE. Start the write transaction here.
        await session.execute(
            update(model)
            .where(model.id == target_id)
            .values(updated_at=model.updated_at)
            .execution_options(synchronize_session=False)
        )
    else:
        await session.scalar(
            select(model.id).where(model.id == target_id).with_for_update()
        )


def _recipients(target) -> set[tuple[str, str]]:
    if target is None or not target.enabled:
        return set()
    return {("group", normalize_target_id(g.group_id)) for g in target.groups} | {
        ("user", normalize_target_id(u.user_id)) for u in target.users
    }


async def _live_recipient_changes(session, old_key, current, previous):
    """同号配置共用启用范围，各旧来源的队列仍按各自的订阅身份核验。"""
    variants = live_room_variants(old_key)
    peers = await session.scalars(
        select(LiveTarget)
        .where(
            LiveTarget.enabled.is_(True),
            LiveTarget.room_id.in_(variants),
            LiveTarget.room_id != old_key,
        )
        .options(selectinload(LiveTarget.groups), selectinload(LiveTarget.users))
    )
    sources = {old_key} if current is not None and current.enabled else set()
    shared = set()
    for peer in peers:
        sources.add(peer.room_id)
        shared.update(_recipients(peer))
    # 正在承载本场监控的旧键可继续轮询，收件范围仍仅取启用项。
    if sources:
        running = await live_sources(session, sources, variants=variants)
        sources.update(running.values())
    keep = _recipients(current) | shared
    before = previous | shared
    changes = dict.fromkeys(sources | {old_key}, (keep, before))
    if not previous:
        # 原先停用且无身份记录的来源，首次启用不能沿用其他来源的旧空身份。
        changes[old_key] = (keep if old_key in sources else set(), set())

    # 已删除或停用的旧别名仍可能有连续订阅的待发项。同步后续退订，
    # 但不为其增加新订阅，也不复活已清空的身份。
    states = await session.execute(
        select(PushSubscriptionState.source_key, PushSubscriptionState.members).where(
            PushSubscriptionState.source_plugin == "live_monitor",
            PushSubscriptionState.source_key.in_(variants),
        )
    )
    for key, members in states:
        if key in sources or members is None or (not members and key != old_key):
            continue
        changes[key] = (
            {(kind, tid) for kind, tid in keep & before if f"{kind}:{tid}" in members},
            set(),
        )
    return changes, sources


async def _retire_recipients(
    session, plugin, old_key, target=None, new_key=None, *, previous=None
):
    renamed = new_key is not None and old_key != new_key
    current = None if renamed else target
    sources = set()
    if plugin == "live_monitor":
        changes, sources = await _live_recipient_changes(
            session, old_key, current, previous
        )
    else:
        changes = {old_key: (_recipients(current), previous)}
    try:
        for key in sorted(changes):
            keep, prior = changes[key]
            await get_push_queue_store().revoke_removed(
                session, plugin, key, keep, previous=prior
            )
        if len(sources) > 1:
            await sync_live_starts(session, sources)
        if renamed:
            await update_subscriptions(
                session, plugin, new_key, _recipients(target), fresh=True
            )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# --- Dynamic targets ---


@router.get("/dynamic-targets", response_model=list[DynamicTargetResponse])
async def list_dynamic_targets(_: AdminUser):
    async with get_session() as session:
        async with session.begin():
            stmt = select(DynamicTarget).options(
                selectinload(DynamicTarget.groups),
                selectinload(DynamicTarget.users),
            )
            targets = (await session.scalars(stmt)).all()
            response = [_dynamic_to_response(t) for t in targets]
            missing = [(t.id, t.uid) for t in targets if not t.name]

    if missing:
        spawn_background_task(
            "补全动态 target 名称",
            resolve_missing_dynamic_target_names(missing),
        )
    return response


@router.post(
    "/dynamic-targets",
    response_model=DynamicTargetResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_dynamic_target(body: DynamicTargetCreate, _: AdminUser):
    uid = _require_stripped_id(body.uid, empty_detail="UID 不能为空")
    group_ids, user_ids = _normalized_recipients(body.group_ids, body.user_ids)

    async with get_session() as session:
        lookup = select(DynamicTarget).where(DynamicTarget.uid == uid)
        async with session.begin():
            existing = await session.scalar(lookup)
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail="UID already exists"
                )

        resolved_name = await resolve_dynamic_target_name(uid, body.name)
        if not resolved_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无法获取 UP 主信息，请检查 UID 是否正确，或手动填写显示名称",
            )

        async with _create_unique_target(session, lookup, "UID already exists"):
            target = DynamicTarget(
                uid=uid,
                name=resolved_name,
                enabled=body.enabled,
                at_all=body.at_all,
            )
            await _sync_groups_dynamic(session, target, group_ids)
            await _sync_users_dynamic(session, target, user_ids)
            session.add(target)
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            await update_subscriptions(
                session, "dynamic_monitor", target.uid, _recipients(target), fresh=True
            )
            response = _dynamic_to_response(target)

    await get_config_service().reload()

    return response


@router.get("/dynamic-targets/{target_id}", response_model=DynamicTargetResponse)
async def get_dynamic_target(target_id: int, _: AdminUser):
    async with get_session() as session:
        async with session.begin():
            target = await session.scalar(
                select(DynamicTarget)
                .where(DynamicTarget.id == target_id)
                .options(
                    selectinload(DynamicTarget.groups),
                    selectinload(DynamicTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            response = _dynamic_to_response(target)
    return response


@router.patch("/dynamic-targets/{target_id}", response_model=DynamicTargetResponse)
async def update_dynamic_target(
    target_id: int,
    body: DynamicTargetUpdate,
    _: AdminUser,
    revision: TargetRevision = None,
):
    async with get_session() as session:
        async with session.begin():
            target = await session.scalar(
                select(DynamicTarget)
                .where(DynamicTarget.id == target_id)
                .options(
                    selectinload(DynamicTarget.groups),
                    selectinload(DynamicTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            current_uid = target.uid
            created_at = target.created_at
            if body.uid is not None:
                uid_for_name = body.uid.strip()
                if not uid_for_name:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="UID 不能为空",
                    )
                if uid_for_name != current_uid:
                    existing = await session.scalar(
                        select(DynamicTarget).where(DynamicTarget.uid == uid_for_name)
                    )
                    if existing:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="UID already exists",
                        )
            else:
                uid_for_name = current_uid
            if body.name is not None:
                pending_name = body.name.strip() or None
            else:
                pending_name = target.name

        resolved_name: str | None = None
        if not pending_name:
            resolved_name = await resolve_up_name(uid_for_name)
            if not resolved_name:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="无法获取 UP 主信息，请检查 UID 是否正确，或手动填写显示名称",
                )

        async with session.begin():
            await _lock_target(session, DynamicTarget, target_id)
            target = await session.scalar(
                select(DynamicTarget)
                .where(DynamicTarget.id == target_id)
                .execution_options(populate_existing=True)
                .options(
                    selectinload(DynamicTarget.groups),
                    selectinload(DynamicTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)

            if (target.created_at, target.uid) != (created_at, current_uid):
                raise HTTPException(
                    status_code=409, detail="订阅来源已变更，请刷新后重新编辑"
                )
            previous = _recipients(target)
            original_key = target.uid
            if body.uid is not None:
                new_uid = body.uid.strip()
                if new_uid != target.uid:
                    existing = await session.scalar(
                        select(DynamicTarget).where(DynamicTarget.uid == new_uid)
                    )
                    if existing:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="UID already exists",
                        )
                    target.uid = new_uid

            if body.name is not None:
                stripped = body.name.strip()
                target.name = stripped if stripped else None
            if resolved_name is not None:
                target.name = resolved_name
            if body.enabled is not None:
                target.enabled = body.enabled
            if body.at_all is not None:
                target.at_all = body.at_all
            if body.group_ids is not None:
                await _sync_groups_dynamic(session, target, body.group_ids)
            if body.user_ids is not None:
                await _sync_users_dynamic(session, target, body.user_ids)
            if body.group_ids is not None or body.user_ids is not None:
                # 仅修改关联表时 ORM 不会自动推进主表时间戳。
                target.updated_at = utcnow()
                _ensure_recipients(
                    [g.group_id for g in target.groups],
                    [u.user_id for u in target.users],
                )
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            if any(
                value is not None
                for value in (body.uid, body.enabled, body.group_ids, body.user_ids)
            ):
                await _retire_recipients(
                    session,
                    "dynamic_monitor",
                    original_key,
                    target,
                    target.uid,
                    previous=previous,
                )
            response = _dynamic_to_response(target)

    await get_config_service().reload()

    return response


@router.delete("/dynamic-targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dynamic_target(
    target_id: int, _: AdminUser, revision: TargetRevision = None
):
    async with get_session() as session:
        async with session.begin():
            await _lock_target(session, DynamicTarget, target_id)
            target = await session.get(DynamicTarget, target_id)
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            await _retire_recipients(session, "dynamic_monitor", target.uid)
            await session.delete(target)

    await get_config_service().reload()


# --- Live targets ---


@router.get("/live-targets", response_model=list[LiveTargetResponse])
async def list_live_targets(_: AdminUser):
    async with get_session() as session:
        async with session.begin():
            stmt = select(LiveTarget).options(
                selectinload(LiveTarget.groups),
                selectinload(LiveTarget.users),
            )
            targets = (await session.scalars(stmt)).all()
            response = [_live_to_response(t) for t in targets]
            missing = [
                (t.id, t.room_id)
                for t in targets
                if not t.name and live_room_number(t.room_id)
            ]

    if missing:
        spawn_background_task(
            "补全直播 target 名称",
            resolve_missing_live_target_names(missing),
        )
    return response


@router.post(
    "/live-targets",
    response_model=LiveTargetResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_live_target(body: LiveTargetCreate, _: AdminUser):
    room_id = _parse_live_room_id(body.room_id)
    group_ids, user_ids = _normalized_recipients(body.group_ids, body.user_ids)

    async with get_session() as session:
        async with session.begin():
            await _check_live_room_available(session, room_id)

        resolved_name = await resolve_live_target_name(room_id, body.name)
        if not resolved_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无法获取直播间信息，请检查房间号是否正确，或手动填写显示名称",
            )

        async with session.begin():
            await _lock_live_rooms(session, room_id, creating=True)
            await _check_live_room_available(session, room_id)

            target = LiveTarget(
                room_id=room_id,
                name=resolved_name,
                enabled=body.enabled,
                at_all=body.at_all,
            )
            await _sync_groups_live(session, target, group_ids)
            await _sync_users_live(session, target, user_ids)
            session.add(target)
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            await update_subscriptions(
                session, "live_monitor", target.room_id, _recipients(target), fresh=True
            )
            response = _live_to_response(target)

    await get_config_service().reload()

    return response


@router.get("/live-targets/{target_id}", response_model=LiveTargetResponse)
async def get_live_target(target_id: int, _: AdminUser):
    async with get_session() as session:
        async with session.begin():
            target = await session.scalar(
                select(LiveTarget)
                .where(LiveTarget.id == target_id)
                .options(
                    selectinload(LiveTarget.groups),
                    selectinload(LiveTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            response = _live_to_response(target)
    return response


@router.patch("/live-targets/{target_id}", response_model=LiveTargetResponse)
async def update_live_target(
    target_id: int,
    body: LiveTargetUpdate,
    _: AdminUser,
    revision: TargetRevision = None,
):
    async with get_session() as session:
        async with session.begin():
            target = await session.scalar(
                select(LiveTarget)
                .where(LiveTarget.id == target_id)
                .options(
                    selectinload(LiveTarget.groups),
                    selectinload(LiveTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            current_room_id = target.room_id
            created_at = target.created_at
            room_id_for_name = current_room_id
            if body.room_id is not None or body.enabled:
                room_id_for_name = _parse_live_room_id(
                    body.room_id if body.room_id is not None else current_room_id,
                    current_room_id,
                )
                if room_id_for_name != current_room_id:
                    await _check_live_room_available(session, room_id_for_name)
            if body.name is not None:
                pending_name = body.name.strip() or None
            else:
                pending_name = target.name

        resolved_name: str | None = None
        if not pending_name and live_room_number(room_id_for_name):
            resolved_name = await resolve_live_streamer_name(room_id_for_name)
            if not resolved_name:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="无法获取直播间信息，请检查房间号是否正确，或手动填写显示名称",
                )

        async with session.begin():
            await _lock_target(session, LiveTarget, target_id)
            target = await session.scalar(
                select(LiveTarget)
                .where(LiveTarget.id == target_id)
                .execution_options(populate_existing=True)
                .options(
                    selectinload(LiveTarget.groups),
                    selectinload(LiveTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)

            if (target.created_at, target.room_id) != (created_at, current_room_id):
                raise HTTPException(
                    status_code=409, detail="订阅来源已变更，请刷新后重新编辑"
                )
            previous = _recipients(target)
            original_key = target.room_id
            await _lock_live_rooms(session, original_key, room_id_for_name)
            if room_id_for_name != original_key:
                await _check_live_room_available(session, room_id_for_name)
                target.room_id = room_id_for_name

            if body.name is not None:
                stripped = body.name.strip()
                target.name = stripped if stripped else None
            if resolved_name is not None:
                target.name = resolved_name
            if body.enabled is not None:
                target.enabled = body.enabled
            if body.at_all is not None:
                target.at_all = body.at_all
            if body.group_ids is not None:
                await _sync_groups_live(session, target, body.group_ids)
            if body.user_ids is not None:
                await _sync_users_live(session, target, body.user_ids)
            if body.group_ids is not None or body.user_ids is not None:
                # 仅修改关联表时 ORM 不会自动推进主表时间戳。
                target.updated_at = utcnow()
                _ensure_recipients(
                    [g.group_id for g in target.groups],
                    [u.user_id for u in target.users],
                )
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            if original_key != target.room_id or previous != _recipients(target):
                await _retire_recipients(
                    session,
                    "live_monitor",
                    original_key,
                    target,
                    target.room_id,
                    previous=previous,
                )
            response = _live_to_response(target)

    await get_config_service().reload()

    return response


@router.delete("/live-targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_live_target(
    target_id: int, _: AdminUser, revision: TargetRevision = None
):
    async with get_session() as session:
        async with session.begin():
            await _lock_target(session, LiveTarget, target_id)
            target = await session.get(
                LiveTarget,
                target_id,
                options=(
                    selectinload(LiveTarget.groups),
                    selectinload(LiveTarget.users),
                ),
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            await _lock_live_rooms(session, target.room_id)
            await _retire_recipients(
                session, "live_monitor", target.room_id, previous=_recipients(target)
            )
            await session.delete(target)

    await get_config_service().reload()


# --- X targets ---


@router.get("/x-targets", response_model=list[XTargetResponse])
async def list_x_targets(_: AdminUser):
    async with get_session() as session:
        async with session.begin():
            stmt = select(XTarget).options(
                selectinload(XTarget.groups),
                selectinload(XTarget.users),
            )
            targets = (await session.scalars(stmt)).all()
            response = [_x_to_response(t) for t in targets]
            missing = [
                (t.id, t.username) for t in targets if not t.name or not t.user_id
            ]

    if missing:
        spawn_background_task(
            "补全 X target 名称",
            resolve_missing_x_target_names(missing),
        )
    return response


@router.post(
    "/x-targets",
    response_model=XTargetResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_x_target(body: XTargetCreate, _: AdminUser):
    group_ids, user_ids = _normalized_recipients(body.group_ids, body.user_ids)
    username = _parse_x_username(body.username)

    async with get_session() as session:
        lookup = _x_target_by_username(username)
        async with session.begin():
            existing = await session.scalar(lookup)
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Username already exists",
                )

        resolved_name, resolved_user_id = await resolve_x_target_name(
            username, body.name
        )
        if not resolved_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无法获取 X 用户信息，请检查用户名与 Bearer Token，或手动填写显示名称",
            )

        async with _create_unique_target(session, lookup, "Username already exists"):
            target = XTarget(
                username=username,
                name=resolved_name,
                user_id=resolved_user_id,
                enabled=body.enabled,
                at_all=body.at_all,
            )
            await _sync_groups_x(session, target, group_ids)
            await _sync_users_x(session, target, user_ids)
            session.add(target)
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            await update_subscriptions(
                session,
                "x_monitor",
                _normalize_x_username(target.username),
                _recipients(target),
                fresh=True,
            )
            response = _x_to_response(target)

    await get_config_service().reload()

    return response


@router.get("/x-targets/{target_id}", response_model=XTargetResponse)
async def get_x_target(target_id: int, _: AdminUser):
    async with get_session() as session:
        async with session.begin():
            target = await session.scalar(
                select(XTarget)
                .where(XTarget.id == target_id)
                .options(
                    selectinload(XTarget.groups),
                    selectinload(XTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            response = _x_to_response(target)
    return response


@router.patch("/x-targets/{target_id}", response_model=XTargetResponse)
async def update_x_target(
    target_id: int, body: XTargetUpdate, _: AdminUser, revision: TargetRevision = None
):
    async with get_session() as session:
        async with session.begin():
            target = await session.scalar(
                select(XTarget)
                .where(XTarget.id == target_id)
                .options(
                    selectinload(XTarget.groups),
                    selectinload(XTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            current_username = target.username
            created_at = target.created_at
            username_changed = False
            if body.username is not None:
                username_for_name = _parse_x_username(body.username)
                if username_for_name != _normalize_x_username(current_username):
                    existing = await session.scalar(
                        _x_target_by_username(username_for_name)
                    )
                    if existing and existing.id != target_id:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Username already exists",
                        )
                    username_changed = True
            else:
                username_for_name = _normalize_x_username(current_username)
            if body.name is not None:
                pending_name = body.name.strip() or None
            else:
                pending_name = target.name
            current_user_id = target.user_id

        resolved_name: str | None = None
        resolved_user_id: str | None = None
        if not pending_name or body.username is not None:
            name, user_id = await resolve_x_target_name(username_for_name, pending_name)
            if not pending_name:
                if not name:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="无法获取 X 用户信息，请检查用户名与 Bearer Token，或手动填写显示名称",
                    )
                resolved_name = name
            resolved_user_id = user_id
        elif not current_user_id:
            user = await resolve_x_user(username_for_name)
            if user:
                resolved_user_id = user.id

        async with session.begin():
            await _lock_target(session, XTarget, target_id)
            target = await session.scalar(
                select(XTarget)
                .where(XTarget.id == target_id)
                .execution_options(populate_existing=True)
                .options(
                    selectinload(XTarget.groups),
                    selectinload(XTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)

            if (target.created_at, target.username) != (created_at, current_username):
                raise HTTPException(
                    status_code=409, detail="订阅来源已变更，请刷新后重新编辑"
                )
            previous = _recipients(target)
            original_key = _normalize_x_username(target.username)
            if body.username is not None:
                new_username = _parse_x_username(body.username)
                if new_username != target.username:
                    existing = await session.scalar(_x_target_by_username(new_username))
                    if existing and existing.id != target_id:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Username already exists",
                        )
                    target.username = new_username

            # 解析期间若被改名，勿把旧账号资料写到新用户名上
            if (
                resolved_name is not None or resolved_user_id is not None
            ) and _normalize_x_username(target.username) != username_for_name:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="目标用户名已变更，请重试",
                )

            if body.name is not None:
                stripped = body.name.strip()
                target.name = stripped if stripped else None
            if resolved_name is not None:
                target.name = resolved_name
            if resolved_user_id is not None:
                target.user_id = resolved_user_id
            elif username_changed:
                # 改名但未能解析到新账号 ID 时清空旧缓存，避免继续拉旧用户推文
                target.user_id = None
            if body.enabled is not None:
                target.enabled = body.enabled
            if body.at_all is not None:
                target.at_all = body.at_all
            if body.group_ids is not None:
                await _sync_groups_x(session, target, body.group_ids)
            if body.user_ids is not None:
                await _sync_users_x(session, target, body.user_ids)
            if body.group_ids is not None or body.user_ids is not None:
                # 仅修改关联表时 ORM 不会自动推进主表时间戳。
                target.updated_at = utcnow()
                _ensure_recipients(
                    [g.group_id for g in target.groups],
                    [u.user_id for u in target.users],
                )
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            if any(
                value is not None
                for value in (
                    body.username,
                    body.enabled,
                    body.group_ids,
                    body.user_ids,
                )
            ):
                await _retire_recipients(
                    session,
                    "x_monitor",
                    original_key,
                    target,
                    _normalize_x_username(target.username),
                    previous=previous,
                )
            response = _x_to_response(target)

    await get_config_service().reload()

    return response


@router.post(
    "/x-targets/{target_id}/refresh-profile",
    response_model=XTargetResponse,
)
async def refresh_x_target_profile(
    target_id: int, _: AdminUser, revision: TargetRevision = None
):
    """强制向 X API 查询用户资料，并写回 name / x_user_id。"""
    async with get_session() as session:
        async with session.begin():
            target = await session.get(XTarget, target_id)
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            username = target.username
            created_at = target.created_at

    user = await resolve_x_user(username)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无法获取 X 用户信息，请检查用户名、Bearer Token 与代理设置",
        )

    display_name = (user.name or user.username or username).strip() or username

    async with get_session() as session:
        async with session.begin():
            await _lock_target(session, XTarget, target_id)
            target = await session.scalar(
                select(XTarget)
                .where(XTarget.id == target_id)
                .options(
                    selectinload(XTarget.groups),
                    selectinload(XTarget.users),
                )
            )
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            # 解析期间若已被改名，勿把旧账号资料写到新用户名上
            _check_revision(target, revision)
            if (target.created_at, target.username) != (created_at, username):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="目标用户名已变更，请重新刷新",
                )
            target.name = display_name
            target.user_id = user.id
            await session.flush()
            await session.refresh(target, ["groups", "users"])
            response = _x_to_response(target)

    await get_config_service().reload()
    return response


@router.delete("/x-targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_x_target(
    target_id: int, _: AdminUser, revision: TargetRevision = None
):
    async with get_session() as session:
        async with session.begin():
            await _lock_target(session, XTarget, target_id)
            target = await session.get(XTarget, target_id)
            if not target:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target not found"
                )
            _check_revision(target, revision)
            await _retire_recipients(
                session, "x_monitor", _normalize_x_username(target.username)
            )
            await session.delete(target)

    await get_config_service().reload()
