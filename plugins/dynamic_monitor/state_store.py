"""动态监控运行时状态的 DB 持久化。"""

import json
from typing import Callable, Dict, Optional

from nonebot_plugin_orm import get_session
from sqlalchemy import delete, literal, select

from shared.db.models import (
    DynamicMonitorState,
    DynamicTimelineCapture,
    PushSubscriptionState,
)
from shared.notify.delivery import (
    PendingDelivery,
    pending_event_time,
    pending_observed_at,
)
from shared.push.subscriptions import pending_members
from shared.push.types import PLUGIN_DYNAMIC_MONITOR


def _with_subscriptions(query, uid):
    return query.outerjoin(
        PushSubscriptionState,
        (PushSubscriptionState.source_plugin == PLUGIN_DYNAMIC_MONITOR)
        & (PushSubscriptionState.source_key == uid),
    )


def _filter_pending(data: dict, subscription: PushSubscriptionState | None) -> None:
    data["groups"], data["users"] = pending_members(
        subscription,
        data["groups"],
        data["users"],
        observed_at=pending_observed_at(data),
        event_time=None if data["is_pinned"] else pending_event_time(data),
    )


class DynamicMonitorStateStore:
    """负责 DynamicMonitor 运行时状态的加载、持久化与删除。"""

    async def load(
        self,
        *,
        uids: list[str],
        last_dynamic_ids: Dict[str, int],
        initialized_uids: Dict[str, bool],
        pinned_dynamic_ids: Dict[str, Optional[int]],
        pending_targets: dict[tuple[str, int | str, bool], PendingDelivery]
        | None = None,
    ) -> None:
        for uid in uids:
            if uid not in pinned_dynamic_ids:
                pinned_dynamic_ids[uid] = None

        if not uids:
            return

        async with get_session() as session:
            async with session.begin():
                rows = await session.execute(
                    _with_subscriptions(
                        select(DynamicMonitorState, PushSubscriptionState),
                        DynamicMonitorState.uid,
                    ).where(DynamicMonitorState.uid.in_(uids))
                )
                by_uid = {row.uid: (row, membership) for row, membership in rows}

                for uid in uids:
                    if pending_targets is not None:
                        for key in [key for key in pending_targets if key[0] == uid]:
                            pending_targets.pop(key)
                    row, membership = by_uid.get(uid, (None, None))
                    if row:
                        last_dynamic_ids[uid] = row.last_dynamic_id
                        initialized_uids[uid] = row.initialized
                        pinned_dynamic_ids[uid] = row.pinned_dynamic_id
                        if pending_targets is not None:
                            for data in json.loads(row.pending_deliveries or "[]"):
                                key = (uid, data["dynamic_id"], data["is_pinned"])
                                _filter_pending(data, membership)
                                pending_targets[key] = PendingDelivery.from_data(data)
                    else:
                        last_dynamic_ids[uid] = 0
                        initialized_uids[uid] = False

    async def persist(
        self,
        uid: str,
        *,
        last_dynamic_ids: Dict[str, int],
        initialized_uids: Dict[str, bool],
        pinned_dynamic_ids: Dict[str, Optional[int]],
        pending_targets: dict[tuple[str, int | str, bool], PendingDelivery]
        | None = None,
        check_still_valid: Optional[Callable[[], bool]] = None,
    ) -> None:
        if check_still_valid is not None and not check_still_valid():
            return
        async with get_session() as session:
            async with session.begin():
                # 首次保存可能还没有监控状态行，仍需在同次查询中取得订阅下界。
                source = select(literal(uid).label("uid")).subquery()
                row, membership = (
                    await session.execute(
                        _with_subscriptions(
                            select(DynamicMonitorState, PushSubscriptionState)
                            .select_from(source)
                            .outerjoin(
                                DynamicMonitorState,
                                DynamicMonitorState.uid == source.c.uid,
                            ),
                            source.c.uid,
                        )
                    )
                ).one()
                if check_still_valid is not None and not check_still_valid():
                    return
                if not row:
                    row = DynamicMonitorState(uid=uid)
                    session.add(row)
                row.last_dynamic_id = last_dynamic_ids.get(uid, 0)
                row.initialized = initialized_uids.get(uid, False)
                row.pinned_dynamic_id = pinned_dynamic_ids.get(uid)
                if pending_targets is not None:
                    entries = []
                    for (owner, dynamic_id, pinned), pending in pending_targets.items():
                        if owner != uid:
                            continue
                        data = dict(
                            pending.to_data(), dynamic_id=dynamic_id, is_pinned=pinned
                        )
                        _filter_pending(data, membership)
                        pending.groups, pending.users = data["groups"], data["users"]
                        entries.append(data)
                    row.pending_deliveries = json.dumps(entries, ensure_ascii=False)

    async def delete(self, uid: str) -> None:
        async with get_session() as session:
            async with session.begin():
                await session.execute(delete(DynamicTimelineCapture).filter_by(uid=uid))
                row = await session.get(DynamicMonitorState, uid)
                if row:
                    await session.delete(row)
