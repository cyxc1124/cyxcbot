"""动态监控运行时状态的 DB 持久化。"""

import asyncio
import json
from collections import defaultdict
from typing import Any, Callable, Dict, Optional

from nonebot_plugin_orm import get_session
from sqlalchemy import select

from shared.db.models import DynamicMonitorState
from shared.notify.delivery import PendingDelivery


class DynamicMonitorStateStore:
    """负责 DynamicMonitor 运行时状态的加载、持久化与删除。"""

    def __init__(self) -> None:
        self._persist_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def load(
        self,
        *,
        uids: list[str],
        last_dynamic_ids: Dict[str, int],
        initialized_uids: Dict[str, bool],
        pinned_dynamic_ids: Dict[str, Optional[int]],
        pending_targets: dict[tuple[str, int | str, bool], PendingDelivery]
        | None = None,
        pinned_enqueued_in_cycle: set[tuple[str, int | str]] | None = None,
    ) -> None:
        for uid in uids:
            if uid not in pinned_dynamic_ids:
                pinned_dynamic_ids[uid] = None

        if not uids:
            return

        async with get_session() as session:
            async with session.begin():
                rows = (
                    await session.scalars(
                        select(DynamicMonitorState).where(
                            DynamicMonitorState.uid.in_(uids)
                        )
                    )
                ).all()
                by_uid = {row.uid: row for row in rows}

                for uid in uids:
                    if pending_targets is not None:
                        for key in [key for key in pending_targets if key[0] == uid]:
                            pending_targets.pop(key)
                    if pinned_enqueued_in_cycle is not None:
                        for pkey in [
                            k for k in pinned_enqueued_in_cycle if k[0] == uid
                        ]:
                            pinned_enqueued_in_cycle.discard(pkey)
                    row = by_uid.get(uid)
                    if row:
                        last_dynamic_ids[uid] = row.last_dynamic_id
                        initialized_uids[uid] = row.initialized
                        pinned_dynamic_ids[uid] = row.pinned_dynamic_id
                        if pending_targets is not None:
                            for data in json.loads(row.pending_deliveries or "[]"):
                                key = (uid, data["dynamic_id"], data["is_pinned"])
                                pending_targets[key] = PendingDelivery.from_data(data)
                                if (
                                    pinned_enqueued_in_cycle is not None
                                    and data.get("is_pinned")
                                    and data.get("enqueued_in_cycle")
                                ):
                                    pinned_enqueued_in_cycle.add(
                                        (uid, data["dynamic_id"])
                                    )
                    else:
                        last_dynamic_ids[uid] = 0
                        initialized_uids[uid] = False

    async def _write_row(
        self,
        session: Any,
        uid: str,
        *,
        last_dynamic_ids: Dict[str, int],
        initialized_uids: Dict[str, bool],
        pinned_dynamic_ids: Dict[str, Optional[int]],
        pending_targets: dict[tuple[str, int | str, bool], PendingDelivery]
        | None = None,
        pinned_enqueued_in_cycle: set[tuple[str, int | str]] | None = None,
        check_still_valid: Optional[Callable[[], bool]] = None,
    ) -> None:
        row = await session.get(DynamicMonitorState, uid)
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
            for key, pending in pending_targets.items():
                if key[0] != uid:
                    continue
                entry = {
                    "dynamic_id": key[1],
                    "is_pinned": key[2],
                    **pending.to_data(),
                }
                if (
                    key[2]
                    and pinned_enqueued_in_cycle is not None
                    and (key[0], key[1]) in pinned_enqueued_in_cycle
                ):
                    entry["enqueued_in_cycle"] = True
                entries.append(entry)
            row.pending_deliveries = json.dumps(entries, ensure_ascii=False)

    async def persist(
        self,
        uid: str,
        *,
        last_dynamic_ids: Dict[str, int],
        initialized_uids: Dict[str, bool],
        pinned_dynamic_ids: Dict[str, Optional[int]],
        pending_targets: dict[tuple[str, int | str, bool], PendingDelivery]
        | None = None,
        pinned_enqueued_in_cycle: set[tuple[str, int | str]] | None = None,
        check_still_valid: Optional[Callable[[], bool]] = None,
        session: Any = None,
    ) -> None:
        if check_still_valid is not None and not check_still_valid():
            return
        if session is not None:
            await self._write_row(
                session,
                uid,
                last_dynamic_ids=last_dynamic_ids,
                initialized_uids=initialized_uids,
                pinned_dynamic_ids=pinned_dynamic_ids,
                pending_targets=pending_targets,
                pinned_enqueued_in_cycle=pinned_enqueued_in_cycle,
                check_still_valid=check_still_valid,
            )
            return
        async with self._persist_locks[uid]:
            if check_still_valid is not None and not check_still_valid():
                return
            async with get_session() as db:
                async with db.begin():
                    await self._write_row(
                        db,
                        uid,
                        last_dynamic_ids=last_dynamic_ids,
                        initialized_uids=initialized_uids,
                        pinned_dynamic_ids=pinned_dynamic_ids,
                        pending_targets=pending_targets,
                        pinned_enqueued_in_cycle=pinned_enqueued_in_cycle,
                        check_still_valid=check_still_valid,
                    )

    async def delete(self, uid: str) -> None:
        async with self._persist_locks[uid]:
            async with get_session() as session:
                async with session.begin():
                    row = await session.get(DynamicMonitorState, uid)
                    if row:
                        await session.delete(row)
