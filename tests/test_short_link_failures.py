"""Exercise short-link diagnostics with in-memory HTTP and DNS replies only."""

import asyncio
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import aiohttp
import pytest
from nonebot.log import logger

from utils.bilibili_api.link_parser import BilibiliRef, extract_bilibili_refs
from utils.x_api.url_parser import extract_x_tweet_ids, is_blocked_redirect_host


@pytest.fixture
def warnings():
    records = []
    sink = logger.add(records.append, level="WARNING", diagnose=False)
    try:
        yield records
    finally:
        logger.remove(sink)
    assert "private" not in "".join(records)
    assert "https://" not in "".join(records)
    assert all(record.record["exception"] is None for record in records)


def _session(results):
    @asynccontextmanager
    async def request(url, **kwargs):
        result = results[url]
        if isinstance(result, BaseException):
            raise result
        status, target = result
        if status == 302:
            assert not kwargs["allow_redirects"]
            yield SimpleNamespace(status=status, url=url, headers={"Location": target})
        else:
            yield SimpleNamespace(status=status, url=target or url, headers={})

    return SimpleNamespace(get=MagicMock(side_effect=request))


async def test_bilibili_combines_batches_without_losing_direct_or_resolved_refs(
    warnings,
):
    urls = {
        "https://b23.tv/private1?token=private": (503, None),
        "https://bili2233.cn/private2": TimeoutError("private"),
        "https://b23.tv/private3": (503, None),
        "https://b23.tv/private4": (200, "https://www.bilibili.com/opus/33"),
    }
    refs = await extract_bilibili_refs(
        "av42 " + " ".join(urls), _session(urls), max_count=2
    )
    assert refs == [
        BilibiliRef(kind="video", aid=42),
        BilibiliRef(kind="dynamic", dynamic_id=33),
    ]
    (warning,) = warnings
    assert "B 站短链" in warning and "3 次" in warning
    assert "HTTP 503" in warning and "TimeoutError" in warning


async def test_tco_mixed_message_keeps_valid_and_blocked_links_out_of_failure_count(
    warnings,
):
    urls = {
        "https://t.co/private1": (503, None),
        "https://t.co/private2": TimeoutError("private"),
        "https://t.co/private3": (302, "https://127.0.0.1/private"),
        "https://t.co/private4": (302, "https://x.com/author"),
        "https://x.com/author": (200, None),
    }
    session = _session(urls)
    text = " ".join(list(urls)[:4]) + " https://x.com/author/status/42"
    assert await extract_x_tweet_ids(text, session) == ["42"]
    assert session.get.call_count == 5
    (warning,) = warnings
    assert "X 短链" in warning and "2 次" in warning
    assert "HTTP 503" in warning and "TimeoutError" in warning


@pytest.mark.parametrize("empty", [True, False])
async def test_tco_dns_failure_is_distinct_from_policy_block(
    empty, monkeypatch, warnings
):
    def lookup(host, port):
        if empty:
            return []
        raise socket.gaierror("private")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    assert is_blocked_redirect_host("private.example")
    urls = {"https://t.co/private": (302, "https://private.example/path")}
    session = _session(urls)
    assert await extract_x_tweet_ids(next(iter(urls)), session) == []
    session.get.assert_called_once()
    (warning,) = warnings
    assert "DNS" in warning


async def test_skips_non_targets_and_keeps_ids_from_final_landing_pages(warnings):
    urls = {
        "https://b23.tv/private": (200, "https://www.bilibili.com/unsupported"),
        "https://b23.tv/abc": (403, "https://www.bilibili.com/video/av123"),
        "https://t.co/private": (302, "https://127.0.0.1/private"),
        "https://t.co/abc": (302, "https://x.com/i/status/42"),
        "https://x.com/i/status/42": (403, None),
    }
    session = _session(urls)
    text = " ".join(list(urls)[:4])
    assert await extract_bilibili_refs(text, session) == [
        BilibiliRef(kind="video", aid=123)
    ]
    assert await extract_x_tweet_ids(text, session) == ["42"]
    assert session.get.call_count == 5
    assert not warnings


@pytest.mark.parametrize("url", ["https://b23.tv/private", "https://t.co/private"])
async def test_cancelled_expansion_is_not_reported(url, warnings):
    session = _session({url: asyncio.CancelledError()})
    with pytest.raises(asyncio.CancelledError):
        if "b23" in url:
            await extract_bilibili_refs(url, session)
        else:
            await extract_x_tweet_ids(url, session)
    assert not warnings


@pytest.mark.parametrize("platform", ["b23.tv", "t.co"])
async def test_http_exception_uses_only_the_status(platform, warnings):
    url = f"https://{platform}/private"
    session = _session(
        {
            url: aiohttp.ClientResponseError(
                SimpleNamespace(real_url=url), (), status=429, message="private-error"
            )
        }
    )
    if platform == "b23.tv":
        assert await extract_bilibili_refs(url, session) == []
    else:
        assert await extract_x_tweet_ids(url, session) == []
    (warning,) = warnings
    assert "HTTP 429" in warning
