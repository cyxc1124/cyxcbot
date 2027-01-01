"""Exercise selection, failed writes and slow detail reads on the built React pages."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, Route, expect, sync_playwright
from push_confirmation import DIST, message


def check_page(
    page: Page,
    action: str,
    *,
    opened: bool = False,
    fail: bool = False,
    skip_uncertain: bool = False,
    refresh: bool = False,
    auto_refresh: bool = False,
    filtered: bool = False,
    switch: bool = False,
):
    records = action == "retry"
    ignore = action == "ignore"
    confirm = "确认忽略" if ignore else "确认放行"
    bulk = "忽略选中" if ignore else "批量放行"
    items = [message(201, 2), message(202)]
    # A is in an older batch for 201, and pending for 202. Only B is pending for 201.
    first = items[0]
    owned = first["targets"][0]
    first["targets"].append(dict(owned, target_id="10002", id=2))
    owned.update(id=1, owner_batch_id=7, status="sending")
    first["target_counts"].update(total=2, sending=1)
    if fail and not ignore:
        first["targets"][1]["status"] = "uncertain"
        first["target_counts"].update(pending=0, uncertain=1)
    batch = dict(
        id=7, status="running", completed_items=0, failed_items=0, aborted_items=0
    )
    writes = []
    details = []
    held_settings = []
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            route.fulfill(
                path=DIST / (path[1:] if path.startswith("/assets/") else "index.html")
            )
            return
        endpoint = path.removeprefix("/api/v1/")
        if route.request.method == "POST":
            writes.append((endpoint, route.request.post_data_json))
            if fail:
                route.fulfill(status=503, json={})
            else:
                route.fulfill(json=dict(results=[], accepted_ids=[], ignored_ids=[]))
            return
        if endpoint == "push/settings" and fail and writes:
            # Keep the post-write refresh pending through the assertions.
            held_settings.append(route)
            return
        if endpoint.startswith("push/queue/"):
            details.append(route)
            return
        history = [
            dict(i, queue_item_id=i["id"], can_re_release=True, outcome="failed")
            for i in items
        ]
        if filtered:
            # The other admin's new record falls outside the selected outcome.
            history[0]["queue_item_version"] = 3 if details else 2
        elif auto_refresh and details:
            history[0].update(can_re_release=False, queue_item_status="completed")
            history.insert(0, dict(history[0], id=203, outcome="success"))
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": dict(username="review", is_admin=True),
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/queue": dict(items=items, total=2, pending_total=2),
            "push/records": dict(items=history, total=len(history)),
            "push/summary": dict(pending_count=2),
            "push/settings": dict(push_target_interval_seconds=15),
            "push/batches": dict(items=[] if fail else [batch]),
        }
        route.fulfill(json=data.get(endpoint, {}))

    page.route("**/*", serve)
    page.clock.install()
    page.goto("http://push.test/push/" + ("records" if records else "queue"))
    dialog = page.get_by_role("dialog")
    if records:
        retry = page.get_by_role("button", name="再次放行", exact=True)
        with page.expect_request("**/push/queue/201"):
            retry.first.click()
        expect(page.get_by_role("button", name="读取中…")).to_be_disabled()
        expect(retry.last).to_be_enabled()
        assert len(details) == 1
        if switch:
            # The second selection supersedes the pending first read.
            with page.expect_request("**/push/queue/202"):
                retry.last.click()
            expect(page.get_by_role("button", name="读取中…")).to_be_disabled()
            details[1].fulfill(json=items[1])
            expect(dialog).to_contain_text("消息 202")
            details[0].fulfill(json=first)
            page.wait_for_load_state("networkidle", timeout=4000)
            expect(dialog).to_contain_text("消息 202")
            expect(dialog).not_to_contain_text("消息 201")
            assert not writes and not errors
            page.unroute_all(behavior="wait")
            page.close()
            return
        if refresh or auto_refresh:
            if auto_refresh:
                with page.expect_response("**/push/records?*"):
                    page.clock.fast_forward(2200)
                expect(page.locator("article")).to_have_count(2 if filtered else 3)
            else:
                page.get_by_text("刷新记录", exact=True).click()
            expect(retry.first).to_be_enabled()
            details[0].fulfill(json=first)
            with page.expect_request("**/push/queue/202"):
                retry.last.click()
            details[1].fulfill(json=items[1])
            expect(dialog).to_contain_text("消息 202")
            assert not writes and not errors
            page.wait_for_load_state("networkidle", timeout=4000)
            page.unroute_all(behavior="wait")
            page.close()
            return
        details[0].fulfill(json=first)
        expect(dialog).to_contain_text("消息 201")
    else:
        page.get_by_label("全选本页").check()
        if refresh:
            items.pop(0)
            page.clock.fast_forward(2200)
            expect(
                page.get_by_text("已不在当前页，已取消勾选", exact=False)
            ).to_be_visible()
            expect(page.get_by_label("选择消息 作者 202")).to_be_checked()
            page.get_by_text(f"{bulk} (1)", exact=True).click()
            dialog.get_by_text(confirm, exact=True).click()
            expect(dialog).not_to_be_visible()
            assert len(writes) == 1 and not errors
            assert writes[0][1]["items"] == [dict(id=202, version=1)]
            page.wait_for_load_state("networkidle", timeout=4000)
            page.unroute_all(behavior="wait")
            page.close()
            return
        if opened or fail:
            page.get_by_text(f"{bulk} (2)", exact=True).click()
        if not fail:
            first.update(version=3)
            first["target_counts"].update(sending=0, pending=2)
            owned.update(owner_batch_id=None, status="pending")
            page.clock.fast_forward(2200)
            expect(
                page.get_by_text("请核对目标后重新勾选", exact=False)
            ).to_be_attached()
            if not opened:
                changed = page.get_by_label("选择消息 作者 201")
                expect(changed).not_to_be_checked()
                expect(page.get_by_label("选择消息 作者 202")).to_be_checked()
                page.get_by_text(f"{bulk} (1)", exact=True).click()
        count = 2 if opened or fail else 1
        expect(dialog).to_contain_text(f"{count} 个群或好友，共 {count} 次待投递")

    submit = dialog.get_by_text(confirm, exact=True)
    if fail:
        for attempt in range(2):
            if not ignore:
                checkbox = dialog.get_by_role("checkbox")
                if not records and (not attempt or skip_uncertain):
                    # The mixed batch can still deliver 202 while leaving 201 for review.
                    expect(submit).to_be_enabled()
                    expect(dialog).to_contain_text("本次不发")
                else:
                    expect(submit).to_be_disabled()
                if attempt and skip_uncertain:
                    expect(checkbox).to_have_count(0)
                    expect(dialog).to_contain_text("重试时仍会跳过")
                else:
                    expect(checkbox).not_to_be_checked()
                    if not skip_uncertain:
                        checkbox.check()
                        expect(submit).to_be_enabled()
            submit.click()
            expect(dialog.get_by_role("alert")).to_contain_text("后端服务暂不可用")
            expect(dialog.get_by_text("取消", exact=True)).to_be_enabled()
            expect(dialog).to_contain_text("消息 #201")
            if not records:
                expect(dialog).to_contain_text("消息 #202")
        assert len(writes) == 2 and writes[0] == writes[1]
        if ignore:
            dialog.get_by_text("取消", exact=True).click()
        else:
            assert writes[0][1]["allow_uncertain"] is not skip_uncertain
            page.keyboard.press("Escape")
    else:
        submit.click()
    expect(dialog).not_to_be_visible()
    expected = [dict(id=201, version=2), dict(id=202, version=1)]
    if records:
        expected = expected[:1]
    elif not opened and not fail:
        expected = expected[1:]
    assert writes[0][0] == "push/queue/" + ("ignore" if ignore else "release")
    assert writes[0][1]["items"] == expected
    if not opened and not fail:
        page.get_by_label("全选本页").check()
        page.get_by_text(f"{bulk} (2)", exact=True).click()
        expect(dialog).to_contain_text("2 个群或好友，共 3 次待投递")
    assert not errors, errors
    for route in held_settings:
        route.abort()
    page.unroute_all(behavior="wait")
    page.close()


def check_stalled_write(
    page: Page,
    action: str,
    *,
    interval_conflict=False,
    reload=False,
    switch_admin=False,
    late_ack=False,
):
    """Leave a pending POST, abort independently and replay only the original body."""
    records = action == "retry"
    ignore = action == "ignore"
    admin = dict(id=1, username="review", is_admin=True)
    original = message(201, 2)
    if reload and not ignore:
        # The detail API includes explicit nulls, even for intact media.
        original.update(
            media_status="available", media_note=None, release_blocked_reason=None
        )
    original["targets"][0].update(id=1, status="uncertain")
    initial = [original]
    if reload and not records:
        # Preserve nonascending order even when the first message has since disappeared.
        initial.insert(0, message(203, 5))
        initial[0]["targets"][0]["id"] = 2
    batch = dict(
        id=7,
        status="running",
        total_items=1,
        completed_items=0,
        failed_items=0,
        aborted_items=0,
    )
    writes = []
    held = []
    aborts = []
    acknowledged = False
    expired = False
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if not path.startswith("/api/v1/"):
            route.fulfill(
                path=DIST / (path[1:] if path.startswith("/assets/") else "index.html")
            )
            return
        endpoint = path.removeprefix("/api/v1/")
        nonlocal expired
        if endpoint == "auth/me" and expired:
            route.fulfill(status=401, json={})
            return
        if endpoint == "auth/login":
            expired = False
            route.fulfill(json={})
            return
        if endpoint == "push/batches/7/abort":
            aborts.append(endpoint)
            batch.update(status="aborted", aborted_items=1)
            route.fulfill(json=dict(batch=batch, pending_count=1))
            return
        if route.request.method == "POST":
            writes.append((endpoint, route.request.post_data_json))
            if len(writes) == 1:
                held.append(route)
                return
            if interval_conflict:
                route.fulfill(
                    status=409,
                    json=dict(
                        code="push_interval_conflict",
                        detail="该命令最初被拒绝时的间隔为 25 秒",
                    ),
                )
            elif ignore:
                route.fulfill(json=dict(results=[], ignored_ids=[201]))
            elif records:
                route.fulfill(json=dict(results=[], accepted_ids=[]))
            else:
                route.fulfill(json=dict(results=[], accepted_ids=[201], batch=batch))
            return
        # A release was accepted, an ignore coincides with another batch,
        # and a record retry has not reached the server at all.
        running = (ignore or writes) and not records and batch["status"] == "running"
        # The same item may return with a new version while its command is pending.
        visible = (
            [dict(original, version=3, summary="更新后的摘要"), message(202)]
            if writes
            else initial
        )
        if late_ack:
            # Keep the count stable and the queue idle to exclude polling and
            # summary mismatches as alternative reasons for a fresh list.
            running = False
            visible = [message(202)] if acknowledged else initial
        data = {
            "setup/status": dict(initialized=True),
            "auth/me": admin,
            "connections/bots": dict(
                qq=dict(connected=True), official_qq=dict(connected=False)
            ),
            "push/queue": dict(
                items=visible,
                total=len(visible),
                pending_total=len(visible),
            ),
            "push/queue/201": original,
            "push/records": dict(
                items=[
                    dict(
                        original,
                        id=901,
                        queue_item_id=201,
                        can_re_release=True,
                        outcome="failed",
                    )
                ],
                total=1,
            ),
            "push/summary": dict(pending_count=1),
            "push/settings": dict(push_target_interval_seconds=3 if writes else 15),
            "push/batches": dict(items=[batch] if running else []),
        }
        route.fulfill(json=data.get(endpoint, {}))

    def leave_push() -> None:
        system = page.get_by_role("button", name="系统", exact=True)
        if system.get_attribute("aria-expanded") != "true":
            system.click()
        page.locator('nav a[href="/about"]').click()
        expect(page.get_by_role("heading", name="关于机器草")).to_be_visible()

    page.route("**/*", serve)
    page.clock.install()
    page.goto("http://push.test/push/" + ("records" if records else "queue"))
    expect(page.locator("article").filter(has_text="消息 201")).to_contain_text(
        "消息 #201"
    )
    dialog = page.get_by_role("dialog")
    title = "忽略" if ignore else "放行"
    confirm = dialog.get_by_text("确认" + title, exact=True)
    if len(initial) > 1:
        page.get_by_label("全选本页").check()
        bulk = "忽略选中" if ignore else "批量放行"
        page.get_by_text(f"{bulk} (2)", exact=True).click()
    else:
        page.get_by_text("再次放行" if records else title, exact=True).click()
    if not ignore:
        dialog.get_by_role("checkbox").check()
    with page.expect_request("**/push/queue/" + ("ignore" if ignore else "release")):
        confirm.click()
    expect(dialog.get_by_text("返回列表", exact=True)).to_be_enabled()
    if not ignore:
        expect(dialog.get_by_role("checkbox")).to_be_checked()
        expect(dialog.get_by_role("checkbox")).to_be_disabled()
    if ignore:
        page.keyboard.press("Escape")
    else:
        dialog.get_by_text("返回列表", exact=True).click()
    expect(dialog).to_have_count(0)
    if late_ack:
        leave_push()
        with page.expect_response("**/push/queue?*"):
            page.go_back()
        old = page.locator("article").filter(has_text="消息 #201")
        expect(old.get_by_role("button", name="保留", exact=True)).to_be_disabled()
        acknowledged = True
        with page.expect_response("**/push/queue?*", timeout=4000):
            held[0].fulfill(json=dict(results=[], ignored_ids=[201]))
        expect(page.locator("article")).to_contain_text("消息 #202")
        expect(old).to_have_count(0)
        assert len(writes) == 1 and not errors
        page.close()
        return
    abort = page.get_by_text("中止批次", exact=True)
    row = page.locator("article").filter(has_text="更新后的摘要")
    keep = row.get_by_role("button", name="保留", exact=True)
    if not records:
        expect(keep).to_be_disabled()
        expect(row).to_contain_text("更改勾选不会撤销请求")
        other = page.locator("article").filter(has_text="消息 202")
        expect(other.get_by_role("button", name="保留", exact=True)).to_be_enabled()
        row.get_by_role("checkbox").check()
        row.get_by_role("checkbox").uncheck()
        with page.expect_response("**/push/batches/7/abort"):
            abort.click()
        expect(abort).to_have_count(0)
        assert len(aborts) == 1
    assert len(writes) == 1 and held
    page.clock.fast_forward(8100)
    review = page.get_by_text("核对原命令并重试", exact=True)
    expect(review).to_be_visible()
    if not records:
        expect(keep).to_be_disabled()
    page.locator(
        'a[href="/push/' + ("queue" if records else "records") + '"]'
    ).first.click()
    page.get_by_text("刷新列表" if records else "刷新记录", exact=True).wait_for()
    if records:
        expect(keep).to_be_disabled()
    if reload:
        # Leave the push route entirely before testing a full document reload.
        leave_push()
        expect(review).to_have_count(0)
        page.go_back()
        expect(review).to_be_visible()
        assert len(writes) == 1
        if switch_admin:
            admin.update(id=2, username="other")
        if ignore:
            # An expired cookie requires a new login, not an explicit logout.
            expired = True
            return_url = page.url
            page.goto("http://push.test/login")
            page.locator("#username").fill(admin["username"])
            page.locator("#password").fill("test-password")
            page.get_by_role("button", name="登录", exact=True).click()
            page.wait_for_url("http://push.test/")
            page.goto(return_url)
        else:
            page.reload()
        page.get_by_text("刷新列表" if records else "刷新记录", exact=True).wait_for()
        if switch_admin:
            expect(review).to_have_count(0)
            admin.update(id=1, username="review")
            page.reload()
            page.get_by_text("刷新记录", exact=True).wait_for()
            expect(review).to_have_count(0)
            assert len(writes) == 1 and not errors
            page.close()
            return
        expect(review).to_be_visible()
        expect(dialog).to_have_count(0)
    review.click()
    assert len(writes) == 1
    expect(dialog).to_contain_text("消息 #201")
    if not reload:
        expect(dialog).to_contain_text("消息 201")
    elif not records:
        expect(dialog).to_contain_text("消息 #203")
    expect(dialog).not_to_contain_text("更新后的摘要")
    expect(dialog).not_to_contain_text("消息 202")
    if not ignore:
        expect(dialog).to_contain_text("间隔为 15 秒")
        expect(confirm).to_be_disabled()
        expect(dialog.get_by_role("checkbox")).not_to_be_checked()
        dialog.get_by_role("checkbox").check()
    confirm.click()
    expect(dialog).to_have_count(0)
    expect(review).to_have_count(0)
    if interval_conflict:
        expect(page.get_by_text("原放行请求已拒绝", exact=False)).to_be_visible()
        expect(page.get_by_text("25 秒", exact=False)).to_have_count(0)
    assert len(writes) == 2 and writes[0] == writes[1]
    endpoint, body = writes[0]
    assert endpoint == "push/queue/" + ("ignore" if ignore else "release")
    assert body["command_id"] and body["items"] == [
        dict(id=item["id"], version=item["version"]) for item in initial
    ]
    if ignore:
        assert body["reason"] == ""
    else:
        assert body["allow_uncertain"] is True and body["at_all"] is False
        assert body["expected_interval_seconds"] == 15
    if reload:
        page.reload()
        page.get_by_text("刷新列表" if records else "刷新记录", exact=True).wait_for()
        expect(review).to_have_count(0)
        assert len(writes) == 2
    else:
        held[0].fulfill(
            json=dict(
                results=[], accepted_ids=[201], batch=dict(batch, status="running")
            )
        )
    page.wait_for_load_state("networkidle", timeout=4000)
    expect(abort).to_have_count(0)
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        for action in ["release", "ignore"]:
            for opened in [False, True]:
                check_page(browser.new_page(), action, opened=opened)
        for action in ["release", "ignore", "retry"]:
            check_stalled_write(browser.new_page(), action)
            check_stalled_write(browser.new_page(), action, reload=True)
            check_page(browser.new_page(), action, fail=True)
            check_page(browser.new_page(), action, refresh=True)
        check_stalled_write(
            browser.new_page(), "release", reload=True, switch_admin=True
        )
        check_stalled_write(browser.new_page(), "ignore", late_ack=True)
        check_page(browser.new_page(), "release", fail=True, skip_uncertain=True)
        check_stalled_write(browser.new_page(), "retry", interval_conflict=True)
        check_page(browser.new_page(), "retry", switch=True)
        check_page(browser.new_page(), "retry", auto_refresh=True)
        check_page(browser.new_page(), "retry", auto_refresh=True, filtered=True)
        browser.close()
