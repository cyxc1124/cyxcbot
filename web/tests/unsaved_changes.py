"""Exercise draft protection in the built Web Admin with isolated API fixtures."""

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"
BASE = "http://draft.test"
# Route, edited field, optional control that reveals it, and a distinct draft value.
CASES = [
    ("/system/advanced", "#link_parser_shared_media_dir", "", "/tmp/unsaved-test"),
    ("/system/permissions", "#nonebot_superusers", "", "512345"),
    ("/system/commands", "#command-extra-prefixes", "", "fakeprefix"),
    (
        "/system/commands",
        'textarea[id^="command-"]:not(#command-extra-prefixes)',
        "",
        "新指令",
    ),
    ("/system/connections", "#official-qq-app-id", "", "12345678"),
    ("/system/proxies", 'input[id$="-host"]', "默认代理", "new.example.invalid"),
    ("/system/proxies", 'input[id$="-host"]', "添加代理", "new.example.invalid"),
    ("/x/account", "#x-bearer", "", "placeholder-only"),
    ("/douyin/account", "#douyin-cookie", "", "placeholder-only"),
    ("/ai-image/sources", "#ai_image_openai_api_key", "", "placeholder-only"),
    ("/ai-image/sources", "main button[role=switch]", "", "switch"),
    ("/ai-image/vision", 'input[id$="-model"]', "主模型", "unsaved-model"),
    ("/ai-image/vision", 'input[id$="-model"]', "添加视觉模型", "unsaved-model"),
    ("/ai-image/command", "textarea", "", "新指令"),
    ("/ai-image/cache", "#ai-image-cache-max-entries", "", "471"),
    ("/ai-image/cache", "textarea", "样例记录1", "未提交的缓存结果"),
    ("/push/settings", "#push-interval-seconds", "", "72"),
    ("/bilibili/settings", "#dynamic_interval", "", "217"),
    ("/x/settings", "#x_interval", "", "431"),
    ("/groups?tab=special-title", "#special_title_daily_limit", "", "29"),
    ("/rust/remote/servers", "#rcon-alias", "编辑", "unsavedalias"),
    ("/rust/remote/custom", "form input", "编辑", "新指令"),
    ("/rust/remote/commands", "textarea", "", "新指令"),
    ("/rust/players/accounts", "main input[type=number]", "", "3"),
    ("/rust/players/accounts", "tbody input[type=number]", "", "688"),
    ("/rust/players/shop", "form input", "编辑", "未提交的商品名"),
    *[
        (
            path,
            "#subscription-target-id",
            "编辑",
            "4567332" if "bilibili" in path else "unsaved_x",
        )
        for path in ["/bilibili/dynamic", "/bilibili/live", "/x/subscriptions"]
    ],
    *[
        (path, "textarea[id^=template-]", "模板列表", "未提交的模板")
        for path in ["/bilibili/templates", "/x/templates", "/douyin/templates"]
    ],
]


def fixtures():
    stamp = "2026-01-01T00:00:00Z"
    configured = dict(configured=True, preview=None)
    settings = dict(
        command_prefixes=["/"],
        command_aliases={},
        command_extra_prefixes=["!"],
        status_check_allowed_qq=[],
        nonebot_superusers=["10001"],
        link_parser_shared_media_dir="",
        dynamic_monitor_interval=180,
        live_monitor_interval=60,
        x_monitor_interval=300,
        official_qq=dict(app_id="123", secret=configured),
        douyin_cookie=configured,
        x_api_bearer=configured,
        ai_image_cache_max_entries=500,
        proxies=[
            dict(
                id="a",
                name="默认代理",
                scheme="http",
                host="example.invalid",
                port=7890,
                username="",
                password_configured=False,
            )
        ],
        ai_image_vision_providers=[
            dict(
                id="b",
                name="主模型",
                api_type="openai",
                base_url="",
                model="demo",
                enabled=True,
                proxy_id="",
                api_key_configured=False,
            )
        ],
    )
    push = dict(
        push_target_interval_seconds=15,
        push_auto_rate_limit_enabled=True,
        dynamic_online_push_timeout_minutes=240,
    )
    targets = [
        dict(
            id=i,
            name=f"示例{i}",
            uid=str(i),
            room_id=str(i),
            username=f"user{i}",
            enabled=True,
            at_all=False,
            group_ids=["10001"],
            user_ids=[],
            created_at=stamp,
            updated_at=stamp,
        )
        for i in (1, 2)
    ]
    group = dict(group_id="10001", group_name="测试群", member_count=2, source="onebot")
    return {
        "setup/status": dict(initialized=True),
        "auth/me": dict(username="tester", is_admin=True),
        "connections/bots": dict(qq=dict(connected=True), official_qq={}),
        "push/summary": dict(pending_count=0, active_batches=0, channels={}),
        "push/settings": dict(
            push,
            push_effective=push,
            push_version=1,
            push_effective_version=1,
            push_synced=True,
        ),
        "settings": settings,
        "groups": dict(groups=[group]),
        "private/friends": dict(friends=[]),
        "groups/special-title-policy": dict(
            groups=[group],
            restrict=False,
            enabled_group_ids=[],
            daily_limit=10,
            group_list_available=True,
        ),
        "dynamic-targets": targets,
        "live-targets": targets,
        "x-targets": targets,
        "rust-rcon/bindings": [
            dict(
                id=1,
                alias="demo",
                host="example.invalid",
                port=28016,
                password=configured,
                enabled=True,
                name="示例",
                allowed_qq_ids=["10001"],
            )
        ],
        "rust-rcon/custom-commands": dict(
            items=[
                dict(
                    id=1,
                    name="示例",
                    template="status",
                    binding_id=1,
                    enabled=True,
                    allowed_qq_ids=["10001"],
                )
            ]
        ),
        "rust-players/overview": dict(
            items=[dict(user_id="10002", group_id="10001", points=50, steam_id=None)]
        ),
        "rust-players/checkin-config": dict(
            min_points=1,
            max_points=10,
            online_bonus_points=3,
            steam_bind_bonus_points=10,
            rcon_binding_id=1,
        ),
        "rust-shop/items": dict(
            items=[
                dict(
                    id=1,
                    name="商品",
                    item_id="wood",
                    points_cost=1,
                    enabled=True,
                    sort_order=0,
                )
            ]
        ),
    }


def check_drafts(page: Page):
    api = fixtures()
    writes = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route: Route):
        request = route.request
        url = urlsplit(request.url)
        if not url.path.startswith("/api/v1/"):
            asset = (
                url.path.lstrip("/")
                if url.path.startswith("/assets/")
                else "index.html"
            )
            route.fulfill(path=DIST / asset)
            return
        key = url.path.removeprefix("/api/v1/")
        if request.method != "GET":
            writes.append((request.method, key))
            if key not in ("settings", "groups/special-title-policy"):
                route.fulfill(status=409, json={})
                return
            api[key].update(request.post_data_json)
        if key == "ai-image/cache":
            number = int(parse_qs(url.query)["page"][0])
            entry = dict(
                id=number,
                result=f"样例记录{number}",
                sha256=str(number) * 64,
                edited=False,
                hit_count=0,
                used_at="2026-01-01T00:00:00Z",
            )
            route.fulfill(
                json=dict(
                    items=[entry],
                    total=21,
                    unedited_total=21,
                    page=number,
                    page_size=20,
                )
            )
        elif key in ("monitors/system", "monitors/status"):
            route.fulfill(status=503, json={})
        elif key.startswith("monitors/"):
            route.fulfill(json=dict(poll_schedule=None, target_count=2))
        else:
            route.fulfill(json=api.get(key, {}))

    page.route("**/*", serve)
    dialog = page.get_by_role("dialog", name="未保存的修改")
    dashboard = page.locator('nav a[href="/"]').first

    def button(name):
        return page.get_by_role("button", name=name, exact=True).first

    def cancel():
        expect(dialog.get_by_text("继续编辑")).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).not_to_be_visible()

    def discard():
        dialog.get_by_text("放弃修改并离开").click()
        expect(dialog).not_to_be_visible()

    def dirty():
        return page.evaluate(
            "!window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"
        )

    def read(field: Locator):
        if field.get_attribute("role") == "switch":
            return field.get_attribute("aria-checked")
        return field.input_value()

    for path, selector, open_button, value in CASES:
        page.goto(BASE + path)
        if open_button == "模板列表":
            page.locator('nav[aria-label="模板列表"] button').first.click()
        elif open_button:
            page.get_by_role("button", name=open_button).first.click()
        field = page.locator(selector).first
        expect(field).to_be_visible()
        before = read(field)
        assert not dirty(), path
        if value == "switch":
            field.click()
        else:
            field.fill(value)
        changed = read(field)
        assert before != changed and dirty(), path
        expect(page.get_by_text("有未保存修改", exact=True).first).to_be_visible()
        if selector in ("#x-bearer", "#douyin-cookie"):
            label = "Token" if selector == "#x-bearer" else "Cookie"
            expect(field).to_have_attribute("type", "password")
            button(f"显示{label}").click()
            expect(field).to_have_attribute("type", "text")
            expect(field).to_have_value(value)
            button(f"隐藏{label}").click()
            expect(field).to_have_attribute("type", "password")
        dashboard.click()
        cancel()
        expect(page).to_have_url(BASE + path)
        assert read(field) == changed and not writes, path
        if value == "switch":
            field.click()
        else:
            field.fill(before)
        assert not dirty(), path
        if value == "switch":
            field.click()
        else:
            field.fill(value)
        page.get_by_role("button", name="放弃修改", exact=True, disabled=False).click()
        assert read(field) == before and not dirty() and not writes, path
        if value == "switch":
            field.click()
        else:
            field.fill(value)
        dashboard.click()
        discard()
        expect(page).to_have_url(BASE + "/")
        expect(field).not_to_be_attached()
        assert not dirty() and not writes, path

    page.goto(BASE + "/system/permissions")
    page.locator('nav a[href="/system/advanced"]').click()
    directory = page.locator("#link_parser_shared_media_dir")
    expect(button("保存设置")).to_be_disabled()
    directory.fill("/tmp/new-draft")
    page.evaluate("history.back()")
    cancel()
    expect(directory).to_have_value("/tmp/new-draft")
    page.evaluate("history.back()")
    discard()
    expect(page.locator("#nonebot_superusers")).to_be_visible()
    page.evaluate("history.forward()")
    expect(directory).to_have_value("")
    page.evaluate("history.back()")
    expect(page.locator("#nonebot_superusers")).to_be_visible()
    page.locator("#nonebot_superusers").fill("12345")
    page.evaluate("history.forward()")
    cancel()
    expect(page.locator("#nonebot_superusers")).to_have_value("12345")
    page.evaluate("history.forward()")
    discard()
    expect(directory).to_have_value("")
    directory.fill("/tmp/after-save")
    button("保存设置").click()
    expect(page.get_by_text("设置已保存", exact=True)).to_be_visible()
    expect(button("保存设置")).to_be_disabled()
    directory.fill("/tmp/second-draft")
    button("放弃修改").click()
    expect(directory).to_have_value("/tmp/after-save")
    assert not dirty() and writes == [("PATCH", "settings")]

    page.goto(BASE + "/bilibili/dynamic")
    button("编辑").click()
    uid = page.locator("#subscription-target-id")
    uid.fill("98765")
    page.locator("main aside li button").nth(1).click()
    cancel()
    expect(uid).to_have_value("98765")
    button("添加订阅").click()
    dialog.get_by_text("放弃修改并继续").click()
    expect(uid).to_have_value("")
    assert not dirty()

    page.goto(BASE + "/ai-image/cache")
    limit = page.locator("#ai-image-cache-max-entries")
    limit.fill("230")
    button("下一页").click()
    page.get_by_role("button", name="样例记录2").first.click()
    reply = page.locator("main textarea")
    reply.fill("未保存回复")
    button("上一页").click()
    cancel()
    expect(reply).to_have_value("未保存回复")
    button("上一页").click()
    dialog.get_by_text("放弃修改并继续").click()
    expect(page.get_by_role("button", name="样例记录1")).to_be_visible()
    expect(limit).to_have_value("230")
    assert dirty()
    limit.fill("500")
    assert not dirty()

    page.goto(BASE + "/groups?tab=special-title")
    daily = page.locator("#special_title_daily_limit")
    daily.fill("23")
    toggle = page.get_by_role("switch").first
    toggle.click()
    expect(toggle).to_be_enabled()
    expect(daily).to_have_value("23")
    assert dirty() and writes[-1] == ("PUT", "groups/special-title-policy")
    page.get_by_role("tab", name="群消息").click()
    cancel()
    expect(daily).to_have_value("23")
    with page.expect_request("**/groups/special-title-policy") as saving:
        page.get_by_role("button", name="保存上限").click()
    assert saving.value.method == "PATCH"
    assert saving.value.post_data_json == {"daily_limit": 23}
    expect(daily).to_be_enabled()
    assert not dirty()
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        page = browser.new_page(locale="zh-CN", viewport=dict(width=1440, height=900))
        page.set_default_timeout(5000)
        check_drafts(page)
        browser.close()
