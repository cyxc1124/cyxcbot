"""Tests for X API timeline query params (since_id)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from utils.x_api.client import XApiClient, build_user_timeline_params


async def test_missing_bearer_skips_requests_without_per_call_warnings(monkeypatch):
    from utils.x_api.client import logger

    warning = MagicMock()
    monkeypatch.setattr(logger, "warning", warning)
    session = MagicMock()
    client = XApiClient(session, "  ")
    assert await client.get_user_by_username("alice") is None
    assert await client.fetch_user_tweets("42") is None
    assert await client.get_tweet_by_id("100") is None
    session.get.assert_not_called()
    warning.assert_not_called()


def test_build_params_without_since_id():
    params = build_user_timeline_params(max_results=5)
    assert params["max_results"] == "5"
    assert params["exclude"] == "retweets,replies"
    assert "since_id" not in params


def test_build_params_with_since_id():
    params = build_user_timeline_params(max_results=10, since_id="1234567890")
    assert params["max_results"] == "10"
    assert params["since_id"] == "1234567890"


def test_build_params_ignores_zero_since_id():
    params = build_user_timeline_params(since_id="0")
    assert "since_id" not in params
    params = build_user_timeline_params(since_id="")
    assert "since_id" not in params
    params = build_user_timeline_params(since_id=None)
    assert "since_id" not in params


def test_build_params_with_pagination_token():
    params = build_user_timeline_params(
        since_id="10",
        pagination_token="abc",
    )
    assert params["since_id"] == "10"
    assert params["pagination_token"] == "abc"


@pytest.mark.asyncio
async def test_fetch_user_tweets_aborts_on_mid_pagination_failure():
    client = XApiClient(session=MagicMock(), bearer="token")
    first_page = {
        "data": [{"id": "20", "text": "newer", "created_at": "2026-01-02T00:00:00Z"}],
        "meta": {"next_token": "page2"},
    }
    client._get_user_timeline_page = AsyncMock(side_effect=[first_page, None])

    result = await client.fetch_user_tweets(
        "42",
        since_id="10",
        username="demo",
        max_pages=5,
    )

    assert result is None
    assert client._get_user_timeline_page.await_count == 2


@pytest.mark.asyncio
async def test_fetch_user_tweets_aborts_when_page_cap_leaves_next_token():
    client = XApiClient(session=MagicMock(), bearer="token")
    pages = [
        {
            "data": [
                {"id": str(30 - i), "text": "t", "created_at": "2026-01-02T00:00:00Z"}
            ],
            "meta": {"next_token": f"page{i + 1}"},
        }
        for i in range(2)
    ]
    client._get_user_timeline_page = AsyncMock(side_effect=pages)

    result = await client.fetch_user_tweets(
        "42",
        since_id="10",
        username="demo",
        max_pages=2,
    )

    assert result is None
    assert client._get_user_timeline_page.await_count == 2


@pytest.mark.asyncio
async def test_fetch_user_tweets_paginates_without_since_id_when_requested():
    client = XApiClient(session=MagicMock(), bearer="token")
    pages = [
        {
            "data": [{"id": "20", "text": "a", "created_at": "2026-01-02T00:00:00Z"}],
            "meta": {"next_token": "page2"},
        },
        {
            "data": [{"id": "10", "text": "b", "created_at": "2026-01-01T00:00:00Z"}],
            "meta": {},
        },
    ]
    client._get_user_timeline_page = AsyncMock(side_effect=pages)

    result = await client.fetch_user_tweets(
        "42",
        username="demo",
        paginate=True,
        max_pages=5,
    )

    assert result is not None
    assert [t.id for t in result] == ["20", "10"]
    assert client._get_user_timeline_page.await_count == 2
    first_params = client._get_user_timeline_page.await_args_list[0].args[1]
    assert first_params["max_results"] == "100"
    assert "since_id" not in first_params


async def test_monitor_timeline_resumes_earlier_than_last_batch():
    from utils.x_api.client import TimelineCatchup

    client = XApiClient(session=MagicMock(), bearer="token")
    client._get_user_timeline_page = AsyncMock(
        side_effect=[
            {"data": [{"id": "30"}, {"id": "27"}], "meta": {"next_token": "one"}},
            None,
            {"data": [{"id": "20"}, {"id": "15"}], "meta": {}},
        ]
    )
    catchup = TimelineCatchup("42", "10")
    kwargs = {"since_id": "10", "max_pages": 1, "catchup": catchup}
    assert await client.fetch_user_tweets("42", **kwargs) == []
    assert catchup.until_id == "27"
    assert await client.fetch_user_tweets("42", **kwargs) is None
    result = await client.fetch_user_tweets("42", **kwargs)
    assert [tweet.id for tweet in result] == ["30", "27", "20", "15"]
    assert catchup.until_id is None
    requests = [call.args[1] for call in client._get_user_timeline_page.await_args_list]
    assert [req.get("until_id") for req in requests] == [None, "27", "27"]
