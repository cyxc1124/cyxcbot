"""Regression checks for Web Admin with delayed and partially failing mocked requests."""

from collections import Counter
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"
BASE = "http://admin.test"


def button(page: Page, label: str):
    return page.get_by_role("button", name=label, exact=True).first


def wait_for_writes(page: Page, pending: list[Route], count=1):
    # The request event can arrive before the route handler has queued the write.
    deadline = monotonic() + 5
    while len(pending) < count and monotonic() < deadline:
        page.wait_for_timeout(10)
    assert len(pending) == count


def check_admin(page: Page):
    proxy = dict(
        id="p",
        name="测试代理",
        scheme="http",
        host="before.invalid",
        port=7890,
        username="",
        password_configured=False,
    )
    model = dict(
        id="m",
        name="测试模型",
        api_type="openai",
        base_url="",
        model="demo",
        enabled=True,
        proxy_id="",
        api_key_configured=False,
    )
    settings = dict(
        proxies=[proxy],
        ai_image_vision_enabled=True,
        ai_image_vision_providers=[model],
        x_api_bearer=dict(configured=True),
        link_parser_shared_media_dir="/tmp/demo",
        command_prefixes=["/"],
        nonebot_superusers=[],
        status_check_allowed_qq=[],
    )
    data = {
        "setup/status": dict(initialized=True),
        "auth/me": dict(username="tester", is_admin=True),
        "connections/bots": dict(qq=dict(connected=True), official_qq={}),
        "push/summary": dict(pending_count=0, channels={}),
        "settings": settings,
        "private/friends": dict(friends=[]),
    }
    reads = Counter()
    fail = {"connections/status"}
    pending: list[Route] = []
    writes = []

    def serve(route: Route):
        url = urlsplit(route.request.url)
        if url.hostname != "admin.test":
            route.abort()
        elif not url.path.startswith("/api/v1/"):
            asset = (
                url.path.lstrip("/")
                if url.path.startswith("/assets/")
                else "index.html"
            )
            route.fulfill(path=DIST / asset)
        elif route.request.method != "GET":
            writes.append(url.path)
            pending.append(route)
        else:
            key = url.path.removeprefix("/api/v1/")
            reads[key] += 1
            if key in fail:
                route.fulfill(status=503, json={"detail": "模拟读取失败"})
            else:
                route.fulfill(json=data.get(key, {}))

    page.route("**/*", serve)

    def submit(label: str):
        button(page, label).click()
        wait_for_writes(page, pending)
        return pending.pop()

    # Probes may complete after the user edits the draft. Saves must lock the card.
    for entry, path, name, field, save, test, key, result in [
        (
            proxy,
            "/system/proxies",
            "测试代理",
            "host",
            "保存此代理",
            "测试连接",
            "proxies",
            dict(success=True, targets=[], message="模拟代理可达"),
        ),
        (
            model,
            "/ai-image/vision",
            "测试模型",
            "model",
            "保存此模型",
            "获取模型列表",
            "providers",
            dict(
                success=True,
                models=[dict(id="demo", vision=True)],
                message="模拟获取成功",
            ),
        ),
    ]:
        page.goto(BASE + path)
        title = page.get_by_role("button", name=name).first
        title.click()
        control = page.locator(f'input[id$="-{field}"]').first
        message = page.get_by_text(result["message"])
        late = submit(test)
        control.fill("first.invalid")
        late.fulfill(json=result)
        expect(button(page, test)).to_be_enabled()
        expect(message).to_have_count(0)
        submit(test).fulfill(json=result)
        expect(message).to_be_visible()
        if entry is model:
            select = page.get_by_label("从获取的模型中选择")
            expect(select).to_be_visible()
            page.locator('input[id$="-base-url"]').fill("https://example.invalid")
            expect(select).to_have_count(0)
            response = submit("测试响应")
            control.fill("another-model")
            response.fulfill(status=409, json={"detail": "旧模型错误"})
            expect(button(page, "测试响应")).to_be_enabled()
            expect(page.get_by_text("旧模型错误", exact=False)).to_have_count(0)
        else:
            control.fill("second.invalid")
        expect(message).to_have_count(0)
        value = control.input_value()
        first = submit(save)
        expect(control).to_be_disabled()
        first.fulfill(status=409, json={"detail": "模拟保存失败"})
        expect(control).to_be_editable()
        expect(control).to_have_value(value)
        saved = submit(save)
        expect(control).to_be_disabled()
        entry.update(saved.request.post_data_json)
        saved.fulfill(json={"id": entry["id"], key: [entry]})
        expect(control).not_to_be_visible()
        title.click()
        expect(control).to_have_value(value)

    page.goto(BASE + "/x/account")
    token = page.locator("#x-bearer")
    token.fill("draft-only")
    test = submit("测试已保存的 Token")
    assert test.request.post_data_json == {"username": "X"}
    test.fulfill(json=dict(success=True, message="模拟成功"))
    expect(button(page, "保存 Token")).to_be_enabled()
    expect(token).to_have_value("draft-only")

    fail.add("connections/bots")
    page.goto(BASE + "/system/advanced")
    directory = page.locator("#link_parser_shared_media_dir")
    expect(directory).to_be_editable()
    expect(directory).to_have_value("/tmp/demo")
    directory.fill("/tmp/changed")
    page.locator('summary[aria-label*="状态未知"]').click()
    fail.remove("connections/bots")
    n = reads["settings"]
    button(page, "立即重试").click()
    expect(page.locator('summary[aria-label*="OneBot 已连接"]')).to_be_visible()
    expect(directory).to_have_value("/tmp/changed")
    assert reads["settings"] == n and reads["connections/status"] == 0

    for path, kind, scope, roster, available in [
        ("groups", "group", "群组", "groups", "group_list_available"),
        ("friends", "user", "好友", "users", "friend_list_available"),
    ]:
        rows = [
            {
                f"{kind}_id": str(i),
                "group_name": f"群 {i}",
                "nickname": f"好友 {i}",
                "enabled": True,
                "customized": True,
                "editable": True,
                "source": "onebot",
            }
            for i in range(1001, 1004)
        ]
        data[roster] = {roster: rows}
        field = f"enabled_{kind}_ids"
        policy = {
            "onebot_list_status": "ok",
            available: True,
            roster: rows,
            "restrict": True,
            field: ["1001", "9999"],
        }
        data[
            "groups/message-policy" if path == "groups" else "private/message-policy"
        ] = policy
        page.goto(BASE + "/" + path)
        query = page.get_by_role("searchbox")
        query.fill("1002")
        expect(page.get_by_text(f"仅操作匹配的 1 个{scope}")).to_be_visible()
        expect(button(page, "全部启用")).to_have_count(0)
        add = submit("启用匹配项")
        result = add.request.post_data_json
        assert result["restrict"] and set(result[field]) == {"1001", "9999", "1002"}
        add.fulfill(json={**policy, **result})
        button(page, "关闭匹配项").click()
        expect(page.get_by_role("dialog")).to_contain_text(f"匹配的 1 个{scope}")
        remove = submit("确认关闭")
        assert remove.request.post_data_json == {
            "restrict": True,
            field: ["1001", "9999"],
        }
        remove.fulfill(json=policy)
        expect(page.get_by_role("dialog")).to_be_hidden()
        query.fill("missing")
        expect(button(page, "启用匹配项")).to_be_disabled()
        expect(button(page, "关闭匹配项")).to_be_disabled()
        query.clear()
        all_rows = submit("全部启用")
        assert all_rows.request.post_data_json == {"restrict": False, field: []}
        all_rows.fulfill(json={**policy, **all_rows.request.post_data_json})
        policy.update({available: False, "onebot_list_status": "incomplete"})
        page.goto(BASE + "/" + path)
        query.fill("1002")
        expect(button(page, "启用匹配项")).to_be_disabled()
        query.fill("1001")
        expect(button(page, "关闭匹配项")).to_be_disabled()

        key = f"rust-rcon/policies/{roster}"
        data[key] = {roster: rows, available: True}
        page.goto(BASE + "/rust/remote/" + path)
        button(page, "全部关闭").click()
        start = len(writes)
        # Collect all three requests before delivering a failure ahead of the successes.
        button(page, "确认关闭").click()
        wait_for_writes(page, pending, 3)
        batch = {route.request.url.rsplit("/", 1)[-1]: route for route in pending}
        pending.clear()
        batch["1002"].fulfill(status=409, json={"detail": "模拟保存失败"})
        if path == "friends":
            fail.add(key)
        for index in (0, 2):
            assert reads[key] == 1
            rows[index].update(enabled=False, customized=False)
            batch[str(1001 + index)].fulfill(json=dict(item=rows[index]))
        retry = button(page, "仅重试失败项（1）")
        expect(page.get_by_text("批量关闭成功 2 项，失败 1 项。")).to_be_visible()
        if key in fail:
            expect(page.get_by_text("权限列表刷新失败", exact=False)).to_be_visible()
            expect(page.get_by_role("switch", checked=True)).to_have_count(1)
            expect(retry).to_be_disabled()
            fail.remove(key)
            button(page, "重试").click()
        expect(retry).to_be_enabled()
        before_retry = 3 if path == "friends" else 2
        assert reads[key] == before_retry and len(writes) == start + 3
        expect(page.get_by_role("switch", checked=True)).to_have_count(1)
        retry.click()
        last = submit("确认关闭")
        assert last.request.url.endswith("/1002")
        rows[1].update(enabled=False, customized=False)
        last.fulfill(json=dict(item=rows[1]))
        expect(button(page, "全部启用")).to_be_enabled()
        expect(page.get_by_role("switch", checked=True)).to_have_count(0)
        expect(retry).to_have_count(0)
        assert reads[key] == before_retry + 1 and len(writes) == start + 4

    # Retrying a refresh must never resubmit a successful mutation.
    for kind, path, field in [
        ("dynamic", "/bilibili/dynamic", "uid"),
        ("live", "/bilibili/live", "room_id"),
        ("x", "/x/subscriptions", "username"),
    ]:
        status = "monitors/" + kind
        targets = kind + "-targets"
        data[status] = dict(poll_schedule=None, target_count=1)
        item = {
            field: "10001",
            "id": 1,
            "name": "示例",
            "enabled": True,
            "at_all": False,
            "group_ids": ["1001"],
            "user_ids": [],
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        data[targets] = [item]
        page.goto(BASE + path)
        expect(button(page, "编辑")).to_be_visible()
        # A status retry must keep the check receipt and must not send another POST.
        before_check = len(writes)
        check = submit("立即检查")
        assert check.request.url == f"{BASE}/api/v1/{status}/check"
        fail.add(status)
        receipt = f"{kind} 已检查 1 个目标"
        check.fulfill(json=dict(success=True, message=receipt))
        check_warning = page.get_by_role("alert").filter(
            has_text=f"检查结果「{receipt}」，监控状态刷新失败"
        )
        expect(check_warning).to_be_visible()
        fail.remove(status)
        check_warning.get_by_role("button", name="重试").click()
        expect(check_warning).to_be_hidden()
        assert len(writes) == before_check + 1 and reads[targets] == 1
        status_reads = reads[status]
        button(page, "编辑").click()
        control = page.locator("#subscription-target-id")
        control.fill("10002")
        start = len(writes)
        write = submit("保存")
        item.update(write.request.post_data_json)
        fail.add(status)
        write.fulfill(json=item)
        warning = page.get_by_role("alert").filter(
            has_text="订阅已更新，监控状态刷新失败"
        )
        expect(warning).to_be_visible()
        expect(control).to_be_hidden()
        expect(page.get_by_text("订阅已更新", exact=True)).to_have_count(0)
        fail.remove(status)
        warning.get_by_role("button", name="重试").click()
        expect(warning).to_be_hidden()
        assert reads[status] == status_reads + 2
        assert reads[targets] == 2 and len(writes) == start + 1
        button(page, "编辑").click()
        expect(control).to_have_value("10002")
        if kind == "dynamic":
            control.fill("10003")
            submit("保存").fulfill(status=409, json={"detail": "模拟版本冲突"})
            button(page, "保留当前草稿").click()
            expect(page.get_by_role("alert")).to_contain_text("已保留当前草稿")
            expect(control).to_have_value("10003")
            expect(button(page, "保存")).to_be_enabled()
            fail.add(targets)
            item.update(uid="10003", updated_at="2026-01-02T00:00:00Z")
            submit("保存").fulfill(json=item)
            alert = page.get_by_role("alert").filter(
                has_text="订阅已更新，订阅列表刷新失败"
            )
            expect(alert).to_be_visible()
            expect(control).to_be_hidden()
            fail.remove(targets)
            alert.get_by_role("button", name="重试").click()
            expect(alert).to_be_hidden()
            assert len(writes) == start + 3 and reads[targets] == 4
            button(page, "编辑").click()
            control.fill("10004")
            submit("保存").fulfill(status=409, json={"detail": "模拟版本冲突"})
            conflict = page.get_by_role("dialog", name="订阅版本冲突")
            expect(conflict.get_by_text("保留当前草稿")).to_be_focused()
            fail.add(targets)
            button(page, "重新加载").click()
            expect(conflict).to_contain_text("重新读取订阅失败")
            expect(control).to_have_value("10004")
            fail.remove(targets)
            item.update(created_at="2026-02-01T00:00:00Z")
            button(page, "重新加载").click()
            expect(conflict).to_contain_text("原订阅已删除或重建")
            expect(control).to_have_value("10004")
            item.update(created_at="2026-01-01T00:00:00Z")
            item.update(uid="10005", updated_at="2026-01-03T00:00:00Z")
            button(page, "重新加载").click()
            expect(control).to_have_value("10005")
            expect(button(page, "保存")).to_be_disabled()
            assert len(writes) == start + 4 and reads[targets] == 7
    assert not pending


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        page = browser.new_page(
            viewport={"width": 1280, "height": 720},
            locale="zh-CN",
            service_workers="block",
        )
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)
        check_admin(page)
        assert not errors, errors
        browser.close()
