"""Commit Bilibili observations and cursors together, independently of delivery."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, replace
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
    REASON_UNRELIABLE_EVENT_TIME,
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
    later_timestamp: int | float | None = None

    @property
    def timestamp(self) -> int | float | None:
        first = self.dynamic.timestamp if self.dynamic.timestamp_from_api else None
        if first is None or self.later_timestamp is None:
            return first or self.later_timestamp
        return min(first, self.later_timestamp)

    def narrow(self, published: datetime | None) -> Capture:
        if published is not None:
            stamp = published.timestamp()
            if self.timestamp is None or stamp < self.timestamp:
                return replace(self, later_timestamp=stamp)
        return self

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

    def _page_times(self, uid, items, cursor):
        known, staged = {}, {}
        observed = utcnow()
        for item in items:
            published = from_unix_timestamp(item.timestamp)
            if not item.timestamp_from_api or not published or published > observed:
                item.timestamp_from_api = False
                item.timestamp = 0
                continue
            key = str(item.id)
            times = staged if item.id > cursor else known
            times[key] = min(times.get(key, published), published)
        self.dispatcher.publications.remember(uid, staged)
        return known

    def _remember_page(self, uid, items, cursor, ctx, at_all):
        # Freeze the full page before any cancellable work. A live DynamicItem
        # or a later read of the config is not a snapshot of first observation.
        pages = self.dispatcher.publications.uncommitted_pages
        originals = {}
        for item in items:
            if item.id <= cursor:
                continue
            key = str(item.id)
            pending = pages.setdefault(uid, {})
            if key not in pending:
                pending[key] = Capture(item, ctx, at_all).dump()
            originals[key] = pending[key]
        return originals

    async def _narrow_pending(self, uid, generation, known):
        await self.dispatcher.publications.narrow(
            uid, known, lambda apply: self.transaction(uid, generation, apply)
        )

    async def retry_publications(self, uid, generation, event_id=None):
        publications = self.dispatcher.publications
        failed = publications.pending(uid, event_id)
        cursor = self.monitor.last_dynamic_ids.get(uid, 0)
        originals = {}
        if event_id is None:
            for key, raw in publications.uncommitted_pages.get(uid, {}).items():
                if int(key) > cursor:
                    originals[key] = raw
        if not failed and not originals:
            return
        await self._narrow_pending(
            uid,
            generation,
            {key: at for key, at in failed.items() if int(key) <= cursor},
        )
        staged = {key for key in failed if int(key) > cursor}
        if staged or originals:
            await self._capture_page(uid, generation, originals, keys=staged)

    async def _capture_page(self, uid, generation, originals, *, keys=()):
        keys = originals.keys() | set(keys)
        if keys:
            async with self.dispatcher.publications.lock(uid):
                await self._persist_page(uid, generation, originals, keys)

    async def _persist_page(self, uid, generation, originals, keys):
        publications = self.dispatcher.publications
        pending = publications.pending(uid)
        table = DynamicTimelineCapture

        async def persist(db):
            existing = {
                row.dynamic_id: row
                for row in await db.scalars(
                    select(table)
                    .where(table.uid == uid, table.dynamic_id.in_(keys))
                    .with_for_update()
                )
            }
            for key in keys:
                row = existing.get(key)
                if row is None:
                    if key not in originals:
                        continue
                    row = table(uid=uid, dynamic_id=key, payload_json=originals[key])
                    db.add(row)
                if key in pending:
                    first = Capture.load(uid, row.payload_json)
                    corrected = first.narrow(pending[key])
                    if corrected is not first:
                        row.payload_json = corrected.dump()
            return originals.keys() | existing.keys()

        saved = await self.transaction(uid, generation, persist)
        if buffered := publications.uncommitted_pages.get(uid):
            # A UID may have been removed and re-added while awaiting COMMIT.
            for key, raw in originals.items():
                if buffered.get(key) is raw:
                    del buffered[key]
            if not buffered:
                del publications.uncommitted_pages[uid]
        publications.committed(
            uid, {key: pending[key] for key in saved if key in pending}
        )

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
        await self.reconcile(uid, generation)
        await self.migrate(uid, generation)
        await self.retry_publications(uid, generation)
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
            self.check(uid, generation)
            known = self._page_times(uid, items, cursor)
            originals = self._remember_page(
                uid, items, cursor, ctx, cfg.dynamic_at_all.get(uid, False)
            )
            await self._narrow_pending(uid, generation, known)
            await self._capture_page(uid, generation, originals)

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
            keys = await db.scalars(
                select(DynamicTimelineCapture.dynamic_id).where(
                    DynamicTimelineCapture.uid == uid
                )
            )
        for key in sorted(keys, key=int):
            if int(key) > cursor:
                await self._stage(uid, generation, key, ctx, original)
        await m._poll_pin(uid, generation, items, pinned)
        return True

    async def _stage(self, uid, generation, key, current, original):
        m = self.monitor
        publications = self.dispatcher.publications
        async with publications.lock(uid):
            pending = publications.pending(uid, key)

            async def save(db):
                row = await db.get(
                    DynamicTimelineCapture, (uid, key), with_for_update=True
                )
                if row is None:
                    raise StalePoll()
                post = Capture.load(uid, row.payload_json).narrow(pending.get(key))
                if post.dynamic.id != int(key):
                    raise ValueError("动态快照与游标不符")
                return await self._admit(db, post, current, original)

            plan, kind = await self.transaction(uid, generation, save)
            publications.committed(uid, pending)
            self.check(uid, generation)
            m.last_dynamic_ids[uid] = int(key)
        if plan.ticket:
            m._spawn_delivery_task(self._deliver(uid, plan, kind))

    async def _admit(self, db, post, current, original):
        m = self.monitor
        uid = post.context.source_key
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
        return plan, request.event_type

    async def _deliver(self, uid, plan, kind):
        async with self.monitor._delivery_locks[uid]:
            task = self.dispatcher.start_auto(plan)
            if task is not None:
                await asyncio.shield(task)
                if kind in (EVENT_TYPE_DYNAMIC, EVENT_TYPE_VIDEO):
                    row = await self.dispatcher.store.get_item(plan.item_id)
                    if row and any(t.status == TARGET_STATUS_SENT for t in row.targets):
                        self.monitor.new_dynamics_total += 1
