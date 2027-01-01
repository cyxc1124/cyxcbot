"""Keep one polling key per live room while retaining the original queue owners."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import NamedTuple

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload
from sqlalchemy.orm.attributes import flag_modified

from shared.adapter.ids import (
    live_room_number,
    normalize_target_id,
    normalize_target_ids,
)
from shared.db.defaults import utcnow
from shared.db.models import (
    LiveMonitorState,
    LiveTarget,
    PushAttempt,
    PushDecision,
    PushPlanTarget,
    PushQueueItem,
    PushQueueTarget,
    PushSubscriptionState,
)
from shared.notify.delivery import (
    load_pending_starts,
    pending_outcomes,
    pending_part_count,
)
from shared.notify.pending_media import inline_segments
from shared.push.decisions import (
    _event_key,
    _write_decisions,
    read_decisions,
    sent_receipts,
)
from shared.push.legacy_compat import build_request_from_legacy_live_entry
from shared.push.permit import invalidate
from shared.push.roster import STOP_STATUSES
from shared.push.subscriptions import canonical_member, members_at
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    EVENT_TYPE_LIVE_END,
    EVENT_TYPE_LIVE_START,
    PLATFORM_BILIBILI,
    PLUGIN_LIVE_MONITOR,
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_EXPIRED,
    QUEUE_STATUS_IGNORED,
    SENDABLE_TARGET_STATUSES,
    TARGET_STATUS_REJECTED,
    TARGET_STATUS_SENT,
    TARGET_STATUS_UNCERTAIN,
    TARGET_STATUS_UNSUBSCRIBED,
    dedupe_key_for,
    from_unix_timestamp,
)


def live_room_variants(room_id: str) -> list[str]:
    number = live_room_number(room_id)
    if number is None or len(room_id) > 32:
        return [room_id]  # 仍允许删除或修正旧库中的无效配置。
    return [number.zfill(size) for size in range(len(number), 33)]


async def live_sources(
    db: AsyncSession, enabled: Iterable[str], *, variants: list[str] | None = None
) -> dict[str, str]:
    """Prefer a running session to the first enabled row in target ID order."""
    active = set()
    sources = {}
    for key in enabled:
        if number := live_room_number(key):
            active.add(key)
            sources.setdefault(number, key)
    if not sources:
        return sources

    # 更换轮询键会令监控热加载删除原场次。若原配置已移除，只有仍在
    # 同号订阅事务中维护的来源可以继续承载台账，已清空的来源不能复活。
    state = LiveMonitorState
    scope = PushSubscriptionState
    stmt = (
        select(state.room_id, scope.members)
        .outerjoin(
            scope,
            and_(
                scope.source_plugin == PLUGIN_LIVE_MONITOR,
                scope.source_key == state.room_id,
            ),
        )
        .where(
            or_(
                state.previous_status.is_not(None),
                state.start_time.is_not(None),
                state.pending_notifications != "{}",
            )
        )
        .order_by(state.updated_at, state.room_id)
    )
    if variants is not None:
        stmt = stmt.where(state.room_id.in_(variants))
    for key, members in await db.execute(stmt):
        number = live_room_number(key)
        if number in sources and (key in active or members):
            sources[number] = key
    return sources


def is_live_dedupe_key(key: str) -> bool:
    parts = key.split(":", 3)
    return (
        len(parts) == 4
        and parts[0] == PLATFORM_BILIBILI
        and parts[1] in (EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END)
        and live_room_number(parts[2]) is not None
    )


async def removable_live_items(db: AsyncSession, chunk: list[int]) -> list[int]:
    """Keep terminal decisions while a conflicting alias can still be released."""
    item, target = PushQueueItem, PushQueueTarget
    peer, recipient = aliased(item), aliased(target)
    rows = await db.execute(
        select(item.id, item.source_key, peer.source_key, item.event_id, peer.event_id)
        .join(target, target.item_id == item.id)
        .join(
            peer,
            and_(
                peer.source_plugin == PLUGIN_LIVE_MONITOR,
                peer.event_type == item.event_type,
                or_(
                    peer.event_id.endswith(item.event_id),
                    item.event_id.endswith(peer.event_id),
                ),
                peer.source_key != item.source_key,
                peer.status.in_(ACTIVE_QUEUE_STATUSES),
            ),
        )
        .join(
            recipient,
            and_(
                recipient.item_id == peer.id,
                recipient.target_type == target.target_type,
                recipient.target_id == target.target_id,
                recipient.status.in_(SENDABLE_TARGET_STATUSES),
            ),
        )
        .where(item.id.in_(chunk), item.source_plugin == PLUGIN_LIVE_MONITOR)
    )
    keep = {
        row_id
        for row_id, key, alias, event, alt in rows
        if live_room_number(key)
        and live_room_number(key) == live_room_number(alias)
        and alt in _event_ids(key, event)
    }
    return [row_id for row_id in chunk if row_id not in keep]


def _event_ids(room: str, event: str) -> list[str]:
    prefix, sep, suffix = event.partition(":")
    number = live_room_number(room)
    if sep and number and live_room_number(prefix) == number:
        return [f"{key}:{suffix}" for key in live_room_variants(room)]
    return [event]


def live_session_id(row: LiveMonitorState, data: dict) -> str | None:
    if data.get("session_id"):
        return str(data["session_id"])
    if row.start_time and (room := live_room_number(row.room_id)):
        return f"{room}:{row.start_time}"
    return None


class LiveAliasClaim(NamedTuple):
    subscription: str
    sent: bool
    withdrawn: bool = False


def _target_names(member: str) -> list[str]:
    """Match historical zero-padded OneBot IDs without conflating groups and users."""
    kind, raw = canonical_member(member).split(":", 1)
    if raw.isascii() and raw.isdecimal():
        return [f"{kind}:{raw.zfill(size)}" for size in range(len(raw), 129)]
    return [f"{kind}:{raw}"]


def _target_filter(member: str):
    kind = member.split(":", 1)[0]
    ids = [name.split(":", 1)[1] for name in _target_names(member)]
    return and_(
        PushQueueTarget.target_type == kind,
        PushQueueTarget.target_id.in_(ids),
    )


async def live_alias_claims(
    db: AsyncSession,
    key: str,
    event: str,
    session: str,
    room: dict,
    *,
    item_id: int | None = None,
    member: str | None = None,
) -> dict[str, LiveAliasClaim]:
    """Read the other room number's original subscription and confirmed receipt."""
    if not isinstance(room, dict):
        return {}
    real, short = room.get("room_id"), room.get("short_room_id")
    if (
        type(real) is not int
        or type(short) is not int
        or min(real, short) <= 0
        or real == short
        or live_room_number(key) not in (str(real), str(short))
    ):
        return {}
    prefix, _, stamp = session.partition(":")
    if (
        live_room_number(prefix) not in (str(real), str(short))
        or stamp != str(room.get("live_start_time"))
        or not stamp.isdecimal()
        or not int(stamp)
    ):
        return {}

    # 新场次以真实房号命名，旧短号快照仍保留其原始事件 ID。
    peer = str(short if int(key) == real else real)
    sources = live_room_variants(peer)
    sessions = {f"{real}:{stamp}", f"{peer}:{stamp}"}
    event_ids = {f"{source}:{stamp}" for source in sources} | sessions
    target, item = PushQueueTarget, PushQueueItem
    # 只有退订前从未进入执行计划的目标可交由另一条连续订阅承接。
    withdrawn = and_(
        target.status == TARGET_STATUS_UNSUBSCRIBED,
        target.part_progress == 0,
        target.owner_batch_id.is_(None),
        target.in_flight_part.is_(None),
        ~exists().where(PushPlanTarget.target_pk == target.id),
        ~exists().where(PushAttempt.target_pk == target.id),
    )
    query = (
        select(
            target.target_type,
            target.target_id,
            target.subscription_id,
            target.status,
            withdrawn,
        )
        .join(item, target.item_id == item.id)
        .where(
            item.source_plugin == PLUGIN_LIVE_MONITOR,
            item.source_key.in_(sources),
            item.event_type == event,
            item.event_id.in_(event_ids),
        )
    )
    if member is not None:
        query = query.where(_target_filter(member))
    if item_id is not None:
        # 旧库两侧可能各自已有待发正文。未发送时只允许较早的计划继续，
        # 另一侧已有进度或终态则绝不从头发送。
        query = query.where(
            or_(
                item.id < item_id,
                target.status.in_(STOP_STATUSES),
                target.part_progress > 0,
                target.in_flight_part.is_not(None),
            )
        )
    claims = {}
    for kind, recipient, identity, status, retired in await db.execute(query):
        name = f"{kind}:{normalize_target_id(recipient)}"
        if name not in claims or claims[name].withdrawn or status == TARGET_STATUS_SENT:
            claims[name] = LiveAliasClaim(
                identity, status == TARGET_STATUS_SENT, retired
            )

    keys = {
        _event_key(PLATFORM_BILIBILI, event, source, event_id)
        for source in sources
        for event_id in sessions
    }
    decision = PushDecision
    query = select(
        decision.target_key, decision.subscription_id, decision.decision
    ).where(
        decision.event_key.in_(keys),
        decision.target_key != "*",
        decision.decision.in_(
            STOP_STATUSES | {QUEUE_STATUS_EXPIRED, QUEUE_STATUS_IGNORED}
        ),
    )
    if member is not None:
        query = query.where(decision.target_key.in_(_target_names(member)))
    for name, identity, status in await db.execute(query):
        name = canonical_member(name)
        if name not in claims or claims[name].withdrawn or status == TARGET_STATUS_SENT:
            claims[name] = LiveAliasClaim(identity, status == TARGET_STATUS_SENT)

    # 旧直发台账可能尚未迁入队列。没有原订阅身份的结果只止发，不授予下播资格。
    direction = "start" if event == EVENT_TYPE_LIVE_START else "end"
    states = await db.scalars(
        select(LiveMonitorState).where(
            LiveMonitorState.room_id.in_(sources),
            LiveMonitorState.start_time == int(stamp),
        )
    )
    for state in states:
        data = json.loads(state.pending_notifications or "{}")
        if live_session_id(state, data) not in event_ids:
            continue
        if (data.get("last_live_room_info") or {}).get("room_id", real) != real:
            continue
        stopped = _recorded_stops(data, direction)
        stopped.update(_snapshot_stops(data.get(f"pending_{direction}_delivery") or {}))
        if member is not None:
            stopped.intersection_update({canonical_member(member)})
        for name in stopped:
            if name not in claims or claims[name].withdrawn:
                claims[name] = LiveAliasClaim("", False)
    return claims


def _snapshot_stops(snapshot: dict) -> dict[str, str]:
    """Retain the original cursor evidence before a merge or removal loses its body."""
    stops = pending_outcomes(snapshot)
    message = None
    for kind in ("group", "user"):
        for target, offset in load_pending_starts(snapshot, f"{kind}_starts").items():
            name = f"{kind}:{target}"
            if not offset or name in stops:
                continue
            if message is None:
                message = Message(
                    MessageSegment(**segment)
                    for segment in inline_segments(snapshot.get("message") or [])
                )
            if not pending_part_count(
                message, kind, target, at_all=bool(snapshot.get("at_all")), start=offset
            ):
                stops[name] = TARGET_STATUS_UNCERTAIN
    return stops


def retain_pending_stops(data: dict) -> None:
    """Carry vetoes across removal of the last legacy recipient and snapshot."""
    for direction in ("start", "end"):
        pending = data.get(f"pending_{direction}_delivery") or {}
        for name, outcome in _snapshot_stops(pending).items():
            if outcome != TARGET_STATUS_SENT:
                data.setdefault(f"{direction}_stopped", {})[name] = outcome


async def confirmed_live_starts(
    db: AsyncSession,
    key: str,
    session: str,
    data: dict,
    *,
    member: str | None = None,
    remember_aliases: bool = False,
) -> dict[str, str]:
    """Verify start receipts, optionally retaining their source identities for release."""
    identities = data.get("start_subscriptions") or {}
    confirmed = {}
    for kind in ("group", "user"):
        for value in data.get(f"start_delivered_{kind}s") or []:
            name = f"{kind}:{normalize_target_id(value)}"
            confirmed[name] = identities.get(
                name, identities.get(f"{kind}:{value}", "")
            )
    starts = await live_receipts(
        db,
        dedupe_key_for(PLATFORM_BILIBILI, EVENT_TYPE_LIVE_START, key, session),
        member=member,
    )
    if starts:
        for target in starts.targets:
            if target.status == TARGET_STATUS_SENT:
                confirmed[f"{target.target_type}:{target.target_id}"] = (
                    target.subscription_id
                )
    shared = data.get("start_alias_subscriptions") or {}
    # 升级前可能已按两种号码各自入队。去重时另一侧的正文不再发送，
    # 但本侧原目标的订阅身份仍可与同场确认回执交叉核对。
    room = data.get("last_live_room_info") or {}
    originals = {
        f"{t.target_type}:{normalize_target_id(t.target_id)}": t.subscription_id
        for t in (starts.targets if starts else ())
        if t.status != TARGET_STATUS_SENT
    }
    if shared or originals:
        claims = await live_alias_claims(
            db,
            key,
            EVENT_TYPE_LIVE_START,
            session,
            room,
            member=member,
        )
        for name, (identity, peer_identity) in shared.items():
            if claims.get(name) == LiveAliasClaim(peer_identity, True):
                confirmed.setdefault(name, identity)
        if candidates := (originals.keys() & claims.keys()) - shared.keys():
            subscription = await db.get(
                PushSubscriptionState, (PLUGIN_LIVE_MONITOR, key)
            )
            continuous = members_at(
                subscription, candidates, from_unix_timestamp(room["live_start_time"])
            )
            for name, identity in continuous.items():
                if identity == originals[name] and claims[name].sent:
                    confirmed.setdefault(name, identity)
                    if remember_aliases:
                        # 下播待放行期间，终态清理会删掉未实际发包的本侧原目标。
                        # 保留两侧订阅身份；放行仍需核实对侧的真实送达回执。
                        data.setdefault("start_alias_subscriptions", {})[name] = [
                            identity,
                            claims[name].subscription,
                        ]
    return confirmed


def _recorded_stops(data: dict, direction: str) -> set[str]:
    stopped = {
        canonical_member(name) for name in data.get(f"{direction}_stopped") or {}
    }
    for kind in ("group", "user"):
        stopped.update(
            f"{kind}:{normalize_target_id(target)}"
            for target in data.get(f"{direction}_delivered_{kind}s") or []
        )
    return stopped


async def live_stops(
    db: AsyncSession, row: LiveMonitorState, data: dict, direction: str
) -> set[str]:
    """Only suppress a repeat. An alias cannot acknowledge this pending body."""
    stopped = _recorded_stops(data, direction)
    if session_id := live_session_id(row, data):
        item = PushQueueItem(
            platform=PLATFORM_BILIBILI,
            source_key=row.room_id,
            event_type=EVENT_TYPE_LIVE_START
            if direction == "start"
            else EVENT_TYPE_LIVE_END,
            event_id=session_id,
        )
        # 先查尚未清理的逐目标结果，再查清理时写入的决定。尚未尝试过的
        # 别名退订不能取消另一侧仍连续的订阅。
        target = PushQueueTarget
        rows = await db.execute(
            select(target.target_type, target.target_id)
            .join(PushQueueItem)
            .where(
                PushQueueItem.source_plugin == PLUGIN_LIVE_MONITOR,
                PushQueueItem.event_type == item.event_type,
                PushQueueItem.source_key.in_(live_room_variants(row.room_id)),
                PushQueueItem.event_id.in_(_event_ids(row.room_id, session_id)),
                or_(
                    target.owner_batch_id.is_not(None),
                    target.in_flight_part.is_not(None),
                    target.status.in_(STOP_STATUSES - {TARGET_STATUS_UNSUBSCRIBED}),
                    and_(
                        target.status == TARGET_STATUS_UNSUBSCRIBED,
                        or_(
                            target.part_progress > 0,
                            exists().where(PushPlanTarget.target_pk == target.id),
                            exists().where(PushAttempt.target_pk == target.id),
                        ),
                    ),
                ),
            )
        )
        stopped.update(f"{kind}:{normalize_target_id(raw)}" for kind, raw in rows)
        decisions, _ = await read_decisions(db, item)
        # Ignore of one snapshot leaves its already captured siblings intact.
        if decisions.pop("*", None) == QUEUE_STATUS_EXPIRED:
            stopped.add("*")
        stopped.update(decisions)
    return stopped


def _pending_ids(data: dict, prefix: str, kind: str) -> list[str]:
    if not data.get(prefix):
        return []
    if data.get(f"{prefix}_groups") or data.get(f"{prefix}_users"):
        return data.get(f"{prefix}_{kind}s") or []
    return (data.get(f"{prefix}_delivery") or {}).get(f"{kind}s") or []


def _clear_pending(data: dict, prefix: str) -> None:
    for suffix in ("", "_groups", "_users", "_delivery", "_observed_at"):
        data.pop(prefix + suffix, None)


def _pending_progress(
    snapshot: dict | None, kind: str, ids: list[str], *, keep_outcomes: bool = False
):
    starts = {}
    outcomes = pending_outcomes(snapshot or {}) if keep_outcomes else {}
    for raw, offset in ((snapshot or {}).get(f"{kind}_starts") or {}).items():
        key = normalize_target_id(raw)
        if key in ids or f"{kind}:{key}" in outcomes:
            starts[key] = max(starts.get(key, 0), offset)
    return starts


def _transfer_pending(current: dict, old: dict, status: str) -> bool:
    prefix = f"pending_{status}"
    # 当前快照可能已在上一次启动时转入队列。没有正文可比时不能再次借用当前键。
    if not current.get(prefix):
        return False
    delivery_key = f"{prefix}_delivery"
    first, other = current.get(delivery_key), old.get(delivery_key)
    if old.get(prefix) and (
        bool(first) != bool(other)
        or (
            first
            and (
                first.get("message") != other.get("message")
                or first.get("at_all") != other.get("at_all")
            )
        )
    ):
        return False
    if not first and old.get(prefix):
        key = f"{prefix}_observed_at"
        if current.get(key) != old.get(key):
            # 两份未渲染名单不能互借观察时间。
            return False
    left_ids = {
        kind: normalize_target_ids(_pending_ids(current, prefix, kind))
        for kind in ("group", "user")
    }
    for kind, left in left_ids.items():
        field = f"{kind}s"
        right = normalize_target_ids(_pending_ids(old, prefix, kind))
        sent = normalize_target_ids(current.get(f"{status}_delivered_{field}") or [])
        stopped = current.get(f"{status}_stopped") or {}
        recipients = [
            key
            for key in normalize_target_ids(left + right)
            if key not in sent and f"{kind}:{key}" not in stopped
        ]
        current[f"{prefix}_{field}"] = recipients
        if first:
            starts = _pending_progress(first, kind, left, keep_outcomes=True)
            for key, offset in _pending_progress(other, kind, right).items():
                starts[key] = max(starts.get(key, 0), offset)
            first[f"{kind}_starts"] = starts
            first[field] = recipients
    if not (current[f"{prefix}_groups"] or current[f"{prefix}_users"]):
        _clear_pending(current, prefix)
    return True


async def _queue_legacy_snapshot(
    db: AsyncSession, row: LiveMonitorState, data: dict, status: str, session: str
) -> bool:
    # 两份正文、前缀或旧队列归属不能证明相同时，按原始别名独立入队。
    from shared.push.queue_store import PushQueueStore

    prefix = f"pending_{status}"
    delivery = dict(data.get(f"{prefix}_delivery") or {})
    for kind in ("group", "user"):
        delivery[f"{kind}s"] = _pending_ids(data, prefix, kind)
    if not (delivery["groups"] or delivery["users"]):
        return False
    request = build_request_from_legacy_live_entry(
        row.room_id,
        status,
        delivery,
        session_id=session,
        start_time=row.start_time,
        streamer_name=row.streamer_name or "",
        room_info_dict=data.get("last_live_room_info"),
        user_info_dict=data.get("last_live_user_info"),
    )
    if not delivery.get("message"):
        request.payload["missing_legacy_body"] = True
        request.summary = "历史直播提醒未保存正文，需核实"
    request.subscription_scope = {
        f"{t.target_type}:{t.target_id}": "" for t in request.targets
    }
    outcome = await PushQueueStore().enqueue(request, session=db)
    return outcome.action in ("ignored", "already_completed", "already_expired") or (
        outcome.accepted and outcome.added_targets == len(request.targets)
    )


def live_state_scope(room_ids: list[str]):
    state = LiveMonitorState
    enabled = select(LiveTarget.room_id).where(
        LiveTarget.enabled.is_(True),
        or_(
            LiveTarget.room_id.like("0%"),
            LiveTarget.room_id.in_(
                [live_room_number(key) for key in room_ids if key.startswith("0")]
            ),
        ),
    )
    return or_(
        state.room_id.in_(room_ids),
        and_(
            state.room_id.in_(enabled),
            or_(state.pending_notifications != "{}", state.start_time.is_not(None)),
        ),
    )


def _merge_receipts(
    data: dict, old: dict, members, original, *, imported: bool
) -> None:
    # 只有开播回执仍属于原订阅时，才能成为下播资格。退订重加不能继承旧身份。
    for status in ("start", "end"):
        stopped = old.get(f"{status}_stopped")
        if stopped:
            data.setdefault(f"{status}_stopped", {}).update(stopped)
    identities = old.get("start_subscriptions") or {}
    stopped = {canonical_member(name) for name in data.get("start_stopped") or {}}
    for kind in ("group", "user"):
        end = f"end_delivered_{kind}s"
        if old.get(end):
            data[end] = normalize_target_ids((data.get(end) or []) + old[end])
        start = f"start_delivered_{kind}s"
        for recipient in old.get(start) or []:
            target = normalize_target_id(recipient)
            name = f"{kind}:{target}"
            previous = identities.get(name, identities.get(f"{kind}:{recipient}", ""))
            identity = _continuous_identity(
                name, previous, original, members, imported=imported
            )
            if target in (data.get(start) or []):
                continue
            # 旧直发只在收到完整成功回执后才写入逐目标名单，没有整场标记。
            # 这份名单不能为后来创建的订阅或存在冲突的目标证明送达。
            legacy_receipt = (
                "start_delivery_recorded" not in old
                and isinstance(old[start], list)
                and previous == identity == ""
                and name not in stopped
            )
            if identity is None or not (
                old.get("start_delivery_recorded") or legacy_receipt
            ):
                # 仅证明同场已发，不能为另一个来源补造下播资格。
                data.setdefault("start_stopped", {})[name] = "uncertain"
                continue
            data.setdefault(start, []).append(target)
            data.setdefault("start_subscriptions", {})[name] = identity
            data["start_delivery_recorded"] = True


def _continuous_identity(name, previous, old, current, *, imported=False):
    if previous != (old.get(name) if old is not None else ""):
        return None
    identity = current.get(name) if current is not None else ""
    # 原配置能证明旧成员资格，但不能把空身份换成后来生成的订阅 ID。
    if (imported or old is None or current is None) and identity != previous:
        return None
    return identity


async def _live_members(
    db: AsyncSession, keys: Iterable[str], originals: Iterable[str]
):
    scope = PushSubscriptionState
    rows = await db.execute(
        select(scope.source_key, scope.members).where(
            scope.source_plugin == PLUGIN_LIVE_MONITOR,
            scope.source_key.in_(keys),
        )
    )
    members = dict(rows.all())
    # 导入库没有订阅表时，只有原配置上的收件人能证明曾经订阅该来源。
    imported = {key for key in originals if members.get(key) is None}
    if imported:
        members.update({key: {} for key in imported})
        targets = await db.scalars(
            select(LiveTarget)
            .where(LiveTarget.enabled.is_(True), LiveTarget.room_id.in_(imported))
            .options(selectinload(LiveTarget.groups), selectinload(LiveTarget.users))
        )
        for target in targets:
            members[target.room_id] = {
                **{
                    f"group:{normalize_target_id(g.group_id)}": ""
                    for g in target.groups
                },
                **{f"user:{normalize_target_id(u.user_id)}": "" for u in target.users},
            }
    return members, imported


async def merge_live_states(
    db: AsyncSession, by_key: dict[str, LiveMonitorState], room_ids: list[str]
) -> None:
    """Move old same-session pending snapshots onto the single polling row once."""
    requested = set(room_ids)
    sources = {live_room_number(key): key for key in room_ids if live_room_number(key)}
    aliases = [
        (by_key[owner], previous)
        for key, previous in by_key.items()
        if key not in requested
        and (owner := sources.get(live_room_number(key))) in by_key
    ]
    if not aliases:
        return
    members, imported = await _live_members(
        db, by_key, (old.room_id for _, old in aliases)
    )
    # 轮询键仍以配置选定的为准。较新的空 PREPARING 观测没有场次证据，
    # 先恢复同号来源中最近已知的场次，再交给消费者和实时观测比较。
    aliases.sort(
        key=lambda pair: (pair[1].start_time or 0, pair[1].updated_at), reverse=True
    )
    for row, previous in aliases:
        before = members.get(previous.room_id)
        if not before:
            continue
        invalidate(db, live_room=row.room_id)
        data = json.loads(row.pending_notifications or "{}")
        old = json.loads(previous.pending_notifications or "{}")
        session = live_session_id(row, data)
        original = live_session_id(previous, old)
        if not original:
            continue
        # Keep the configured polling key, but choose the broadcast by its
        # verified start time. A later idle check can touch an older row.
        stamp = previous.start_time or 0
        snapshot = old.get("last_live_room_info") or {}
        if (
            session
            and (row.start_time or 0) < stamp <= utcnow().timestamp()
            and type(snapshot.get("live_start_time")) is int
            and snapshot["live_start_time"] == stamp
            and int(row.room_id)
            in (snapshot.get("room_id"), snapshot.get("short_room_id"))
            and original in _event_ids(row.room_id, f"{row.room_id}:{stamp}")
        ):
            from shared.push.queue_store import PushQueueStore

            await preserve_live_stops(db, row)
            await PushQueueStore().expire_by_source(
                PLUGIN_LIVE_MONITOR,
                row.room_id,
                [EVENT_TYPE_LIVE_START, EVENT_TYPE_LIVE_END],
                reason="同号直播间已换场",
                exclude_event_id=original,
                session=db,
            )
            session = None
            data = {}
        if (
            not session
            and not data.get("pending_start")
            and not data.get("pending_end")
        ):
            session = original
            row.previous_status = previous.previous_status
            row.start_time = previous.start_time
            row.streamer_name = previous.streamer_name
            data["session_id"] = session
            for name in (
                "observed_start_only",
                "session_observed_at",
                "previous_start",
                "end_observed_at",
                "last_live_room_info",
                "last_live_user_info",
            ):
                if name in old:
                    data[name] = old[name]
        if not session or original not in _event_ids(row.room_id, session):
            continue
        retain_pending_stops(data)
        retain_pending_stops(old)
        current = members.get(row.room_id)
        _merge_receipts(
            data, old, current, before, imported=previous.room_id in imported
        )
        moved = False
        for status in ("start", "end"):
            prefix = f"pending_{status}"
            if not old.get(prefix):
                _transfer_pending(data, {}, status)
                continue
            # 留下不能确认连续订阅的原记录，不让一个已退订目标阻止其他目标恢复。
            # A different legacy body is queued independently. Apply the
            # same start-receipt requirement before it can bypass normal polling.
            confirmed = (
                await confirmed_live_starts(db, row.room_id, session, data)
                if status == "end"
                else None
            )
            pending = dict(old)
            remaining = {}
            for kind in ("group", "user"):
                field = f"{prefix}_{kind}s"
                pending[field], remaining[field] = [], []
                for target in normalize_target_ids(_pending_ids(old, prefix, kind)):
                    name = f"{kind}:{target}"
                    identity = _continuous_identity(name, "", before, current)
                    eligible = identity == "" and (
                        confirmed is None or confirmed.get(name) == identity
                    )
                    (pending if eligible else remaining)[field].append(target)
            if not (pending[f"{prefix}_groups"] or pending[f"{prefix}_users"]):
                continue
            if _transfer_pending(data, pending, status) or await _queue_legacy_snapshot(
                db, previous, pending, status, original
            ):
                if any(remaining.values()):
                    old.update(remaining)
                    if delivery := old.get(f"{prefix}_delivery"):
                        for kind in ("group", "user"):
                            ids = remaining[f"{prefix}_{kind}s"]
                            delivery[f"{kind}s"] = ids
                            delivery[f"{kind}_starts"] = _pending_progress(
                                delivery, kind, ids, keep_outcomes=True
                            )
                else:
                    _clear_pending(old, prefix)
                moved = True
        row.pending_notifications = json.dumps(data, ensure_ascii=False)
        if moved:
            previous.pending_notifications = json.dumps(old, ensure_ascii=False)
            flag_modified(previous, "updated_at")


async def _polling_source(db: AsyncSession, variants: list[str]) -> str | None:
    number = live_room_number(variants[0])
    if not number:
        return None
    enabled = await db.scalars(
        select(LiveTarget.room_id)
        .where(LiveTarget.enabled.is_(True), LiveTarget.room_id.in_(variants))
        .order_by(LiveTarget.id)
    )
    return (await live_sources(db, enabled, variants=variants)).get(number)


async def project_live_subscription(
    db: AsyncSession, original: str, target: PushQueueTarget
) -> bool:
    """Translate a detached claim for the polling ledger, leaving the queue untouched."""
    source = await _polling_source(db, live_room_variants(original))
    if source is None or source == original:
        return True
    scopes, imported = await _live_members(db, (original, source), (original,))
    identity = _continuous_identity(
        f"{target.target_type}:{target.target_id}",
        target.subscription_id,
        scopes.get(original),
        scopes.get(source),
        imported=original in imported,
    )
    if identity is None:
        return False
    target.subscription_id = identity
    return True


async def preserve_live_stops(
    db: AsyncSession, row: LiveMonitorState, data: dict | None = None
) -> None:
    """Keep the veto beyond the polling row, without confirming a different body."""
    retiring = data is None
    saved = json.loads(row.pending_notifications or "{}")
    if retiring:
        data = saved
    session = live_session_id(row, data)
    if not session:
        return
    entries = {}
    now = utcnow()
    before = {} if retiring or live_session_id(row, saved) != session else saved
    for direction, event_type in (
        ("start", EVENT_TYPE_LIVE_START),
        ("end", EVENT_TYPE_LIVE_END),
    ):
        key = _event_key(PLATFORM_BILIBILI, event_type, row.room_id, session)
        record = f"{direction}_stopped"
        old = before.get(record) or {}
        stopped = dict(data.get(record) or {})
        if retiring:
            pending = data.get(f"pending_{direction}_delivery") or {}
            for name, outcome in _snapshot_stops(pending).items():
                stopped.setdefault(name, outcome)
        for name, result in stopped.items():
            if name not in old:
                decision = (
                    TARGET_STATUS_REJECTED
                    if result == TARGET_STATUS_REJECTED
                    else TARGET_STATUS_UNCERTAIN
                )
                entries[key, name, "", decision, None] = now
        for kind in ("group", "user"):
            field = f"{direction}_delivered_{kind}s"
            for recipient in set(data.get(field) or ()) - set(before.get(field) or ()):
                name = f"{kind}:{normalize_target_id(recipient)}"
                entries[key, name, "", TARGET_STATUS_UNCERTAIN, None] = now
    await _write_decisions(db, entries)


async def route_live_item(db: AsyncSession, item: PushQueueItem) -> bool:
    """Project the detached execution copy only. All claims still use the original IDs."""
    try:
        payload = json.loads(item.payload_json or "{}")
    except ValueError:
        return False
    if not isinstance(payload, dict) or payload.get("missing_legacy_body"):
        return False
    variants = live_room_variants(item.source_key)
    source = await _polling_source(db, variants)
    claimed = {
        (target.target_type, normalize_target_id(target.target_id))
        for target in item.targets
        if target.status in SENDABLE_TARGET_STATUSES
        and target.owner_batch_id is not None
    }
    conflicts, session = await _live_conflicts(db, item, claimed, variants, source)
    if conflicts:
        if conflicts == claimed:
            return False
        item.targets = [
            target
            for target in item.targets
            if (target.target_type, normalize_target_id(target.target_id))
            not in conflicts
        ]
    item.source_key = source or item.source_key
    item.event_id = session or item.event_id
    return True


async def live_target_conflicts(
    db: AsyncSession, item: PushQueueItem, target: PushQueueTarget
) -> bool:
    # Use the stored owner here. The renderer sees the polling key, which
    # might itself be the alias that supplied a late receipt.
    claimed = {(target.target_type, normalize_target_id(target.target_id))}
    conflicts, _ = await _live_conflicts(
        db, item, claimed, live_room_variants(item.source_key), None
    )
    return bool(conflicts)


async def _live_conflicts(db, item, claimed, variants, source):
    session = None
    # 同场次的另一个来源已有同目标计划或回执时不能再次发送，也不能
    # 按退订处理。保留原行和计划，由管理员核实。
    event_ids = _event_ids(item.source_key, item.event_id)
    query = (
        select(PushQueueTarget.target_type, PushQueueTarget.target_id)
        .join(PushQueueItem)
        .where(
            PushQueueItem.source_plugin == PLUGIN_LIVE_MONITOR,
            PushQueueItem.source_key.in_(variants),
            PushQueueItem.source_key != item.source_key,
            PushQueueItem.event_type == item.event_type,
            PushQueueItem.event_id.in_(event_ids),
        )
    )
    member = None
    if len(claimed) == 1:
        kind, recipient = next(iter(claimed))
        member = f"{kind}:{normalize_target_id(recipient)}"
        query = query.where(_target_filter(member))
    peers = await db.execute(query)
    decisions, _ = await read_decisions(
        db, item, target_keys=_target_names(member) if member else None
    )
    # 整条忽略阻止后来补入的目标；已独立入队的另一份快照只核对重叠收件人。
    if decisions.get("*") == QUEUE_STATUS_EXPIRED:
        return claimed, session
    conflicts = claimed.intersection(
        (kind, normalize_target_id(target)) for kind, target in peers
    )
    payload = json.loads(item.payload_json or "{}")
    room = payload.get("room_info") or {}
    conflicts.update(
        (kind, key) for kind, key in claimed if f"{kind}:{key}" in decisions
    )
    # 队列清理早于旧别名入队时，仍可从同场次的持久化台账核实回执。
    event = "start" if item.event_type == EVENT_TYPE_LIVE_START else "end"
    states = await db.scalars(
        select(LiveMonitorState).where(
            LiveMonitorState.room_id.in_(variants),
        )
    )
    for row in states:
        data = json.loads(row.pending_notifications)
        session_id = live_session_id(row, data)
        if session_id in event_ids:
            # 老正文可能只有消息段。优先采用同场查房核实过的号码关系。
            saved = data.get("last_live_room_info") or {}
            if (
                saved.get("short_room_id")
                and saved.get("live_start_time") == row.start_time
                and (not room.get("room_id") or room["room_id"] == saved.get("room_id"))
            ):
                room = saved
            if row.room_id == source:
                session = session_id
            # The legacy poller can resume its own pending body before or
            # after the queue worker. Only one spelling may own this target.
            if row.room_id != item.source_key:
                for kind in ("group", "user"):
                    conflicts.update(
                        claimed.intersection(
                            (kind, normalize_target_id(key))
                            for key in _pending_ids(data, f"pending_{event}", kind)
                        )
                    )
            pending = data.get(f"pending_{event}_delivery") or {}
            stopped = set(_snapshot_stops(pending))
            stopped.update(
                canonical_member(k) for k in data.get(f"{event}_stopped") or {}
            )
            conflicts.update(
                (kind, key) for kind, key in claimed if f"{kind}:{key}" in stopped
            )
            for kind in ("group", "user"):
                delivered = data.get(f"{event}_delivered_{kind}s") or []
                conflicts.update(
                    claimed.intersection(
                        (kind, normalize_target_id(key)) for key in delivered
                    )
                )
    alternate = await live_alias_claims(
        db,
        item.source_key,
        item.event_type,
        item.event_id,
        room,
        item_id=item.id,
        member=member,
    )
    conflicts.update(
        (kind, key)
        for kind, key in claimed
        if (claim := alternate.get(f"{kind}:{key}")) and not claim.withdrawn
    )
    return conflicts, session


def _copy_row(row):
    """Return a transient projection without attaching a second owner's targets."""
    return type(row)(
        **{col.key: getattr(row, col.key) for col in row.__table__.columns}
    )


async def live_receipts(
    db: AsyncSession, dedupe_key: str, *, member: str | None = None
) -> PushQueueItem | None:
    """Read plans and receipts across spellings of exactly one room and session."""
    platform, event, source, session_id = dedupe_key.split(":", 3)
    variants = live_room_variants(source)
    load_targets = PushQueueItem.targets
    if member is not None:
        load_targets = load_targets.and_(_target_filter(member))
    rows = (
        await db.scalars(
            select(PushQueueItem)
            .options(selectinload(load_targets))
            .where(
                PushQueueItem.platform == platform,
                PushQueueItem.source_plugin == PLUGIN_LIVE_MONITOR,
                PushQueueItem.event_type == event,
                PushQueueItem.source_key.in_(variants),
                PushQueueItem.event_id.in_(_event_ids(source, session_id)),
            )
            .order_by(PushQueueItem.id)
        )
    ).all()
    history = await sent_receipts(
        db,
        platform,
        event,
        source,
        session_id,
        target_keys=_target_names(member) if member else None,
    )
    if not rows and not history:
        return None
    # 已清理的消息只投影回执。它没有可执行的队列 ID，也没有可借用的正文。
    if rows:
        primary = next((row for row in rows if row.dedupe_key == dedupe_key), rows[0])
        result = _copy_row(primary)
    else:
        result = PushQueueItem(
            platform=platform,
            source_plugin=PLUGIN_LIVE_MONITOR,
            event_type=event,
            source_key=source,
            event_id=session_id,
            dedupe_key=dedupe_key,
            status=QUEUE_STATUS_COMPLETED,
        )
    claims = [
        (row.source_key, _copy_row(target)) for row in rows for target in row.targets
    ]
    for original, name, identity in history:
        kind, _, recipient = name.partition(":")
        claims.append(
            (
                original,
                PushQueueTarget(
                    target_type=kind,
                    target_id=recipient,
                    subscription_id=identity,
                    status=TARGET_STATUS_SENT,
                ),
            )
        )
    if event == EVENT_TYPE_LIVE_START:
        originals = (
            key
            for key, target in claims
            if key != source and target.status == TARGET_STATUS_SENT
        )
        scopes, imported = await _live_members(db, variants, originals)
    targets = {}
    for original, target in claims:
        name = f"{target.target_type}:{target.target_id}"
        if event == EVENT_TYPE_LIVE_START and target.status == TARGET_STATUS_SENT:
            # 原身份和轮询身份都必须仍连续，退订重加不能继承上一段订阅的下播资格。
            identity = _continuous_identity(
                name,
                target.subscription_id,
                scopes.get(original),
                scopes.get(source),
                imported=original in imported,
            )
            if identity is None:
                continue
            target.subscription_id = identity
        if name not in targets or target.status == TARGET_STATUS_SENT:
            targets[name] = target
    result.targets = list(targets.values())
    return result
