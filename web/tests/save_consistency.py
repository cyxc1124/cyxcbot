"""Verify independent Web Admin edits and delayed replies against mock APIs."""

from collections import Counter
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

from admin_interactions import button, wait_for_writes
from playwright.sync_api import Page, Route, expect, sync_playwright
from push_confirmation import message
from unsaved_changes import BASE, DIST, fixtures


def check_saves(page: Page):
    data = fixtures()
    settings = data["settings"]
    for key, name in [("proxies", "代理"), ("ai_image_vision_providers", "模型")]:
        original = settings[key][0]
        settings[key] += [
            dict(original, id=f"{key}{i}", name=f"{name}{i}") for i in (2, 3)
        ]
    data["groups/message-policy"] = dict(
        groups=[
            dict(group_id=str(i), group_name=f"测试群{i}") for i in (101, 102, 103)
        ],
        restrict=True,
        enabled_group_ids=["101"],
        group_list_available=True,
    )
    data["push/batches"] = dict(items=[])
    data["push/summary"] = dict(pending_count=2, channels={})
    entries = [
        dict(
            id=i,
            result=f"回复{i}",
            sha256=str(i) * 64,
            edited=False,
            hit_count=0,
            used_at=f"2026-01-0{3 - i}T00:00:00Z",
        )
        for i in (1, 2)
    ]
    reads = Counter()
    writes: list[Route] = []
    held: list[Route] = []
    pause = set()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route: Route):
        url = urlsplit(route.request.url)
        if url.hostname != urlsplit(BASE).hostname:
            route.abort()
            return
        if not url.path.startswith("/api/v1/"):
            name = url.path.lstrip("/")
            route.fulfill(
                path=DIST / (name if name.startswith("assets/") else "index.html")
            )
            return
        key = url.path.removeprefix("/api/v1/")
        if route.request.method != "GET":
            writes.append(route)
            return
        reads[key] += 1
        if key in pause:
            pause.remove(key)
            held.append(route)
            return
        if key in ("push/queue", "push/records"):
            q = parse_qs(url.query).get("q", [""])[0]
            items = [message(i) for i in (201, 202) if q in str(i)]
            if key == "push/records":
                items = [
                    dict(
                        row,
                        queue_item_id=row["id"],
                        queue_item_version=1,
                        can_re_release=True,
                        outcome="failed",
                    )
                    for row in items
                ]
            route.fulfill(json=dict(items=items, total=len(items), pending_total=2))
        elif key == "ai-image/cache":
            route.fulfill(
                json=dict(
                    items=entries,
                    total=len(entries),
                    unedited_total=len(entries),
                    page=1,
                    page_size=20,
                )
            )
        elif key.startswith("monitors/"):
            route.fulfill(json=dict(target_count=1, poll_schedule=None))
        else:
            route.fulfill(json=data.get(key, {}))

    page.route("**/*", serve)
    main = page.locator("main")

    def submit(name):
        button(page, name).click()
        wait_for_writes(page, writes)
        return writes.pop()

    def dirty():
        return page.evaluate(
            "!window.dispatchEvent(new Event('beforeunload',{cancelable:true}))"
        )

    # Re-read after an account change must not overwrite an unrelated draft.
    page.goto(BASE + "/x/account")
    page.locator("#x-bearer").fill("example-only")
    request = submit("保存 Token")
    pause.add("settings")
    request.fulfill(json={"configured": True})
    wait_for_writes(page, held)
    page.get_by_role("navigation", name="功能导航").get_by_role(
        "button", name="系统", exact=True
    ).click()
    page.locator('nav a[href="/system/advanced"]').click()
    directory = page.locator("#link_parser_shared_media_dir")
    directory.fill("/tmp/independent")
    held.pop().fulfill(json=settings)
    expect(directory).to_have_value("/tmp/independent")
    assert dirty()

    settings.update(nonebot_superusers_revision=3, status_check_allowed_qq_revision=5)
    page.goto(BASE + "/system/permissions")
    users = page.locator("#nonebot_superusers")
    page.locator("#status_check_allowed_qq").fill("10005")
    before = reads["settings"]
    settings.update(nonebot_superusers=["10006"], nonebot_superusers_revision=4)
    update = submit("保存权限")
    assert update.request.post_data_json == {
        "status_check_allowed_qq": ["10005"],
        "status_check_allowed_qq_revision": 5,
    }
    settings.update(
        status_check_allowed_qq=["10005"], status_check_allowed_qq_revision=6
    )
    update.fulfill(json=settings)
    expect(users).to_have_value("10006")
    assert reads["settings"] == before

    # Another tab revokes the user before this tab submits its draft.
    users.fill("10006\n10007")
    settings.update(nonebot_superusers=[], nonebot_superusers_revision=5)
    update = submit("保存权限")
    assert update.request.post_data_json == {
        "nonebot_superusers": ["10006", "10007"],
        "nonebot_superusers_revision": 4,
    }
    update.fulfill(status=409, json={"detail": "权限名单已变化"})
    expect(main.get_by_role("alert")).to_contain_text("已保留草稿")
    expect(users).to_have_value("10006\n10007")
    expect(button(page, "保存权限")).to_be_disabled()
    assert dirty() and reads["settings"] == before
    button(page, "重新读取名单").click()
    button(page, "取消").click()
    assert dirty() and reads["settings"] == before
    button(page, "重新读取名单").click()
    pause.add("settings")
    button(page, "放弃草稿并重新读取").click()
    wait_for_writes(page, held)
    held.pop().fulfill(status=503, json={})
    expect(button(page, "重新读取名单")).to_be_enabled()
    expect(users).to_have_value("10006\n10007")
    assert dirty()
    button(page, "重新读取名单").click()
    button(page, "放弃草稿并重新读取").click()
    expect(users).to_have_value("")
    assert not dirty() and not writes
    page.locator('nav a[href="/system/advanced"]').click()
    directory.fill("/tmp/example")
    expect(directory).to_have_value("/tmp/example")
    assert dirty()

    page.goto(BASE + "/bilibili/settings")
    page.locator("#dynamic_interval").fill("200")
    settings.update(live_monitor_interval=300)
    update = submit("保存设置")
    assert update.request.post_data_json == {"dynamic_monitor_interval": 200}
    settings.update(update.request.post_data_json)
    update.fulfill(json=settings)
    expect(page.locator("#live_interval")).to_have_value("300")

    # Deliver per-card snapshots out of order, while keeping a third draft open.
    for path, key, field, save, labels, result_key in [
        (
            "/system/proxies",
            "proxies",
            "host",
            "保存此代理",
            ["默认代理", "代理2", "代理3"],
            "proxies",
        ),
        (
            "/ai-image/vision",
            "ai_image_vision_providers",
            "model",
            "保存此模型",
            ["主模型", "模型2", "模型3"],
            "providers",
        ),
    ]:
        page.goto(BASE + path)
        rows = settings[key]
        replies = []
        if field == "model":
            master = main.get_by_role("switch", name="启用视觉模型")
            master.click()
            wait_for_writes(page, writes)
            master_write = writes.pop()
            snapshot = dict(deepcopy(settings), ai_image_vision_enabled=False)
        for index, label in enumerate(labels):
            page.get_by_role("button", name=label).first.click()
            item = page.locator(f'input[id$="-{field}"]').nth(index)
            value = f"item{index}.invalid"
            item.fill(value)
            if index < 2:
                write = submit(save)
                assert write.request.post_data_json == {field: value}
                rows[index][field] = value
                replies.append(
                    (write, dict(id=rows[index]["id"], **{result_key: deepcopy(rows)}))
                )
        for index in (1, 0):
            write, payload = replies[index]
            write.fulfill(json=payload)
            expect(
                page.get_by_role("button", name=labels[index]).first
            ).to_have_attribute("aria-expanded", "false")
        if field == "model":
            master_write.fulfill(json=snapshot)
            expect(master).not_to_be_checked()
        expect(page.get_by_role("button", name=labels[1]).first).to_contain_text(
            "item1.invalid"
        )
        expect(page.locator(f'input[id$="-{field}"]')).to_have_value("item2.invalid")
        assert dirty()
        button(page, "放弃修改").click()
        assert not dirty()

    page.goto(BASE + "/groups?tab=special-title")
    limit = page.locator("#special_title_daily_limit")
    limit.clear()
    expect(limit).to_have_attribute("aria-invalid", "true")
    expect(button(page, "保存上限")).to_be_disabled()
    limit.fill("0")
    update = submit("保存上限")
    assert update.request.post_data_json == {"daily_limit": 0}
    update.fulfill(json=dict(data["groups/special-title-policy"], daily_limit=0))
    expect(limit).to_be_enabled()

    page.goto(BASE + "/rust/players/accounts")
    row = page.locator("tbody input[type=number]").first
    row.fill("12.9")
    button(page, "保存").click()
    expect(main.get_by_role("alert").first).to_contain_text("非负整数")
    assert not writes
    row.fill("12")
    update = submit("保存")
    assert update.request.post_data_json["points"] == 12
    update.fulfill(json=dict(points=12))
    expect(row).to_be_enabled()
    main.locator("input[type=number]").first.fill("2.9")
    button(page, "保存配置").click()
    expect(main.get_by_role("alert").first).to_contain_text("非负整数")
    assert not writes
    page.goto(BASE + "/rust/remote/servers")
    button(page, "编辑").click()
    port = page.locator("#rcon-port")
    port.fill("1e3")
    button(page, "保存更改").click()
    expect(main.get_by_role("alert")).to_contain_text("十进制整数")
    assert not writes
    port.fill("1000")
    update = submit("保存更改")
    assert update.request.post_data_json["port"] == 1000
    update.fulfill(json=dict(data["rust-rcon/bindings"][0], port=1000))
    expect(port).not_to_be_visible()

    # A reply edited while the cleanup count is loading is also protected.
    page.goto(BASE + "/ai-image/cache")
    page.get_by_role("button", name="回复2").click()
    reply = main.locator("textarea")
    page.locator("#ai-image-cache-max-entries").fill("1")
    pause.add("ai-image/cache")
    button(page, "保存设置").click()
    wait_for_writes(page, held)
    reply.fill("回复草稿")
    held.pop().fulfill(json=dict(items=[], total=2, unedited_total=2))
    expect(main.get_by_role("alert")).to_contain_text("未保存的检测回复")
    expect(reply).to_have_value("回复草稿")
    assert not writes
    reply.locator("xpath=ancestor::form").get_by_role("button", name="放弃修改").click()
    button(page, "保存设置").click()
    button(page, "取消").click()
    assert not writes
    button(page, "保存设置").click()
    update = submit("确认保存并清理")
    assert update.request.post_data_json == {"ai_image_cache_max_entries": 1}
    expect(reply).to_be_disabled()
    entries.pop()
    update.fulfill(json=dict(settings, ai_image_cache_max_entries=1))
    expect(reply).to_have_count(0)

    for path, selector in [
        ("/push/queue", "#push-search"),
        ("/push/records", "#rec-search"),
    ]:
        page.goto(BASE + path)
        query = page.locator(selector)
        query.fill("201")
        button(page, "筛选").click()
        expect(main.locator("article")).to_have_count(1)
        if selector == "#push-search":
            main.get_by_role("checkbox").last.check()
        query.fill("202")
        expect(main.get_by_text("筛选条件尚未应用", exact=False)).to_contain_text("201")
        action = "忽略选中" if selector == "#push-search" else "再次放行"
        target = main.get_by_role("button", name=action).first
        expect(target).to_be_disabled()
        button(page, "恢复原条件").click()
        expect(query).to_have_value("201")
        expect(target).to_be_enabled()
        if selector == "#push-search":
            time_input = page.locator("#push-start-time")
            time_input.fill("2026-01-03T06:30")
            expect(target).to_be_disabled()
            expect(main.get_by_role("button", name="批量放行")).to_be_disabled()
            expect(main.get_by_role("checkbox").last).to_be_disabled()
            button(page, "恢复原条件").click()
            expect(time_input).to_have_value("")
            expect(target).to_be_enabled()
        query.fill("202")
        page.locator('nav a[href="/"]').first.click()
        expect(page).to_have_url(BASE + "/")
        expect(query).not_to_be_attached()
        page.go_back()
        expect(page).to_have_url(BASE + path)
        expect(query).to_have_value("201")
        expect(main.locator("article")).to_have_count(1)
        expect(main.locator("article")).to_contain_text("201")
        expect(main.get_by_role("checkbox", checked=True)).to_have_count(0)

    page.goto(BASE + "/groups")
    switch = main.locator("tbody tr").filter(has_text="测试群102").get_by_role("switch")
    expect(switch).not_to_be_checked()
    switch.click()
    wait_for_writes(page, writes)
    pending = writes.pop()
    page.locator('nav a[href="/"]').first.click()
    expect(page).to_have_url(BASE + "/")
    expect(switch).to_have_count(0)
    page.go_back()
    expect(page).to_have_url(BASE + "/groups")
    expect(main.get_by_role("status", name="加载中")).to_be_visible()
    assert reads["groups/message-policy"] == 1
    policy = data["groups/message-policy"]
    policy.update(pending.request.post_data_json)
    pending.fulfill(json=policy)
    expect(switch).to_be_checked()
    assert (
        reads["groups/message-policy"] == 2 and not writes and not held and not errors
    ), errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page(
            viewport=dict(width=1280, height=720),
            locale="zh-CN",
            service_workers="block",
        )
        page.set_default_timeout(5000)
        check_saves(page)
        browser.close()
