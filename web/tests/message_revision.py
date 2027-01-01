"""Two open tabs must not undo a group or friend revocation."""

from urllib.parse import urlsplit

from admin_interactions import BASE, DIST, button
from playwright.sync_api import Browser, Route, expect, sync_playwright


def check_concurrent_edit(browser: Browser, groups: bool) -> None:
    path, endpoint, roster, kind, available = (
        ("groups", "groups/message-policy", "groups", "group", "group_list_available")
        if groups
        else (
            "friends",
            "private/message-policy",
            "users",
            "user",
            "friend_list_available",
        )
    )
    field = f"enabled_{kind}_ids"
    policy = {
        roster: [
            {f"{kind}_id": i, "group_name": i, "nickname": i, "source": "onebot"}
            for i in ("1001", "1002", "1003")
        ],
        field: ["1001", "1003"],
        available: True,
        "restrict": True,
        "revision": 7,
        "onebot_list_status": "ok",
    }
    data = {
        "setup/status": {"initialized": True},
        "auth/me": dict(id=1, username="tester", is_admin=True),
        "connections/bots": dict(qq=dict(connected=True), official_qq={}),
        "push/summary": dict(pending_count=0, channels={}),
        endpoint: policy,
    }
    writes = []
    reads = 0

    def serve(route: Route):
        nonlocal reads
        url = urlsplit(route.request.url)
        if url.hostname != urlsplit(BASE).hostname:
            route.abort()
            return
        if not url.path.startswith("/api/v1/"):
            asset = url.path.lstrip("/")
            route.fulfill(
                path=DIST / (asset if asset.startswith("assets/") else "index.html")
            )
            return
        key = url.path.removeprefix("/api/v1/")
        if key == endpoint:
            if route.request.method == "GET":
                reads += 1
            else:
                assert route.request.method == "PUT"
                body = route.request.post_data_json
                writes.append(body)
                if body["revision"] != policy["revision"]:
                    route.fulfill(
                        status=409, json={"detail": "消息权限已变更，请重新读取名单。"}
                    )
                    return
                policy[field] = body[field]
                policy["restrict"] = body["restrict"]
                policy["revision"] += 1
        route.fulfill(json=data.get(key, {}))

    context = browser.new_context()
    context.route("**/*", serve)
    first, second = context.new_page(), context.new_page()
    for page in (first, second):
        page.goto(f"{BASE}/{path}")
        expect(page.get_by_role("switch")).to_have_count(3)

    url = f"{BASE}/api/v1/{endpoint}"
    with first.expect_response(url):
        first.locator("tbody tr").filter(has_text="1001").get_by_role("switch").click()
    assert policy[field] == ["1003"] and policy["revision"] == 8
    query = second.get_by_role("searchbox")
    query.fill("1002")
    apply = button(second, "启用匹配项")
    apply.click()
    warning = second.get_by_role("alert").filter(has_text="消息权限已变更")
    expect(warning).to_be_visible()
    expect(apply).to_be_disabled()
    expect(second.get_by_role("switch")).not_to_be_checked()
    assert writes[1]["revision"] == 7 and "1001" in writes[1][field]
    assert policy[field] == ["1003"]

    warning.get_by_role("button", name="重试").click()
    expect(warning).to_be_hidden()
    expect(apply).to_be_enabled()
    assert reads == 3 and len(writes) == 2
    with second.expect_response(url):
        apply.click()
    expect(apply).to_be_disabled()
    assert writes[-1]["revision"] == 8
    assert set(policy[field]) == {"1002", "1003"} and policy["restrict"]
    query.clear()
    with second.expect_response(url):
        button(second, "全部启用").click()
    assert writes[-1]["revision"] == 9 and not policy["restrict"]
    context.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        for groups in (True, False):
            check_concurrent_edit(browser, groups)
        browser.close()
