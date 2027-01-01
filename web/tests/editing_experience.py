"""Exercise list restoration, independent saves, conflicts and transient switch states."""

from urllib.parse import parse_qs, urlsplit

from admin_interactions import wait_for_writes
from playwright.sync_api import Page, Route, expect, sync_playwright
from unsaved_changes import BASE, DIST, fixtures


def check_interactions(page: Page):
    data = fixtures()
    pending: list[Route] = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    groups = [
        dict(
            group_id=str(i),
            group_name=f"测试群 {i}",
            member_count=3,
            enabled=False,
            source="onebot",
        )
        for i in range(1001, 1004)
    ]
    data["x-link-parser/policies/groups"] = dict(
        groups=groups, group_list_available=True
    )
    data["groups/message-policy"] = dict(
        groups=groups, group_list_available=True, restrict=True, enabled_group_ids=[]
    )
    data["dynamic-targets"] = [
        dict(
            data["dynamic-targets"][0],
            id=i,
            name=f"列表测试 {i}",
            uid=str(1000 + i),
            enabled=i % 2 == 0,
        )
        for i in range(80)
    ]
    pages = []

    def serve(route: Route):
        url = urlsplit(route.request.url)
        if url.hostname != "draft.test":
            route.abort()
            return
        if not url.path.startswith("/api/v1/"):
            asset = url.path.lstrip("/")
            route.fulfill(
                path=DIST
                / (
                    asset
                    if url.path.startswith("/assets/")
                    or asset
                    in {"brand-avatar.png", "icons.svg", "ui-icons.svg", "favicon.svg"}
                    else "index.html"
                )
            )
            return
        key = url.path.removeprefix("/api/v1/")
        if route.request.method != "GET":
            pending.append(route)
        elif key == "ai-image/cache":
            number = int(parse_qs(url.query)["page"][0])
            pages.append(number)
            entry = dict(
                id=number,
                result=f"第{number}页",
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
        elif key.startswith("monitors/"):
            route.fulfill(json=dict(poll_schedule=None, target_count=2))
        else:
            route.fulfill(json=data.get(key, {}))

    def write(control):
        control.click()
        wait_for_writes(page, pending)
        return pending.pop()

    def button(label):
        return page.get_by_role("button", name=label, exact=True).first

    def back_after_navigation():
        page.locator('nav a[href="/"]').first.click()
        expect(page).to_have_url(BASE + "/")
        page.go_back()

    page.route("**/*", serve)
    page.goto(BASE + "/bilibili/dynamic")
    search = page.get_by_role("searchbox").first
    search.fill("列表测试")
    enabled = page.locator("main button[aria-pressed]").filter(has_text="已启用").first
    enabled.click()
    expect(page.locator("tbody tr")).to_have_count(40)
    page.evaluate("window.scrollTo(0,750)")
    page.wait_for_function("window.scrollY===750")
    back_after_navigation()
    expect(search).to_have_value("列表测试")
    expect(enabled).to_have_attribute("aria-pressed", "true")
    expect(page.locator("tbody tr")).to_have_count(40)
    page.wait_for_function("Math.abs(window.scrollY-750)<4")
    page.locator("tbody tr").nth(11).get_by_role("button", name="详情").click()
    button("← 返回列表").click()
    page.wait_for_function("Math.abs(window.scrollY-750)<4")
    expect(search).to_have_value("列表测试")
    expect(enabled).to_have_attribute("aria-pressed", "true")
    page.reload()
    expect(search).to_have_value("")

    page.goto(BASE + "/ai-image/cache")
    button("下一页").click()
    expect(page.get_by_role("button", name="第2页")).to_be_visible()
    back_after_navigation()
    expect(page.get_by_role("button", name="第2页")).to_be_visible()
    assert pages[-1] == 2

    page.goto(BASE + "/system/commands")
    field = page.locator("#command-extra-prefixes")
    save = button("保存设置")
    expect(save).to_be_disabled()
    field.fill("临时前缀")
    expect(save).to_be_enabled()
    expect(save).to_be_in_viewport()
    first = write(save)
    expect(field).to_be_disabled()
    first.fulfill(status=422, json={"detail": "前缀模拟保存失败"})
    expect(page.locator("main [role=alert]")).to_contain_text("前缀模拟保存失败")
    expect(field).to_have_value("临时前缀")
    button("放弃修改").click()
    expect(field).to_have_value("!")
    expect(page.locator("main [role=alert]")).to_have_count(0)
    expect(save).to_be_disabled()

    page.goto(BASE + "/x/parser")
    rows = page.locator("tbody tr")
    first = rows.nth(0).get_by_role("switch")
    second = rows.nth(1).get_by_role("switch")
    request_a = write(first)
    expect(first).to_be_disabled()
    expect(rows.nth(0).get_by_role("status")).to_contain_text("保存中")
    request_b = write(second)
    request_b.fulfill(json=dict(item=dict(groups[1], enabled=True)))
    expect(rows.nth(1).get_by_role("status")).to_have_text("已保存")
    request_a.fulfill(status=409, json={"detail": "模拟冲突"})
    expect(rows.nth(0).get_by_role("status")).to_contain_text("保存失败")
    expect(first).not_to_be_checked()
    expect(second).to_be_checked()
    assert not pending and not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page(
            viewport=dict(width=1280, height=720),
            locale="zh-CN",
            service_workers="block",
        )
        page.set_default_timeout(5000)
        check_interactions(page)
        browser.close()
