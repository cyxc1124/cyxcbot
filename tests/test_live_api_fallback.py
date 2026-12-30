"""LiveApi.get_room_and_user_info 回退链不应重复请求同一接口。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from utils.bilibili_api.live_api import LiveApi
from utils.bilibili_api.live_models import LiveStatus, RoomInfo

ROOM = {"room_id": 1, "live_status": 0, "title": "t"}


def _api(info_by_room, html, get_info):
    api = LiveApi(session=None)  # type: ignore[arg-type]
    api._get_info_by_room = AsyncMock(side_effect=info_by_room)
    api._get_room_page_data_via_html = AsyncMock(side_effect=html)
    api._get_room_info_via_get_info = AsyncMock(side_effect=get_info)
    return api


@pytest.mark.asyncio
async def test_all_endpoints_failing_requests_each_once():
    err = Exception("boom")
    api = _api(err, err, err)
    assert await api.get_room_and_user_info(1) == (None, None)
    calls = Counter(
        info=api._get_info_by_room.await_count,
        html=api._get_room_page_data_via_html.await_count,
        get_info=api._get_room_info_via_get_info.await_count,
    )
    assert calls == {"info": 1, "html": 1, "get_info": 1}


@pytest.mark.asyncio
async def test_get_info_fallback_returns_room_without_user():
    err = Exception("boom")
    api = _api(err, err, [ROOM])
    room, user = await api.get_room_and_user_info(1)
    assert room is not None and room.room_id == 1
    assert user is None


@pytest.mark.parametrize("value", [None, False, True, 0.0, "0", [], {}, 3, -1])
async def test_incomplete_status_retries_other_sources(value):
    partial = {"room_id": 1, "live_status": value}
    assert RoomInfo.from_api_data(partial).live_status == LiveStatus.UNKNOWN
    first = {"room_info": partial, "anchor_info": {"base_info": {}}}
    html = {"room_info": {"room_id": 1}, "anchor_info": {"base_info": {}}}
    api = _api([first], [html], [dict(ROOM, live_status=2)])
    room, _ = await api.get_room_and_user_info(1)
    assert room.live_status == LiveStatus.ROUND
    api._get_room_page_data_via_html.assert_awaited_once()
    api._get_room_info_via_get_info.assert_awaited_once()


async def test_room_identity_accepts_short_id_but_not_another_room():
    def room(short):
        return {
            "room_info": dict(ROOM, short_id=short),
            "anchor_info": {"base_info": {}},
        }

    api = _api([room(2)], [room(3)], Exception())
    info, _ = await api.get_room_and_user_info(3)
    assert info.room_id == 1 and info.short_room_id == 3
    api._get_room_info_via_get_info.assert_not_awaited()


@pytest.mark.parametrize("raw", ["2026-06-01 17:00:00", "2026-06-01T09:00:00Z"])
def test_live_time_fallback_preserves_known_timezone(raw):
    room = RoomInfo.from_api_data(dict(ROOM, live_status=1, live_time=raw))
    assert room.live_start_time == int(
        datetime(2026, 6, 1, 9, tzinfo=timezone.utc).timestamp()
    )
