"""X whole receipts, partial cursors and stop decisions after a fresh rendering."""

from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from test_push_legacy_time import plugin as plugin
from test_push_queue import isolated_push_db as isolated_push_db

from shared.config.message_templates import XMessageTemplates
from shared.notify.x_delivery import (
    COMPLETED_TARGET,
    CONFIRMED_TARGET,
    QUEUED_TARGET,
    REJECTED_TARGET,
    UNKNOWN_TARGET,
    plan_fingerprint,
    reply_batches,
    retry_offsets,
    saved_plan,
)
from shared.push import (
    CHANNEL_ONEBOT,
    PreparedPushMessage,
    PushQueueStore,
    build_request_from_legacy_x_pending,
)
from shared.push.legacy_compat import legacy_x_layout_matches
from utils.x_api.models import TweetItem, TweetMediaItem


def _plan(message, *, prefix=False):
    return plan_fingerprint(reply_batches(message), at_all_enabled=prefix)


@pytest.mark.parametrize("change", ["none", "text", "media", "file", "prefix"])
async def test_restart_rebinds_only_compatible_receipts(
    isolated_push_db, plugin, monkeypatch, tmp_path, change
):
    session, _ = isolated_push_db
    mod = plugin("x_monitor", "x_monitor")
    sender = plugin("x_monitor", "sender")
    monkeypatch.setattr(plugin("x_monitor"), "get_session", session)
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()])
    monkeypatch.setattr(sender, "iter_onebot_bots", lambda: [])
    calls = []

    async def send_group(target, message, **kwargs):
        calls.append(("group", target))
        if target == "2002":
            raise RuntimeError("temporary failure")

    async def send_user(target, message, **kwargs):
        calls.append(("user", target))

    monkeypatch.setattr(sender, "send_group", send_group)
    monkeypatch.setattr(sender, "send_user", send_user)
    previous = ""
    for retry in (False, True):
        prefix = retry and change == "prefix"
        config = mod.Config(
            x_monitor_mapping={"alice": ["1001", "2002"] + (["3003"] if retry else [])},
            x_monitor_user_mapping={"alice": ["1001"]},
            x_at_all={"alice": prefix},
        )
        monitor = mod.XMonitor(config)
        if retry:
            await monitor._load_persisted_states()
        template = "{name}" if retry and change == "text" else "{text}"
        if change == "file" or (retry and change == "media"):
            template += "{media}"
        path = tmp_path / "图 片.jpg"
        path.write_bytes(b"two" if retry and change == "file" else b"one")
        tweet = TweetItem(
            id="123",
            text="caption",
            created_at="",
            name="Alice",
            username="alice",
            url="",
            media_items=[
                TweetMediaItem("image", "https://example.invalid/photo", path)
            ],
        )
        monitor.sender = sender.XSender(XMessageTemplates(push=template))
        assert not await monitor._send_tweet_notification("alice", tweet)
        reader = mod.XMonitor(config)
        await reader._load_persisted_states()
        tid, fp, groups, users = reader._pending_tweet_delivery["alice"]
        if retry:
            assert (previous == fp) is (change == "none")
        previous = fp

    assert [pair for pair in calls if pair[1] == "1001"] == [
        ("group", "1001"),
        ("user", "1001"),
    ]
    request = build_request_from_legacy_x_pending(
        "alice",
        tweet_id=tid,
        fingerprint=fp,
        group_entries=groups,
        user_entries=users,
        at_all_configured=prefix,
    )
    store = PushQueueStore()
    key = (await store.enqueue(request)).item_id
    await store.enqueue(request)
    await store.recover_interrupted_items()
    item = await store.get_item(key)
    assert {(t.target_type, t.target_id): t.status for t in item.targets} == {
        ("group", "1001"): "sent" if change == "none" else "uncertain",
        ("user", "1001"): "sent" if change in ("none", "prefix") else "uncertain",
        ("group", "2002"): "pending",
        ("group", "3003"): "sent",
    }


@pytest.mark.parametrize("media", [MessageSegment.image, MessageSegment.video])
def test_repeated_download_uses_file_bytes_and_preserves_v2_layout(tmp_path, media):
    first, second = tmp_path / "file 1", tmp_path / "file 2"
    first.write_bytes(b"one")
    second.write_bytes(b"one")
    fp = _plan(Message(media(first)))
    assert fp == _plan(Message(media(second)))
    assert len(fp) <= 128
    second.write_bytes(b"two")
    changed = _plan(Message(media(second)))
    assert saved_plan(fp).layout == saved_plan(changed).layout
    assert saved_plan(fp).body != saved_plan(changed).body


@pytest.mark.parametrize("group", [True, False])
def test_partial_progress_and_stop_evidence_are_scoped_to_the_rendering(group):
    a = Message("a") + MessageSegment.video(b"clip")
    b = Message("b") + MessageSegment.video(b"clip")
    plan = saved_plan(_plan(a))
    entries = [
        ("01", CONFIRMED_TARGET),
        ("1", 0),
        ("2", UNKNOWN_TARGET - 1),
        ("3", REJECTED_TARGET),
        ("4", QUEUED_TARGET),
        ("5", 1),
    ]
    original = {
        "1": CONFIRMED_TARGET,
        "2": UNKNOWN_TARGET - 1,
        "3": REJECTED_TARGET,
        "4": QUEUED_TARGET,
        "5": 1,
    }
    stale = {**original, "1": COMPLETED_TARGET, "2": UNKNOWN_TARGET, "5": 0}
    assert retry_offsets(entries, plan, plan, group=group) == original
    assert retry_offsets(entries, plan, saved_plan(_plan(b)), group=group) == stale
    assert retry_offsets(entries, saved_plan(plan.layout), plan, group=group) == stale
    assert retry_offsets(
        entries, plan, saved_plan(_plan(a, prefix=True)), group=group
    ) == (stale if group else original)


@pytest.mark.parametrize("kind", ["group", "user"])
def test_compatible_layout_cannot_override_a_different_rendered_body(kind):
    body = Message("old") + MessageSegment.video(b"clip")
    changed = Message("new") + MessageSegment.video(b"clip")
    fp = _plan(body)
    item = SimpleNamespace(
        source_plugin="x_monitor",
        at_all_configured=False,
        payload_json='{"legacy_fingerprint":"roster:' + fp + '"}',
    )
    target = SimpleNamespace(
        target_type=kind,
        part_progress=1,
        channel=CHANNEL_ONEBOT,
        plan_fingerprint=fp,
        had_at_all_prefix=False,
    )
    prepared = PreparedPushMessage(
        payload=changed,
        fingerprint=_plan(changed),
        compatible_fingerprints=frozenset({fp}),
        total_parts_by_channel={CHANNEL_ONEBOT: 2},
    )
    assert not legacy_x_layout_matches(item, target, prepared, at_all=False)
    # A genuine legacy v2 layout still supports the original projection.
    target.plan_fingerprint = saved_plan(fp).layout
    item.payload_json = (
        '{"legacy_fingerprint":"roster:' + target.plan_fingerprint + '"}'
    )
    prepared.payload = body
    prepared.fingerprint = fp
    assert legacy_x_layout_matches(item, target, prepared, at_all=False)


def test_import_with_conflicting_reminder_preserves_only_private_confirmation():
    request = build_request_from_legacy_x_pending(
        "alice",
        tweet_id="123",
        fingerprint="roster:" + _plan(Message("text"), prefix=True),
        group_entries=[("1001", CONFIRMED_TARGET)],
        user_entries=[("1001", CONFIRMED_TARGET)],
        at_all_configured=False,
    )
    assert [(t.target_type, t.status, t.evidence_kind) for t in request.targets] == [
        ("group", "uncertain", "cursor"),
        ("user", "sent", "whole"),
    ]


@pytest.mark.parametrize("change", ["same", "text", "file", "missing"])
def test_direct_import_recomputes_the_explicit_template(tmp_path, change):
    path = tmp_path / "img.jpg"
    path.write_bytes(b"before")
    fp = _plan(Message("old") + MessageSegment.image(path))
    if change == "file":
        path.write_bytes(b"after")
    if change == "missing":
        path.unlink()
    request = build_request_from_legacy_x_pending(
        "alice",
        tweet_id="123",
        fingerprint="roster:" + fp,
        group_entries=[("1001", CONFIRMED_TARGET), ("2002", 1)],
        user_entries=[("3003", REJECTED_TARGET)],
        tweet_payload={
            "text": "new" if change == "text" else "old",
            "template": "{text}{media}",
            "media_items": [{"kind": "image", "file_path": str(path)}],
        },
    )
    assert (request.payload["plan_fingerprint"] == fp) is (change == "same")
    assert [(t.status, t.part_progress) for t in request.targets] == [
        ("sent", 0) if change == "same" else ("uncertain", 0),
        ("pending", 1) if change == "same" else ("uncertain", 0),
        ("rejected", 0),
    ]


@pytest.mark.parametrize("target", ["1001", "OPENID_A"])
@pytest.mark.parametrize("outcome", ["sent", "uncertain", "rejected"])
async def test_cancelled_post_hook_preserves_absolute_result(
    plugin, monkeypatch, target, outcome
):
    from shared.adapter.outbound import DeliveryInterrupted

    sender = plugin("x_monitor", "sender")
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()])
    body = Message("caption") + MessageSegment.video(b"video")
    progress = []

    async def observe(kind, recipient, part):
        progress.append((kind, recipient, part))

    async def interrupt(recipient, message, **kwargs):
        if target == "OPENID_A" and outcome == "sent":
            await kwargs["on_part_sent"](2)
        raise DeliveryInterrupted(outcome)

    monkeypatch.setattr(sender, "send_user", interrupt)
    with pytest.raises(DeliveryInterrupted):
        await sender.XSender().send_to_users(
            body,
            [target],
            start_by_target={target: 1},
            on_progress=observe,
            expected_fingerprint=_plan(body),
        )
    expected = {
        "sent": CONFIRMED_TARGET,
        "uncertain": UNKNOWN_TARGET - 1,
        "rejected": REJECTED_TARGET,
    }
    assert progress == [("user", target, expected[outcome])]


async def test_cancelling_a_write_waits_for_the_whole_receipt(
    isolated_push_db, plugin, monkeypatch
):
    import asyncio

    session, _ = isolated_push_db
    mod = plugin("x_monitor", "x_monitor")
    sender = plugin("x_monitor", "sender")
    monkeypatch.setattr(plugin("x_monitor"), "get_session", session)
    monkeypatch.setattr(sender, "messaging_bots", lambda: [object()])
    config = mod.Config(x_monitor_mapping={"alice": ["1001"]})
    monitor = mod.XMonitor(config)
    monitor.sender = sender.XSender(XMessageTemplates(push="{text}"))
    tweet = TweetItem("123", "caption", "", "alice", "Alice", "")
    calls = []
    writing, resume = asyncio.Event(), asyncio.Event()
    persist = monitor._state_store.persist

    async def hold(*args, **kwargs):
        if calls:
            writing.set()
            await resume.wait()
        await persist(*args, **kwargs)

    async def send(target, message, **kwargs):
        calls.append(target)

    monkeypatch.setattr(monitor._state_store, "persist", hold)
    monkeypatch.setattr(sender, "send_group", send)
    task = asyncio.create_task(monitor._send_tweet_notification("alice", tweet))
    try:
        await asyncio.wait_for(writing.wait(), 2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    restored = mod.XMonitor(config)
    restored.sender = monitor.sender
    await restored._load_persisted_states()
    assert restored._pending_tweet_delivery["alice"][2] == [("1001", CONFIRMED_TARGET)]
    assert await restored._send_tweet_notification("alice", tweet)
    assert calls == ["1001"]
