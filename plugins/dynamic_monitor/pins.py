"""Per-source pin observations and per-subscription notification baselines."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import nullcontext
from itertools import count
from typing import TYPE_CHECKING

from shared.db.models import DynamicMonitorState
from shared.push.collection import CollectionContext
from shared.push.contracts import ReleaseValidationResult
from shared.push.decisions import next_pin_round
from shared.push.permit import pending_expiry, pending_pin_change
from shared.push.pin_origins import PendingPinChange, pin_origins_with_receipts
from shared.push.subscriptions import capture_subscriptions
from shared.push.types import (
    EVENT_TYPE_PINNED,
    PLUGIN_DYNAMIC_MONITOR,
    REASON_PINNED_CHANGE_BACKLOG,
)

from .check_logic import find_pinned_dynamic, should_notify_pinned_change

if TYPE_CHECKING:
    from .timeline import DynamicTimeline


class PinTracker:
    def __init__(self, timeline: DynamicTimeline):
        self.timeline = timeline
        self.monitor = timeline.monitor
        self.dispatcher = timeline.dispatcher
        self._interrupted = self.dispatcher.pending_pin_changes
        self._locks = defaultdict(asyncio.Lock)
        self._observations = count(1)
        self._applied: dict[str, int] = {}
        self._baselines: dict[str, CollectionContext] = {}

    def forget(self, uid):
        self._baselines.pop(uid, None)
        self._applied.pop(uid, None)

    def begin(self):
        return next(self._observations)

    def baseline(self, ctx, order):
        self._baselines[ctx.source_key] = ctx
        self._applied[ctx.source_key] = order

    async def reconcile(self, uid, generation):
        async with self._locks[uid]:
            await self.timeline.reconcile(uid, generation)

    def poll_fence(self, uid, order, pin):
        previous = self.monitor.pinned_dynamic_ids.get(uid)
        if (
            previous is not None
            and previous != pin
            and order > self._applied.get(uid, 0)
        ):
            return pending_pin_change(uid, previous)
        return nullcontext()

    async def validate(self, item):
        """Never reuse a finished lookup for a later release or network attempt."""
        uid = item.source_key
        m = self.monitor
        config = m.config
        generation = m._check_generation.get(uid, 0)
        if not m.fetcher or m._stopped:
            return ReleaseValidationResult("unverifiable", "置顶监控尚未就绪")
        ctx = await self.dispatcher.begin_collection(
            PLUGIN_DYNAMIC_MONITOR,
            uid,
            config.dynamic_monitor_mapping.get(uid, []),
            config.dynamic_monitor_user_mapping.get(uid, []),
        )
        order = self.begin()
        evidence = []

        async def collect_page(rows):
            # The fetcher's result is unique by ID. A second copy on the
            # same page can carry an earlier timestamp for the ordinary post.
            evidence.extend(rows)

        try:
            result = await m.fetcher.fetch_user_dynamics(
                uid,
                cookie=config.bilibili_cookie or None,
                after_id=None,
                on_page=collect_page,
            )
        except Exception:
            result = None
        if (
            not result
            or config is not m.config
            or not m._check_still_valid(uid, generation)
        ):
            return ReleaseValidationResult(
                "unverifiable", "无法核实当前置顶，等待重新确认"
            )
        items, pin = result
        async with self.timeline.publications(ctx, generation, evidence or items):
            return await self._validate_round(item, ctx, order, generation, items, pin)

    async def _validate_round(self, item, ctx, order, generation, items, pin):
        uid = item.source_key
        if str(pin) != item.event_id:
            # A release is not an automatic poll. Record the new observation
            # without granting delivery to an unselected replacement.
            with pending_expiry(item):
                applied = await self.observe(
                    ctx, order, generation, items, pin, checking=True
                )
            if not applied and self.monitor.pinned_dynamic_ids.get(uid) == int(
                item.event_id
            ):
                return ReleaseValidationResult(
                    "unverifiable", "置顶复核已过期，请重新核实"
                )
            return ReleaseValidationResult("expired", "原置顶已取消或被替换")
        async with self._locks[uid]:
            self.timeline.check(uid, generation)
            await self.timeline.reconcile(uid, generation)
            async with self.dispatcher.session() as db:
                state = await db.get(DynamicMonitorState, uid)
                if state is None:
                    return ReleaseValidationResult(
                        "unverifiable", "无法核实当前置顶轮次"
                    )
                interrupted = self._interrupted.get(uid)
                if (
                    (interrupted and interrupted.matches(state))
                    or state.pinned_dynamic_id != pin
                    or state.pinned_queue_item_id != item.id
                ):
                    return ReleaseValidationResult(
                        "expired", "该置顶提醒已不属于当前轮次"
                    )
            self._applied[uid] = max(order, self._applied.get(uid, 0))
            return ReleaseValidationResult("valid")

    async def observe(
        self, ctx, order, generation, items, pin, *, checking=False, at_all=False
    ) -> bool:
        uid = ctx.source_key
        async with self._locks[uid]:
            self.timeline.check(uid, generation)
            await self.timeline.reconcile(uid, generation)
            if order <= self._applied.get(uid, 0):
                return False
            current = self.monitor.pinned_dynamic_ids.get(uid)
            interrupted = self._interrupted.get(uid)
            if interrupted and interrupted.previous != current:
                self._interrupted.pop(uid, None)
                interrupted = None
            before = self._baselines.get(uid)
            if (
                current == pin
                and not interrupted
                and before
                and before.members == ctx.members
            ):
                self.baseline(ctx, order)
                return True
            dynamic = find_pinned_dynamic(items, pin) if pin else None
            if pin and not dynamic:
                raise ValueError("未取得当前置顶正文")
            epochs = (
                {} if checking or interrupted or not before else dict(before.epochs)
            )

            async def save(db):
                return await self._write(db, ctx, dynamic, epochs, current, at_all)

            if current != pin and current is not None:
                # A rollback restores the old DB pointer, not the continuity
                # of its approval. Keep this evidence across monitor reloads.
                change = self._interrupted.setdefault(uid, PendingPinChange(current))
                change.cleared |= pin is None
            if current != pin or interrupted:
                # An admission failure must not promote a retry to an online change.
                self._baselines.pop(uid, None)
            # An older lookup must not supersede this observation if COMMIT
            # succeeded but the calling task never received its result.
            self._applied[uid] = order
            plan = await self.timeline.transaction(uid, generation, save)
            self.timeline.check(uid, generation)
            self.monitor.pinned_dynamic_ids[uid] = pin
            self._interrupted.pop(uid, None)
            self.baseline(ctx, order)
            if plan and plan.ticket:
                self.monitor._spawn_delivery_task(
                    self.timeline._deliver(uid, plan, EVENT_TYPE_PINNED)
                )

            return True

    async def _write(self, db, ctx, dynamic, epochs, current, at_all):
        from .timeline import Capture, StalePoll

        uid = ctx.source_key
        pin = dynamic.id if dynamic else None
        store = self.dispatcher.store
        config = self.monitor.config
        # Lock subscription identity before the cursor. New subscriptions
        # cannot inherit a previous incarnation's observed or sent pin.
        latest = await capture_subscriptions(
            PLUGIN_DYNAMIC_MONITOR,
            uid,
            config.dynamic_monitor_mapping.get(uid, []),
            config.dynamic_monitor_user_mapping.get(uid, []),
            session=db,
            lock=True,
        )
        scope = {name: sub for name, sub in ctx.members if latest.get(name) == sub}
        state = await db.get(DynamicMonitorState, uid, with_for_update=True)
        if state is None or state.pinned_dynamic_id != current:
            raise StalePoll()
        change = self._interrupted.get(uid)
        if change and not change.matches(state):
            # A different committed item proves the interrupted rotation
            # succeeded despite the lost acknowledgement.
            change = None
        if change:
            change.anchor = state.pinned_queue_item_id
        rotate = current != pin or change is not None
        if rotate:
            await store.expire_by_source(
                PLUGIN_DYNAMIC_MONITOR,
                uid,
                [EVENT_TYPE_PINNED],
                reason="UP 主已取消置顶或置顶发生变化",
                session=db,
            )
        previous = (
            await store.get_item(state.pinned_queue_item_id, session=db)
            if state.pinned_queue_item_id
            else None
        )
        # While the same pin is current, an in-flight body can still be
        # explicitly rejected. Only a transition needs a provisional baseline.
        saved = pin_origins_with_receipts(state, previous, include_in_flight=rotate)
        origins = {}
        for name, sub in scope.items():
            old = saved.get(name)
            if old and old[0] == sub:
                origins[name] = old[1]
            elif state.pin_origins is None and not sub:
                origins[name] = current
        if not rotate:
            state.pin_origins = {
                name: [sub, origins.get(name, pin)] for name, sub in scope.items()
            }
            return None

        state.pinned_dynamic_id = pin
        state.pinned_queue_item_id = None
        if (change and change.cleared) or not should_notify_pinned_change(pin, current):
            state.pin_origins = (
                {name: [sub, pin] for name, sub in scope.items()} if pin else {}
            )
            return None

        origins = {
            name: origin for name, origin in origins.items() if origin and origin != pin
        }
        state.pin_origins = {
            name: [sub, origins.get(name, pin)] for name, sub in scope.items()
        }
        if not origins:
            return None

        capture = Capture(dynamic, ctx, at_all)
        request = capture.request(config)
        request.event_type = EVENT_TYPE_PINNED
        request.targets = [
            t for t in request.targets if f"{t.target_type}:{t.target_id}" in origins
        ]
        request.subscription_scope = {name: scope[name] for name in origins}
        request.pin_round = await next_pin_round(db, uid, request.event_id)
        request.payload.update(
            is_pinned=True,
            previous_pinned_id=next(iter(origins.values())),
            pin_origins=origins,
        )
        online = dict(ctx.epochs)
        candidates = {
            (t.target_type, t.target_id)
            for t in request.targets
            if t.resolved_channel() in epochs
            and epochs[t.resolved_channel()] == online.get(t.resolved_channel())
        }
        if len(candidates) < len(request.targets):
            request.enqueue_reason = REASON_PINNED_CHANGE_BACKLOG
        plan = await self.dispatcher.stage_event(
            request,
            session=db,
            collection=ctx,
            auto_targets=candidates,
            reopen_terminal=True,
        )
        state.pinned_queue_item_id = plan.item_id or None
        return plan
