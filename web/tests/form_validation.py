"""Check inline validation in the built Web Admin using only simulated API responses."""

from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"


def check_forms(page: Page) -> None:
    writes = []
    proxy = dict(
        id="demo",
        name="测试代理",
        scheme="http",
        host="example.org",
        port=8080,
        username="",
        password_configured=False,
    )

    def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)
            return
        if route.request.method != "GET":
            writes.append(path)
            route.fulfill(status=422, json={"detail": "模拟提交"})
            return
        if path == "/api/v1/auth/me" and page.url.endswith("/login"):
            route.fulfill(status=401, json={})
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="tester", is_admin=True),
            "connections/bots": dict(qq=dict(connected=True), official_qq={}),
            "settings": dict(proxies=[proxy]),
            "push/queue": dict(items=[], total=0),
        }
        route.fulfill(json=data.get(path.removeprefix("/api/v1/"), {}))

    page.route("**/*", serve)
    page.goto("http://form.test/login")
    username = page.locator("#username")
    password = page.locator("#password")
    username.press("Enter")
    expect(username).to_be_focused()
    expect(username).to_have_accessible_description("请填写用户名")
    expect(password).to_have_accessible_description("请填写密码")
    username.fill("tester")
    password.fill("abc")
    page.get_by_role("button", name="登录", exact=True).click()
    expect(password).to_be_focused()
    expect(password).to_have_accessible_description("请至少输入 8 个字符")
    assert not writes
    password.fill("example-only")
    expect(page.locator('[aria-invalid="true"]')).to_have_count(0)
    password.press("Enter")
    expect(page.get_by_text("模拟提交")).to_be_visible()
    assert writes == ["/api/v1/auth/login"]

    page.goto("http://form.test/system/proxies")
    page.get_by_role("button", name="测试代理").click()
    port = page.get_by_label("端口", exact=True)
    port.fill("65536")
    port.press("Enter")
    expect(port).to_have_accessible_description("请输入 1 到 65535 之间的整数")
    port.fill("12.5")
    expect(port).to_have_accessible_description("请输入整数")
    page.get_by_role("button", name="放弃修改").click()
    expect(port).to_have_value("8080")
    expect(port).not_to_have_attribute("aria-invalid", "true")

    page.goto("http://form.test/push/queue")
    start = page.locator("#push-start-time")
    start.press("2")
    page.get_by_role("button", name="筛选", exact=True).click()
    expect(start).to_have_accessible_description("请输入完整的日期和时间")
    page.get_by_role("button", name="重置", exact=True).click()
    expect(start).not_to_have_attribute("aria-invalid", "true")
    assert start.evaluate("field => field.validity.valid")
    assert writes == ["/api/v1/auth/login"]


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        check_forms(browser.new_page(locale="zh-CN"))
        browser.close()
