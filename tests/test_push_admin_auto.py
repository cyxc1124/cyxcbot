"""Admin settings, automatic admission and receipt-aware manual continuation."""

from dataclasses import replace
from datetime import timedelta

import pytest
from push_collection import stage_collected
from test_push_admin_api import _claim_request, _SimpleHandler
from test_push_admin_api import api_env as _api_env
from test_push_admin_contract import _api, _selection

from admin.services.push import queries
from shared.db.models import PushDispatchJob
from shared.push import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    PreparedPushMessage,
    TargetSendResult,
    dispatcher,
    execution,
    outbox,
    policy,
    queue_store,
)

api_env = _api_env


def _job_clock(monkeypatch, clock):
    # Admission, execution, lease recovery and the admin projection share UTC.
    for module in (dispatcher, execution, outbox, policy, queue_store, queries):
        monkeypatch.setattr(module, "utcnow", clock)


async def _settings(env, minutes, *, limited=True):
    result = await env["client"].patch(
        "/api/v1/push/settings",
        headers=env["admin_headers"],
        json={
            "push_target_interval_seconds": 1,
            "push_auto_rate_limit_enabled": limited,
            "dynamic_online_push_timeout_minutes": minutes,
        },
    )
    assert result.status_code == 200


async def _stage(env, request):
    d = env["dispatcher"]
    async with d.session() as db, db.begin():
        return await stage_collected(
            d,
            request,
            session=db,
            auto_targets={
                (target.target_type, target.target_id) for target in request.targets
            },
        )


@pytest.mark.parametrize("minutes", [0, 240])
async def test_offline_and_unknown_never_acquire_a_plan(api_env, minutes):
    await _settings(api_env, minutes)
    recovered = api_env["ch_svc"].get_state(CHANNEL_ONEBOT).recovered_at
    for i, (age, kind, why) in enumerate(
        [
            (240, "dynamic", "offline_backlog"),
            (10, "video", "offline_backlog"),
            (None, "dynamic", "unreliable_event_time"),
        ]
    ):
        request = replace(
            _claim_request("10001"),
            event_type=kind,
            event_time=recovered - timedelta(minutes=age) if age else None,
            event_id=str(i + 401),
        )
        staged = await _stage(api_env, request)
        assert not staged.ticket and not staged.batch_id
        detail = await _api(api_env, f"queue/{staged.item_id}")
        assert detail["status"] == "pending" and detail["enqueue_reason"] == why
    current = await _stage(api_env, _claim_request("10001"))
    assert current.batch_id
    assert (await _api(api_env, "summary"))["pending_count"] == 3


async def test_settings_apply_to_new_jobs_across_sources(api_env):
    for limited, plugin, event_type in [
        (True, "dynamic_monitor", "video"),
        (True, "x_monitor", "tweet"),
        (False, "dynamic_monitor", "dynamic"),
    ]:
        await _settings(api_env, 1, limited=limited)
        d = api_env["dispatcher"]
        request = replace(
            _claim_request("10001"),
            source_plugin=plugin,
            platform="x" if event_type == "tweet" else "bilibili",
            event_id=event_type,
            event_type=event_type,
        )
        staged = await _stage(api_env, request)
        assert staged.auto_rate_limit_enabled is limited
        async with d.session() as db:
            job = await db.get(PushDispatchJob, staged.batch_id)
            assert job.auto_rate_limit_enabled is limited


@pytest.mark.parametrize("kind", ["dynamic", "video"])
async def test_deadline_inclusive_for_online_posts_only(api_env, monkeypatch, kind):
    await _settings(api_env, 240)
    request = replace(_claim_request("10001"), event_type=kind)
    now = request.event_time + timedelta(minutes=240)
    _job_clock(monkeypatch, lambda: now)
    staged = await _stage(api_env, request)
    assert not staged.batch_id
    row = await _api(api_env, f"queue/{staged.item_id}")
    assert row["enqueue_reason"] == "online_timeout"
    recent = replace(
        request, event_id="202", event_time=request.event_time + timedelta(seconds=1)
    )
    assert (await _stage(api_env, recent)).batch_id
    assert (
        await _stage(api_env, replace(request, event_type="pinned", event_id="203"))
    ).batch_id
    await _settings(api_env, 0)
    assert (await _stage(api_env, replace(request, event_id="204"))).batch_id
    assert not (await _stage(api_env, request)).batch_id


@pytest.mark.parametrize("pause", ["queue", "render", "segment"])
async def test_timeout_before_prepare_or_before_next_part_never_replays(
    api_env, monkeypatch, pause
):
    await _settings(api_env, 1, limited=False)
    req = _claim_request("10001")
    deadline = req.event_time + timedelta(minutes=1)
    # Advance through the cutoff without also simulating a missed worker heartbeat.
    now = deadline - timedelta(seconds=1)
    _job_clock(monkeypatch, lambda: now)
    starts = []
    rendered = []

    class Handler(_SimpleHandler):
        async def prepare_message(self, item, *, at_all):
            nonlocal now
            rendered.append(item.id)
            if pause == "render":
                now = deadline
            return PreparedPushMessage(
                "two", total_parts_by_channel={CHANNEL_ONEBOT: 2}, fingerprint="frozen"
            )

        async def send_to_target(
            self,
            item,
            prepared,
            target,
            *,
            can_send,
            on_part_sent,
            effective_start,
            at_all,
        ):
            nonlocal now
            for part in range(effective_start, 2):
                if not await can_send.before_part() or not can_send.take_permit():
                    return TargetSendResult(False, actually_attempted=False)
                starts.append(part)
                await on_part_sent(part + 1)
                if pause == "segment":
                    now = deadline
            return TargetSendResult(True, part_progress=2, total_parts=2)

    d = api_env["dispatcher"]
    d.register_handler("dynamic_monitor", Handler({"100": {"10001"}}))
    staged = await _stage(api_env, req)
    assert staged.ticket
    if pause == "queue":
        now = deadline
    await d.start_auto(staged)
    row = await _api(api_env, f"queue/{staged.item_id}")
    assert row["status"] == "pending" and row["enqueue_reason"] == "online_timeout"
    assert "时限" in row["records"][0]["reason"]
    assert bool(rendered) == (pause != "queue")
    assert starts == ([0] if pause == "segment" else [])
    res = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await d.wait_for_batch(res["batch"]["id"])
    assert starts == [0, 1]
    assert (await _api(api_env, "summary"))["pending_count"] == 0


@pytest.mark.parametrize("automatic", [True, False])
async def test_records_reflect_current_pending_targets_not_previous_success(
    api_env, automatic
):
    d = api_env["dispatcher"]
    ch = api_env["ch_svc"]
    handler = _SimpleHandler({"100": {"10001", "OPENID_B"}})
    d.register_handler("dynamic_monitor", handler)
    await ch.record_channel_disconnected(CHANNEL_OFFICIAL_QQ, still_connected=False)
    request = _claim_request("10001", "OPENID_B")
    if automatic:
        staged = await _stage(api_env, request)
        await d.start_auto(staged)
        iid = staged.item_id
    else:
        iid = (await d.store.enqueue(request)).item_id
        item = await _api(api_env, f"queue/{iid}")
        result = await _api(api_env, "queue/release", {"items": [_selection(item)]})
        await d.wait_for_batch(result["batch"]["id"])

    async def record():
        row = (await _api(api_env, "records"))["items"][0]
        assert (
            row["outcome"] == "success"
            and row["target_succeeded"] == row["target_total"] == 1
        )
        return row

    assert not (await record())["can_re_release"]
    await ch.record_channel_connected(CHANNEL_OFFICIAL_QQ)
    assert (await record())["can_re_release"]
    d.unregister_handler("dynamic_monitor")
    blocked = await record()
    assert (
        not blocked["can_re_release"]
        and "处理器" in blocked["re_release_blocked_reason"]
    )
    d.register_handler("dynamic_monitor", handler)
    row = await _api(api_env, f"queue/{iid}")
    assert row["records"][0]["can_re_release"]
    approved = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await d.wait_for_batch(approved["batch"]["id"])
    assert handler.sent == [("201", "10001"), ("201", "OPENID_B")]
    assert all(
        not rec["can_re_release"] for rec in (await _api(api_env, "records"))["items"]
    )


@pytest.mark.parametrize("updated", [0, 2])
async def test_approved_deadline_survives_relaxation_before_claim(
    api_env, monkeypatch, updated
):
    from shared.push.types import ensure_utc

    await _settings(api_env, 1)
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    request = replace(_claim_request("10001"), event_type="video")
    staged = await _stage(api_env, request)
    deadline = request.event_time + timedelta(minutes=1)
    async with d.session() as db:
        job = await db.get(PushDispatchJob, staged.batch_id)
        assert ensure_utc(job.auto_deadline_at) == deadline
    _job_clock(monkeypatch, lambda: deadline)
    await _settings(api_env, updated)
    await d.start_auto(staged)
    row = await _api(api_env, f"queue/{staged.item_id}")
    assert row["status"] == "pending"
    assert row["enqueue_reason"] == "online_timeout" and not handler.sent
    result = await _api(api_env, "queue/release", {"items": [_selection(row)]})
    await d.wait_for_batch(result["batch"]["id"])
    assert handler.sent == [(request.event_id, "10001")]


async def test_tightening_interrupts_queued_render_and_never_revives_it(
    api_env, monkeypatch
):
    import asyncio

    d = api_env["dispatcher"]
    entered, cancelled = asyncio.Event(), asyncio.Event()

    class Rendering(_SimpleHandler):
        async def prepare_message(self, item, *, at_all):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    handler = Rendering({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    await _settings(api_env, 0)
    request = _claim_request("10001")
    now = request.event_time + timedelta(minutes=2)
    _job_clock(monkeypatch, lambda: now)
    staged = await _stage(api_env, request)
    task = d.start_auto(staged)
    await asyncio.wait_for(entered.wait(), 3)
    await _settings(api_env, 1)
    await _settings(api_env, 0)
    await asyncio.wait_for(task, 3)
    row = await _api(api_env, f"queue/{staged.item_id}")
    assert cancelled.is_set() and not handler.sent
    assert row["status"] == "pending" and row["enqueue_reason"] == "online_timeout"


async def test_auto_connection_change_sets_hold_reason(api_env):
    d = api_env["dispatcher"]
    handler = _SimpleHandler({"100": {"10001"}})
    d.register_handler("dynamic_monitor", handler)
    staged = await _stage(api_env, _claim_request("10001"))
    await d.channel_service.record_channel_disconnected(
        CHANNEL_ONEBOT, still_connected=False
    )
    await d.channel_service.record_channel_connected(CHANNEL_ONEBOT)
    await d.start_auto(staged)
    row = await _api(api_env, f"queue/{staged.item_id}")
    assert not handler.sent and row["enqueue_reason"] == "channel_offline"


@pytest.mark.parametrize("channel", [CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ])
@pytest.mark.parametrize("kind", ["dynamic", "video", "pinned", "tweet", "live_start"])
async def test_reconnect_during_policy_read_does_not_change_auto_channel(
    api_env, monkeypatch, kind, channel
):
    env = api_env
    d, channels = env["dispatcher"], env["ch_svc"]
    targets = {CHANNEL_ONEBOT: "10001", CHANNEL_OFFICIAL_QQ: "OPENID_B"}
    source, platform = {
        "tweet": ("x_monitor", "x"),
        "live_start": ("live_monitor", "bilibili"),
    }.get(kind, ("dynamic_monitor", "bilibili"))
    handler = _SimpleHandler({"100": set(targets.values())})
    d.register_handler(source, handler)
    request = replace(
        _claim_request(*targets.values()),
        platform=platform,
        source_plugin=source,
        event_type=kind,
        event_id="100:201" if kind == "live_start" else "201",
    )
    # Even a coarse event timestamp on the new side of the recovery boundary
    # cannot make the new connection eligible for this old poll.
    request.event_time += timedelta(seconds=1)
    read = policy.read_policy

    async def reconnect(session, *, lock=False):
        monkeypatch.setattr(policy, "read_policy", read)
        await channels.record_channel_disconnected(channel, still_connected=False)
        await channels.record_channel_connected(channel)
        return await read(session, lock=lock)

    monkeypatch.setattr(policy, "read_policy", reconnect)
    staged = await _stage(env, request)
    assert staged.batch_id
    await d.start_auto(staged)
    assert handler.sent == [
        (request.event_id, next(t for ch, t in targets.items() if ch != channel))
    ]
    item = await d.store.get_item(staged.item_id)
    assert {t.channel: t.status for t in item.targets} == {
        ch: "pending" if ch == channel else "sent" for ch in targets
    }
