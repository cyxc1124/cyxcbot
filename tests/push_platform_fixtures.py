"""An isolated platform with a single-part source and no management service."""

from datetime import datetime, timezone

import pytest
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.exception import ActionFailed
from test_push_queue import isolated_push_db as isolated_push_db

from shared.adapter import outbound
from shared.config import service as config
from shared.push import (
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    EVENT_TYPE_DYNAMIC,
    ChannelAvailabilityService,
    PlannedTarget,
    PreparedPushMessage,
    PushDispatcher,
    PushEnqueueRequest,
    PushQueueStore,
    ReleaseValidationResult,
    TargetRateLimiter,
    TargetSendResult,
    channel_state,
    dispatcher,
    rate_limiter,
)


def claim_request(*groups, event_id="201"):
    return PushEnqueueRequest(
        platform="bilibili",
        source_plugin="dynamic_monitor",
        event_type=EVENT_TYPE_DYNAMIC,
        source_key="100",
        event_id=event_id,
        event_time=datetime.now(timezone.utc),
        enqueue_reason="",
        targets=[PlannedTarget("group", gid) for gid in groups],
    )


class PlatformSource:
    def __init__(self):
        self.active_groups = {"100": {"10001", "10002", "10003"}}

    async def get_active_targets(self, source_key):
        return set(self.active_groups.get(source_key, ())), set()

    async def validate_before_release(self, item):
        return ReleaseValidationResult(status="valid")

    async def prepare_message(self, item, *, at_all):
        return PreparedPushMessage(
            payload={"event_id": item.event_id},
            total_parts_by_channel={CHANNEL_ONEBOT: 1, CHANNEL_OFFICIAL_QQ: 1},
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
        try:
            await outbound.send_group(
                target.target_id,
                Message(item.event_id),
                start=effective_start,
                at_all=at_all,
                can_send=can_send,
                on_part_sent=on_part_sent,
            )
        except (TimeoutError, ActionFailed) as exc:
            return TargetSendResult(False, error=str(exc))
        return TargetSendResult(True, part_progress=1, total_parts=1)


@pytest.fixture
async def platform_env(isolated_push_db, monkeypatch):
    session, _ = isolated_push_db
    for module in (config, dispatcher, rate_limiter):
        monkeypatch.setattr(module, "get_session", session)
    cfg = config.ConfigService()
    monkeypatch.setattr(config.ConfigService, "_instance", cfg)
    await cfg.load()
    channels = ChannelAvailabilityService()
    await channels.record_process_startup()
    for channel in (CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ):
        await channels.record_channel_connected(channel)

    limiter = TargetRateLimiter()
    store = PushQueueStore()
    dispatch = PushDispatcher(
        store=store, rate_limiter=limiter, channel_service=channels
    )
    channels.register_disconnect_callback(dispatch.on_channel_disconnected)
    monkeypatch.setattr(channel_state, "_service_instance", channels)
    monkeypatch.setattr(rate_limiter, "_limiter_instance", limiter)
    monkeypatch.setattr(dispatcher, "_dispatcher_instance", dispatch)
    source = PlatformSource()
    dispatch.register_handler("dynamic_monitor", source)
    try:
        yield {
            "dispatcher": dispatch,
            "store": store,
            "ch_svc": channels,
            "cfg": cfg,
            "handler": source,
        }
    finally:
        await dispatch.shutdown()
