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


@pytest.mark.parametrize("key", [PROXIES_KEY, VISION_PROVIDERS_KEY])
@pytest.mark.parametrize(
    "damage", ["invalid_json", "wrong_shape", "invalid_entry", "duplicate"]
)
async def test_damaged_list_cannot_be_rewritten_by_crud(
    loading, monkeypatch, key, damage
):
    from fastapi import HTTPException

    from admin.api.v1 import ai_image, proxies
    from admin.schemas.ai_image import VisionProviderCreate, VisionProviderPatch
    from admin.schemas.proxies import ProxyCreate, ProxyPatch

    cfg, _ = loading
    if key == PROXIES_KEY:
        api = proxies
        row = dict(
            id="valid", name="original", host="private-host", scheme="http", port=3128
        )
        invalid = dict(row, id="invalid", port=-1)
        create = api.create_proxy
        edit = api.update_proxy
        delete = api.delete_proxy
        new = ProxyCreate(name="new", host="example.invalid", scheme="http", port=80)
        patch = ProxyPatch(name="renamed")
    else:
        api = ai_image
        row = dict(
            id="valid", name="original", api_type="openai", model="private-model"
        )
        invalid = dict(row, id="invalid", enabled="false")
        create = api.create_vision_provider
        edit = api.update_vision_provider
        delete = api.delete_vision_provider
        new = VisionProviderCreate(name="new", api_type="anthropic", model="test")
        patch = VisionProviderPatch(enabled=False)
    raw = {
        "invalid_json": "private-json",
        "wrong_shape": json.dumps(row),
        "invalid_entry": json.dumps([row, invalid]),
        "duplicate": json.dumps([row, row]),
    }[damage]
    monkeypatch.setattr(api, "get_config_service", lambda: cfg)
    # 页面读取后存储损坏，写入前必须再次验证库中当前值。
    await cfg.set_settings({key: json.dumps([row])})
    await cfg.reload()
    await cfg.set_settings({key: raw})
    for action, args in [
        (create, (new, None)),
        (edit, (patch, None, "valid")),
        (delete, (None, "valid")),
    ]:
        with pytest.raises(HTTPException) as error:
            await action(*args)
        assert error.value.status_code == 409
        assert "修复" in error.value.detail and "private-" not in error.value.detail
        assert await cfg.get_setting(key) == raw


async def test_invalid_enabled_flag_does_not_activate_or_hide_a_proxy_reference(
    loading, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import proxies

    cfg, rows = loading
    monkeypatch.setattr(proxies, "get_config_service", lambda: cfg)
    proxy = json.dumps(
        [dict(id="local", name="local", scheme="http", host="private-host", port=7890)]
    )
    provider = dict(
        id="legacy", name="legacy", api_type="openai", model="private-model"
    )
    bad = [
        dict(provider, id=f"bad{i}", enabled=value, proxy_id="local")
        for i, value in enumerate(("false", "true", 0, 1, None))
    ]
    raw = json.dumps([provider, dict(provider, id="off", enabled=False), *bad])
    await cfg.set_settings({PROXIES_KEY: proxy, VISION_PROVIDERS_KEY: raw})
    snap = await cfg.reload()
    assert [(r.id, r.enabled) for r in snap.ai_image_vision_providers] == [
        ("legacy", True),
        ("off", False),
    ]
    (warning,) = warnings(rows)
    assert "视觉模型列表跳过 5/7" in warning
    with pytest.raises(HTTPException) as error:
        await proxies.delete_proxy(None, "local")
    assert error.value.status_code == 409
    assert "视觉模型" in error.value.detail
    assert await cfg.get_setting(PROXIES_KEY) == proxy
    assert await cfg.get_setting(VISION_PROVIDERS_KEY) == raw


async def test_legacy_defaults_and_untouched_secrets_survive_valid_edits(loading):
    from shared.security.crypto import encrypt_value

    cfg, _ = loading
    encrypted = encrypt_value("private-credential")
    proxy = dict(
        id="px",
        name="local",
        scheme="http",
        host="private-host",
        port=7890,
        password_encrypted=encrypted,
        legacy={"tag": "old-proxy"},
    )
    provider = dict(
        id="vision",
        name="vision",
        api_type="openai",
        model="private-model",
        api_key_encrypted=encrypted,
        legacy={"tag": "old-provider"},
    )
    await cfg.set_settings(
        {PROXIES_KEY: json.dumps([proxy]), VISION_PROVIDERS_KEY: json.dumps([provider])}
    )
    await cfg.upsert_proxy("px", {"name": "renamed"})
    await cfg.upsert_vision_provider("vision", {"name": "renamed"})
    stored = json.loads(await cfg.get_setting(PROXIES_KEY))[0]
    assert stored["password_encrypted"] == encrypted
    assert stored["legacy"] == proxy["legacy"]
    saved = json.loads(await cfg.get_setting(VISION_PROVIDERS_KEY))[0]
    assert saved["api_key_encrypted"] == encrypted and saved["enabled"] is True
    assert saved["legacy"] == provider["legacy"]
    assert cfg.snapshot.proxies[0].password == "private-credential"
    assert cfg.snapshot.ai_image_vision_providers[0].api_key == "private-credential"
