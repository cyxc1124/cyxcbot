"""Report actual video query submissions even if the shared event budget changes."""

import pytest
from nonebot.log import logger
from test_video_query_reply_budget import _official_event, _video
from test_video_query_reply_budget import pipeline as pipeline

from shared.adapter import outbound


@pytest.fixture
def logs():
    entries = []
    sink = logger.add(entries.append, level="DEBUG", diagnose=False)
    try:
        yield entries
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("stage", ["query", "send"])
async def test_exhausted_reply_budget_never_announces_success(
    pipeline, logs, stage, monkeypatch
):
    plugin, bot, api, set_results = pipeline
    event = _official_event()
    manager = set_results({"1": [_video(1)]})
    if stage == "query":

        async def fetch(*args, **kwargs):
            event._reply_seq = 5
            return [_video(1)]

        manager.get_user_videos.side_effect = fetch
    else:
        # Let the budget run out between preparing the captions and acquiring
        # the shared sender lock.
        monkeypatch.setattr(outbound, "official_reply_remaining", lambda _: 0)

    await plugin.handle_video_commands(bot, event)
    manager.get_user_videos.assert_awaited_once()
    api.assert_not_awaited()
    (summary,) = [m.record for m in logs if "最新视频汇总" in m.record["message"]]
    assert summary["level"].name == "DEBUG"
    assert "未发送" in summary["message"]


@pytest.mark.parametrize(
    "remaining,expected",
    [
        (1, "文案 1/2 段，封面 0/2 张"),
        (2, "文案 2/2 段，封面 0/2 张"),
        (3, "文案 2/2 段，封面 1/2 张"),
        (4, "文案 2/2 段，封面 2/2 张"),
    ],
)
async def test_summary_reports_actual_caption_and_image_submissions(
    pipeline, logs, remaining, expected
):
    plugin, bot, api, set_results = pipeline
    set_results({str(uid): [_video(uid, title="长" * 2100)] for uid in (1, 2)})
    event = _official_event()
    event._reply_seq = 5 - remaining
    await plugin.handle_video_commands(bot, event)
    assert api.await_count == remaining
    (summary,) = [m.record for m in logs if "最新视频汇总" in m.record["message"]]
    assert summary["level"].name == "INFO"
    assert expected in summary["message"]


@pytest.mark.parametrize("cover", [True, False])
async def test_refused_reply_only_has_the_shared_diagnostic(pipeline, logs, cover):
    class Refused(Exception):
        code = 40054013
        status_code = 403

    plugin, bot, api, set_results = pipeline
    set_results({"1": [_video(1)]})
    api.side_effect = [None, Refused()] if cover else Refused()
    await plugin.handle_video_commands(bot, _official_event())
    assert api.await_count == 1 + int(cover)
    assert sum("官方消息未发出" in m for m in logs) == 1
    assert "最新视频汇总" not in "".join(logs)
