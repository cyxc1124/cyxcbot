"""Monitor state cleanup must not be announced until the transaction commits."""

import asyncio

import pytest
from nonebot.log import logger
from sqlalchemy import event, func, select
from test_config_service_load_perf import db_context as db_context


@pytest.mark.parametrize("outcome", ["commit", "prune_error", "commit_error", "cancel"])
async def test_prune_diagnostics_follow_the_cleanup_transaction(
    db_context, monkeypatch, outcome
):
    from shared.config import service
    from shared.db.models import (
        DynamicMonitorState,
        DynamicTimelineCapture,
        LiveMonitorState,
        XMonitorState,
        XTimelineCapture,
    )

    _, factory, service_class, *_ = db_context
    cfg = service_class()
    monkeypatch.setattr(service, "get_session", factory)
    monkeypatch.setattr(service, "apply_nonebot_superusers", lambda _: None)
    rows = [
        DynamicTimelineCapture(uid="1", dynamic_id="10", payload_json="{}"),
        DynamicMonitorState(uid="1"),
        LiveMonitorState(room_id="2"),
        XTimelineCapture(username="sample", tweet_id="30", payload_json="{}"),
        XMonitorState(username="sample"),
    ]
    async with factory() as db, db.begin():
        db.add_all(rows)

    committed = []
    messages = []
    sink = logger.add(
        lambda line: messages.append((line.record["message"], bool(committed))),
        filter=lambda record: record["message"].startswith("已清除 "),
    )
    original = cfg._prune_dynamic_monitor_states

    async def prune(session, active):
        def before_commit(_):
            if outcome == "commit_error":
                raise RuntimeError("test commit rejected")

        event.listen(session.sync_session, "before_commit", before_commit)
        event.listen(
            session.sync_session, "after_commit", lambda _: committed.append(True)
        )
        return await original(session, active)

    monkeypatch.setattr(cfg, "_prune_dynamic_monitor_states", prune)
    if outcome in ("prune_error", "cancel"):

        async def fail(*_):
            if outcome == "cancel":
                raise asyncio.CancelledError
            raise RuntimeError("test X cleanup failed")

        monkeypatch.setattr(cfg, "_prune_x_monitor_states", fail)

    try:
        if outcome == "commit":
            await cfg.reload()
            assert len(messages) == 5
            assert all(done for _, done in messages)
            for label in (
                "动态监控分页暂存",
                "动态监控持久化状态",
                "直播监控持久化状态",
                "X 监控分页暂存",
                "X 监控持久化状态",
            ):
                assert sum(f"已清除 1 条{label}" in line for line, _ in messages) == 1
            await cfg.reload()
            assert len(messages) == 5
        else:
            expected = asyncio.CancelledError if outcome == "cancel" else RuntimeError
            with pytest.raises(expected):
                await cfg.reload()
            assert not committed
            assert not messages
    finally:
        logger.remove(sink)
    async with factory() as db:
        for row in rows:
            assert await db.scalar(select(func.count()).select_from(type(row))) == int(
                outcome != "commit"
            )
