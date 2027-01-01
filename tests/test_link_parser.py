"""Tests for utils.bilibili_api.link_parser."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from utils.bilibili_api.link_parser import (
    BilibiliRef,
    _dedupe_preserve_order,
    _dynamic_id_from_url,
    _live_room_id_from_url,
    _ref_from_url,
    _video_ref_from_url,
    extract_bilibili_refs,
)


def test_video_ref_from_bv_url() -> None:
    ref = _video_ref_from_url("https://www.bilibili.com/video/BV1xx411c7mD")
    assert ref == BilibiliRef(kind="video", bvid="BV1xx411c7mD")


def test_video_ref_from_av_url() -> None:
    ref = _video_ref_from_url("https://m.bilibili.com/video/av170001")
    assert ref == BilibiliRef(kind="video", aid=170001)


def test_video_ref_from_bv_in_text() -> None:
    ref = _video_ref_from_url("看看这个 BV1GJ411x7h7 不错")
    assert ref == BilibiliRef(kind="video", bvid="BV1GJ411x7h7")


@pytest.mark.parametrize("identifier", ["BV1xx411c7mD", "av170001"])
@pytest.mark.parametrize(
    ("query", "page"),
    [
        ("?p=2", 2),
        ("/?from=share&amp;p=3", 3),
        ("?p=1。", 1),
        ("?p=0", 0),
        ("?p=-1", 0),
        ("?p=abc", 0),
        ("?p=", 0),
        ("?p=1&p=2", 0),
        ("?p=" + "9" * 5000, 0),
    ],
)
def test_video_ref_preserves_page(identifier, query, page):
    ref = _video_ref_from_url(f"https://www.bilibili.com/video/{identifier}{query}")
    assert ref is not None
    assert ref.page == page


@pytest.mark.asyncio
async def test_extract_pages_without_implicit_first_page():
    refs = await extract_bilibili_refs(
        "https://www.bilibili.com/video/BV1xx411c7mD?p=2 "
        "https://www.bilibili.com/video/BV1xx411c7mD?p=3 "
        "https://www.bilibili.com/video/BV1xx411c7mD?p=2",
        MagicMock(),
    )
    assert refs == [
        BilibiliRef(kind="video", bvid="BV1xx411c7mD", page=2),
        BilibiliRef(kind="video", bvid="BV1xx411c7mD", page=3),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "expected_cookie"), [("b23.tv", "SESSDATA=test"), ("bili2233.cn", None)]
)
async def test_short_link_preserves_redirect_page(host, expected_cookie):
    short_url = f"https://{host}/abc?share=1"
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.url = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"

    refs = await extract_bilibili_refs(short_url, session, cookie="SESSDATA=test")

    assert refs == [BilibiliRef(kind="video", bvid="BV1xx411c7mD", page=2)]
    session.get.assert_called_once()
    assert session.get.call_args.args == (short_url,)
    assert session.get.call_args.kwargs["allow_redirects"] is True
    assert session.get.call_args.kwargs["headers"].get("Cookie") == expected_cookie


def test_live_room_id_from_path() -> None:
    assert _live_room_id_from_url("https://live.bilibili.com/21919321") == 21919321
    assert _live_room_id_from_url("https://live.bilibili.com/blanc/12345") == 12345


def test_live_room_id_from_query() -> None:
    url = "https://live.bilibili.com/h5/123?room_id=99887766"
    assert _live_room_id_from_url(url) == 99887766


def test_dynamic_id_from_opus_url() -> None:
    url = "https://www.bilibili.com/opus/1217074344495153155?plat_id=5"
    assert _dynamic_id_from_url(url) == 1217074344495153155
    ref = _ref_from_url(url)
    assert ref == BilibiliRef(kind="dynamic", dynamic_id=1217074344495153155)


def test_dynamic_id_from_t_bilibili_url() -> None:
    url = "https://t.bilibili.com/1217074344495153155"
    assert _dynamic_id_from_url(url) == 1217074344495153155


@pytest.mark.parametrize(
    "url",
    [
        "https://notbilibili.com/opus/123",
        "https://bilibili.com.evil.invalid/opus/123",
        "https://nott.bilibili.com/123",
        "https://t.bilibili.com.evil.invalid/123",
        "https://bilibili.com@evil.invalid/opus/123",
        "https://t.bilibili.com@evil.invalid/123",
        "https://evil.invalid/?next=https://www.bilibili.com/opus/123",
        "https://evil.invalid/path/https://t.bilibili.com/123",
        "https://evil.invalid/#https://t.bilibili.com/123",
    ],
)
def test_dynamic_id_from_url_rejects_unrelated_hosts(url: str) -> None:
    assert _dynamic_id_from_url(url) is None
    assert _ref_from_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://bilibili.com/opus/123",
        "https://space.bilibili.com/opus/123/",
        "https://WWW.BILIBILI.COM:443/opus/123?plat_id=5",
        "https://user@www.bilibili.com/opus/123",
        "https://t.bilibili.com/123/",
        "https://T.BILIBILI.COM:443/123/?plat_id=5",
    ],
)
def test_dynamic_id_from_url_uses_hostname_and_path(url: str) -> None:
    assert _dynamic_id_from_url(url) == 123
    assert _ref_from_url(url) == BilibiliRef(kind="dynamic", dynamic_id=123)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_url",
    [
        "https://notbilibili.com/opus/123",
        "https://t.bilibili.com.evil.invalid/123",
        "https://evil.invalid/?next=https://t.bilibili.com/123",
    ],
)
async def test_extract_bilibili_refs_rejects_unrelated_redirect_hosts(
    monkeypatch: pytest.MonkeyPatch, final_url: str
) -> None:
    async def fake_resolve(
        _session: object, _url: str, *, cookie: str | None = None, failures=None
    ) -> str:
        return final_url

    monkeypatch.setattr(
        "utils.bilibili_api.link_parser.resolve_short_url", fake_resolve
    )
    refs = await extract_bilibili_refs("https://b23.tv/abc", MagicMock())
    assert refs == []


@pytest.mark.asyncio
async def test_extract_bilibili_refs_b23_opus_short_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opus_url = (
        "https://www.bilibili.com/opus/1217074344495153155?plat_id=5&unique_k=p4xCtl6"
    )

    async def fake_resolve(
        _session: object, url: str, *, cookie: str | None = None, failures=None
    ) -> str:
        assert url == "https://b23.tv/p4xCtl6"
        return opus_url

    monkeypatch.setattr(
        "utils.bilibili_api.link_parser.resolve_short_url", fake_resolve
    )

    refs = await extract_bilibili_refs(
        "https://b23.tv/p4xCtl6", MagicMock(), max_count=3
    )
    assert refs == [
        BilibiliRef(kind="dynamic", dynamic_id=1217074344495153155),
    ]


def test_dedupe_preserve_order() -> None:
    refs = [
        BilibiliRef(kind="video", bvid="BV1xx411c7mD"),
        BilibiliRef(kind="video", bvid="BV1xx411c7mD"),
        BilibiliRef(kind="live", room_id=123),
    ]
    assert _dedupe_preserve_order(refs) == [
        BilibiliRef(kind="video", bvid="BV1xx411c7mD"),
        BilibiliRef(kind="live", room_id=123),
    ]


@pytest.mark.asyncio
async def test_extract_bilibili_refs_stops_b23_after_budget_filled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls: list[str] = []
    bv_ids = ["BV1aa411c7mA", "BV1bb411c7mB", "BV1cc411c7mC"]

    async def fake_resolve(
        _session: object, url: str, *, cookie: str | None = None, failures=None
    ) -> str:
        resolve_calls.append(url)
        index = int(url.rsplit("abc", 1)[-1])
        return f"https://www.bilibili.com/video/{bv_ids[index]}"

    monkeypatch.setattr(
        "utils.bilibili_api.link_parser.resolve_short_url", fake_resolve
    )

    text = " ".join(f"https://b23.tv/abc{i}" for i in range(20))
    refs = await extract_bilibili_refs(text, MagicMock(), max_count=3)

    assert len(resolve_calls) == 3
    assert refs == [
        BilibiliRef(kind="video", bvid="BV1aa411c7mA"),
        BilibiliRef(kind="video", bvid="BV1bb411c7mB"),
        BilibiliRef(kind="video", bvid="BV1cc411c7mC"),
    ]


@pytest.mark.asyncio
async def test_extract_bilibili_refs_b23_skips_duplicates_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls: list[str] = []

    async def fake_resolve(
        _session: object, url: str, *, cookie: str | None = None, failures=None
    ) -> str | None:
        resolve_calls.append(url)
        if url.endswith("abc0"):
            return "https://www.bilibili.com/video/BV1xx411c7mD"
        if url.endswith("abc1"):
            return None
        if url.endswith("abc2"):
            return "https://www.bilibili.com/video/BV1yy411c7mE"
        raise AssertionError(f"unexpected resolve: {url}")

    monkeypatch.setattr(
        "utils.bilibili_api.link_parser.resolve_short_url", fake_resolve
    )

    text = (
        "BV1xx411c7mD BV1zz411c7mF "
        "https://b23.tv/abc0 https://b23.tv/abc1 https://b23.tv/abc2"
    )
    refs = await extract_bilibili_refs(text, MagicMock(), max_count=3)

    assert resolve_calls == [
        "https://b23.tv/abc0",
        "https://b23.tv/abc1",
        "https://b23.tv/abc2",
    ]
    assert refs == [
        BilibiliRef(kind="video", bvid="BV1xx411c7mD"),
        BilibiliRef(kind="video", bvid="BV1zz411c7mF"),
        BilibiliRef(kind="video", bvid="BV1yy411c7mE"),
    ]


@pytest.mark.asyncio
async def test_extract_bilibili_refs_b23_respects_existing_ref_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls: list[str] = []

    async def fake_resolve(
        _session: object, url: str, *, cookie: str | None = None, failures=None
    ) -> str:
        resolve_calls.append(url)
        return "https://www.bilibili.com/video/BV1yy411c7mE"

    monkeypatch.setattr(
        "utils.bilibili_api.link_parser.resolve_short_url", fake_resolve
    )

    text = "BV1xx411c7mD BV1zz411c7mF " + " ".join(
        f"https://b23.tv/abc{i}" for i in range(10)
    )
    refs = await extract_bilibili_refs(text, MagicMock(), max_count=3)

    assert len(resolve_calls) == 1
    assert refs == [
        BilibiliRef(kind="video", bvid="BV1xx411c7mD"),
        BilibiliRef(kind="video", bvid="BV1zz411c7mF"),
        BilibiliRef(kind="video", bvid="BV1yy411c7mE"),
    ]


@pytest.mark.asyncio
async def test_extract_bilibili_refs_b23_resolve_is_bounded_concurrent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_flight = 0
    peak = 0

    async def fake_resolve(
        _session: object, url: str, *, cookie: str | None = None, failures=None
    ) -> str:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return "https://www.bilibili.com/video/BV1xx411c7mD"

    monkeypatch.setattr(
        "utils.bilibili_api.link_parser.resolve_short_url", fake_resolve
    )

    text = " ".join(f"https://b23.tv/abc{i}" for i in range(6))
    await extract_bilibili_refs(text, MagicMock(), max_count=3)

    assert peak <= 3
