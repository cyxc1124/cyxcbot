"""Short-link diagnostics must omit URLs, including those carried by exceptions."""

from unittest.mock import MagicMock

import pytest
from nonebot.log import logger

from utils.bilibili_api.link_parser import extract_bilibili_refs
from utils.douyin_api.client import DouyinAPIClient
from utils.x_api.url_parser import resolve_tco


@pytest.fixture
def records():
    rows = []
    sink = logger.add(
        rows.append,
        level=0,
        diagnose=False,
        filter=lambda record: (
            record["function"] in ("resolve_short_url", "resolve_tco")
        ),
    )
    try:
        with logger.contextualize(nonebot_log_level="CRITICAL"):
            yield rows
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("host", ["b23.tv", "bili2233.cn", "v.douyin.com", "t.co"])
@pytest.mark.parametrize("error", [TimeoutError, ValueError])
async def test_short_link_failure_omits_url_and_exception(host, error, records):
    url = f"https://{host}/samplePath?sampleKey=sampleValue"
    session = MagicMock(closed=False, cookie_jar=None)
    session.get.side_effect = error(f"sampleDetail {url}")

    if host == "t.co":
        assert await resolve_tco(session, url) is None
    elif host == "v.douyin.com":
        client = DouyinAPIClient({})
        client._session = session
        assert await client.resolve_short_url(url) is None
    else:
        assert await extract_bilibili_refs(url, session) == []

    session.get.assert_called_once()
    assert "sample" not in "".join(records)
    assert all(row.record["exception"] is None for row in records)
    if host != "t.co":
        assert len(records) == 1
        expected = (
            "超时"
            if host == "v.douyin.com" and error is TimeoutError
            else error.__name__
        )
        assert "短链" in records[0] and expected in records[0]


async def test_douyin_short_link_http_error_omits_both_urls(records):
    client = DouyinAPIClient({})
    session = client._session = MagicMock(closed=False, cookie_jar=None)
    response = session.get.return_value.__aenter__.return_value
    response.history = ()
    response.cookies = {}
    response.status = 403
    response.url = "https://www.douyin.com/video/sampleRedirect?sampleKey=abc"
    assert await client.resolve_short_url("https://v.douyin.com/samplePath/") is None
    assert len(records) == 1
    assert "403" in records[0] and "sample" not in records[0]
