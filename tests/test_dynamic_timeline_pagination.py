from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from utils.bilibili_api.dynamic_api import DynamicFetcher


def row(item_id, *, pinned=False):
    return {
        "id_str": str(item_id),
        "modules": {"module_tag": {"text": "置顶"}} if pinned else {},
    }


@pytest.mark.parametrize(
    "after_id,ids,expected_offsets",
    [
        (None, [15, 14, 3], [""]),
        (11, [15, 14, 13, 11, 3], ["", "page-2"]),
    ],
)
async def test_dynamic_history_follows_offset_without_stopping_at_old_pin(
    monkeypatch, after_id, ids, expected_offsets
):
    fetcher = DynamicFetcher(object())
    pages = AsyncMock(
        side_effect=[
            {
                "items": [row(3, pinned=True), row(15), row(14)],
                "has_more": True,
                "offset": "page-2",
            },
            {
                "items": [row(14), row(13), row(11)],
                "has_more": True,
                "offset": "page-3",
            },
        ]
    )
    monkeypatch.setattr(fetcher, "_fetch_user_dynamic_page", pages)
    monkeypatch.setattr(
        fetcher,
        "_parse_dynamic_item",
        AsyncMock(
            side_effect=lambda item, *_: SimpleNamespace(
                id=int(item["id_str"]), timestamp=int(item["id_str"])
            )
        ),
    )
    items, pin = await fetcher.fetch_user_dynamics("123", after_id=after_id)
    assert pin == 3
    assert [item.id for item in items] == ids
    assert [call.args[-1] for call in pages.await_args_list] == expected_offsets


@pytest.mark.parametrize(
    "second_page", [None, {"items": [], "has_more": True, "offset": "retry"}]
)
async def test_incomplete_history_is_not_returned(monkeypatch, second_page):
    fetcher = DynamicFetcher(object())
    pages = AsyncMock(
        side_effect=[
            {"items": [row(15)], "has_more": True, "offset": "retry"},
            second_page,
        ]
    )
    monkeypatch.setattr(fetcher, "_fetch_user_dynamic_page", pages)
    monkeypatch.setattr(
        fetcher,
        "_parse_dynamic_item",
        AsyncMock(return_value=SimpleNamespace(id=15, timestamp=15)),
    )
    assert await fetcher.fetch_user_dynamics("123", after_id=11) is None


@pytest.mark.parametrize(
    "page",
    [
        {},
        {"items": "error"},
        {"items": [row("broken", pinned=True)]},
        {"items": [row(-1)]},
        {"items": [{"id_str": "505"}]},
        {"items": [{"id_str": "505", "modules": {"module_tag": "置顶"}}]},
        {"items": [row(5)], "has_more": "false"},
    ],
)
async def test_incomplete_feed_cannot_confirm_cancellation(page):
    fetcher = DynamicFetcher(object())
    fetcher._fetch_user_dynamic_page = AsyncMock(return_value=page)
    assert await fetcher.fetch_user_dynamics("123") is None


async def test_explicitly_empty_feed_or_live_item_can_complete():
    fetcher = DynamicFetcher(object())
    fetcher._fetch_user_dynamic_page = AsyncMock(
        side_effect=[
            {"items": []},
            {"items": [{**row(6), "type": "DYNAMIC_TYPE_LIVE_RCMD"}, row(5)]},
        ]
    )
    assert await fetcher.fetch_user_dynamics("123") == ([], None)
    result, pin = await fetcher.fetch_user_dynamics("123", after_id=4)
    assert [item.id for item in result] == [5]
    assert pin is None
