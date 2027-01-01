"""Persist X pages before continuing, then admit in increasing snowflake order."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import datetime

from nonebot.log import logger
from sqlalchemy import func, select

from shared.db.defaults import utcnow
from shared.db.models import XMonitorState, XTimelineCapture
from shared.notify.x_delivery import ROSTER_PREFIX, saved_plan
from shared.push import media
from shared.push.collection import CollectionContext
from shared.push.legacy_compat import build_request_from_legacy_x_pending
from shared.push.tasks import retry_transaction, sqlite_contention
from shared.push.types import (
    EVENT_TYPE_TWEET,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_NONE,
    PLATFORM_X,
    PLUGIN_X_MONITOR,
    REASON_OFFLINE_BACKLOG,
    REASON_UNRELIABLE_EVENT_TIME,
    TARGET_STATUS_SENT,
    PlannedTarget,
    PushEnqueueRequest,
)
from utils.x_api.client import TimelineCatchup, x_poll_failures
from utils.x_api.models import tweet_id_as_int

from .check_logic import compute_first_baseline_last_id
from .delivery_retry import decode_pending_targets, decode_pending_tweet_ref
from .push_handler import snapshot, summary


class StalePoll(Exception):
    pass


class TweetTimeline:
    def __init__(self, monitor):
        self.m = monitor
        self.d = monitor.dispatcher
        self.tasks = set()
        self.pages = self.d.x_uncommitted_pages

    def forget(self, name):
        self.pages.pop(name, None)

    async def stop(self):
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.m._handler.stop()

    def guard(self, name, generation, client):
        if (
            self.m._stopped
            or self.m.client is not client
            or not self.m._check_still_valid(name, generation)
        ):
            raise StalePoll

    async def transaction(self, name, generation, client, apply):
        async def write():
            async with self.d.session() as db, self.d.store.worker_transaction(db):
                self.guard(name, generation, client)
                result = await apply(db)
                self.guard(name, generation, client)
                return result

        return await retry_transaction(write, retryable=sqlite_contention)

    async def migrate(self, name, generation):
        client = self.m.client

        async def apply(db):
            state = await db.get(XMonitorState, name, with_for_update=True)
            if not state or not state.pending_tweet_id:
                return
            tid, fp = decode_pending_tweet_ref(state.pending_tweet_id)
            if not tweet_id_as_int(tid):
                raise ValueError("旧推文编号无效")
            prefix = saved_plan(fp.removeprefix(ROSTER_PREFIX)).at_all
            request = build_request_from_legacy_x_pending(
                name,
                tweet_id=tid,
                fingerprint=fp,
                group_entries=decode_pending_targets(state.pending_group_ids),
                user_entries=decode_pending_targets(state.pending_user_ids),
                display_name=self.m.config.x_display_names.get(name, ""),
                at_all_configured=prefix
                if prefix is not None
                else self.m.config.x_at_all.get(name, False),
            )
            await self.d.store.enqueue(request, session=db)
            if tweet_id_as_int(tid) > tweet_id_as_int(state.last_tweet_id):
                state.last_tweet_id = tid
            state.initialized = True
            state.pending_tweet_id = None
            state.pending_group_ids = state.pending_user_ids = ""

        await self.transaction(name, generation, client, apply)
        self.m._pending_tweet_delivery.pop(name, None)

    async def check(self, name):
        if self.m._stopped or not self.m.client or not self.m._is_active_username(name):
            return False
        self.m.checks_total += 1
        task = asyncio.create_task(
            self.collect(name, self.m._check_generation.get(name, 0), self.m.client)
        )
        self.tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self.m._stopped:
                return False
            raise
        except StalePoll:
            return False
        except Exception as exc:
            if not x_poll_failures.record(type(exc).__name__, exc.__traceback__):
                logger.warning(
                    "X {} 时间线未完成（{}），下一轮从已提交进度继续",
                    name,
                    type(exc).__name__,
                )
            return False
        finally:
            self.tasks.discard(task)

    async def collect(self, name, generation, client):
        m = self.m
        async with self.d.session() as db:
            state = await db.get(XMonitorState, name)
        if state and state.pending_tweet_id:
            await self.migrate(name, generation)
            async with self.d.session() as db:
                state = await db.get(XMonitorState, name)
        self.guard(name, generation, client)
        cursor = (
            state.last_tweet_id
            if state and state.initialized and tweet_id_as_int(state.last_tweet_id)
            else None
        )
        m.last_tweet_ids[name] = cursor or "0"
        m.initialized_usernames[name] = bool(cursor)
        cfg = m.config
        ctx = await self.d.begin_collection(
            PLUGIN_X_MONITOR,
            name,
            cfg.x_monitor_mapping.get(name, []),
            cfg.x_monitor_user_mapping.get(name, []),
        )
        user = await m._resolve_user(name)
        self.guard(name, generation, client)
        if not user or not user.id or user.username.lower() != name.lower():
            return False

        def valid():
            self.guard(name, generation, client)
            if m.config.x_user_ids.get(name, user.id) != user.id:
                raise StalePoll

        async def save_page():
            buffered = self.pages.get(name)
            if not buffered:
                return
            current = buffered.copy()

            async def persist(db):
                valid()
                table = XTimelineCapture
                existing = {
                    row.tweet_id: row
                    for row in await db.scalars(
                        select(table)
                        .where(table.username == name, table.tweet_id.in_(current))
                        .with_for_update()
                    )
                }
                for tid, raw in current.items():
                    if int(tid) <= tweet_id_as_int(cursor):
                        continue
                    row = existing.get(tid)
                    if not row:
                        media.retain_snapshot_media(db, json.loads(raw), raw)
                        db.add(
                            XTimelineCapture(
                                username=name, tweet_id=tid, payload_json=raw
                            )
                        )
                    else:
                        old = json.loads(row.payload_json)
                        candidate = json.loads(raw)
                        at = candidate["published"]
                        if (
                            old["user_id"] == candidate["user_id"]
                            and at
                            and (
                                not old["published"]
                                or datetime.fromisoformat(at)
                                < datetime.fromisoformat(old["published"])
                            )
                        ):
                            old["published"] = at
                            row.payload_json = json.dumps(old, ensure_ascii=False)

            await self.transaction(name, generation, client, persist)
            for tid, raw in current.items():
                if buffered.get(tid) is raw:
                    del buffered[tid]
            if not buffered and self.pages.get(name) is buffered:
                self.forget(name)

        paged = False

        async def on_page(tweets):
            nonlocal paged
            valid()
            paged = True
            now = utcnow()
            local = []
            for tweet in tweets:
                if tweet_id_as_int(tweet.id) <= tweet_id_as_int(cursor):
                    continue
                published = tweet.parse_created_at_utc()
                if published and published > now:
                    published = None
                buffer = self.pages.setdefault(name, {})
                tid = str(tweet.id)
                if tid not in buffer:
                    data = snapshot(tweet, cfg.message_templates.push)
                    for index, part in enumerate(tweet.media_items):
                        if part.file_path:
                            local.append((tid, index, part.file_path))
                    data.update(
                        user_id=user.id,
                        context=asdict(ctx),
                        at_all=cfg.x_at_all.get(name, False),
                        published=None,
                        manual=not published,
                    )
                    data["context"]["started_at"] = ctx.started_at.isoformat()
                else:
                    data = json.loads(buffer[tid])
                if published and (
                    not data["published"]
                    or published < datetime.fromisoformat(data["published"])
                ):
                    data["published"] = published.isoformat()
                buffer[tid] = json.dumps(data, ensure_ascii=False)
            for tid, index, path in local:
                valid()
                try:
                    ref = await asyncio.to_thread(media.store_file, path)
                except OSError:
                    continue
                data = json.loads(buffer[tid])
                data["media_items"][index]["file"] = ref
                buffer[tid] = json.dumps(data, ensure_ascii=False)
            await save_page()

        catchup = None
        if cursor:
            await save_page()
            catchup = m._timeline_catchup.get(name)
            if not catchup or (catchup.user_id, catchup.since_id) != (user.id, cursor):
                catchup = m._timeline_catchup[name] = TimelineCatchup(user.id, cursor)
        tweets = await client.fetch_user_tweets(
            user.id,
            username=name,
            name=user.name or name,
            since_id=cursor,
            paginate=bool(cursor),
            catchup=catchup,
            **({"on_page": on_page} if cursor else {}),
        )
        valid()
        if tweets is None:
            return False
        if not cursor:
            baseline = compute_first_baseline_last_id(tweets)
            if baseline:

                async def initialize(db):
                    valid()
                    row = await db.get(XMonitorState, name, with_for_update=True)
                    if not row:
                        row = XMonitorState(username=name)
                        db.add(row)
                    if not row.initialized or not tweet_id_as_int(row.last_tweet_id):
                        row.last_tweet_id = baseline
                        row.initialized = True
                    return row.last_tweet_id

                m.last_tweet_ids[name] = await self.transaction(
                    name, generation, client, initialize
                )
                m.initialized_usernames[name] = True
            return True
        if not paged and tweets:
            await on_page(tweets)
        if catchup.until_id:
            return True
        pending = await self._page_scopes(name, user.id)
        for tid, upper_scope in reversed(pending):

            async def admit(db, tid=tid):
                valid()
                row = await db.get(XTimelineCapture, (name, tid), with_for_update=True)
                if row is None:
                    return None, False
                data = json.loads(row.payload_json)
                if data["tweet_id"] != tid:
                    raise ValueError("推文暂存与编号不符")
                # A previous owner of the handle cannot advance the new user's
                # cursor. Keep its snapshot visible but withhold approval.
                changed = data["user_id"] != user.id
                advance = not changed and int(tid) > int(cursor)
                plan = None
                if advance or changed:
                    plan = await self.stage(
                        db, ctx, data, changed=changed, upper_scope=upper_scope
                    )
                if advance:
                    state = await db.get(XMonitorState, name, with_for_update=True)
                    if not state or state.last_tweet_id != m.last_tweet_ids[name]:
                        raise StalePoll
                    state.last_tweet_id = tid
                await db.delete(row)
                valid()
                return plan, advance

            plan, advanced = await self.transaction(name, generation, client, admit)
            valid()
            if advanced:
                m.last_tweet_ids[name] = tid
            if plan and plan.item_id and plan.action == "created":
                m._spawn_delivery_task(self.deliver(name, plan))
        return True

    async def _page_scopes(self, name, user_id):
        # A later page may be fetched after a reload or a restart. An older
        # snowflake was already present when we saw a newer one, even if its
        # publication time is missing. Newer posts keep their own recipients.
        table = XTimelineCapture
        pending = []
        first = None
        upper_scope = None
        async with self.d.session() as db:
            rows = await db.stream(
                select(table.tweet_id, table.payload_json)
                .where(table.username == name)
                .order_by(func.length(table.tweet_id).desc(), table.tweet_id.desc())
                .execution_options(yield_per=32)
            )
            async for tid, raw in rows:
                data = json.loads(raw)
                if data["user_id"] != user_id:
                    pending.append((tid, None))
                    continue
                context = data["context"]
                observed = datetime.fromisoformat(context["started_at"])
                if first is None or observed < first:
                    first = observed
                    upper_scope = dict(context["members"])
                pending.append((tid, upper_scope))
        return pending

    async def stage(self, db, current, data, *, changed, upper_scope):
        raw = data.pop("context")
        raw["started_at"] = datetime.fromisoformat(raw["started_at"])
        ctx = CollectionContext(**raw)
        name = current.source_key
        if ctx.source_key != name or ctx.source_plugin != PLUGIN_X_MONITOR:
            raise StalePoll
        members = dict(current.members)
        scope = {
            key: identity
            for key, identity in ctx.members
            if members.get(key) == identity
            and (upper_scope is None or upper_scope.get(key) == identity)
        }
        targets = [PlannedTarget(*key.split(":", 1)) for key in scope]
        at = datetime.fromisoformat(data["published"]) if data["published"] else None
        reason = (
            "x_account_changed"
            if changed
            else REASON_OFFLINE_BACKLOG
            if ctx.run_id != current.run_id
            else REASON_UNRELIABLE_EVENT_TIME
            if data["manual"]
            else ""
        )
        req = PushEnqueueRequest(
            platform=PLATFORM_X,
            source_plugin=PLUGIN_X_MONITOR,
            source_key=name,
            event_type=EVENT_TYPE_TWEET,
            event_id=data["tweet_id"],
            source_name=data["name"] or name,
            source_url=data["url"],
            event_time=at,
            event_time_reliable=at is not None,
            observed_at=ctx.started_at,
            enqueue_reason=reason,
            summary=summary(data),
            targets=targets,
            subscription_scope=scope,
            payload=data,
            media_status=MEDIA_STATUS_DEFERRED
            if data["media_items"]
            else MEDIA_STATUS_NONE,
            media_note="正在保存推文媒体" if data["media_items"] else None,
            at_all_configured=data["at_all"]
            and self.m.config.x_at_all.get(name, False),
        )
        return await self.d.stage_event(
            req,
            session=db,
            collection=ctx,
            auto_targets=set()
            if reason
            else {(t.target_type, t.target_id) for t in targets},
        )

    async def deliver(self, name, plan):
        if self.m._stopped:
            return
        if plan.ticket:
            async with self.m._delivery_locks[name]:
                if self.m._stopped:
                    return
                task = self.d.start_auto(plan)
                if task:
                    await asyncio.shield(task)
        # Historical downloads have their own per-item coalescing and capacity.
        # They must not occupy the account's automatic delivery turn.
        try:
            item = await self.d.store.get_item(plan.item_id)
        except Exception as exc:
            logger.warning(
                "X 推送消息 {} 读取归档状态失败（{}）", plan.item_id, type(exc).__name__
            )
            return
        if item and any(t.status == TARGET_STATUS_SENT for t in item.targets):
            self.m.new_tweets_total += 1
        if item and item.media_status == MEDIA_STATUS_DEFERRED and not self.m._stopped:
            await self.m._handler.archive(item, background=True)
