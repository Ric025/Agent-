"""真实前端斜杠列表与临时本机服务。没有外部模型或真实工作区。"""
import importlib.util
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from helpers import ApiCase


@unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
class CommandMenu(ApiCase):
    def setUp(self):
        super().setUp()
        from playwright.sync_api import sync_playwright, expect
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        if not Path(pw.chromium.executable_path).is_file():
            self.skipTest("没有已安装的 Chromium")
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.expect = expect
        self.page = page = browser.new_context(viewport={"width": 1300, "height": 890}).new_page()
        page.set_default_timeout(6000)
        self.errors = []
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.posts = []
        host = urlsplit(self.srv.url()).netloc

        def gate(route):
            req = route.request
            url = urlsplit(req.url)
            if url.netloc != host:
                self.errors.append(url.hostname)
                return route.abort()
            if req.method == "POST":
                self.posts.append(url.path)
            return route.continue_()
        page.route("**/*", gate)
        self.menu = page.locator("#slash-menu")
        self.field = page.locator("#home-input")

    def visit(self, mode="cariai"):
        self.page.goto(self.srv.url() + "#/" + mode + "/new")
        self.expect(self.field).to_be_visible()

    def selected(self):
        row = self.menu.locator('.slash-item[aria-selected="true"]')
        self.expect(row).to_have_count(1)
        self.expect(self.field).to_be_focused()
        self.assertEqual(self.field.get_attribute("aria-activedescendant"), row.get_attribute("id"))
        return row

    def no_send(self):
        self.assertEqual(self.errors, [])
        self.assertFalse(self.e.mock.calls)
        self.assertFalse([path for path in self.posts if path != "/api/settings"], self.posts)

    def test_hover_arrows_back_exact_filter_and_only_explicit_choice_writes_settings(self):
        self.visit()
        field, expect = self.field, self.expect
        field.fill("/mo")
        mode = self.menu.locator('[data-command="mode"]')
        model = self.menu.locator('[data-command="model"]')
        expect(mode.locator(".slash-next")).to_be_visible()
        model.hover()
        expect(self.selected()).to_contain_text("/模型")
        field.press("ArrowRight")
        expect(field).to_have_value("/mo")
        mode.hover()
        expect(self.selected()).to_contain_text("/批准")
        field.press("ArrowRight")
        expect(field).to_have_value("/批准 ")
        expect(self.menu.locator(".slash-back")).to_be_visible()
        expect(self.selected()).to_contain_text("自动")
        field.press("ArrowDown")
        expect(self.selected()).to_contain_text("全放行")
        field.press("ArrowLeft")
        expect(field).to_have_value("/mo")
        expect(self.selected()).to_contain_text("/批准")
        field.press("Enter")
        field.press("Escape")
        expect(field).to_have_value("/mo")
        expect(self.selected()).to_contain_text("/批准")
        mode.click()
        self.menu.locator(".slash-back").click()
        expect(field).to_have_value("/mo")
        self.assertFalse(self.posts)
        mode.click()
        self.menu.locator(".slash-opt").filter(has_text="每步都问").click()
        expect(self.page.locator("#home-mode")).to_contain_text("每步都问")
        self.assertEqual(self.e.cfg.get("approval_mode"), "manual")
        expect(self.menu).to_be_hidden()
        self.assertEqual(self.posts, ["/api/settings"])
        self.no_send()

    def test_locked_approval_describes_policy_even_with_a_typed_argument(self):
        cfg = self.e.cfg
        original = Path(cfg.path).read_bytes()
        cfg.set_overlay({"locked": {("approval_mode",): "manual"}})
        self.addCleanup(cfg.set_overlay, None)
        for mode in ("cariai", "hspace"):
            self.visit(mode)
            self.expect(self.page.locator("#home-mode")).to_contain_text("每步都问")
            for query in ("/approval full", "/批准 自动", "/mode manual"):
                with self.subTest(mode=mode, query=query):
                    self.field.fill(query)
                    self.expect(self.menu).to_contain_text("公司统一设置为「每步都问」", timeout=1200)
                    self.expect(self.menu.locator(".slash-opt")).to_have_count(0)
                    self.field.press("Enter")
                    self.expect(self.menu).to_be_hidden()
                    self.assertEqual(cfg.get("approval_mode"), "manual")
        self.no_send()
        self.assertEqual(self.posts, [])
        self.assertEqual(Path(cfg.path).read_bytes(), original)

    def test_theme_tab_completes_enter_applies_escape_preserves_draft(self):
        self.visit("hspace")
        field, expect = self.field, self.expect
        field.fill("下一段要修改\n保留我的草稿")
        self.page.locator("#home-plus").click()
        self.page.locator("#plus-menu").get_by_text("指令…", exact=True).click()
        expect(field).to_have_value("/")
        self.menu.locator('[data-command="theme"]').click()
        field.press("Escape")
        expect(self.selected()).to_contain_text("/主题")
        field.press("Escape")
        expect(self.menu).to_be_hidden()
        expect(field).to_have_value("下一段要修改\n保留我的草稿")
        field.fill("／zhuti")
        field.press("Tab")
        expect(field).to_have_value("/主题 ")
        field.press("ArrowDown")
        field.press("Tab")
        expect(field).to_have_value("/主题 素白")
        self.assertEqual(self.page.evaluate("CATheme.pref()"), "auto")
        field.press("Enter")
        expect(self.page.locator("html")).to_have_attribute("data-theme-pref", "plain")
        field.fill("/theme 墨")
        field.press("ArrowLeft")
        self.assertEqual(field.evaluate("e=>e.selectionStart"), len("/theme 墨") - 1)
        field.press("Escape")
        expect(field).to_have_value("/theme 墨")
        expect(self.menu).to_be_hidden()
        self.no_send()

    def test_navigation_ime_fallback_and_at_are_separate_in_both_spaces(self):
        (Path(self.e.root) / "差旅测试.csv").write_text("项目,示例\n甲,01", encoding="utf-8")
        for mode in ("cariai", "hspace"):
            with self.subTest(mode=mode):
                self.visit(mode)
                field, menu, expect = self.field, self.menu, self.expect
                field.fill("/")
                expect(menu).to_be_visible()
                expected = 1 if mode == "hspace" else 0
                expect(menu.locator('[data-command="deep"]')).to_have_count(expected)
                expect(menu.get_by_text("/文件", exact=True)).to_have_count(0)
                expect(menu.locator('[data-command="folder"]')).to_contain_text("打开文件夹")
                expect(menu.locator('[data-command="file"]')).to_contain_text("上传附件")
                self.assertTrue(menu.locator(".slash-item").evaluate_all(
                    """items=>items.every(r=>r.querySelector('svg.ic') && r.querySelector('.slash-desc'))"""))
                first = self.selected().get_attribute("id")
                field.press("End")
                last = self.selected()
                self.assertNotEqual(first, last.get_attribute("id"))
                expect(last).to_be_in_viewport()
                field.press("ArrowDown")
                self.assertEqual(first, self.selected().get_attribute("id"))
                field.press("ArrowUp")
                field.press("Home")
                self.assertEqual(first, self.selected().get_attribute("id"))
                for key in ("Enter", "ArrowDown", "Tab"):
                    field.dispatch_event("keydown", dict(key=key, isComposing=True))
                self.assertEqual(first, self.selected().get_attribute("id"))
                field.fill("/nocommandzz")
                field.press("Enter")
                expect(menu).to_contain_text("按 Esc")
                self.assertIsNone(field.get_attribute("aria-activedescendant"))
                field.fill("@差旅")
                expect(menu).to_be_hidden()
                expect(self.page.locator("#hash-menu")).to_contain_text("差旅测试.csv")
                field.press("Enter")
                expect(field).to_have_attribute("aria-controls", "slash-menu")
                field.fill("/mx")
                expect(self.selected()).to_contain_text("/模型")
                field.press("Escape")
                expect(field).to_have_attribute("aria-expanded", "false")
                self.assertIsNone(field.get_attribute("aria-activedescendant"))
                field.fill("")
        self.no_send()

    def test_home_and_session_fit_on_resize_without_clipping_or_overlapping_input(self):
        self.visit()
        sid = self.e.new_session()
        for position in ("home", "composer"):
            if position == "composer":
                self.page.goto(self.srv.url() + "#/task/" + sid)
                self.field = self.page.locator("#composer-input")
            for width, height in [(1320, 900), (900, 738), (375, 688)]:
                with self.subTest(position=position, width=width):
                    self.page.set_viewport_size(dict(width=width, height=height))
                    self.field.fill("/")
                    self.expect(self.menu).to_be_visible()
                    self.page.evaluate("() => new Promise(r => requestAnimationFrame(()=>requestAnimationFrame(r)))")
                    box = self.field.evaluate("e => e.closest('.composer').getBoundingClientRect().toJSON()")
                    pop = self.menu.bounding_box()
                    self.assertGreaterEqual(min(pop["x"], pop["y"]), 0)
                    self.assertLessEqual(pop["x"] + pop["width"], width + 1)
                    self.assertLessEqual(pop["y"] + pop["height"], height + 1)
                    self.assertLessEqual(self.menu.evaluate("e=>e.scrollWidth-e.clientWidth"), 1)
                    if box["top"] >= 160:
                        self.assertLessEqual(pop["y"] + pop["height"], box["top"] - 3)
                    else:
                        self.assertGreaterEqual(pop["y"], box["bottom"])
                    self.field.press("End")
                    self.expect(self.selected()).to_be_in_viewport()
                    self.field.fill("")
        self.no_send()

    def test_full_draft_keeps_current_approval_visible_on_compact_screens(self):
        for i in range(6):
            Path(self.e.root, f"入职安排-{i}.txt").write_text("合成材料", encoding="utf8")
        self.visit()
        page, expect = self.page, self.expect
        sid = self.e.new_session()
        for place in ("home", "composer"):
            if place == "composer":
                page.goto(self.srv.url() + "#/task/" + sid)
            self.field = field = page.locator(f"#{place}-input")
            page.set_viewport_size({"width": 320, "height": 575})
            for i in range(6):
                field.fill(f"@入职安排-{i}.txt")
                expect(page.locator("#hash-menu").get_by_role("option")).to_have_count(1)
                field.press("Tab")
            chips = page.locator(f"#{place}-files .att")
            expect(chips).to_have_count(6)
            field.fill("/mode")
            field.press("ArrowRight")
            expect(self.selected()).to_contain_text("自动")
            for key in ("ArrowDown", "ArrowUp", "ArrowUp"):
                with self.subTest(place=place, key=key):
                    field.press(key)
                    row = self.selected()
                    self.assertTrue(row.evaluate("""e => {
                        const r = e.getBoundingClientRect(), list = e.parentNode.getBoundingClientRect();
                        const hit = document.elementFromPoint(r.x + 20, r.y + r.height / 2);
                        return r.y >= list.y - 1 && r.bottom <= list.bottom + 1 && e.contains(hit);
                    }"""))
                    pop, box = self.menu.bounding_box(), field.bounding_box()
                    self.assertTrue(pop["y"] + pop["height"] <= box["y"] or pop["y"] >= box["y"] + box["height"])
            field.press("Escape")
            expect(field).to_have_value("/mode")
            expect(chips).to_have_count(6)
        self.no_send()

    def test_approval_shows_all_three_explanations_when_one_side_fits(self):
        self.visit("hspace")
        field, menu, page = self.field, self.menu, self.page
        page.set_viewport_size({"width": 1280, "height": 832})
        field.fill("/mode")
        field.press("ArrowRight")
        self.expect(menu.locator(".slash-opt")).to_have_count(3)
        for width, height in [(1280, 832), (1368, 910), (385, 710), (1512, 1238)]:
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("() => new Promise(r => requestAnimationFrame(()=>requestAnimationFrame(r)))")
                box = field.evaluate("e => e.closest('.composer').getBoundingClientRect().toJSON()")
                pop = menu.bounding_box()
                clip = menu.locator("#slash-list").evaluate("e => e.scrollHeight - e.clientHeight")
                self.assertLessEqual(clip, 1, "有足够空间时应显示完整批准说明")
                self.assertTrue(pop["y"] >= box["bottom"] or pop["y"] + pop["height"] <= box["top"])
                if box["top"] >= pop["height"] + 16:
                    self.assertLess(pop["y"], box["top"])
                self.expect(self.selected()).to_contain_text("自动")
        field.press("ArrowDown")
        self.expect(self.selected()).to_contain_text("全放行")
        field.press("ArrowLeft")
        self.expect(field).to_have_value("/mode")
        self.no_send()

    def test_pending_skills_do_not_swallow_mouse_click_on_approval_option(self):
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        held = []
        page.route("**/api/skills", lambda r: held.append(r))
        with page.expect_request("**/api/skills"):
            field.fill("/mode")
        field.press("ArrowRight")
        item = self.menu.locator(".slash-opt").filter(has_text="每步都问").first
        expect(item).to_be_visible()
        item.hover()
        box = item.bounding_box()
        page.mouse.move(box["x"] + 20, box["y"] + box["height"] / 2)
        page.mouse.down()
        try:
            with page.expect_response("**/api/skills"):
                held[0].fulfill(json={"skills": [{"name": "测试技能", "description": "返回主菜单后可搜索"}]})
            page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        finally:
            page.mouse.up()
        expect(page.locator("#home-mode")).to_contain_text("每步都问")
        self.assertEqual(self.e.cfg.get("approval_mode"), "manual")
        self.assertEqual(self.posts.count("/api/settings"), 1)
        field.fill("/测试技能")
        expect(self.menu).to_contain_text("返回主菜单后可搜索")
        field.press("Escape")
        self.no_send()

    def test_live_refresh_preserves_selection_but_follows_current_approval_if_not_changed(self):
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        held = []
        page.route("**/api/skills", lambda r: held.append(r))
        with page.expect_request("**/api/skills"):
            field.fill("/")
        field.press("ArrowDown")
        expect(self.selected()).to_contain_text("/找回任务")
        held[0].fulfill(json={"skills": [
            {"name": "审阅" * 150, "description": "/ 扩展测试"},
            {"name": "文件", "description": "旧别名不能抢占"}]})
        expect(self.menu).to_contain_text("扩展测试")
        expect(self.selected()).to_contain_text("/找回任务")
        expect(self.menu.get_by_text("/文件", exact=True)).to_have_count(0)
        skill = self.menu.locator('[data-command="skill"]')
        skill.hover()
        self.assertTrue(skill.evaluate("n=>n.scrollWidth<=n.clientWidth+1"))
        other = page.context.new_page()
        self.addCleanup(other.close)
        other.goto(self.srv.url())
        expect(other.locator("#home-mode")).to_contain_text("自动")
        field.fill("/mode")
        field.press("Enter")
        expect(self.selected()).to_contain_text("自动")
        other.locator("#home-input").fill("/mode manual")
        other.locator("#home-input").press("Enter")
        expect(page.locator("#home-mode")).to_contain_text("每步都问")
        expect(self.menu.locator(".is-current")).to_contain_text("每步都问")
        expect(self.selected()).to_contain_text("每步都问")
        field.press("Enter")
        expect(self.menu).to_be_hidden()
        self.assertFalse(self.posts)
        self.assertEqual(self.e.cfg.get("approval_mode"), "manual")
        self.no_send()

    def test_submenu_back_with_direct_input_and_argument_caret_shortcuts(self):
        self.visit()
        field, expect = self.field, self.expect
        field.fill("/theme ")
        field.press("ArrowLeft")
        expect(field).to_have_value("/theme")
        expect(self.selected()).to_contain_text("/主题")
        field.press("ArrowRight")
        field.press("Escape")
        expect(field).to_have_value("/theme")
        field.fill("/搜索 年末清单")
        field.press("Home")
        self.assertEqual(field.evaluate("e=>e.selectionStart"), 0)
        field.press("End")
        field.press("ArrowLeft")
        self.assertEqual(field.evaluate("e=>e.selectionStart"), len("/搜索 年末清单")-1)
        field.fill("/批准 不存在")
        expect(self.menu).to_contain_text("没有叫")
        self.menu.locator(".slash-back").click()
        expect(field).to_have_value("/批准")
        expect(self.selected()).to_contain_text("/批准")
        self.no_send()

    def test_replacing_an_open_workspace_picker_keeps_the_command_accessible(self):
        self.visit()
        (Path(self.e.root) / "差旅.csv").write_text("编号,合成\n001,甲", encoding="utf-8")
        with self.page.expect_response("**/api/skills"):
            self.field.fill("/")
        self.field.fill("@差旅")
        self.expect(self.page.locator("#hash-menu")).to_contain_text("差旅.csv")
        self.field.fill("/model")
        self.expect(self.page.locator("#hash-menu")).to_be_hidden()
        self.expect(self.field).to_have_attribute("aria-controls", "slash-menu")
        self.expect(self.field).to_have_attribute("aria-expanded", "true")
        self.expect(self.selected()).to_contain_text("模型")
        self.no_send()

    def test_late_resume_cannot_steal_the_next_command_or_reopen_after_escape(self):
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        url = "**/api/sessions?recoverable=1"
        held = []
        page.route(url, lambda r: held.append(r))
        item = dict(id=self.e.new_session(), title="延迟的合成任务", status="paused", mode="cariai")
        for next_key in ("Escape", "/theme", "合成草稿"):
            with self.subTest(next_key=next_key):
                self.visit()
                old_url = page.url
                field.fill("/resume")
                with page.expect_request(url):
                    field.press("Enter")
                if next_key == "Escape":
                    field.press("Escape")
                else:
                    field.fill(next_key)
                with page.expect_response(url) as response:
                    held.pop(0).fulfill(json=[item])
                response.value.finished()
                page.evaluate("() => new Promise(r => requestAnimationFrame(()=>requestAnimationFrame(r)))")
                self.assertEqual(page.url, old_url)
                expect(field).to_have_value("" if next_key == "Escape" else next_key)
                expect(field).to_be_focused()
                expect(page.locator("#slash-card")).to_be_hidden()
                if next_key == "/theme":
                    expect(self.selected()).to_contain_text("主题")
        self.no_send()

    def test_late_status_cannot_displace_a_new_menu_or_an_at_reference(self):
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        self.e.write("合成收据.txt", "合成材料")
        url = "**/api/memories*"
        held = []
        page.route(url, lambda r: held.append(r))
        for value, popup, label in (("/mode", "#slash-menu", "批准"), ("@收据", "#hash-menu", "合成收据.txt")):
            with self.subTest(value=value):
                field.fill("/status")
                with page.expect_request(url):
                    field.press("Enter")
                field.fill(value)
                expect(page.locator(popup)).to_contain_text(label)
                with page.expect_response(url) as response:
                    held.pop(0).fulfill(json={"memories": [], "usage": {}})
                response.value.finished()
                page.evaluate("() => new Promise(r => requestAnimationFrame(()=>requestAnimationFrame(r)))")
                expect(page.locator("#slash-card")).to_be_hidden(timeout=700)
                expect(page.locator(popup)).to_contain_text(label)
                expect(field).to_have_value(value)
                expect(field).to_be_focused()
        self.no_send()

    def test_resume_selects_the_intended_task_with_keyboard_without_starting_it(self):
        for title in ("合成采购清单", "合成考勤清单"):
            sid = self.e.new_session()
            self.e.rt.store.set_session(sid, status="paused", title=title)
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        field.fill("/resume")
        field.press("Enter")
        rows = page.locator("#slash-card .menu-item")
        expect(rows).to_have_count(2)
        expect(rows.first).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(rows.last).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(rows.first).to_be_focused()
        if "合成考勤清单" not in rows.first.inner_text():
            page.keyboard.press("ArrowDown")
        expect(rows.filter(has_text="合成考勤清单")).to_be_focused()
        page.keyboard.press("Enter")
        page.wait_for_url("**/task/" + sid)
        expect(page.locator("#composer-input")).to_be_focused()
        self.assertEqual(self.e.status(sid), "paused")
        self.no_send()

    def test_confirmed_model_switch_updates_setting_without_displacing_next_picker(self):
        from fake_openai import FakeOpenAI
        a = FakeOpenAI("合成模型服务", model="old-choice")
        self.addCleanup(a.close)
        a.extra_models = ["new-choice"]
        self.e.cfg.update({"endpoints": [a.endpoint()]})
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        model = page.locator("#home-model")
        expect(model).to_contain_text("old-choice")
        field.fill("/model")
        field.press("Enter")
        card = page.locator("#slash-card")
        url = "**/api/model"
        held = []
        page.route(url, lambda r: held.append(r))
        with page.expect_request(url):
            card.locator("li").filter(has_text="new-choice").get_by_role("button").click()
        page.keyboard.press("Escape")
        field.fill("/theme")
        field.press("ArrowRight")
        with page.expect_response(url):
            held.pop().fallback()
        expect(model).to_contain_text("new-choice")
        page.evaluate("() => new Promise(r => requestAnimationFrame(()=>requestAnimationFrame(r)))")
        expect(self.menu).to_be_visible(timeout=700)
        expect(card).to_be_hidden(timeout=700)
        expect(self.selected()).to_be_visible()
        self.assertEqual(self.posts, ["/api/model"])
        self.assertFalse(a.chats() or self.e.mock.calls or self.errors)

    def test_remember_and_undo_never_need_a_model_in_either_mode(self):
        for mode in ("cariai", "hspace"):
            with self.subTest(mode=mode):
                self.visit(mode)
                field, expect, page = self.field, self.expect, self.page
                field.fill("/remember 请用万元汇总合成报告")
                field.press("Enter")
                toast = page.locator("#toasts")
                expect(toast).to_contain_text("记住了")
                memories = self.req("GET", "/api/memories")[1]["memories"]
                self.assertEqual([(r["target"], r["text"]) for r in memories], [("user", "请用万元汇总合成报告")])
                toast.get_by_role("button", name="撤销", exact=True).click()
                expect(toast).to_contain_text("已撤销")
                self.assertEqual(self.req("GET", "/api/memories")[1]["memories"], [])
                self.assertFalse(self.errors or self.e.mock.calls)

    def test_history_rename_search_export_new_and_confirmed_delete(self):
        self.e.mock.script[:] = [{"content": "合成编号 AB8789"}]
        sid = self.e.start("前台登记合成单号")
        self.assertTrue(self.e.wait_status(sid, "done"))
        self.e.write("独立文件.txt", "此文件应保留")
        page, expect = self.page, self.expect
        page.goto(self.srv.url() + "#/task/" + sid)
        field = page.locator("#composer-input")
        expect(page.locator("#task-status")).to_have_text("已完成")
        def enter(text):
            field.fill(text)
            field.press("Enter")
        enter("/rename 行政登记确认表")
        expect(page.locator("#task-title")).to_have_text("行政登记确认表")
        self.assertEqual(self.e.rt.store.session(sid)["title"], "行政登记确认表")
        with page.expect_download() as output:
            enter("/export")
        data = output.value.path().read_text(encoding="utf-8")
        for s in ("行政登记确认表", "前台登记合成单号", "AB8789"):
            self.assertIn(s, data)
        enter("/new")
        expect(self.field).to_be_visible()
        self.field.fill("/search AB8789")
        self.field.press("Enter")
        expect(page.locator("#task-search")).to_have_value("AB8789")
        result = page.locator("#task-list .search-hit")
        expect(result).to_have_count(1)
        expect(result).to_contain_text("行政登记确认表")
        result.click()
        expect(page.locator("#task-title")).to_have_text("行政登记确认表")
        dialogs = []
        def handle(dialog):
            dialogs.append(dialog.message)
            if len(dialogs) == 1:
                dialog.dismiss()
            else:
                dialog.accept()
        page.on("dialog", handle)
        enter("/delete")
        self.assertTrue(self.e.rt.store.session(sid))
        expect(field).to_be_visible()
        enter("/删除")
        expect(self.field).to_be_visible()
        self.assertEqual(len(dialogs), 2)
        self.assertNotIn(sid, [s["id"] for s in self.e.rt.store.sessions()])
        self.assertEqual((Path(self.e.root) / "独立文件.txt").read_text(encoding="utf-8"), "此文件应保留")
        self.assertEqual(len(self.e.mock.calls), 1)
        self.assertFalse(self.errors)

    def test_fork_is_editable_and_retry_sends_only_from_the_new_task(self):
        self.e.mock.script[:] = [{"content": "首次答复"}, {"content": "新任务的答复"}]
        sid = self.e.start("合成清单的用途")
        self.assertTrue(self.e.wait_status(sid, "done"))
        page, expect = self.page, self.expect
        field = page.locator("#composer-input")
        address = self.srv.url() + "#/task/" + sid
        branches = []
        for cmd in ("/fork", "/retry"):
            page.goto(address)
            expect(page.locator("#task-status")).to_have_text("已完成")
            field.fill(cmd)
            with page.expect_response("**/api/sessions/" + sid + "/fork") as got:
                field.press("Enter")
            branch = got.value.json()["session"]["id"]
            page.wait_for_url("**/task/" + branch)
            branches.append(branch)
            if cmd == "/fork":
                expect(field).to_have_value("合成清单的用途")
                self.assertEqual(len(self.e.mock.calls), 1)
            else:
                expect(page.locator("#task-status")).to_have_text("已完成")
                expect(page.locator(".msg-agent").last).to_contain_text("新任务的答复")
        self.assertEqual(len({sid, *branches}), 3)
        self.assertEqual(len(self.e.mock.calls), 2)
        self.assertTrue(all(m[-1]["content"] == "合成清单的用途" for m in self.e.mock.calls))
        self.assertEqual(self.e.status(sid), "done")
        self.assertFalse(self.errors)

    def test_slash_stop_and_continue_use_control_instead_of_another_message(self):
        self.e.mock.script[:] = [{"content": "先暂停", "delay": 18}, {"content": "已恢复原任务"}]
        sid = self.e.start("合成采购统计")
        page, expect = self.page, self.expect
        page.goto(self.srv.url() + "#/task/" + sid)
        expect(page.locator("#task-status")).to_have_text("运行中")
        field = page.locator("#composer-input")
        for name, op, status in (("/stop", "pause", "已暂停"), ("/continue", "resume", "已完成")):
            field.fill(name)
            self.expect(self.menu.locator(".is-sel")).to_have_attribute("data-command", name[1:])
            with page.expect_response("**/api/sessions/" + sid + "/control") as response:
                field.press("Enter")
            self.assertEqual(response.value.request.post_data_json["op"], op)
            self.assertTrue(response.value.ok)
            expect(page.locator("#task-status")).to_have_text(status)
        expect(page.locator(".msg-agent").last).to_contain_text("已恢复原任务")
        self.assertEqual(len(self.e.events(sid, ("user_message",))), 1)
        self.assertEqual(len(self.e.mock.calls), 2)
        self.assertFalse(self.errors)

    def test_slash_compact_keeps_focus_and_save_skill_is_a_request(self):
        self.e.mock.script[:] = [
            {"content": "汇总结果" + "季度数据。" * 40}, {"content": "第二轮答复"},
            {"content": "摘要保留合成报销金额 1234"}, {"content": "仅测试收到存成技能的请求"},
        ]
        e = self.e
        sid = e.start("合成报销金额 1234。" + "说明。" * 40)
        self.assertTrue(e.rt.wait_idle(sid, 5))
        e.rt.send_message(sid, "再核对")
        self.assertTrue(e.rt.wait_idle(sid, 5))
        page, expect = self.page, self.expect
        page.goto(self.srv.url() + "#/task/" + sid)
        field = page.locator("#composer-input")
        expect(page.locator("#task-status")).to_have_text("已完成")
        field.fill("/compact 保留金额")
        with page.expect_response("**/api/sessions/" + sid + "/control") as got:
            field.press("Enter")
        self.assertEqual(got.value.request.post_data_json, {"op": "compact", "focus": "保留金额"})
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertIn("保留金额", e.mock.calls[-1][0]["content"])
        self.assertIn("1234", e.events(sid, ("summary",))[-1]["payload"]["text"])
        expect(page.locator("#task-status")).to_have_text("已完成")
        field.fill("/save-skill")
        field.press("Enter")
        expect(page.locator(".msg-agent").last).to_contain_text("仅测试收到存成技能的请求")
        self.assertEqual(e.events(sid, ("user_message",))[-1]["payload"]["text"], "把这次的做法存成技能")
        self.assertEqual(len(e.mock.calls), 4)
        self.assertFalse(self.errors)

    def test_folder_opens_existing_workspace_and_install_skill_only_inspects(self):
        from unittest.mock import patch
        self.visit()
        folder = Path(self.e.tmp) / "合成办公资料"
        folder.mkdir()
        page, field, expect = self.page, self.field, self.expect
        with patch("agent.picker.pick_folder", return_value={"supported": True, "path": str(folder)}):
            field.fill("/folder")
            field.press("Enter")
            expect(page.locator("#home-folder")).to_contain_text(folder.name)
        self.assertEqual(list(folder.iterdir()), [])
        inspections = []
        def preview(route):
            inspections.append(route.request.post_data_json)
            route.fulfill(status=400, json={"error": "合成样例，预检已拦截"})
        page.route("**/api/skills/inspect", preview)
        field.fill("/install-skill 合成考勤核对")
        field.press("Enter")
        expect(page.locator("#skill-src")).to_have_value("合成考勤核对")
        expect(page.get_by_text("合成样例，预检已拦截", exact=False).first).to_be_visible()
        self.assertEqual(inspections, [{"source": "合成考勤核对"}])
        self.assertFalse([p for p in self.posts if p.startswith("/api/skills/")])
        self.assertFalse(self.e.mock.calls or self.errors)

    def test_restore_cancel_then_confirm_and_keep_reversible_copy(self):
        file = Path(self.e.root) / "计划.md"
        versions = file.parent / ".agent" / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        file.write_text("合成新版本", encoding="utf-8")
        (versions / "计划.md.20260101-083000").write_text("合成旧版本", encoding="utf-8")
        self.visit()
        field, page, expect = self.field, self.page, self.expect
        field.fill("/restore")
        field.press("Enter")
        card = page.locator("#slash-card")
        card.get_by_role("button", name="看 计划.md 的旧版本").click()
        restore = card.get_by_role("button", name="恢复成这一份")
        page.once("dialog", lambda d: d.dismiss())
        restore.click()
        self.assertEqual(file.read_text(encoding="utf-8"), "合成新版本")
        self.assertFalse(self.posts)
        page.once("dialog", lambda d: d.accept())
        restore.click()
        expect(restore).to_have_count(2)
        self.assertEqual(file.read_text(encoding="utf-8"), "合成旧版本")
        self.assertTrue(any(p.read_text(encoding="utf-8") == "合成新版本" for p in versions.glob("计划.md.*")))
        self.assertEqual(self.posts, ["/api/versions/restore"])
        self.assertFalse(self.errors or self.e.mock.calls)


    def _diag(self, sid, when):
        page, e = self.page, self.e
        try:
            state = page.evaluate("""() => ({
                input: (document.querySelector('#composer-input') || {}).value,
                toasts: Array.from(document.querySelectorAll('.toast, [class*=toast]')).map(n => n.textContent).slice(-4),
                chips: Array.from(document.querySelectorAll('.scope-chip, [class*=scope]')).map(n => n.textContent).slice(0, 6),
                slash: (document.querySelector('#slash-card') || {}).hidden,
                hash: location.hash })""")
        except Exception as x:
            state = "页面读不出来：%r" % x
        print("\n[诊断 %s] 会话状态=%s meta=%r 模型调用=%d 页面=%r 页面报错=%r 请求=%r" % (
            when, e.status(sid), e.rt.store.session(sid)["meta"], len(e.mock.calls), state, self.errors, self.seen[-12:]), flush=True)
    def test_scope_and_deep_reach_only_the_chosen_hspace_session(self):
        from agent import context, kb
        page, expect, e = self.page, self.expect, self.e
        self.seen = []
        page.on("request", lambda r: self.seen.append("%s %s" % (r.method, r.url.split("/api/", 1)[-1][:60])) if "/api/" in r.url else None)
        lib = kb.create_library(e.rt.store, "合成行政手册")
        kb.create_library(e.rt.store, "合成项目记录")
        e.mock.script[:] = [{"content": "合成检索回应"}]
        sid = e.rt.store.add_session(e.ws["id"], "查制度", mode="hspace")["id"]
        other = e.rt.store.add_session(e.ws["id"], "另一任务", mode="hspace")["id"]
        page.goto(self.srv.url() + "#/hspace/task/" + sid)
        expect(page.locator("#task-title")).to_contain_text("查制度")
        field = page.locator("#composer-input")
        field.fill("/scope 合成行政手册")
        with page.expect_response(lambda r: r.url.endswith("/api/sessions/" + sid) and r.request.method == "PATCH"):
            field.press("Enter")
        self.assertEqual(e.rt.store.session(sid)["meta"]["libraries"], [lib["id"]])
        self.assertFalse(e.rt.store.session(other)["meta"].get("libraries"))
        field.fill("/deep 核对行政制度")
        field.press("Enter")
        expect(page.locator(".msg-agent").last).to_contain_text("合成检索回应")
        self.assertEqual(e.events(sid, ("user_message",))[-1]["payload"]["depth"], "deep")
        self.assertIn(context.DEEP_NOTE, e.mock.calls[0][-1]["content"])
        self.assertFalse(e.events(other, ("user_message",)))
        # 回答的字出来了，任务不一定已经收尾（Windows 构建机上慢，有一次下一条指令发出去 18 秒没等到改范围的请求）。等它做完再发下一条
        self.assertTrue(e.wait_status(sid, "done", timeout=30))
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self._diag(sid, "发第二条之前")
        field.fill("/范围 全部")
        try:
            with page.expect_response(lambda r: r.url.endswith("/api/sessions/" + sid) and r.request.method == "PATCH", timeout=8000):
                field.press("Enter")
        except Exception:
            self._diag(sid, "没等到改范围的请求")
            raise
        self.assertEqual(e.rt.store.session(sid)["meta"]["libraries"], [])
        self.assertEqual(len(e.mock.calls), 1)
        self.assertFalse(self.errors)

    def test_scope_probe_nowait(self):
        from agent import context, kb
        page, expect, e = self.page, self.expect, self.e
        self.seen = []
        page.on("request", lambda r: self.seen.append("%s %s" % (r.method, r.url.split("/api/", 1)[-1][:60])) if "/api/" in r.url else None)
        lib = kb.create_library(e.rt.store, "合成行政手册")
        kb.create_library(e.rt.store, "合成项目记录")
        e.mock.script[:] = [{"content": "合成检索回应"}]
        sid = e.rt.store.add_session(e.ws["id"], "查制度", mode="hspace")["id"]
        other = e.rt.store.add_session(e.ws["id"], "另一任务", mode="hspace")["id"]
        page.goto(self.srv.url() + "#/hspace/task/" + sid)
        expect(page.locator("#task-title")).to_contain_text("查制度")
        field = page.locator("#composer-input")
        field.fill("/scope 合成行政手册")
        with page.expect_response(lambda r: r.url.endswith("/api/sessions/" + sid) and r.request.method == "PATCH"):
            field.press("Enter")
        self.assertEqual(e.rt.store.session(sid)["meta"]["libraries"], [lib["id"]])
        self.assertFalse(e.rt.store.session(other)["meta"].get("libraries"))
        field.fill("/deep 核对行政制度")
        field.press("Enter")
        expect(page.locator(".msg-agent").last).to_contain_text("合成检索回应")
        self.assertEqual(e.events(sid, ("user_message",))[-1]["payload"]["depth"], "deep")
        self.assertIn(context.DEEP_NOTE, e.mock.calls[0][-1]["content"])
        self.assertFalse(e.events(other, ("user_message",)))
        self._diag(sid, "发第二条之前")
        field.fill("/范围 全部")
        try:
            with page.expect_response(lambda r: r.url.endswith("/api/sessions/" + sid) and r.request.method == "PATCH", timeout=8000):
                field.press("Enter")
        except Exception:
            self._diag(sid, "没等到改范围的请求")
            raise
        self.assertEqual(e.rt.store.session(sid)["meta"]["libraries"], [])
        self.assertEqual(len(e.mock.calls), 1)
        self.assertFalse(self.errors)

    def test_legacy_library_alias_opens_the_local_library_in_both_modes(self):
        for mode in ("cariai", "hspace"):
            self.visit(mode)
            self.field.fill("/kb")
            self.expect(self.selected()).to_contain_text("/知识库")
            self.field.press("Enter")
            self.page.wait_for_url("**/#/hspace/kb" if mode == "hspace" else "**/#/kb")
            self.expect(self.page.locator("#ms-" + mode)).to_have_attribute("aria-selected", "true")
        self.no_send()

    def test_keyboard_can_reach_and_switch_a_discovered_model_without_submitting(self):
        from fake_openai import FakeOpenAI
        a, b = FakeOpenAI("测试甲", model="base"), FakeOpenAI("测试乙", model="other")
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.extra_models = ["new-choice"]
        self.e.cfg.update({"endpoints": [a.endpoint(), b.endpoint()]})
        self.visit()
        page, field, expect = self.page, self.field, self.expect
        model = page.locator("#home-model")
        expect(model).to_contain_text("base")
        field.fill("/model")
        field.press("Enter")
        card = page.locator("#slash-card")
        expect(card).to_contain_text("new-choice")
        choice = card.locator("li").filter(has_text="new-choice").get_by_role("button")
        other = card.locator("li").filter(has_text="other").get_by_role("button")
        page.keyboard.press("ArrowDown")
        expect(choice).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(other).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(choice).to_be_focused()
        self.assertEqual(self.posts, [])
        page.keyboard.press("Enter")
        expect(model).to_contain_text("new-choice")
        expect(card.locator("li.is-current")).to_contain_text("new-choice")
        expect(field).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(card.locator("li button").first).to_be_focused()
        self.assertEqual(self.e.cfg.get("endpoints")[0]["model"], "new-choice")
        page.keyboard.press("Escape")
        expect(card).to_be_hidden()
        expect(field).to_be_focused()
        self.assertEqual(self.posts, ["/api/model"])
        self.assertFalse(a.chats() or b.chats() or self.e.mock.calls or self.errors)

    def test_escape_literal_survives_edits_but_select_all_and_type_reopens_commands(self):
        self.visit()
        field, expect = self.field, self.expect
        field.fill("/未知")
        field.press("Escape")
        self.page.keyboard.insert_text(" 继续写")
        expect(self.menu).to_be_hidden()
        expect(field).to_have_value("/未知 继续写")
        field.select_text()
        self.page.keyboard.insert_text("/mode")
        expect(self.menu).to_be_visible()
        expect(self.selected()).to_contain_text("/批准")
        field.press("ArrowRight")
        expect(self.menu.locator(".is-current")).to_contain_text("自动")
        field.press("Escape")
        field.press("Escape")
        field.select_text()
        self.page.keyboard.insert_text("/model")
        expect(self.selected()).to_contain_text("/模型")
        self.no_send()
