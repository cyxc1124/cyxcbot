"""Re-evaluate a Bilibili post without granting new automatic delivery."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from shared.db.defaults import utcnow
from shared.db.models import PushBatch, PushDispatchJob, PushQueueItem, PushQueueTarget
from shared.push.after_commit import on_commit
from shared.push.decisions import (
    dynamic_publication_cutoffs,
    earlier_dynamic_publications,
)
from shared.push.ingestion import same_event
from shared.push.lifecycle import CLAIMED, READY
from shared.push.permit import pending_publications
from shared.push.settings import online_deadline
from shared.push.stops import record_stop
from shared.push.tasks import finish_handoff
from shared.push.types import (
    EVENT_TYPE_DYNAMIC,
    PLATFORM_BILIBILI,
    PLUGIN_DYNAMIC_MONITOR,
    REASON_OFFLINE_BACKLOG,
    TRIGGER_MODE_AUTO,
    PushEnqueueRequest,
    ensure_utc,
)

if TYPE_CHECKING:
    from shared.push.dispatcher import PushDispatcher


def _tighten(task, proof, original, previous, minutes):
    published = ensure_utc(proof.event_time)
    old_time = ensure_utc(original)
    if previous is not None:
        old_time = min(previous, old_time)
    if published >= old_time:
        return None
    limit = online_deadline(proof, minutes)
    old_limit = ensure_utc(task.auto_deadline_at)
    if old_limit is not None:
        # Later policy relaxation must not enlarge the original window.
        shifted = old_limit - (old_time - published)
        limit = min(shifted, limit) if limit else shifted
    if limit is None:
        return None
    limit = max(utcnow(), limit)
    if old_limit is not None and limit >= old_limit:
        return None
    task.auto_deadline_at = limit
    if task.phase == READY and task.expires_at is not None:
        task.expires_at = min(ensure_utc(task.expires_at), limit)
    return limit


class PublicationCorrections:
    """Keep uncommitted observations across monitor replacement within this dispatcher."""

    def __init__(self, dispatcher: PushDispatcher):
        self.dispatcher = dispatcher
        self._locks = defaultdict(asyncio.Lock)
        self._pending: dict[str, dict[str, datetime]] = {}

    def pending(self, uid, event_id=None):
        failed = self._pending.get(uid, {})
        if event_id is None:
            return failed.copy()
        return {event_id: failed[event_id]} if event_id in failed else {}

    @asynccontextmanager
    async def observe(self, uid, known, write):
        """Protect ordinary posts from observation through a concurrent pin decision."""
        if not known:
            yield
            return
        proofs = {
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
        with pending_publications(proofs) as retain_only:
            try:
                yield
            finally:
                await finish_handoff(self._apply(uid, proofs, retain_only, write))

    async def _apply(self, uid, proofs, retain_only, write):
        async with self._locks[uid]:
            pending = self._pending.setdefault(uid, {})
            for key, proof in proofs.items():
                proof.event_time = min(
                    proof.event_time, pending.get(key, proof.event_time)
                )
                pending[key] = proof.event_time
            # Clear a witnessed restriction only after reading committed
            # evidence or writing it successfully. Rollback keeps it for retry.
            async with self.dispatcher.session() as db:
                changed = await earlier_dynamic_publications(
                    db, uid, {key: proof.event_time for key, proof in proofs.items()}
                )
            retain_only(changed)
            for key in proofs.keys() - changed:
                pending.pop(key, None)
            if changed:
                ordered = [proofs[key] for key in sorted(changed)]
                await write(lambda db: self._write(db, ordered))
                for key in changed:
                    pending.pop(key, None)
            if not pending:
                self._pending.pop(uid, None)

    async def _write(self, session, proofs):
        """Narrow subscriptions and existing auto plans in one source transaction."""
        from shared.config.service import get_config_service
        from shared.push.policy import read_policy, stricter_timeout

        policy = await read_policy(session, lock=True)
        minutes = stricter_timeout(
            get_config_service().push_active_timeout,
            policy.dynamic_online_push_timeout_minutes,
        )
        job, item, target = PushDispatchJob, PushQueueItem, PushQueueTarget
        deadlines = {}
        for proof in proofs:
            # Settlement and receipt writers lock the job before its members.
            # An automatic approval belongs to one post, never a manual batch.
            jobs = (
                await session.execute(
                    select(job, item.event_time, target.id, target.channel)
                    .select_from(job)
                    .join(PushBatch, PushBatch.id == job.batch_id)
                    .join(target, target.owner_batch_id == job.batch_id)
                    .join(item, item.id == target.item_id)
                    .where(
                        same_event(item, proof),
                        PushBatch.trigger_mode == TRIGGER_MODE_AUTO,
                        job.phase.in_((READY, CLAIMED)),
                    )
                    .order_by(job.batch_id, target.id)
                    .with_for_update(of=job)
                )
            ).all()
            key = proof.source_key, proof.event_id
            previous = (
                (await dynamic_publication_cutoffs(session, [key])).get(key)
                if jobs
                else None
            )
            await self.dispatcher.store.enqueue(proof, session=session)
            offline = defaultdict(list)
            published = ensure_utc(proof.event_time)
            for task, original, tid, channel in jobs:
                bid = task.batch_id
                if (
                    self.dispatcher.channel_service.decide_for_channel(
                        channel, published
                    ).reason
                    == REASON_OFFLINE_BACKLOG
                ):
                    offline[bid].append(tid)
                if bid in deadlines:
                    continue
                if limit := _tighten(task, proof, original, previous, minutes):
                    deadlines[bid] = limit
            for bid, ids in offline.items():
                await record_stop(
                    session,
                    bid,
                    REASON_OFFLINE_BACKLOG,
                    target_pks=ids,
                    channel_service=self.dispatcher.channel_service,
                )
        if deadlines:
            on_commit(session, lambda: self.dispatcher.tighten_deadlines(deadlines))
