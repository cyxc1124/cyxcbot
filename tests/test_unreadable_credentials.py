"""Distinguish corrupted storage, actual removal and a successful credential load."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.log import logger
from test_config_service_load_perf import db_context as db_context

from shared.security.crypto import encrypt_value


@pytest.fixture
async def setup(db_context, monkeypatch):
    from admin.api.v1 import douyin_link_parser, settings, x
    from admin.services import connection_status
    from shared.adapter import official_runtime
    from shared.config import service

    _, factory, service_class, *_ = db_context
    cfg = service_class()
    monkeypatch.setattr(service, "get_session", factory)
    monkeypatch.setattr(service, "apply_nonebot_superusers", lambda _: None)
    for module in (settings, x, connection_status, douyin_link_parser):
        monkeypatch.setattr(module, "get_config_service", lambda: cfg)
    adapter = SimpleNamespace(
        qq_config=SimpleNamespace(qq_bots=[]), bots={}, tasks=set()
    )
    monkeypatch.setattr(official_runtime, "_get_adapter", lambda: adapter)
    monkeypatch.setattr(official_runtime, "_applied_key", None)
    monkeypatch.setattr(
        connection_status,
        "iter_official_bots",
        lambda: [SimpleNamespace(self_id="12345")],
    )
    cfg.register_reload_callback(official_runtime.on_config_reload)
    records = []
    sink = logger.add(records.append, level="DEBUG", diagnose=False)
    try:
        yield cfg, factory, adapter, records
    finally:
        logger.remove(sink)
    assert "private-" not in "".join(records)


async def test_unreadable_does_not_reuse_or_clear_credentials(setup, monkeypatch):
    from admin.api.v1 import settings, x
    from admin.schemas.x import XBearerTestRequest
    from admin.services.connection_status import get_official_qq_connection_status
    from shared.config.proxies import probe_proxy
    from shared.push import policy

    cfg, factory, adapter, records = setup

    def values(encrypted):
        return {
            "x_api_bearer_encrypted": encrypted,
            "official_qq_app_id": "12345",
            "official_qq_app_secret_encrypted": encrypted,
            "x_proxy_id": "proxy",
            "proxies": json.dumps(
                [
                    dict(
                        id="proxy",
                        name="demo",
                        host="example.invalid",
                        scheme="http",
                        port=3128,
                        username="demo",
                        password_encrypted=encrypted,
                    )
                ]
            ),
        }

    await cfg.set_settings(values(""))
    assert not (await cfg.reload()).unreadable_credentials
    assert (await x.get_x_bearer_status(None)).message == "未配置"
    assert not (await get_official_qq_connection_status())["configured"]
    valid = encrypt_value("private-plaintext")
    await cfg.set_settings(values(valid))
    assert not (await cfg.reload()).unreadable_credentials
    assert len(adapter.qq_config.qq_bots) == 1
    assert (await x.get_x_bearer_status(None)).message == "已配置"
    assert (await get_official_qq_connection_status())["connected"]
    assert cfg.snapshot.x_proxy.password

    records.clear()
    broken = "private-ciphertext"
    async with factory() as session, session.begin():
        await cfg._write_settings(session, {**values(broken), policy.VERSION_KEY: "1"})
    snap = await cfg.reload()
    assert (
        not snap.x_api_bearer
        and not snap.official_qq_app_secret
        and not snap.x_proxy.password
    )
    assert not adapter.qq_config.qq_bots
    assert cfg.push_effective_version == 1
    assert "凭证已清除" not in "".join(records)
    assert any("已断开连接" in row and "无法解密" in row for row in records)
    assert not any("配置热重载完成" in row for row in records)
    summary = next(row for row in records if "配置热重载，" in row)
    assert summary.record["level"].name == "WARNING"
    for label in ("X Bearer Token", "官方 QQ AppSecret", "代理密码"):
        assert label in summary
    saved = await settings.get_settings(None)
    assert saved.x_api_bearer.configured and saved.x_api_bearer.unreadable
    assert saved.official_qq.secret.configured and saved.official_qq.secret.unreadable
    assert saved.proxies[0].password_configured and saved.proxies[0].password_unreadable
    assert "private-" not in saved.model_dump_json()
    state = await get_official_qq_connection_status()
    assert state["configured"] and not state["connected"] and state["secret_unreadable"]
    assert "等待" not in state["message"]
    status = await x.get_x_bearer_status(None)
    assert status.configured and status.unreadable and "无法解密" in status.message
    lookup = AsyncMock()
    monkeypatch.setattr(x, "resolve_x_user", lookup)
    assert not (await x.test_x_bearer(XBearerTestRequest(), None)).success
    lookup.assert_not_awaited()
    proxy_fields = dict(
        proxy_id="proxy", scheme="http", host="example.invalid", port=3128
    )
    with pytest.raises(ValueError, match="无法解密"):
        probe_proxy(snap.proxies, **proxy_fields)
    assert (
        probe_proxy(snap.proxies, **proxy_fields, password="typed").password == "typed"
    )
    assert await cfg.get_setting("official_qq_app_secret_encrypted") == broken
    await x.clear_x_bearer(None)
    assert not (await x.get_x_bearer_status(None)).configured

    await cfg.set_settings(values(valid))
    assert not (await cfg.reload()).unreadable_credentials
    assert adapter.qq_config.qq_bots
    assert "配置热重载完成" in records[-1]
    await cfg.set_settings(values(""))
    assert not (await cfg.reload()).unreadable_credentials
    assert not adapter.qq_config.qq_bots
    assert any("凭证已清除" in row for row in records)
    assert valid not in "".join(records)


async def test_other_unreadable_credentials_are_summarized_and_not_echoed(setup):
    from admin.api.v1 import douyin_link_parser, settings
    from shared.config.ai_image import VISION_PROVIDERS_KEY, probe_provider
    from shared.db.models import RustRconBinding

    cfg, factory, _, records = setup
    broken = "private-invalid"
    async with factory() as session, session.begin():
        session.add(
            RustRconBinding(
                alias="server", host="example.invalid", password_encrypted=broken
            )
        )
    await cfg.set_settings(
        {
            "bilibili_accounts_encrypted": broken,
            "douyin_cookie_encrypted": broken,
            "ai_image_openai_api_key_encrypted": broken,
            VISION_PROVIDERS_KEY: json.dumps(
                [
                    dict(
                        id="provider",
                        name="demo",
                        api_type="openai",
                        model="m",
                        api_key_encrypted=broken,
                    )
                ]
            ),
        }
    )
    snap = await cfg.reload()
    assert len(snap.unreadable_credentials) == 5
    assert all(label in records[-1] for label in snap.unreadable_credentials)
    saved = await settings.get_settings(None)
    assert saved.bilibili_cookie.unreadable
    assert saved.douyin_cookie.unreadable
    assert (await douyin_link_parser.get_cookie_status(None)).unreadable
    assert saved.ai_image_openai_api_key.unreadable
    assert saved.ai_image_vision_providers[0].api_key_unreadable
    assert not snap.rust_rcon_bindings[0].password
    with pytest.raises(ValueError, match="无法解密"):
        probe_provider(
            snap.ai_image_vision_providers, provider_id="provider", api_type="openai"
        )


async def test_rust_binding_distinguishes_unreadable_and_replaced_password(
    setup, monkeypatch
):
    from admin.api.v1 import rust_rcon
    from admin.schemas.rust_rcon import RustRconBindingUpdate
    from shared.db.models import RustRconBinding

    cfg, factory, _, _ = setup
    monkeypatch.setattr(rust_rcon, "get_session", factory)
    monkeypatch.setattr(rust_rcon, "get_config_service", lambda: cfg)
    async with factory() as db, db.begin():
        db.add(
            RustRconBinding(
                alias="server",
                host="example.invalid",
                password_encrypted="private-broken",
            )
        )
    await cfg.reload()
    (binding,) = await rust_rcon.list_rust_rcon_bindings(None)
    assert binding.password.configured and binding.password.unreadable
    assert binding.password.preview is None
    assert "private-" not in binding.model_dump_json()
    untouched = await rust_rcon.update_rust_rcon_binding(
        binding.id, RustRconBindingUpdate(name="new"), None
    )
    assert untouched.password.unreadable
    async with factory() as db:
        assert (
            await db.get(RustRconBinding, binding.id)
        ).password_encrypted == "private-broken"
    replaced = await rust_rcon.update_rust_rcon_binding(
        binding.id, RustRconBindingUpdate(password="replacement"), None
    )
    assert not replaced.password.unreadable and replaced.password.configured
    assert cfg.snapshot.rust_rcon_bindings[0].password == "replacement"


async def test_bilibili_corrupt_accounts_block_login_and_preserve_ciphertext(
    setup, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import bilibili
    from admin.schemas.bilibili import QrcodePollRequest

    cfg, _, _, _ = setup
    monkeypatch.setattr(bilibili, "get_config_service", lambda: cfg)
    start = AsyncMock()
    poll = AsyncMock(
        return_value={
            "cookie_info": {"cookies": [{"name": "SESSDATA", "value": "private-new"}]}
        }
    )
    monkeypatch.setattr(bilibili, "get_tv_qrcode", start)
    monkeypatch.setattr(bilibili, "poll_tv_qrcode_login", poll)
    monkeypatch.setattr(
        bilibili,
        "check_bilibili_cookie",
        AsyncMock(return_value={"logged_in": True, "uid": "100"}),
    )
    body = QrcodePollRequest(qrcode={})
    await cfg.set_settings({"bilibili_accounts_encrypted": "private-broken"})
    # 扫码完成前存储变化，旧快照尚未反映损坏，写入时也必须拒绝覆盖。
    with pytest.raises(HTTPException) as error:
        await bilibili.poll_qrcode_login(body, None)
    assert error.value.status_code == 409
    poll.assert_awaited_once()
    await cfg.reload()
    for operation, args in (
        (bilibili.start_qrcode_login, (None,)),
        (bilibili.poll_qrcode_login, (body, None)),
        (bilibili.logout_bilibili, (None,)),
        (bilibili.remove_bilibili_account, ("100", None)),
    ):
        with pytest.raises(HTTPException) as error:
            await operation(*args)
        assert error.value.status_code == 409
        assert (
            "WEB_SECRET_KEY" in error.value.detail
            and "private-" not in error.value.detail
        )
    start.assert_not_awaited()
    poll.assert_awaited_once()
    assert await cfg.get_setting("bilibili_accounts_encrypted") == "private-broken"


async def test_unreadable_proxy_blocks_manual_probes_without_network(
    setup, monkeypatch
):
    from fastapi import HTTPException

    from admin.api.v1 import ai_image, x
    from admin.schemas.ai_image import VisionProbeRequest
    from admin.schemas.x import XBearerTestRequest

    cfg, _, _, _ = setup
    monkeypatch.setattr(ai_image, "get_config_service", lambda: cfg)
    await cfg.set_settings(
        {
            "x_api_bearer_encrypted": encrypt_value("test"),
            "x_proxy_id": "demo",
            "proxies": json.dumps(
                [
                    dict(
                        id="demo",
                        name="demo",
                        host="example.invalid",
                        port=8080,
                        scheme="http",
                        password_encrypted="private-broken",
                    )
                ]
            ),
        }
    )
    await cfg.reload()
    request = VisionProbeRequest(api_type="openai", proxy_id="demo", model="model")
    for operation, client in (
        (ai_image.list_vision_models, "list_models"),
        (ai_image.run_vision_test, "judge_image"),
        (ai_image.get_vision_balance, "query_balance"),
    ):
        send = AsyncMock()
        monkeypatch.setattr(ai_image, client, send)
        with pytest.raises(HTTPException) as exc:
            await operation(request, None)
        assert exc.value.status_code == 400 and "代理" in exc.value.detail
        send.assert_not_awaited()
    lookup = AsyncMock()
    monkeypatch.setattr(x, "resolve_x_user", lookup)
    response = await x.test_x_bearer(XBearerTestRequest(), None)
    assert not response.success and "代理" in response.message
    lookup.assert_not_awaited()
