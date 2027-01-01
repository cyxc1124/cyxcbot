"""Keep live session transitions, recipient evidence and approvals atomic."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from contextlib import ExitStack
from itertools import count, product
from types import SimpleNamespace

from nonebot.log import logger

from shared.adapter.ids import live_room_number, normalize_target_id
from shared.db.defaults import utcnow
from shared.db.models import LiveMonitorState, PushSubscriptionState
from shared.push.legacy_compat import build_request_from_legacy_live_entry
from shared.push.live_sources import (
    confirmed_live_starts,
    live_alias_claims,
    live_session_id,
    live_stops,
    preserve_live_stops,
    retain_pending_stops,
)
from shared.push.permit import pending_expiry
from shared.push.policy import read_policy
from shared.push.subscriptions import capture_subscriptions, members_at
from shared.push.tasks import finish_handoff, retry_transaction, sqlite_contention
from shared.push.types import (
    EVENT_TYPE_LIVE_END as END,
)
from shared.push.types import (
    EVENT_TYPE_LIVE_START as START,
)
from shared.push.types import (
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_NONE,
    PLATFORM_BILIBILI,
    REASON_LIVE_RECOVERY,
    PlannedTarget,
    PushEnqueueRequest,
    dedupe_key_for,
    from_unix_timestamp,
)
from shared.push.types import (
    PLUGIN_LIVE_MONITOR as PLUGIN,
)
from utils.bilibili_api import LiveStatus, api_manager

from .models import LiveRoomState
from .state_store import _restore_pending


def valid_observation(key, room):
    return (
        room is not None
        and int(key) in (room.room_id, room.short_room_id)
        and room.room_id > 0
        and room.live_status
        in (LiveStatus.LIVE, LiveStatus.PREPARING, LiveStatus.ROUND)
        and type(room.live_start_time) is int
        and 0 <= room.live_start_time <= int(utcnow().timestamp())
    )


class LiveSessions:
    def __init__(self, monitor):
        self.m = monitor
        self.d = monitor.dispatcher
        self.locks = defaultdict(asyncio.Lock)
        self.orders = count(1)
        self.applied = {}
        self.previous = {}
        self.active = set()
        self.deliveries = set()
        self.stopped = False

    def forget(self, key):
        self.previous.pop(key, None)
        self.applied.pop(key, None)

    async def stop(self):
        self.stopped = True
        for task in list(self.active):
            task.cancel()
        await asyncio.gather(*self.active, *self.deliveries, return_exceptions=True)

    def current(self, key, state):
        return (
            not self.stopped
            and self.m._is_active_room(key)
            and self.m.room_states.get(key) is state
        )

    async def check(self, key, *, raise_errors=False):
        state = self.m.room_states.get(key)
        if not state or not self.current(key, state):
            return False
        self.m.checks_total += 1
        task = asyncio.create_task(self.poll(key, state))
        self.active.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self.stopped:
                return False
            raise
        except Exception as exc:
            if raise_errors:
                raise
            logger.warning(
                "直播间 {} 场次写入未确认（{}），下一轮重新核对",
                key,
                type(exc).__name__,
            )
            return False
        finally:
            self.active.discard(task)

    async def supersede(self, item, state, room):
        """Called under the room lock. A release can observe a successor before the poller."""
        key = item.source_key
        stamp = room.live_start_time
        session = f"{room.room_id}:{stamp}"

        async def write():
            async with self.d.session() as db, self.d.store.worker_transaction(db):
                cfg = self.m.config
                await capture_subscriptions(
                    PLUGIN,
                    key,
                    cfg.live_monitor_mapping.get(key, []),
                    cfg.live_monitor_user_mapping.get(key, []),
                    session=db,
                    lock=True,
                )
                row = await db.get(LiveMonitorState, key, with_for_update=True)
                if not row or not row.start_time or stamp <= row.start_time:
                    return False
                if (
                    live_session_id(row, json.loads(row.pending_notifications or "{}"))
                    != item.event_id
                ):
                    return False
                await preserve_live_stops(db, row)
                await self.d.store.expire_by_source(
                    PLUGIN,
                    key,
                    [START, END],
                    reason="直播场次已更换",
                    exclude_event_id=session,
                    session=db,
                )
                # Do not create or approve a new reminder on an admin's recheck.
                row.start_time = stamp
                row.previous_status = LiveStatus.UNKNOWN.name
                row.pending_notifications = json.dumps(
                    {
                        "session_id": session,
                        "observed_start_only": room.is_living(),
                        "last_live_room_info": room.to_dict(),
                    },
                    ensure_ascii=False,
                )
                if not self.current(key, state) or cfg is not self.m.config:
                    raise RuntimeError("直播监控已更新")
                return True

        with ExitStack() as fences:
            for kind in (START, END):
                fences.enter_context(
                    pending_expiry(
                        SimpleNamespace(
                            source_plugin=PLUGIN,
                            platform=PLATFORM_BILIBILI,
                            event_type=kind,
                            source_key=key,
                            event_id=item.event_id,
                        )
                    )
                )

            async def persist():
                if not await retry_transaction(write, retryable=sqlite_contention):
                    return False
                state.start_time = stamp
                self.applied[key] = next(self.orders)
                self.previous.pop(key, None)
                return True

            return await finish_handoff(persist())

    async def poll(self, key, state):
        cfg = self.m.config
        ctx = await self.d.begin_collection(
            PLUGIN,
            key,
            cfg.live_monitor_mapping.get(key, []),
            cfg.live_monitor_user_mapping.get(key, []),
        )
        order = next(self.orders)
        room, user = await api_manager.get_room_and_user_info(int(key))
        if (
            cfg is not self.m.config
            or not self.current(key, state)
            or not valid_observation(key, room)
        ):
            return False
        if order <= self.applied.get(key, 0):
            return True
        start = room.live_start_time
        live = room.live_status == LiveStatus.LIVE
        observed = state.last_live_room_info
        rebound = observed is not None and observed.room_id != room.room_id
        if start and start < state.start_time and not rebound:
            return False
        if live and not start:
            # An unidentifiable live room cannot establish a releaseable event.
            return False
        with ExitStack() as fences:
            changed = rebound or start > state.start_time
            if state.start_time and (not live or changed):
                # 旧短号队列使用输入号作为场次前缀，新队列使用实际房间号。
                prefixes = {live_room_number(key)}
                if observed:
                    prefixes.add(str(observed.room_id))
                for kind, prefix in product(
                    [START, END] if changed else [START], prefixes
                ):
                    fences.enter_context(
                        pending_expiry(
                            SimpleNamespace(
                                source_plugin=PLUGIN,
                                platform=PLATFORM_BILIBILI,
                                event_type=kind,
                                source_key=key,
                                event_id=f"{prefix}:{state.start_time}",
                            )
                        )
                    )
            async with self.locks[str(room.room_id)]:
                if order <= self.applied.get(key, 0):
                    return True
                if not self.current(key, state) or cfg is not self.m.config:
                    return False
                before = self.previous.get(key)
                self.applied[key] = order
                self.previous.pop(key, None)

                async def write():
                    async with (
                        self.d.session() as db,
                        self.d.store.worker_transaction(db),
                    ):
                        result = await self.transition(db, ctx, before, room, user)
                        if not self.current(key, state) or cfg is not self.m.config:
                            raise RuntimeError("直播监控已更新")
                        return result

                result = await retry_transaction(write, retryable=sqlite_contention)
                if result is None or not self.current(key, state):
                    return False
                stamp, plan = result
                state.sync_observed_status(
                    room, room.live_status, new_user_info=user, start_time=stamp
                )
                state.clear_pending_start()
                state.clear_pending_end()
                self.m.initialized_rooms[key] = True
                self.previous[key] = ctx
                if plan and plan.ticket:
                    task = self.d.start_auto(plan)
                    if task:
                        self.deliveries.add(task)
                        task.add_done_callback(self.deliveries.discard)
                return True

    async def transition(self, db, ctx, before, room, user):
        key = ctx.source_key
        cfg = self.m.config
        await read_policy(db, lock=True)
        current = await capture_subscriptions(
            PLUGIN,
            key,
            cfg.live_monitor_mapping.get(key, []),
            cfg.live_monitor_user_mapping.get(key, []),
            session=db,
            lock=True,
        )
        members = {k: v for k, v in ctx.members if current.get(k) == v}
        row = await db.get(LiveMonitorState, key, with_for_update=True)
        baseline = row is None
        if not row:
            row = LiveMonitorState(room_id=key)
            db.add(row)
        data = json.loads(row.pending_notifications or "{}")
        original_room = (data.get("last_live_room_info") or {}).get("room_id")
        if original_room and original_room != room.room_id:
            # 短号改绑后即使开播时间相同，也不能沿用旧房间的场次或回执。
            await preserve_live_stops(db, row)
            await self.d.store.expire_by_source(
                PLUGIN, key, [START, END], reason="直播间短号指向已改变", session=db
            )
            baseline = True
            data = {}
            row.start_time = row.previous_status = row.streamer_name = None
        live = room.live_status == LiveStatus.LIVE
        was_live = row.previous_status == "LIVE"
        prior = row.start_time or 0
        stamp = room.live_start_time
        if stamp and stamp < prior:
            return None
        observed_only = data.pop("observed_start_only", False)
        if live and not was_live and prior and stamp == prior and not observed_only:
            return None
        # A later known start supersedes every reminder of the old session.
        new = live and (not was_live or stamp > prior)
        changed = new or bool(not live and stamp > prior)
        previous = live_session_id(row, data)
        session = f"{room.room_id}:{stamp}" if changed else previous
        if changed and not baseline:
            await preserve_live_stops(db, row)
            data = {}
        if not baseline and (changed or not live and was_live):
            await self.d.store.expire_by_source(
                PLUGIN,
                key,
                [START, END] if changed else [START],
                reason="直播场次已更换" if changed else "本场直播已经结束",
                exclude_event_id=session if changed else None,
                session=db,
            )
        row.previous_status = room.live_status.name
        row.start_time = stamp if changed else prior or None
        if user:
            row.streamer_name = user.name
        if session:
            data["session_id"] = session
        previous_room = data.get("last_live_room_info") or {}
        snapshot = room.to_dict() if live else previous_room
        if snapshot:
            # 部分接口只返回真实号。同一场的另一条订阅可能已核实这对号码。
            if (
                live
                and not room.short_room_id
                and previous_room.get("room_id") == room.room_id
                and previous_room.get("live_start_time") == stamp
            ):
                snapshot["short_room_id"] = previous_room.get("short_room_id", 0)
            if (new or (not live and was_live)) and not snapshot.get("short_room_id"):
                for sibling in self.m.room_states.values():
                    observed = sibling.last_live_room_info
                    if (
                        observed
                        and observed.room_id == room.room_id
                        and observed.live_start_time == row.start_time
                        and observed.short_room_id
                    ):
                        snapshot["short_room_id"] = observed.short_room_id
                        break
            data["last_live_room_info"] = snapshot
        if live and user:
            data["last_live_user_info"] = user.to_dict()
        plan = None
        if not baseline and session:
            has_snapshot = data.get("pending_start_delivery") or data.get(
                "pending_end_delivery"
            )
            if has_snapshot:
                retain_pending_stops(data)
            direction = "start" if live else "end"
            pending = data.get("pending_" + direction, False)
            shared = data.get("start_alias_subscriptions")
            retry_shared = live and not new and not pending and bool(shared)
            if retry_shared:
                members = {
                    name: sub
                    for name, sub in members.items()
                    if name in shared and shared[name][0] == sub
                }
            if not live or new or pending or retry_shared:
                plan = await self.stage(
                    db,
                    row,
                    data,
                    ctx,
                    before,
                    members,
                    room,
                    user,
                    direction,
                    pending,
                    was_live,
                    retry_shared=retry_shared,
                )
            if has_snapshot:
                # Filter vetoed recipients in memory first. Writing a lone stop
                # before admission would make this look like an event whose
                # original roster was lost. Commit both facts with the cursor.
                await preserve_live_stops(db, row, data)
        for name in list(data):
            if name.startswith("pending_"):
                del data[name]
        row.pending_notifications = json.dumps(data, ensure_ascii=False)
        return row.start_time or 0, plan

    async def stage(
        self,
        db,
        row,
        data,
        ctx,
        before,
        members,
        room,
        user,
        direction,
        pending,
        was_live,
        *,
        retry_shared=False,
    ):
        key = ctx.source_key
        session = data["session_id"]
        live = direction == "start"
        event = START if live else END
        cfg = self.m.config
        sender = self.m._sender
        legacy = None
        if pending:
            old = LiveRoomState(room_id=int(key), start_time=row.start_time or 0)
            sub = await db.get(PushSubscriptionState, (PLUGIN, key))
            _restore_pending(
                old, direction, data, sub, await live_stops(db, row, data, direction)
            )
            legacy = getattr(old, f"pending_{direction}_delivery")
            saved = {
                f"{kind}:{normalize_target_id(address)}"
                for kind in ("group", "user")
                for address in getattr(old, f"pending_{direction}_{kind}s")
            }
            members = {name: sub for name, sub in members.items() if name in saved}
        if not live:
            confirmed = await confirmed_live_starts(
                db, key, session, data, remember_aliases=True
            )
            ends = await self.d.store.get_by_dedupe_key(
                dedupe_key_for(PLATFORM_BILIBILI, END, key, session), session=db
            )
            stopped = await live_stops(db, row, data, "end")
            if ends:
                stopped.update(f"{t.target_type}:{t.target_id}" for t in ends.targets)
            members = {
                name: sub
                for name, sub in members.items()
                if confirmed.get(name) == sub and name not in stopped
            }
        original = members
        if members:
            # 此处已持有入队事务的策略锁。仅扣除另一编号已占用的收件人，
            # 不合并快照、审批或订阅身份，也不把待发当成已送达。
            claims = await live_alias_claims(
                db, key, event, session, data.get("last_live_room_info") or {}
            )
            overlap = {
                name
                for name in members.keys() & claims.keys()
                if not claims[name].withdrawn
            }
            if live and overlap and not retry_shared:
                subscription = await db.get(PushSubscriptionState, (PLUGIN, key))
                eligible = members_at(
                    subscription, overlap, from_unix_timestamp(row.start_time)
                )
                data["start_alias_subscriptions"] = {
                    name: [identity, claims[name].subscription]
                    for name, identity in eligible.items()
                    if members[name] == identity
                }
            if retry_shared:
                members = {
                    name: sub
                    for name, sub in members.items()
                    if (claim := claims.get(name))
                    and claim.withdrawn
                    and claim.subscription == data["start_alias_subscriptions"][name][1]
                }
            else:
                members = {
                    name: sub for name, sub in members.items() if name not in overlap
                }
        if not members:
            return None
        at = ctx.started_at
        published = from_unix_timestamp(row.start_time) if live else at
        name = row.streamer_name or f"房间{key}"
        prefix = bool(live and cfg.live_at_all.get(key, False))
        if legacy:
            request = build_request_from_legacy_live_entry(
                key,
                direction,
                # Keep pending-media:// digests until promotion verifies the original
                # file. Re-serializing would prune other rooms' unclaimed images.
                dict(
                    data[f"pending_{direction}_delivery"],
                    groups=legacy.groups,
                    users=legacy.users,
                ),
                session_id=session,
                start_time=row.start_time,
                streamer_name=name,
                room_info_dict=data.get("last_live_room_info"),
                user_info_dict=data.get("last_live_user_info"),
            )
            request.targets = [
                t
                for t in request.targets
                if f"{t.target_type}:{t.target_id}" in members
            ]
        else:
            payload = {
                "snapshot_kind": "live_session",
                "room_id": key,
                "session_id": session,
                "start_time": row.start_time,
                "room_info": data.get("last_live_room_info") or room.to_dict(),
                "user_info": data.get("last_live_user_info"),
                "duration_seconds": max(
                    0, int(at.timestamp()) - (row.start_time or int(at.timestamp()))
                )
                if not live and before and was_live
                else 0,
            }
            request = PushEnqueueRequest(
                platform=PLATFORM_BILIBILI,
                source_plugin=PLUGIN,
                source_key=key,
                event_type=event,
                event_id=session,
                source_name=name,
                source_url=room.get_live_url(),
                event_time=published,
                event_time_reliable=published is not None,
                observed_at=at,
                enqueue_reason="",
                summary=(
                    f"{name} 正在直播：{room.title}" if live else f"{name} 已下播"
                )[:240],
                at_all_configured=prefix,
                payload=payload,
                media_status=MEDIA_STATUS_DEFERRED
                if sender.template_uses_card(direction)
                else MEDIA_STATUS_NONE,
                targets=[PlannedTarget(*name.split(":", 1)) for name in members],
            )
        request.subscription_scope = original
        # A verified start has its own clock. The dispatcher compares it
        # against the current channel's recovery boundary. An end has only
        # an observation time and requires uninterrupted observation.
        epochs = dict(ctx.epochs)
        if pending or retry_shared or (not live and (not before or not was_live)):
            epochs.clear()
        elif live and not before:
            # An existing room can first respond after a new broadcast has
            # started. Its timestamp, unlike an end observation, is verifiable.
            epochs = {
                ch: epoch
                for ch, epoch in epochs.items()
                if self.d.channel_service.decide_for_channel(ch, published).action
                == "auto"
            }
        elif not live:
            prior_epochs = dict(before.epochs)
            epochs = {
                ch: epoch
                for ch, epoch in epochs.items()
                if prior_epochs.get(ch) == epoch
            }
        auto = {
            (t.target_type, t.target_id)
            for t in request.targets
            if t.resolved_channel() in epochs
        }
        if len(auto) < len(request.targets):
            request.enqueue_reason = REASON_LIVE_RECOVERY
        plan = await self.d.stage_event(
            request, session=db, collection=ctx, auto_targets=auto
        )
        if retry_shared and plan.item_id:
            for name in members:
                data["start_alias_subscriptions"].pop(name, None)
        if live and legacy and plan.action == "skipped":
            # A same-room alias may already own the pending recipients.
            existing = await self.d.store.get_by_dedupe_key(
                request.resolved_dedupe_key(), session=db
            )
            if not existing or members.keys() - {
                f"{t.target_type}:{t.target_id}" for t in existing.targets
            }:
                raise RuntimeError("旧开播仍有目标未入队，保留快照等待重试")
        return plan
