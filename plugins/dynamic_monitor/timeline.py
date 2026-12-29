"""Commit Bilibili observations and cursors together, independently of delivery."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from nonebot.log import logger
from sqlalchemy import delete, select

from shared.adapter.ids import normalize_target_ids
from shared.db.defaults import utcnow
from shared.db.models import DynamicMonitorState, DynamicTimelineCapture
from shared.push.collection import CollectionContext
from shared.push.decisions import earlier_dynamic_publications
from shared.push.legacy_compat import build_request_from_legacy_dynamic_entry
from shared.push.permit import pending_publications
from shared.push.tasks import finish_handoff, retry_transaction, sqlite_contention
from shared.push.types import (
    EVENT_TYPE_DYNAMIC,
    EVENT_TYPE_VIDEO,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_NONE,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    REASON_OFFLINE_BACKLOG,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_SENT,
    PlannedTarget,
    PushEnqueueRequest,
    from_unix_timestamp,
)
from utils.bilibili_api.dynamic_models import DynamicItem

from .check_logic import compute_first_baseline_last_id
from .pins import PinTracker

if TYPE_CHECKING:
    from .dynamic_monitor import DynamicMonitor


@dataclass(frozen=True)
class Capture:
    dynamic: DynamicItem
    context: CollectionContext
    at_all: bool
    later_timestamp: int | float | None = None

    @property
    def timestamp(self) -> int | float | None:
        first = self.dynamic.timestamp if self.dynamic.timestamp_from_api else None
        if first is None or self.later_timestamp is None:
            return first or self.later_timestamp
        return min(first, self.later_timestamp)

    def dump(self) -> str:
        ctx = asdict(self.context)
        ctx["started_at"] = self.context.started_at.isoformat()
        return json.dumps(
            dict(
                dynamic=self.dynamic.to_snapshot_dict(),
                context=ctx,
                at_all=self.at_all,
                later_timestamp=self.later_timestamp,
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
            data.get("later_timestamp"),
        )

    def request(self, config) -> PushEnqueueRequest:
        dynamic = self.dynamic
        uid = self.context.source_key
        posted = from_unix_timestamp(self.timestamp)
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
        self.pins = PinTracker(self)
        self._uncertain: set[str] = set()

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

        try:
            return await retry_transaction(write, retryable=sqlite_contention)
        except Exception, asyncio.CancelledError:
            # Cancellation or disconnection can arrive after COMMIT succeeded.
            self._uncertain.add(uid)
            raise

    async def reconcile(self, uid, generation):
        if uid not in self._uncertain:
            return
        async with self.dispatcher.session() as db:
            state = await db.get(DynamicMonitorState, uid)
        self.check(uid, generation)
        if state is not None:
            self.monitor.initialized_uids[uid] = state.initialized
            self.monitor.last_dynamic_ids[uid] = state.last_dynamic_id
            self.monitor.pinned_dynamic_ids[uid] = state.pinned_dynamic_id
        self._uncertain.discard(uid)

    async def migrate(self, uid, generation):
        """Consume raw legacy rows once. Never manufacture automatic permission."""
        m = self.monitor
        keys = [key for key in m._pending_targets if key[0] == uid]
        if not keys:
            return

        async def transfer(db):
            state = await db.get(DynamicMonitorState, uid, with_for_update=True)
            if state is None:
                raise StalePoll()
            entries = json.loads(state.pending_deliveries or "[]")
            # Old monitors retained at most one current replacement. A restored
            # pending pin needs its old baseline until a body receipt exists.
            pin = next(
                (entry for entry in reversed(entries) if entry.get("is_pinned")), None
            )
            for data in entries:
                if data.get("is_pinned") and data is not pin:
                    continue
                request = build_request_from_legacy_dynamic_entry(uid, data)
                if data.get("event_type") == EVENT_TYPE_VIDEO and data is not pin:
                    request.event_type = EVENT_TYPE_VIDEO
                if not request.event_time_reliable:
                    request.event_time = None
                if data is pin:
                    request.payload["previous_pinned_id"] = state.pinned_dynamic_id
                out = await self.dispatcher.store.enqueue(request, session=db)
                if data is pin:
                    state.pinned_dynamic_id = int(request.event_id)
                    state.pinned_queue_item_id = out.item_id or None
                    state.pin_origins = None
                else:
                    state.last_dynamic_id = max(
                        state.last_dynamic_id, int(request.event_id)
                    )
            state.pending_deliveries = "[]"
            return state.last_dynamic_id, state.pinned_dynamic_id

        last, pinned = await self.transaction(uid, generation, transfer)
        self.check(uid, generation)
        m.last_dynamic_ids[uid] = last
        m.pinned_dynamic_ids[uid] = pinned
        for key in keys:
            m._pending_targets.pop(key, None)

    @staticmethod
    def _publication_proofs(uid, known):
        return {
            key: PushEnqueueRequest(
                platform=PLATFORM_BILIBILI,
                source_plugin=PLUGIN_DYNAMIC_MONITOR,
                source_key=uid,
                event_type=EVENT_TYPE_DYNAMIC,
                event_id=key,
                event_time=at,
                enqueue_reason="",
                targets=[],
                subscription_scope={},
            )
            for key, at in known.items()
        }

    async def _narrow_pending(self, uid, generation, known, proofs, retain_only):
        async with self.dispatcher.session() as db:
            changed = await earlier_dynamic_publications(db, uid, known)
        retain_only(changed)
        if not changed:
            return

        async def narrow(db):
            for key in sorted(changed):
                await self.dispatcher.store.enqueue(proofs[key], session=db)

        await self.transaction(uid, generation, narrow)

    async def _capture_page(self, uid, generation, posts):
        if not posts:
            return

        async def persist(db):
            table = DynamicTimelineCapture
            existing = {
                row.dynamic_id: row
                for row in await db.scalars(
                    select(table)
                    .where(
                        table.uid == uid,
                        table.dynamic_id.in_([str(p.dynamic.id) for p in posts]),
                    )
                    .with_for_update()
                )
            }
            for post in posts:
                key = str(post.dynamic.id)
                row = existing.get(key)
                if row is None:
                    row = table(uid=uid, dynamic_id=key, payload_json=post.dump())
                    db.add(row)
                    existing[key] = row
                elif post.dynamic.timestamp_from_api:
                    first = Capture.load(uid, row.payload_json)
                    timestamp = post.dynamic.timestamp
                    if first.timestamp is None or timestamp < first.timestamp:
                        row.payload_json = replace(
                            first, later_timestamp=timestamp
                        ).dump()

        await self.transaction(uid, generation, persist)

    async def _baseline(self, uid, generation, items, pinned, ctx, order):
        last = compute_first_baseline_last_id(items) or 0

        async def persist(db):
            await db.merge(
                DynamicMonitorState(
                    uid=uid,
                    last_dynamic_id=last,
                    initialized=True,
                    pinned_dynamic_id=pinned,
                    pin_origins={
                        name: [identity, pinned] for name, identity in ctx.members
                    }
                    if pinned
                    else {},
                )
            )

        await self.transaction(uid, generation, persist)
        self.check(uid, generation)
        m = self.monitor
        m.initialized_uids[uid] = True
        m.last_dynamic_ids[uid] = last
        m.pinned_dynamic_ids[uid] = pinned
        self.pins.baseline(ctx, order)

    async def collect(self, uid, generation):
        m = self.monitor
        await self.pins.reconcile(uid, generation)
        await self.migrate(uid, generation)
        cfg = m.config
        original = m._capture(uid)
        cursor = m.last_dynamic_ids.get(uid, 0) if m.initialized_uids.get(uid) else None
        ctx = await self.dispatcher.begin_collection(
            PLUGIN_DYNAMIC_MONITOR, uid, original.groups, original.users
        )
        self.check(uid, generation)
        paged = False
        pin_ok = True
        order = self.pins.begin()

        async def on_page(items, first_pin=None):
            nonlocal paged, pin_ok
            first = not paged
            paged = True
            posts = []
            known = {}
            observed = utcnow()
            for item in items:
                published = from_unix_timestamp(item.timestamp)
                if not item.timestamp_from_api or not published or published > observed:
                    item.timestamp_from_api = False
                    item.timestamp = 0
                if item.id > cursor:
                    posts.append(Capture(item, ctx, cfg.dynamic_at_all.get(uid, False)))
                elif item.timestamp_from_api:
                    key = str(item.id)
                    known[key] = min(known.get(key, published), published)

            self.check(uid, generation)
            check_pin = first and cfg.bilibili_cookie == m.config.bilibili_cookie
            new_pin = (
                first_pin
                if first_pin is not None
                else next((item.id for item in items if item.is_pinned), None)
            )
            # Both guards must precede the first database await. Linearize
            # pin rotation under the same UID lock as release validation,
            # before an unrelated capture can wait for a writer.
            proofs = self._publication_proofs(uid, known)
            with pending_publications(proofs) as retain_only:
                try:
                    if check_pin:
                        with self.pins.poll_fence(uid, order, new_pin):
                            await self.pins.observe(
                                ctx,
                                order,
                                generation,
                                items,
                                new_pin,
                                at_all=cfg.dynamic_at_all.get(uid, False),
                            )
                except StalePoll:
                    raise
                except Exception:
                    pin_ok = False
                    logger.opt(exception=True).warning(
                        "UP 主 {} 置顶状态保存失败，保留原轮次", uid
                    )
                finally:
                    if known:
                        await finish_handoff(
                            self._narrow_pending(
                                uid, generation, known, proofs, retain_only
                            )
                        )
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
            await self._baseline(uid, generation, items, pinned, ctx, order)
            return True
        if not paged:
            await on_page(items, pinned)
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
        return pin_ok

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
        if post.later_timestamp and not post.dynamic.timestamp_from_api:
            candidates.clear()
            request.enqueue_reason = REASON_UNRELIABLE_EVENT_TIME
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
