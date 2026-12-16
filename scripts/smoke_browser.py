"""Browser acceptance against a temporary database, or read-only navigation with --live."""

import argparse
import asyncio
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import Page, expect

from hub.local import ROOT
from scripts.browser_session import browser_session
from scripts.smoke_codex import rest
from scripts.smoke_update import serve
from tests.support import temporary_database

LIVE = "http://127.0.0.1:18765"


def sign_in(page: Page, token: str):
    page.locator("#access-token").fill(token)
    page.locator(".signin-form button[type=submit]").click()
    expect(page.locator(".rail-nav")).to_be_attached()


def check_navigation(page: Page):
    expect(page.locator(".dispatch-heading h1")).to_have_text("管理工作台")
    for width in (1440, 1024, 736, 390, 320):
        page.set_viewport_size({"width": width, "height": 850})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        if width == 736:
            expect(page.locator(".side-rail")).to_have_css("position", "fixed")
    page.locator(".rail-toggle").click()
    expect(page.locator(".rail-toggle")).to_have_attribute("aria-expanded", "true")
    page.locator('.section-link[href="#/skills"]').click()
    expect(page.locator(".page h1")).to_have_text("技能库")
    page.set_viewport_size({"width": 1024, "height": 850})
    if page.locator(".skill-name").count():
        page.locator(".skill-name").first.click()
        expect(page.locator('.page a[href="#/skills"]')).to_be_visible()
    page.locator('.section-link[href="#/versions"]').click()
    expect(page.locator(".page h1")).to_have_text("版本")
    if page.locator(".plan-row").count():
        page.locator(".plan-row").first.click()
        expect(page.locator(".tabs")).to_be_visible()
    page.locator('.section-link[href="#/"]').click()
    page.locator(".handoff-panel button.desk-all").click()
    page.locator(".load-panel button.desk-all").click()
    expect(page.locator(".handoff-panel")).to_be_visible()


def setting(page: Page, value: str):
    radio = page.locator(f'.appearance-dialog input[value="{value}"]')
    radio.locator("..").click()
    expect(radio).to_be_checked()


def check_work_views(page: Page):
    page.locator('.section-link[href="#/items"]').click()
    table = page.locator(".issue-table")
    expect(table.locator(".issue-subject")).to_have_count(2)
    page.get_by_role("button", name="我的工作", exact=True).click()
    expect(table.locator(".issue-subject")).to_have_count(1)
    page.get_by_role("button", name="阻塞", exact=True).click()
    page.locator(".head .seg").get_by_text("看板", exact=True).click()
    expect(page.locator(".board .ticket")).to_have_count(1)
    expect(page.locator(".board .ticket")).to_contain_text("联机日志")
    page.locator(".status-tabs").get_by_text("待审核", exact=True).click()
    expect(page.locator(".empty")).to_be_visible()
    page.get_by_text("清空筛选", exact=True).click()
    page.locator(".head .seg").get_by_text("表格", exact=True).click()
    expect(table.locator(".issue-subject")).to_have_count(2)
    page.get_by_role("searchbox", name="搜索工作项").fill("波次")
    expect(table.locator(".issue-subject")).to_have_count(1)
    page.get_by_text("清空筛选", exact=True).click()
    page.get_by_role("button", name="显示", exact=True).click()
    page.get_by_label("工作项排序").select_option("starts_on")
    page.get_by_label("列表分组").select_option("status")
    page.get_by_label("修订号", exact=True).check()
    expect(table.get_by_role("columnheader", name="修订号")).to_be_visible()
    expect(table.locator(".issue-group-toggle")).to_have_count(2)
    table.locator(".issue-group-toggle").first.click()
    expect(table.locator(".issue-subject:visible")).to_have_count(1)
    page.reload()
    expect(table.locator(".issue-group-toggle")).to_have_count(2)
    expect(table.get_by_role("columnheader", name="修订号")).to_be_visible()
    page.get_by_role("button", name="显示", exact=True).click()
    expect(page.get_by_label("工作项排序")).to_have_value("starts_on")
    for width in (736, 390, 320):
        page.set_viewport_size({"width": width, "height": 850})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    page.set_viewport_size({"width": 1024, "height": 850})


def check_delivery(page: Page, admin: str, worker: str):
    dialog = page.locator("dialog[open]")
    drawer = page.locator(".drawer")
    root = page.locator("html")
    page.locator(".settings-open").click()
    page.get_by_role("button", name="海蓝", exact=True).click()
    code = page.get_by_role("textbox", name="主色 HEX 值")
    code.fill("xx")
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_be_visible()
    code.fill("15917a")
    for value in ("strong", "dark", "compact", "icons", "off"):
        setting(page, value)
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(dialog).to_have_count(0)
    page.reload()
    expect(root).to_have_attribute("data-density", "compact")
    expect(root).to_have_attribute("data-palette", "color")
    expect(root).to_have_attribute("data-tint", "strong")
    expect(root).to_have_css("color-scheme", "dark")
    expect(page.locator(".side-rail")).to_have_css("width", "62px")
    page.locator(".settings-open").click()
    expect(code).to_have_value("#15917A")
    dialog.get_by_text("恢复默认", exact=True).click()
    dialog.get_by_text("取消", exact=True).click()
    expect(root).to_have_attribute("data-motion", "off")
    expect(root).to_have_attribute("data-palette", "color")
    page.locator('.section-link[href="#/"]').click()
    page.locator(".q-action.featured").first.click()
    expect(drawer).to_have_css("animation-name", "none")
    expect(drawer.locator(".review-flow")).to_contain_text("三波时间")
    expect(drawer.locator(".review-flow")).to_contain_text("首轮实测")
    drawer.get_by_text("退回修改", exact=True).click()
    dialog.locator("textarea").fill("补齐每波刷新时刻")
    dialog.locator("button[type=submit]").click()
    expect(drawer.locator(".return-note")).to_contain_text("补齐每波刷新时刻")
    drawer.locator(".drawer-dismiss").click()
    page.locator('.section-link[href="#/"]').click()
    page.locator(".rail-exit").click()
    sign_in(page, worker)
    expect(root).to_have_attribute("data-theme", "system")
    expect(root).to_have_attribute("data-palette", "mono")
    page.locator(".q-action").first.click()
    drawer.get_by_text("认领返工", exact=True).click()
    drawer.get_by_text("补充交付", exact=True).click()
    dialog.locator("textarea").first.fill("补交实测：00:08、00:18、00:30。")
    dialog.locator("button[type=submit]").click()
    expect(drawer.locator(".review-flow")).to_contain_text("00:30")
    expect(drawer.locator(".review-return")).to_have_count(0)
    drawer.locator(".drawer-dismiss").click()
    page.locator(".rail-exit").click()
    sign_in(page, admin)
    expect(root).to_have_attribute("data-theme", "dark")
    expect(root).to_have_attribute("data-palette", "color")
    page.locator(".q-action.featured").click()
    drawer.get_by_text("通过验收", exact=True).click()
    dialog.locator("button[type=submit]").click()
    expect(drawer.locator(".tag.ok").first).to_contain_text("已完成")
    drawer.locator(".drawer-dismiss").click()
    expect(page.locator(".handoff-row").first).to_contain_text("审核通过")
    page.locator('.section-link[href="#/versions"]').click()
    expect(page.locator(".plan-progress b").first).to_have_text("1")
    page.set_viewport_size({"width": 320, "height": 850})
    page.emulate_media(color_scheme="dark")
    page.locator(".settings-open").click()
    setting(page, "light")
    dialog.get_by_text("保存", exact=True).click()
    expect(dialog).to_have_count(0)
    expect(root).to_have_css("color-scheme", "light")
    page.locator(".settings-open").click()
    dialog.get_by_text("恢复默认", exact=True).click()
    dialog.get_by_text("保存", exact=True).click()
    expect(dialog).to_have_count(0)
    page.emulate_media(reduced_motion="reduce")
    page.locator(".settings-open").click()
    expect(code).to_have_value("#303030")
    expect(dialog).to_have_css("animation-name", "none")
    dialog.get_by_text("取消", exact=True).click()


def check_task_hierarchy(page: Page, origin: str, admin: str):
    version = rest(origin, admin, "POST", "/versions", {"label": "层级验收", "kind": "test"})["version"]
    flow = rest(origin, admin, "POST", "/pipelines", {"name": "层级验收流程", "steps": [{"name": "改表"}, {"name": "复核"}]})
    parent = rest(origin, admin, "POST", "/items", {"title": "调整攻击力", "version_id": version["id"], "pipeline": flow["id"]})
    first, second = parent["subitems"]
    leaf = rest(origin, admin, "POST", "/items", {"title": "核对变更记录", "parent_id": first["id"], "assignee": "qa-worker"})
    page.set_viewport_size({"width": 1024, "height": 850})
    page.goto(origin + "/#/versions/" + version["id"])
    page.get_by_role("button", name="表格", exact=True).click()
    table = page.locator(".issue-table")

    def row(item):
        return table.locator(f'tr[data-item-id="{item["id"]}"]')

    expect(table.locator(".issue-subject .linklike")).to_have_text(["调整攻击力", "改表", "核对变更记录", "复核"])
    expect(row(parent).locator(".child-count")).to_have_text("2 个子项")
    row(first).locator(".task-disclosure").press("Enter")
    expect(row(leaf)).to_be_hidden()
    row(parent).locator(".task-disclosure").click()
    expect(row(second)).to_be_hidden()
    row(parent).locator(".task-disclosure").click()
    expect(row(leaf)).to_be_hidden()
    expect(row(second)).to_be_visible()
    table.get_by_text("收起全部子项", exact=True).click()
    expect(table.locator("tr[data-item-id]:visible")).to_have_count(1)
    table.get_by_text("展开全部子项", exact=True).click()
    expect(row(leaf)).to_be_visible()

    page.locator('.section-link[href="#/items"]').click()
    page.get_by_role("searchbox", name="搜索工作项").fill("核对变更记录")
    expect(table.locator("tr[data-item-id]")).to_have_count(1)
    expect(row(leaf).locator(".task-parent-link")).to_contain_text(first["title"])
    row(leaf).locator(".task-parent-link").click()
    expect(page.locator(".drawer h1")).to_have_text(first["title"])
    page.locator(".drawer-dismiss").click()
    page.get_by_text("清空筛选", exact=True).click()
    page.get_by_role("button", name="显示", exact=True).click()
    page.get_by_label("列表分组").select_option("assignee")
    expect(row(first).locator(".child-count")).to_have_text("显示 0/1 个子项")
    expect(row(leaf).locator(".task-parent-link")).to_be_visible()
    page.get_by_label("列表分组").select_option("")
    expect(row(leaf).locator(".task-parent-link")).to_have_count(0)
    expect(row(first).locator(".task-disclosure")).to_be_visible()
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 850})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    return version, flow, parent, first


def check_workspace_tools(page: Page, origin: str, worker: str, version, flow, parent, child):
    page.set_viewport_size({"width": 1024, "height": 800})
    page.locator('.section-link[href="#/members"]').click()
    palette = page.locator(".palette")
    query = palette.locator("input")

    def find(term, title):
        page.keyboard.press("Control+k")
        expect(query).to_be_focused()
        query.fill(term)
        expect(palette.locator('.palette-row[aria-selected="true"]')).to_contain_text(title)
        query.press("Enter")

    page.keyboard.press("Control+k")
    query.fill(parent["id"].lower().replace("-", ""))
    query.press("Enter")
    drawer = page.locator(".drawer")
    expect(drawer.locator("h1")).to_have_text(parent["title"])
    drawer.get_by_label("留言", exact=True).fill("待核对的记录")
    next_item = drawer.get_by_text(child["title"]).first
    next_item.scroll_into_view_if_needed()
    position = drawer.evaluate("n=>n.scrollTop")
    next_item.click()
    expect(drawer.locator("h1")).to_have_text(child["title"])
    page.evaluate("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async v=>{window.copied=v}}})")
    drawer.get_by_role("button", name="复制工作项链接").click()
    page.wait_for_function("value=>window.copied===value", arg=origin + "/#/items/" + child["id"])
    page.keyboard.press("Alt+ArrowLeft")
    expect(drawer.locator("h1")).to_have_text(parent["title"])
    expect(drawer.get_by_label("留言", exact=True)).to_have_value("待核对的记录")
    assert abs(drawer.evaluate("n=>n.scrollTop") - position) <= 4
    page.keyboard.press("Escape")
    find(version["label"], version["label"])
    expect(page.locator(".page h1")).to_have_text(version["label"])
    find(flow["name"], flow["name"])
    page.wait_for_url("**/#/pipelines/" + flow["id"])

    page.locator('.section-link[href="#/items"]').click()
    search = page.get_by_role("searchbox", name="搜索工作项")
    search.fill(parent["title"])
    table = page.locator(".issue-table")
    disclosure = table.locator(f'tr[data-item-id="{parent["id"]}"] .task-disclosure')
    expect(table.locator("tbody tr[data-item-id]")).to_have_count(3)
    disclosure.click()
    expect(disclosure).to_have_attribute("aria-expanded", "false")
    disclosure.click()

    saved = page.locator(".saved-views-dialog")
    page.get_by_role("button", name="常用视图", exact=True).click()
    saved.get_by_label("视图名称").fill("配置跟进")
    saved.get_by_text("保存当前视图", exact=True).click()
    expect(saved.locator(".saved-open")).to_contain_text("配置跟进")
    saved.get_by_text("关闭", exact=True).click()
    page.get_by_text("清空筛选", exact=True).click()
    page.locator(".head .seg").get_by_text("看板", exact=True).click()
    page.reload()
    page.locator(".board").wait_for()
    page.get_by_role("button", name="常用视图", exact=True).click()
    saved.get_by_role("button", name="移除 配置跟进").click()
    expect(saved.locator(".saved-open")).to_have_count(0)
    saved.get_by_text("撤销", exact=True).click()
    saved.locator(".saved-open").click()
    expect(search).to_have_value(parent["title"])
    expect(table.locator("tbody tr[data-item-id]")).to_have_count(3)
    expect(table.get_by_role("columnheader", name="修订号")).to_be_visible()

    page.locator(".rail-exit").click()
    sign_in(page, worker)
    page.get_by_role("button", name="常用视图", exact=True).click()
    expect(saved.locator(".saved-open")).to_have_count(0)
    saved.get_by_text("关闭", exact=True).click()
    page.keyboard.press("Control+k")
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 640})
        assert palette.evaluate("n=>n.scrollWidth<=n.clientWidth")
    query.press("Escape")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.goto(origin + "/#/items?q=波次验证&status=all")
    expect(page.get_by_role("searchbox", name="搜索工作项")).to_have_value("波次验证")
    expect(page.locator(".issue-table tbody")).to_contain_text("已完成")


def run_browser(origin: str, admin: str, worker: str | None = None):
    with browser_session() as context:
        page = context.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin)
        sign_in(page, admin)
        check_navigation(page)
        if worker:
            check_work_views(page)
            check_delivery(page, admin, worker)
            hierarchy = check_task_hierarchy(page, origin, admin)
            check_workspace_tools(page, origin, worker, *hierarchy)
        else:
            page.locator(".settings-open").click()
            setting(page, "dark")
            page.get_by_role("button", name="取消", exact=True).click()
        assert not errors, errors


def exercise_fixture(origin: str, admin: str):
    rest(origin, admin, "POST", "/members", {"id": "qa-worker", "role": "member"})
    worker = rest(origin, admin, "POST", "/members/qa-worker/tokens", {})["token"]
    version = rest(origin, admin, "POST", "/versions", {"label": "UI 验收", "kind": "test"})["version"]
    task = rest(origin, admin, "POST", "/items", {
        "title": "波次验证", "version_id": version["id"], "assignee": "qa-worker",
        "skills": ["wave-check"], "acceptance": "三波时间可核对",
    })
    path = "/items/" + task["id"]
    rest(origin, worker, "POST", path + "/claim", {})
    rest(origin, worker, "POST", path + "/submit", {"summary": "首轮实测"})
    other = rest(origin, admin, "POST", "/items", {"title": "联机日志", "version_id": version["id"]})
    other_path = "/items/" + other["id"]
    rest(origin, admin, "POST", other_path + "/claim", {})
    rest(origin, admin, "POST", other_path + "/progress", {"blocker": "等待日志"})
    run_browser(origin, admin, worker)


async def fixture():
    token = secrets.token_urlsafe(32)
    with TemporaryDirectory() as folder:
        skill = Path(folder, "wave-check")
        skill.mkdir()
        (skill / "SKILL.md").write_text("# 波次核验", encoding="utf-8")
        settings = {"AIPM_TOKEN": token, "AIPM_ACTOR": "qa-manager", "AIPM_SKILLS_DIR": folder, "AIPM_SVN_DEV": ""}
        with patch.dict(os.environ, settings), temporary_database():
            async with serve([]) as origin:
                await asyncio.to_thread(exercise_fixture, origin, token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="read-only smoke check on the local running platform")
    if parser.parse_args().live:
        run_browser(LIVE, (ROOT / ".local/token").read_text(encoding="ascii").strip())
    else:
        asyncio.run(fixture())
    print("Browser checks passed.")
