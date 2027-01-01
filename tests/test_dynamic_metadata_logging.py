"""External API fields must not reach the Web DEBUG buffer before validation."""

from unittest.mock import MagicMock

import pytest
from nonebot.log import logger

from shared.logging.broadcast import LogEntry, web_broadcast_filter
from utils.bilibili_api import DynamicFetcher

_PRIVATE = "untrusted-marker"


@pytest.fixture
def logs():
    records = []
    sink = logger.add(
        records.append, level="TRACE", filter=web_broadcast_filter, diagnose=False
    )
    try:
        yield records
    finally:
        logger.remove(sink)
    assert _PRIVATE not in "".join(records)
    for line in records:
        assert line.record["exception"] is None
        entry = LogEntry.from_loguru_record(line.record)
        assert _PRIVATE not in entry.message and "https://" not in entry.message


async def detail(item, *, skip_live=False):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json.return_value = {"code": 0, "data": {"item": {"id_str": "42", **item}}}
    return await DynamicFetcher(session).fetch_dynamic_detail(
        "42", skip_live_dynamic=skip_live
    )


async def test_bad_request_id_is_not_echoed(logs):
    session = MagicMock()
    assert await DynamicFetcher(session).fetch_dynamic_detail(_PRIVATE) is None
    session.get.assert_not_called()
    assert len(logs) == 1 and "动态 ID 无效" in logs[0]


@pytest.mark.parametrize("live", [False, True])
async def test_bad_author_id_is_not_logged_before_validation(logs, live):
    item = {
        "type": "DYNAMIC_TYPE_LIVE" if live else "DYNAMIC_TYPE_WORD",
        "modules": {"module_author": {"mid": _PRIVATE}},
    }
    assert await detail(item, skip_live=True) is None
    warnings = [line for line in logs if line.record["level"].no >= 30]
    if live:
        assert not warnings and any("跳过直播动态" in line for line in logs)
    else:
        assert (
            len(warnings) == 1 and "42" in warnings[0] and "ValueError" in warnings[0]
        )


@pytest.mark.parametrize(
    "archive",
    [
        {"bvid": "BV1xx411c7mD?signature=" + _PRIVATE},
        {"aid": "123?token=" + _PRIVATE},
        {"bvid": "BV1xx411c7mD"},
        {"aid": 123},
    ],
)
async def test_video_url_is_kept_for_delivery_only(logs, archive):
    item = await detail(
        {
            "type": "DYNAMIC_TYPE_AV",
            "modules": {
                "module_author": {"mid": "7"},
                "module_dynamic": {"major": {"archive": archive}},
            },
        }
    )
    assert item.url == "https://www.bilibili.com/video/" + (
        archive.get("bvid") or f"av{archive['aid']}"
    )
    assert len(logs) == 2
    assert "动态 42" in logs[-1] and "UID=7" in logs[-1] and "图片数=0" in logs[-1]


@pytest.mark.parametrize("kind", ["DYNAMIC_TYPE_AV", _PRIVATE])
async def test_forward_type_only_logs_mapped_metadata(logs, kind):
    item = await detail(
        {
            "type": "DYNAMIC_TYPE_FORWARD",
            "orig": {
                "type": kind,
                "modules": {"module_dynamic": {"major": {"type": _PRIVATE}}},
            },
        }
    )
    assert item.type == 1
    assert item.content.endswith("视频" if kind == "DYNAMIC_TYPE_AV" else "动态")
    assert len(logs) == 2 and "映射类型=1" in logs[-1]


async def test_unrecognized_dynamic_type_uses_internal_fallback(logs):
    item = await detail({"type": _PRIVATE})
    assert item.type == 0
    assert "映射类型=0" in logs[-1]
