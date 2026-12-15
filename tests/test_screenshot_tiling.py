"""动态截图出现 Chromium 位图平铺时重截，仍失败则返回给调用方降级。"""

from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from PIL import Image, ImageDraw

import utils.screenshot.screenshot as ss


def _png(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _card(size: tuple[int, int]) -> Image.Image:
    # 复现 784×985 的绘制区域被平铺到 1264×2206，右侧和底部只有部分内容。
    tile = Image.new("RGBA", (784, 985), "white")
    draw = ImageDraw.Draw(tile)
    draw.ellipse((40, 40, 136, 136), fill="skyblue")
    draw.rectangle((176, 40, 430, 75), fill="pink")
    draw.rectangle((176, 248, 783, 984), fill="whitesmoke")
    image = Image.new(tile.mode, size)
    for y in range(0, image.height, tile.height):
        for x in range(0, image.width, tile.width):
            image.paste(tile, (x, y))
    return image


@pytest.mark.parametrize("size", [(1264, 2206), (1264, 985), (784, 2206)])
def test_detects_partial_tiles_on_either_axis(size):
    assert ss._is_tiled_screenshot(_png(_card(size)))


def test_repeated_title_inside_tile_does_not_hide_real_period():
    image = _card((784, 1970))
    heading = image.crop((0, 0, 784, 140))
    image.paste(heading, (0, 330))
    image.paste(heading, (0, 985 + 330))
    assert ss._is_tiled_screenshot(_png(image))


def test_similar_sections_must_match_every_pixel():
    image = _card((1264, 2206))
    # 改动抽样线以外的一个像素，透明度保持不变。
    image.putpixel((1000, 1500), (0, 0, 0, 255))
    assert not ss._is_tiled_screenshot(_png(image))


def test_plain_margins_are_not_tiling():
    image = Image.new("RGB", (632, 1103), "white")
    ImageDraw.Draw(image).rectangle((200, 300, 400, 800), fill="black")
    assert not ss._is_tiled_screenshot(_png(image))


@pytest.fixture
def capture(monkeypatch):
    page = MagicMock(close=AsyncMock(), set_viewport_size=AsyncMock())
    card = MagicMock(
        evaluate=AsyncMock(return_value={"width": 632, "height": 1103}),
        screenshot=AsyncMock(),
    )
    shot = ss.DynamicScreenshot()
    shot.browser_context = MagicMock(new_page=AsyncMock(return_value=page))
    shot._navigate_dynamic_page = AsyncMock(
        return_value=(card, "https://t.bilibili.com/1")
    )
    shot._prepare_dynamic_card = AsyncMock()
    shot._fit_viewport_for_element = AsyncMock()
    monkeypatch.setattr(ss, "Stealth", MagicMock(return_value=AsyncMock()))
    return shot, card, page


async def test_normal_screenshot_keeps_device_resolution(capture):
    shot, card, _ = capture
    original = _png(_card((784, 985)))
    card.screenshot.return_value = original
    assert await shot.get_dynamic_screenshot(1) == (
        original,
        None,
        "https://t.bilibili.com/1",
    )
    card.screenshot.assert_awaited_once_with(type="png", scale="device")


async def test_retries_at_css_resolution_and_keeps_page_url(capture):
    shot, card, page = capture
    recovered = _png(_card((632, 985)))
    card.screenshot.side_effect = [_png(_card((1264, 2206))), recovered]
    assert await shot.get_dynamic_screenshot(1) == (
        recovered,
        None,
        "https://t.bilibili.com/1",
    )
    assert card.screenshot.await_args_list == [
        call(type="png", scale="device"),
        call(type="png", scale="css"),
    ]
    page.close.assert_awaited_once()


async def test_tiled_retry_returns_no_image(capture):
    shot, card, page = capture
    card.screenshot.side_effect = [_png(_card((1264, 2206))), _png(_card((632, 1103)))]
    image, error, url = await shot.get_dynamic_screenshot(1, is_article=True)
    assert image is None and url is None
    assert "重复平铺" in error
    assert card.screenshot.await_count == 2
    page.close.assert_awaited_once()
