"""Commit Bilibili observations and cursors together, independently of delivery."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, select

from shared.adapter.ids import normalize_target_ids
from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, DynamicTimelineCapture
from shared.push.collection import CollectionContext
from shared.push.legacy_compat import build_request_from_legacy_dynamic_entry
from shared.push.tasks import retry_transaction, sqlite_contention
from shared.push.types import (
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_VIDEO,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_NONE,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    REASON_OFFLINE_BACKLOG,
    TARGET_STATUS_SENT,
    PlannedTarget,
    PushEnqueueRequest,
    from_unix_timestamp,
)
from utils.bilibili_api.dynamic_models import DynamicItem

from .check_logic import compute_first_baseline_last_id

if TYPE_CHECKING:
    from .dynamic_monitor import DynamicMonitor


@dataclass(frozen=True)
class Capture:
    dynamic: DynamicItem
    context: CollectionContext
    at_all: bool

    def dump(self) -> str:
        ctx = asdict(self.context)
        ctx["started_at"] = self.context.started_at.isoformat()
        return json.dumps(
            dict(
                dynamic=self.dynamic.to_snapshot_dict(), context=ctx, at_all=self.at_all
            ),
            ensure_ascii=False,
        )

    @classmethod
    def load(cls, uid: str, raw: str) -> Capture:
        data = json.loads(raw)
        ctx = data["context"]
        if ctx["source_plugin"] != PLUGIN_DYNAMIC_MONITOR or ctx["source_key"] != uid:
            raise ValueError("分页快照与当前订阅来源不符")
        return cls(
            DynamicItem.from_snapshot_dict(data["dynamic"]),
            CollectionContext(
                ctx["run_id"],
                PLUGIN_DYNAMIC_MONITOR,
                uid,
                datetime.fromisoformat(ctx["started_at"]),
                tuple(map(tuple, ctx["epochs"])),
                tuple(map(tuple, ctx["members"])),
            ),
            data["at_all"],
        )

    def request(self, config) -> PushEnqueueRequest:
        dynamic = self.dynamic
        uid = self.context.source_key
        posted = (
            from_unix_timestamp(dynamic.timestamp)
            if dynamic.timestamp_from_api
            else None
        )
        video = dynamic.type == 8
        snippet = (
            dynamic.title
            or dynamic.body_text
            or dynamic.forward_text
            or dynamic.get_type_description()
        )
        deferred = config.enable_screenshot or bool(dynamic.images)
        return PushEnqueueRequest(
            platform=PLATFORM_BILIBILI,
            source_plugin=PLUGIN_DYNAMIC_MONITOR,
            source_key=uid,
            source_name=dynamic.name,
            source_url=dynamic.url,
            event_type=EVENT_TYPE_VIDEO if video else EVENT_TYPE_DYNAMIC,
            event_id=str(dynamic.id),
            event_time=posted,
            event_time_reliable=posted is not None,
            observed_at=self.context.started_at,
            summary=" ".join(snippet.split())[:240],
            enqueue_reason="",
            targets=[
                PlannedTarget(*name.split(":", 1)) for name, _ in self.context.members
            ],
            at_all_configured=self.at_all and config.dynamic_at_all.get(uid, False),
            media_status=MEDIA_STATUS_DEFERRED if deferred else MEDIA_STATUS_NONE,
            media_note="投递前生成动态图片或读取原图" if deferred else None,
            payload={
                "snapshot_kind": "dynamic_item",
                "dynamic": dynamic.to_snapshot_dict(),
                "is_pinned": False,
            },
        )


class StalePoll(Exception):
    pass


class DynamicTimeline:
    def __init__(self, monitor: DynamicMonitor):
        self.monitor = monitor
        self.dispatcher = monitor.dispatcher

    def check(self, uid, generation):
        if self.monitor._stopped or not self.monitor._check_still_valid(
            uid, generation
        ):
            raise StalePoll()

    async def transaction(self, uid, generation, apply):
        async def write():
            async with (
                self.dispatcher.session() as db,
                self.dispatcher.store.worker_transaction(db),
            ):
                self.check(uid, generation)
                result = await apply(db)
                self.check(uid, generation)
                return result

        return await retry_transaction(write, retryable=sqlite_contention)

    async def migrate(self, uid, generation):
        """Consume raw legacy rows once. Never manufacture automatic permission."""
        m = self.monitor
        keys = [key for key in m._pending_targets if key[0] == uid and not key[2]]
        if not keys:
            return

        async def transfer(db):
            state = await db.get(DynamicMonitorState, uid, with_for_update=True)
            if state is None:
                raise StalePoll()
            remaining = []
            for data in json.loads(state.pending_deliveries or "[]"):
                if data.get("is_pinned"):
                    remaining.append(data)
                    continue
                request = build_request_from_legacy_dynamic_entry(uid, data)
                if data.get("event_type") == EVENT_TYPE_VIDEO:
                    request.event_type = EVENT_TYPE_VIDEO
                if not request.event_time_reliable:
                    request.event_time = None
                await self.dispatcher.store.enqueue(request, session=db)
                state.last_dynamic_id = max(
                    state.last_dynamic_id, int(request.event_id)
                )
            state.pending_deliveries = json.dumps(remaining, ensure_ascii=False)
            return state.last_dynamic_id

        last = await self.transaction(uid, generation, transfer)
        self.check(uid, generation)
        m.last_dynamic_ids[uid] = last
        for key in keys:
            m._pending_targets.pop(key, None)

    async def _capture_page(self, uid, generation, posts):
        if not posts:
            return

        async def persist(db):
            table = DynamicTimelineCapture
            existing = set(
                await db.scalars(
                    select(table.dynamic_id).where(
                        table.uid == uid,
                        table.dynamic_id.in_([str(p.dynamic.id) for p in posts]),
                    )
                )
            )
            for post in posts:
                key = str(post.dynamic.id)
                if key not in existing:
                    db.add(table(uid=uid, dynamic_id=key, payload_json=post.dump()))
                    existing.add(key)

        await self.transaction(uid, generation, persist)

    async def _baseline(self, uid, generation, items, pinned):
        last = compute_first_baseline_last_id(items) or 0

        async def persist(db):
            await db.merge(
                DynamicMonitorState(
                    uid=uid,
                    last_dynamic_id=last,
                    initialized=True,
                    pinned_dynamic_id=pinned,
                )
            )

        await self.transaction(uid, generation, persist)
        self.check(uid, generation)
        m = self.monitor
        m.initialized_uids[uid] = True
        m.last_dynamic_ids[uid] = last
        m.pinned_dynamic_ids[uid] = pinned

    async def collect(self, uid, generation):
        m = self.monitor
        await self.migrate(uid, generation)
        cfg = m.config
        original = m._capture(uid)
        cursor = m.last_dynamic_ids.get(uid, 0) if m.initialized_uids.get(uid) else None
        ctx = await self.dispatcher.begin_collection(
            PLUGIN_DYNAMIC_MONITOR, uid, original.groups, original.users
        )
        self.check(uid, generation)
        paged = False

        async def on_page(items):
            nonlocal paged
            paged = True
            posts = []
            observed = utcnow()
            for item in items:
                if item.id <= cursor:
                    continue
                published = from_unix_timestamp(item.timestamp)
                if not item.timestamp_from_api or not published or published > observed:
                    item.timestamp_from_api = False
                    item.timestamp = 0
                posts.append(Capture(item, ctx, cfg.dynamic_at_all.get(uid, False)))
            await self._capture_page(uid, generation, posts)

        result = await m.fetcher.fetch_user_dynamics(
            uid,
            cookie=cfg.bilibili_cookie or None,
            after_id=cursor,
            **({"on_page": on_page} if cursor is not None else {}),
        )
        self.check(uid, generation)
        if not result or m.config.bilibili_cookie != cfg.bilibili_cookie:
            return False
        items, pinned = result
        if cursor is None:
            await self._baseline(uid, generation, items, pinned)
            return True
        if not paged:
            await on_page(items)
        async with self.dispatcher.session() as db:
            rows = (
                await db.execute(
                    select(
                        DynamicTimelineCapture.dynamic_id,
                        DynamicTimelineCapture.payload_json,
                    ).where(DynamicTimelineCapture.uid == uid)
                )
            ).all()
        for key, raw in sorted(rows, key=lambda r: int(r[0])):
            if int(key) > cursor:
                post = Capture.load(uid, raw)
                if post.dynamic.id != int(key):
                    raise ValueError("动态快照与游标不符")
                await self._stage(uid, generation, post, ctx, original)
        await m._poll_pin(uid, generation, items, pinned)
        return True

    async def _stage(self, uid, generation, post, current, original):
        m = self.monitor
        request = post.request(m.config)
        # Captures from an interrupted scan keep their original identities.
        # The running poll and any intervening reload can only narrow them.
        members = dict(current.members)
        addresses = {
            f"{kind}:{address}"
            for kind, ids in (("group", original.groups), ("user", original.users))
            for address in normalize_target_ids(ids)
        }
        request.subscription_scope = {
            key: identity
            for key, identity in post.context.members
            if key in addresses and members.get(key) == identity
        }
        candidates = {(t.target_type, t.target_id) for t in request.targets}
        if post.context.run_id != current.run_id:
            request.enqueue_reason = REASON_OFFLINE_BACKLOG

        async def save(db):
            plan = await self.dispatcher.stage_event(
                request, session=db, collection=post.context, auto_targets=candidates
            )
            state = await db.get(DynamicMonitorState, uid, with_for_update=True)
            if state is None:
                state = DynamicMonitorState(
                    uid=uid,
                    initialized=True,
                    pinned_dynamic_id=m.pinned_dynamic_ids.get(uid),
                )
                db.add(state)
            state.last_dynamic_id = max(state.last_dynamic_id or 0, post.dynamic.id)
            await db.execute(
                delete(DynamicTimelineCapture).filter_by(
                    uid=uid, dynamic_id=request.event_id
                )
            )
            return plan

        plan = await self.transaction(uid, generation, save)
        self.check(uid, generation)
        m.last_dynamic_ids[uid] = post.dynamic.id
        if plan.ticket:
            m._spawn_delivery_task(self._deliver(uid, plan, request.event_type))

    async def _deliver(self, uid, plan, kind):
        async with self.monitor._delivery_locks[uid]:
            task = self.dispatcher.start_auto(plan)
            if task is not None:
                await asyncio.shield(task)
                if kind in (EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO):
                    row = await self.dispatcher.store.get_item(plan.item_id)
                    if row and any(t.status == TARGET_STATUS_SENT for t in row.targets):
                        self.monitor.new_dynamics_total += 1
