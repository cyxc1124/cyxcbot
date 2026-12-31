"""Database operations for Rust shop items and point redemption."""

from __future__ import annotations

import math
from dataclasses import dataclass

from nonebot_plugin_orm import get_session
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from shared.config.rust_player import (
    normalize_shop_item_id,
    normalize_shop_item_name,
    normalize_shop_points_cost,
    normalize_shop_quantity,
    normalize_shop_sort_order,
    shop_item_integrity_error_message,
)
from shared.db.models import RustPlayerPoints, RustShopItem, RustShopRedemption
from shared.rust_player.store import _add_points_in_session

SHOP_LIST_PAGE_SIZE = 20


@dataclass(frozen=True)
class ShopListPage:
    items: list[RustShopItem]
    page: int
    total_pages: int
    total_items: int
    page_size: int = SHOP_LIST_PAGE_SIZE


async def _detach_shop_item(session, row: RustShopItem) -> RustShopItem:
    """写入后重载服务端默认值再脱离会话；纯读取直接用 session.expunge。"""
    await session.refresh(row)
    session.expunge(row)
    return row


async def list_shop_items(*, enabled_only: bool = False) -> list[RustShopItem]:
    async with get_session() as session:
        async with session.begin():
            stmt = select(RustShopItem).order_by(
                RustShopItem.sort_order, RustShopItem.id
            )
            if enabled_only:
                stmt = stmt.where(RustShopItem.enabled.is_(True))
            rows = list((await session.scalars(stmt)).all())
            session.expunge_all()
            return rows


async def get_shop_list_page(page: int, *, enabled_only: bool = True) -> ShopListPage:
    page = max(1, int(page))
    async with get_session() as session:
        async with session.begin():
            stmt = select(RustShopItem).order_by(
                RustShopItem.sort_order, RustShopItem.id
            )
            if enabled_only:
                stmt = stmt.where(RustShopItem.enabled.is_(True))
            rows = list((await session.scalars(stmt)).all())
            session.expunge_all()
            total_items = len(rows)
            total_pages = max(1, math.ceil(total_items / SHOP_LIST_PAGE_SIZE))
            if page > total_pages:
                page = total_pages
            start = (page - 1) * SHOP_LIST_PAGE_SIZE
            end = start + SHOP_LIST_PAGE_SIZE
            page_rows = rows[start:end]
            return ShopListPage(
                items=page_rows,
                page=page,
                total_pages=total_pages,
                total_items=total_items,
            )


async def get_shop_item(shop_id: int) -> RustShopItem | None:
    async with get_session() as session:
        async with session.begin():
            row = await session.get(RustShopItem, int(shop_id))
            if row is None:
                return None
            session.expunge(row)
            return row


async def find_shop_item_by_identifier(identifier: str) -> RustShopItem | None:
    key = str(identifier).strip()
    if not key:
        return None
    async with get_session() as session:
        async with session.begin():
            by_item_id = await session.scalar(
                select(RustShopItem).where(
                    RustShopItem.item_id == key,
                    RustShopItem.enabled.is_(True),
                )
            )
            if by_item_id is not None:
                session.expunge(by_item_id)
                return by_item_id
            by_name_rows = (
                await session.scalars(
                    select(RustShopItem).where(
                        RustShopItem.name == key,
                        RustShopItem.enabled.is_(True),
                    )
                )
            ).all()
            if len(by_name_rows) > 1:
                raise ValueError("存在多个同名商品，请使用物品 ID 兑换")
            if len(by_name_rows) == 1:
                session.expunge(by_name_rows[0])
                return by_name_rows[0]
            return None


async def _enabled_name_taken(
    session, name: str, *, exclude_id: int | None = None
) -> bool:
    stmt = select(RustShopItem.id).where(
        RustShopItem.name == name,
        RustShopItem.enabled.is_(True),
    )
    if exclude_id is not None:
        stmt = stmt.where(RustShopItem.id != exclude_id)
    return (await session.scalar(stmt.limit(1))) is not None


def _raise_shop_item_integrity_error(exc: IntegrityError) -> None:
    raise ValueError(shop_item_integrity_error_message(exc)) from exc


async def create_shop_item(
    *,
    name: str,
    item_id: str,
    points_cost: int,
    enabled: bool = True,
    sort_order: int = 0,
) -> RustShopItem:
    name = normalize_shop_item_name(name)
    item_id = normalize_shop_item_id(item_id)
    points_cost = normalize_shop_points_cost(points_cost)
    sort_order = normalize_shop_sort_order(sort_order)
    async with get_session() as session:
        async with session.begin():
            if enabled and await _enabled_name_taken(session, name):
                raise ValueError("已存在同名的启用商品")
            row = RustShopItem(
                name=name,
                item_id=item_id,
                points_cost=points_cost,
                enabled=bool(enabled),
                sort_order=sort_order,
            )
            session.add(row)
            try:
                await session.flush()
            except IntegrityError as exc:
                _raise_shop_item_integrity_error(exc)
            return await _detach_shop_item(session, row)


async def update_shop_item(
    shop_id: int,
    *,
    name: str | None = None,
    item_id: str | None = None,
    points_cost: int | None = None,
    enabled: bool | None = None,
    sort_order: int | None = None,
) -> RustShopItem:
    async with get_session() as session:
        async with session.begin():
            row = await session.get(RustShopItem, int(shop_id))
            if row is None:
                raise ValueError("商品不存在")
            next_name = normalize_shop_item_name(name) if name is not None else row.name
            next_enabled = bool(enabled) if enabled is not None else row.enabled
            if next_enabled and await _enabled_name_taken(
                session, next_name, exclude_id=row.id
            ):
                raise ValueError("已存在同名的启用商品")
            if name is not None:
                row.name = next_name
            if item_id is not None:
                row.item_id = normalize_shop_item_id(item_id)
            if points_cost is not None:
                row.points_cost = normalize_shop_points_cost(points_cost)
            if enabled is not None:
                row.enabled = bool(enabled)
            if sort_order is not None:
                row.sort_order = normalize_shop_sort_order(sort_order)
            try:
                await session.flush()
            except IntegrityError as exc:
                _raise_shop_item_integrity_error(exc)
            return await _detach_shop_item(session, row)


async def delete_shop_item(shop_id: int) -> bool:
    async with get_session() as session:
        async with session.begin():
            row = await session.get(RustShopItem, int(shop_id))
            if row is None:
                return False
            await session.delete(row)
            return True


async def deduct_group_points(
    session, group_id: str, user_id: str, amount: int
) -> int | None:
    """Return the updated balance or None when insufficient."""
    if amount <= 0:
        raise ValueError("扣除积分必须为正数")
    return await session.scalar(
        update(RustPlayerPoints)
        .where(
            RustPlayerPoints.group_id == group_id,
            RustPlayerPoints.user_id == user_id,
            RustPlayerPoints.points >= amount,
        )
        .values(points=RustPlayerPoints.points - amount)
        .returning(RustPlayerPoints.points)
    )


type RedemptionKey = tuple[str, str, str]  # bot, group, OneBot message


async def get_redemption(key: RedemptionKey) -> RustShopRedemption | None:
    async with get_session() as session:
        row = await session.get(RustShopRedemption, key)
        if row is not None:
            session.expunge(row)
        return row


async def redeem_shop_item(
    key: RedemptionKey,
    user_id: str,
    identifier: str,
    quantity: int,
    *,
    steam_id: str,
    binding_id: int,
    binding_alias: str,
) -> tuple[RustShopRedemption, bool]:
    """Return the journal entry and whether this call owns a paid delivery."""
    quantity = normalize_shop_quantity(quantity)
    item = await find_shop_item_by_identifier(identifier)
    if item is None:
        raise ValueError("未找到该商品，请检查物品 ID 或商品中文名")
    bot_id, group_id, message_id = key
    row = RustShopRedemption(
        bot_id=bot_id,
        group_id=group_id,
        message_id=message_id,
        user_id=user_id,
        steam_id=steam_id,
        binding_id=binding_id,
        binding_alias=binding_alias,
        item_id=item.item_id,
        item_name=item.name,
        quantity=quantity,
        total_cost=item.points_cost * quantity,
        remaining_points=0,
        status="pending",
    )
    try:
        async with get_session() as session, session.begin():
            # 先抢占消息主键，让重复事件在扣款前等待首笔事务提交或回滚。
            session.add(row)
            await session.flush()
            balance = await deduct_group_points(
                session, group_id, user_id, row.total_cost
            )
            if balance is None:
                # 记录这次拒绝，避免充值后重放同一条旧消息变成新的购买。
                points = await session.get(RustPlayerPoints, (group_id, user_id))
                row.remaining_points = points.points if points else 0
                row.status = "declined"
                row.reason = f"积分不足，需要 {row.total_cost} 积分，兑换时有 {row.remaining_points} 积分"
            else:
                row.remaining_points = balance
            await session.flush()
            session.expunge(row)
    except IntegrityError:
        existing = await get_redemption(key)
        if existing is None:
            raise
        return existing, False
    return row, row.status == "pending"


def _transition(row: RustShopRedemption, status: str, reason: str = ""):
    return (
        update(RustShopRedemption)
        .where(
            RustShopRedemption.bot_id == row.bot_id,
            RustShopRedemption.group_id == row.group_id,
            RustShopRedemption.message_id == row.message_id,
            RustShopRedemption.status == row.status,
        )
        .values(status=status, reason=reason)
    )


async def begin_delivery(row: RustShopRedemption) -> None:
    """Commit the handoff before the first possible WebSocket write."""
    async with get_session() as session, session.begin():
        if (
            row.status != "pending"
            or (await session.execute(_transition(row, "attempted"))).rowcount != 1
        ):
            raise RuntimeError("兑换已处理，不能再次发货")
    row.status = "attempted"


async def settle_redemption(
    row: RustShopRedemption, *, refund_reason: str = ""
) -> None:
    """A failed credit must roll back the refund marker as well."""
    status = "refunded" if refund_reason else "confirmed"
    if row.status != "attempted" and not (refund_reason and row.status == "pending"):
        raise RuntimeError("兑换状态不允许本次结算")
    async with get_session() as session, session.begin():
        result = await session.execute(_transition(row, status, refund_reason))
        if result.rowcount != 1:
            raise RuntimeError("兑换已经结算，请核实原记录")
        if refund_reason:
            await _add_points_in_session(
                session, row.group_id, row.user_id, row.total_cost
            )
    row.status = status
    row.reason = refund_reason
