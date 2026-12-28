"""Verify that a shared cookie cannot resolve a different admin's command."""

from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import Browser, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"
OWNER = "管理员 A+%"
TIMEOUT = "dynamic_online_push_timeout_minutes"


def check_switch(browser: Browser, notify: bool) -> None:
    context = browser.new_context()
    page = context.new_page()
    other = context.new_page()
    current = OWNER
    writes = []
    values = dict(
        push_target_interval_seconds=2,
        push_auto_rate_limit_enabled=True,
        dynamic_online_push_timeout_minutes=90,
    )
    settings = dict(
        values,
        push_effective=values,
        push_version=1,
        push_effective_version=1,
        push_synced=True,
    )

    def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if path == "/other":
            route.fulfill(content_type="text/html", body="other tab")
            return
        if not path.startswith("/api/v1/"):
            asset = path.lstrip("/") if path.startswith("/assets/") else "index.html"
            route.fulfill(path=DIST / asset)
            return
        endpoint = path.removeprefix("/api/v1/")
        if endpoint.startswith("push/"):
            assert route.request.headers["x-cyxcbot-expected-admin"] == quote(OWNER)
        if route.request.method != "GET":
            command = route.request.post_data_json
            writes.append(command)
            if current != OWNER:
                route.fulfill(
                    status=409,
                    headers={"X-Cyxcbot-Admin-Changed": "1"},
                    json=dict(detail="管理员身份已变更，请重新登录后核实原操作"),
                )
            elif endpoint == "push/settings":
                route.fulfill(status=504, json={})
            else:
                assert endpoint == "push/settings/commands/cancel"
                route.fulfill(
                    json=dict(
                        settings,
                        command_id=command["command_id"],
                        cancelled=True,
                        command_version=None,
                    )
                )
            return
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username=current, is_admin=True),
            "connections/bots": dict(qq=dict(connected=True), official_qq={}),
            "push/settings": settings,
        }
        route.fulfill(json=data.get(endpoint, {}))

    context.route("**/*", serve)
    page.goto("http://push.test/push/settings")
    other.goto("http://push.test/other")
    timeout = page.locator("#dynamic-online-timeout")
    timeout.fill("0")
    page.get_by_role("button", name="保存设置", exact=True).click()
    timeout.fill("90")
    cancel = page.get_by_role("button", name="撤销未执行")
    expect(cancel).to_be_enabled()
    current = "second"
    if notify:
        other.evaluate("localStorage.setItem('cyxcbot_auth_version', 'switch')")
    else:
        cancel.click()
    expect(page.get_by_text("本页操作已暂停")).to_be_visible()
    expect(cancel).not_to_be_visible()
    assert len(writes) == (1 if notify else 2)
    assert all(command == writes[0] for command in writes)
    assert writes[0][TIMEOUT] == 0
    assert page.evaluate(
        "name => !!sessionStorage.getItem('cyxcbot_push_settings_' + name)", OWNER
    )
    assert not page.evaluate("sessionStorage.getItem('cyxcbot_push_settings_second')")
    current = OWNER
    if notify:
        other.evaluate("localStorage.setItem('cyxcbot_auth_version', 'return')")
    else:
        page.get_by_role("button", name="核实登录身份").click()
    page.get_by_role("button", name="撤销").click()
    expect(page.get_by_text("已撤销上次请求")).to_be_visible()
    assert len(writes) == (2 if notify else 3) and writes[-1] == writes[0]
    context.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        for notify in (True, False):
            check_switch(browser, notify)
        browser.close()
