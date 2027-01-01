"""Configuration list damage is reported once without changing proxy selection."""

import json

import pytest
from nonebot.log import logger
from test_config_service_load_perf import db_context as db_context

from shared.config.ai_image import VISION_PROVIDERS_KEY
from shared.config.proxies import PROXIES_KEY, X_PROXY_KEY


@pytest.fixture
async def loading(db_context, monkeypatch):
    from shared.config import service

    _, factory, service_class, *_ = db_context
    cfg = service_class()
    monkeypatch.setattr(service, "get_session", factory)
    monkeypatch.setattr(service, "apply_nonebot_superusers", lambda _: None)
    rows = []
    sink = logger.add(rows.append, level="DEBUG", diagnose=False)
    try:
        yield cfg, rows
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(rows)
    assert all(row.record["exception"] is None for row in rows)


def warnings(rows):
    return [row.record["message"] for row in rows if row.record["level"].no >= 30]


@pytest.mark.parametrize("raw", ["[]", "", "   []  "])
async def test_explicit_empty_list_is_not_a_load_failure(loading, raw):
    cfg, rows = loading
    await cfg.set_settings({PROXIES_KEY: raw, VISION_PROVIDERS_KEY: raw})
    snap = await cfg.reload()
    assert not snap.proxies and not snap.ai_image_vision_providers
    assert not warnings(rows)
    assert rows[-1].record["message"] == "配置热重载完成"


@pytest.mark.parametrize(
    "key,label", [(PROXIES_KEY, "代理列表"), (VISION_PROVIDERS_KEY, "视觉模型列表")]
)
@pytest.mark.parametrize("raw", ["private-corrupt", '{"private-key":true}', "null"])
async def test_malformed_list_degrades_startup_and_reload_then_recovers(
    loading, key, label, raw
):
    cfg, rows = loading
    await cfg.set_settings({key: raw})
    for action in (cfg.load, cfg.reload):
        rows.clear()
        await action()
        (warning,) = warnings(rows)
        assert label in warning and "格式错误" in warning
        assert "无直连回退" in warning
        assert "配置热重载完成" not in "".join(rows)
    assert await cfg.get_setting(key) == raw
    rows.clear()
    await cfg.set_settings({key: "[]"})
    await cfg.reload()
    assert not warnings(rows)
    assert rows[-1].record["message"] == "配置热重载完成"


async def test_partial_skip_counts_and_known_selections_are_preserved(loading):
    cfg, rows = loading
    proxy = dict(
        id="private-proxy",
        name="private-name",
        scheme="http",
        host="private-host",
        port=1234,
    )
    provider = dict(
        id="private-provider",
        name="private-model",
        api_type="openai",
        model="private-model",
        proxy_id="private-missing",
    )
    await cfg.set_settings(
        {
            PROXIES_KEY: json.dumps(
                [None, proxy, proxy, dict(proxy, id="bad", port=0)]
            ),
            X_PROXY_KEY: proxy["id"],
            VISION_PROVIDERS_KEY: json.dumps(
                [provider, dict(provider, id="bad", api_type="unsupported"), provider]
            ),
        }
    )
    snap = await cfg.reload()
    (warning,) = warnings(rows)
    assert "代理列表跳过 3/4" in warning and "视觉模型列表跳过 2/3" in warning
    assert "视觉模型 1 个" in warning and "回退直连" in warning
    assert "X（" not in warning
    assert snap.x_proxy.is_configured
    assert len(snap.proxies) == len(snap.ai_image_vision_providers) == 1
    assert not snap.proxy(snap.ai_image_vision_providers[0].proxy_id).is_configured
    assert cfg.push_effective_version == cfg.push_observed_version


@pytest.mark.parametrize("raw", ["private-corrupt", "[]"])
async def test_missing_selected_proxy_is_reported_even_for_empty_list(loading, raw):
    cfg, rows = loading
    await cfg.set_settings({PROXIES_KEY: raw, X_PROXY_KEY: "private-missing"})
    snap = await cfg.reload()
    assert not snap.x_proxy.enabled
    (warning,) = warnings(rows)
    assert "X（" in warning and "回退直连" in warning
    assert ("格式错误" in warning) == (raw != "[]")
    assert "配置热重载完成" not in "".join(rows)
