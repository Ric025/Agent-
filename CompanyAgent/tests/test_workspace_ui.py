"""两种模式共享的工作区和附件。只访问临时的本机服务，模型答复是脚本。"""
import importlib.util
import re
from pathlib import Path
import unittest
from unittest import mock

from helpers import ApiCase, wait_until


@unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
class WorkspaceUI(ApiCase):
    script = ["收到合成样本。", "已收到。"]

    def setUp(self):
        super().setUp()
        from playwright.sync_api import sync_playwright, expect
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        if not Path(pw.chromium.executable_path).is_file():
            self.skipTest("没有已安装的 Chromium")
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.errors = []
        self.page = page = browser.new_context(viewport={"width": 1260, "height": 850}, color_scheme="dark").new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.expect = expect
        page.goto(self.srv.url())
        page.locator("#home-input").wait_for()

    def test_first_connection_includes_events_after_an_empty_startup_snapshot(self):
        # 首次加载时状态接口返回游标 0。事件流连上之前，另一个窗口刚好完成了任务。
        sid = self.e.new_session()
        self.e.rt.store.set_session(sid, status="running")
        self.assertEqual(self.e.rt.store.last_seq(), 0)
        page = self.page
        page.add_init_script("""(() => {
          const Native = window.EventSource;
          window.EventSource = function (url) {
            if (!url.includes('/api/events')) return new Native(url);
            window.connectHeld = () => {
              const source = new Native(url);
              for (const key of ['onopen', 'onmessage', 'onerror']) source[key] = this[key];
              this.close = () => source.close();
            };
          };
        })()""")
        page.goto(self.srv.url() + "#/task/" + sid)
        status = page.locator("#task-status")
        self.expect(status).to_have_text("运行中")
        self.e.rt.set_status(sid, "done")
        page.evaluate("window.connectHeld()")
        self.expect(status).to_have_text("已完成")
        self.assertEqual(self.errors, [])

    def close_into_composer(self, dialog):
        # close 事件比 close() 晚一帧。员工已经回到输入框时不能再抢走焦点。
        focused = dialog.evaluate("""d => new Promise(resolve => {
            d.addEventListener('close', () => requestAnimationFrame(() => resolve(document.activeElement.id)), {once:true});
            d.close();
            document.getElementById('composer-input').focus();
        })""")
        self.assertEqual(focused, "composer-input")

    def test_enter_after_closing_trace_continues_the_picked_task(self):
        page, expect, rt = self.page, self.expect, self.e.rt
        self.e.mock.script[:] = [{"content": "已收到。"}]
        sid = rt.store.add_session(self.e.ws["id"], "复核交接", mode="hspace")["id"]
        rt.emit(sid, "user_message", {"text": "复核交接"})
        rt.set_status(sid, "paused", "程序重启")
        page.locator("#home-input").fill("/resume")
        page.keyboard.press("Enter")
        expect(page.locator("#task-title")).to_contain_text("复核交接")
        expect(page.locator("#task-status")).to_contain_text("已暂停")
        page.locator("#btn-trace").click()
        expect(page.locator("#trace-turn option")).to_have_count(1)
        self.close_into_composer(page.locator("#trace-dialog"))
        page.keyboard.insert_text("继续")
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/" + sid + "/control")):
            page.keyboard.press("Enter")
        expect(page.locator("#task-status")).to_have_text("已完成")
        self.assertEqual([r["payload"]["text"] for r in rt.store.events(sid, types=["user_message"])], ["复核交接"])
        self.assertEqual(self.errors, [])

    def test_reference_mouse_keyboard_real_read_and_separate_upload(self):
        page, expect = self.page, self.expect
        field = page.locator("#home-input")
        menu, box = page.locator("#hash-menu"), page.locator("#home-files")
        for sub, key in [("人事甲", "A123"), ("人事乙", "B567")]:
            p = Path(self.e.root)/sub/"合成 月报.csv"
            p.parent.mkdir()
            p.write_text("id\n" + key, encoding="utf-8")
        field.fill("核对@合成 月")
        expect(menu.get_by_role("option")).to_have_count(2)
        menu.get_by_role("option").filter(has_text="人事乙").click()
        expect(field).to_have_value("核对")
        expect(box).to_contain_text("引用")
        expect(box).to_contain_text("人事乙")
        page.locator("#home-at").click()
        page.keyboard.insert_text("合成 月")
        rows = menu.get_by_role("option")
        expect(rows).to_have_count(2)
        field.press("ArrowDown")
        expect(rows.nth(1)).to_have_attribute("aria-selected", "true")
        field.press("ArrowUp")
        expect(rows.first).to_have_attribute("aria-selected", "true")
        if "人事乙" in rows.first.inner_text():
            field.press("ArrowDown")
        field.press("Tab")
        expect(box.locator(".att")).to_have_count(2)
        box.locator(".att").filter(has_text="人事甲").locator(".att-x").click()
        field.fill("核对编号@不存在")
        expect(menu).to_contain_text("没有匹配")
        field.press("Enter")
        self.assertFalse(self.e.rt.store.sessions())
        field.press("Escape")
        field.fill("核对编号")
        target = "人事乙/合成 月报.csv"
        def read(messages, tools):
            if target not in messages[-1]["content"]:
                return {"content": "没有找到工作区路径"}
            return {"tool_calls": [("read_file", {"path": target})]}
        self.e.mock.script[:] = [read, {"content": "已经读取指定文件。"}]
        self.req("POST", "/api/settings", {"approval_mode": "manual"})
        expect(page.locator("#home-mode")).to_contain_text("每步都问")
        field.press("Enter")
        card = page.locator(".approve").first
        expect(card).to_contain_text("合成 月报")
        sid = page.url.split("/")[-1]
        self.assertNotIn("B567", str(self.e.mock.calls))
        card.get_by_role("button", name="批准", exact=True).click()
        self.assertTrue(wait_until(lambda: len(self.e.mock.calls) >= 2))
        self.assertIn("B567", str(self.e.mock.calls[-1]))
        self.assertNotIn("A123", str(self.e.mock.calls))
        self.assertEqual(self.e.events(sid, ("user_message",))[0]["payload"]["files"], [target])
        self.assertFalse((Path(self.e.root)/"上传").exists())
        page.locator("#composer-plus").click()
        plus = page.locator("#plus-menu")
        for label in ("上传附件", "新建文件夹", "添加已有文件夹"):
            expect(plus).to_contain_text(label)
        with page.expect_file_chooser() as fc:
            plus.get_by_text("上传附件", exact=True).click()
        fc.value.set_files({"name": "副本.txt", "mimeType": "text/plain", "buffer": b"SYNTHETIC"})
        expect(page.locator("#composer-files")).to_contain_text("已上传")
        self.assertEqual((Path(self.e.root)/"上传"/"副本.txt").read_bytes(), b"SYNTHETIC")
        self.assertEqual(self.errors, [])

    def test_result_preview_pages_and_tables_are_read_only_in_both_modes(self):
        import docx, openpyxl
        from PIL import Image
        root, page, expect, store = Path(self.e.root), self.page, self.expect, self.e.rt.store
        word = docx.Document()
        word.add_heading("合成复核", 1)
        word.add_paragraph("这是一段原文。")
        cells = word.add_table(1, 3).rows[0].cells
        cells[0].text, cells[2].text = "甲|乙", "<b>0007</b>"
        word.save(root / "word.docx")
        book = openpyxl.Workbook()
        book.active.title = "合成甲"
        book.active.append(["编号", "内容"])
        book.active.append(["00112", "甲\t乙"])
        book.create_sheet("合成乙")["C4"] = "0007"
        book.save(root / "two.xlsx")
        book.close()
        Image.new("RGB", (180, 220), "white").save(root / "scan.pdf", "PDF", save_all=True,
                                                     append_images=[Image.new("RGB", (180, 220), "navy")])
        original = {n: (root / n).read_bytes() for n in ("word.docx", "two.xlsx", "scan.pdf")}
        with mock.patch("agent.ocr.pdf_page_text", return_value="已识别合成页") as ocr:
            for mode, width in (("cariai", 1260), ("hspace", 390)):
                ocr.reset_mock()
                sid = store.add_session(self.e.ws["id"], mode + " 预览", mode=mode)["id"]
                store.add_event(sid, "user_message", {"text": "合成样本", "files": list(original)})
                store.set_session(sid, status="done")
                before = store.last_seq()
                page.set_viewport_size({"width": width, "height": 850})
                page.goto(self.srv.url() + "#/" + mode + "/task/" + sid)
                expect(page.locator("#task-title")).to_contain_text(mode)
                pane = page.locator("#rp-preview")
                def open_file(name):
                    page.locator(".att-sent").filter(has_text=name).click()
                    expect(pane.locator(".pv-name")).to_have_text(name)
                def back():
                    pane.get_by_role("button", name="返回", exact=True).click()
                    if width < 600:
                        page.keyboard.press("Escape")
                open_file("scan.pdf")
                expect(pane.locator(".pv-page")).to_have_value("1")
                pane.get_by_role("button", name="下一页").click()
                expect(pane.locator(".pv-page")).to_have_value("2")
                pane.get_by_role("button", name="文字摘录").click()
                expect(pane.locator(".pv-text")).to_contain_text("【第2页】")
                pane.get_by_role("button", name="返回原页").click()
                expect(pane.locator(".pv-page")).to_have_value("2")
                expect(pane.locator(".pv-scan")).to_have_attribute("alt", "第 2 页")
                self.assertFalse(ocr.called)
                pane.get_by_role("button", name="识别此页文字").click()
                expect(pane.locator(".pv-text")).to_contain_text("已识别合成页")
                ocr.assert_called_once()
                pane.locator(".pv-page").fill("1")
                pane.locator(".pv-page").press("Enter")
                expect(pane.locator(".pv-scan")).to_have_attribute("alt", "第 1 页")
                expect(pane).not_to_contain_text("已识别合成页")
                self.assertEqual(ocr.call_count, 1)
                back()
                open_file("two.xlsx")
                expect(pane.locator("tbody tr").nth(1).locator("td")).to_have_count(2)
                expect(pane.locator("tbody")).to_contain_text("00112")
                pane.get_by_role("button", name="合成乙").click()
                expect(pane.locator("tbody tr th")).to_have_text("4")
                expect(pane.locator("tbody tr td").nth(2)).to_have_text("0007")
                pane.get_by_role("button", name="放大预览").click()
                large = page.locator("#preview-dialog")
                expect(large.locator("tbody")).to_contain_text("0007")
                self.assertTrue(large.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
                page.keyboard.press("Escape")
                expect(large).not_to_be_visible()
                expect(pane.locator("tbody")).to_contain_text("0007")
                pane.get_by_role("button", name="放大预览").click()
                self.close_into_composer(large)
                pane.get_by_role("button", name="原始文本").click()
                expect(pane.locator("pre.pv-text")).to_contain_text("【工作表 合成甲】")
                back()
                open_file("word.docx")
                expect(pane.locator(".pv-doc h2")).to_have_text("合成复核")
                expect(pane.locator(".pv-doc td")).to_have_text(["甲|乙", "", "<b>0007</b>"])
                expect(pane.locator(".pv-doc b")).to_have_count(0)
                back()
                self.assertFalse(self.e.mock.calls)
                self.assertEqual(store.last_seq(), before)
                for n, raw in original.items():
                    self.assertEqual((root / n).read_bytes(), raw)
        self.assertFalse(self.errors)

    def test_card_downloads_its_revision_and_refuses_a_missing_backup(self):
        page, expect = self.page, self.expect
        name = "报表.txt"
        for i, content in enumerate(("旧记录", "新记录")):
            self.e.mock.script[:] = [{"tool_calls": [("write_file", {"path": name, "content": content})]},
                                     {"content": "已保存。"}]
            field = page.locator("#composer-input" if i else "#home-input")
            field.fill("写入 " + name + "，内容为" + content)
            field.press("Enter")
            if i:
                page.locator(".approve").get_by_role("button", name="批准", exact=True).click()
            expect(page.locator(".fc-open")).to_have_count(i + 1)
            self.assertTrue(self.e.rt.wait_idle(page.url.split("/")[-1]))
        card = page.locator(".file-card").first
        card.locator(".fc-open").click()
        expect(page.locator(".pv-title .ver")).to_have_text("v1")
        expect(page.locator(".pv-text")).to_have_text("旧记录")
        for button in (card.locator(".fc-dl"), page.locator(".pv-head a")):
            with page.expect_download() as item:
                button.click()
            self.assertEqual(item.value.suggested_filename, name)
            self.assertEqual(item.value.path().read_text(encoding="utf-8"), "旧记录")
        for backup in (Path(self.e.root) / ".agent" / "versions").iterdir():
            backup.unlink()
        unexpected = []
        page.on("download", lambda item: unexpected.append(item))
        card.locator(".fc-dl").click()
        expect(page.locator("#toasts")).to_contain_text("无法核实这个版本")
        card.locator(".fc-open").click()
        expect(page.locator("#rp-preview .form-error")).to_contain_text("备份不可用")
        expect(page.locator(".pv-head a")).to_have_count(0)
        page.locator(".fc-open").last.click()
        expect(page.locator(".pv-text")).to_have_text("新记录")
        self.assertFalse(unexpected)
        self.assertFalse(self.errors)

    def test_hidden_file_alias_and_templates_never_auto_send(self):
        page, expect = self.page, self.expect
        field, slash = page.locator("#home-input"), page.locator("#slash-menu")
        field.fill("/")
        expect(slash).to_contain_text("上传附件")
        expect(slash.get_by_text("/文件", exact=True)).to_have_count(0)
        expect(slash).to_contain_text("模板")
        field.fill("/文件")
        with page.expect_file_chooser() as fc:
            field.press("Enter")
        fc.value.set_files([])
        field.fill("/销售周报")
        slash.get_by_role("option").filter(has_text="销售周报").first.click()
        dlg = page.locator("#home-tplform")
        expect(dlg).to_contain_text("不自动发送")
        editor = dlg.locator(".tf-preview")
        expect(editor).to_have_value(re.compile("签约额"))
        editor.fill("只统计本周，保留我的修改")
        dlg.locator('button[type="submit"]').click()
        expect(field).to_have_value("只统计本周，保留我的修改")
        page.locator("#home-plus").click()
        page.locator("#plus-menu").get_by_text("提示词模板", exact=True).click()
        search = dlg.locator('input[type="search"]')
        search.fill("两张表")
        dlg.locator(".tpl-result").first.click()
        (Path(self.e.root)/"报表").mkdir()
        for name in ("订单", "入账"):
            (Path(self.e.root)/"报表"/(name+".csv")).write_bytes(b"id,01")
        dlg.locator('button[type="submit"]').click()
        expect(dlg.locator('[aria-invalid="true"]')).to_have_count(2)
        page.locator("#home-tf-0").fill("订单")
        dlg.locator(".tf-files").get_by_text("报表/订单.csv", exact=True).click()
        page.locator("#home-tf-1").fill("报表/缺失.csv")
        dlg.locator('button[type="submit"]').click()
        expect(dlg).to_contain_text("找不到")
        page.locator("#home-tf-1").fill("报表/入账.csv")
        expect(editor).to_have_value(re.compile("报表/入账.csv"))
        dlg.locator('button[type="submit"]').click()
        expect(dlg).to_be_hidden()
        self.assertIn("保留我的修改\n", field.input_value())
        self.assertIn("报表/入账.csv", field.input_value())
        expect(page.locator("#home-files .att")).to_have_count(2)
        self.assertFalse(self.e.rt.store.sessions())
        self.assertFalse(self.e.mock.calls)
        self.assertEqual(self.errors, [])

    def test_incomplete_search_distinguishes_unknown_from_missing_in_both_pickers(self):
        page, expect = self.page, self.expect
        field, menu = page.locator("#home-input"), page.locator("#hash-menu")
        folder = Path(self.e.root)/"行政"
        folder.mkdir()
        (folder/"结算Q4.CSV").write_bytes(b"id,01")
        with mock.patch("agent.references.MAX_DIRECTORIES", 1):
            field.fill("查@结算")
            expect(menu).to_contain_text("搜索范围有限")
            expect(menu).not_to_contain_text("没有匹配")
            field.press("Enter")
            expect(field).to_have_value("查@结算")
            field.press("Escape")
            field.fill("/两张表对账")
            field.press("Enter")
            dlg = page.locator("#home-tplform")
            page.locator("#home-tf-0").fill("结算")
            expect(dlg).to_contain_text("搜索范围有限")
            dlg.get_by_role("button", name="取消", exact=True).click()
        with mock.patch("agent.references.MAX_ENTRIES", 0):
            field.fill("查@行政/结算Q4.CSV")
            expect(menu.get_by_role("option")).to_contain_text("结算Q4.CSV")
            field.press("Tab")
            expect(page.locator("#home-files")).to_contain_text("结算Q4.CSV")
        self.assertFalse(self.e.rt.store.sessions())
        self.assertFalse(self.e.mock.calls)
        self.assertEqual(self.errors, [])

    def test_unresolved_reference_and_command_escape_are_scoped_to_draft(self):
        page, expect = self.page, self.expect
        field, menu = page.locator("#home-input"), page.locator("#hash-menu")
        for text, notice in [("请核对@不存在", "没有匹配"), ("请核对@../越界", "工作区内")]:
            field.fill(text)
            expect(menu).to_contain_text(notice)
            page.locator("#home-send").click()
            expect(field).to_have_value(text)
            expect(menu).to_be_visible()
            field.press("Enter")
            self.assertFalse(self.e.rt.store.sessions())
            field.press("Escape")
            field.fill("")
        field.fill("留着这段文字。")
        page.locator("#home-plus").click()
        page.locator("#plus-menu").get_by_text("指令…", exact=True).click()
        field.press("Escape")
        expect(field).to_have_value("留着这段文字。")
        field.fill("/模板")
        field.press("Enter")
        expect(page.locator("#home-tplform .tf-search")).to_be_visible()
        page.keyboard.press("Escape")
        self.assertFalse(self.e.rt.store.sessions())
        field.fill("普通文字@未知")
        expect(menu).to_contain_text("没有匹配")
        field.press("Escape")
        field.press("Enter")
        expect(page.locator("#composer-input")).to_be_visible()
        self.assertEqual(len(self.e.rt.store.sessions()), 1)
        self.assertEqual(self.errors, [])

    def test_template_search_edit_dirty_and_unknown_command_safety(self):
        page, expect = self.page, self.expect
        field = page.locator("#home-input")
        dlg = page.locator("#home-tplform")
        field.fill("/没有这个功能")
        field.press("Enter")
        expect(page.locator("#slash-menu")).to_contain_text("按 Esc")
        expect(field).to_have_value("/没有这个功能")
        field.fill("/templates 客户拜访")
        field.press("Enter")
        expect(dlg.locator(".tf-search")).to_have_value("客户拜访")
        # 模式切换时 hashchange 可能晚于打开模板。仍在这个草稿中，不能关闭刚打开的窗口。
        page.evaluate("window.dispatchEvent(new HashChangeEvent('hashchange'))")
        expect(dlg.locator(".tf-search")).to_be_focused()
        expect(dlg.locator(".tpl-result")).to_have_count(1)
        page.keyboard.press("Enter")
        customer, editor = dlg.locator("#home-tf-0"), dlg.locator(".tf-preview")
        customer.fill("合成甲")
        expect(editor).to_have_value(re.compile("合成甲"))
        editor.fill("仅本次自定义")
        customer.fill("合成乙")
        expect(editor).to_have_value("仅本次自定义")
        expect(dlg.locator("button[type=submit]")).to_be_disabled()
        dlg.get_by_role("button", name="按填空重新生成").click()
        expect(editor).to_have_value(re.compile("合成乙"))
        editor.fill("/mode full")
        dlg.locator("button[type=submit]").click()
        expect(field).to_have_value("/mode full")
        for which in ("Hspace", "CariAi"):
            page.locator("#mode-switch [role=tab]").filter(has_text=which).click()
        expect(field).to_have_value("/mode full")
        self.assertFalse(self.e.rt.store.sessions())
        self.assertFalse(self.e.mock.calls)
        field.press("Enter")
        expect(page.locator("#composer-input")).to_be_visible()
        self.assertEqual(self.e.cfg.get("approval_mode"), "auto")
        self.assertEqual(self.e.events(page.url.split("/")[-1], ("user_message",))[0]["payload"]["text"], "/mode full")
        self.assertEqual(self.errors, [])

    def test_each_builtin_template_previews_and_inserts_without_model_calls(self):
        from agent import templates
        page, expect = self.page, self.expect
        field, dlg = page.locator("#home-input"), page.locator("#home-tplform")
        for mode, name in (("cariai", "CariAi"), ("hspace", "Hspace")):
            page.locator("#mode-switch [role=tab]").filter(has_text=name).click()
            items = [t for t in templates.all_items(self.e.rt) if t.get("mode") == mode and t["source"] == "builtin"]
            self.assertTrue(items)
            for t in items:
                with self.subTest(mode=mode, title=t["title"]):
                    field.fill("/模板")
                    field.press("Enter")
                    search = dlg.locator(".tf-search")
                    search.fill(t["title"])
                    row = dlg.locator(".tpl-result").filter(has=page.get_by_text(t["title"], exact=True))
                    row.first.click()
                    vals, files = {}, []
                    for i, slot in enumerate(t["params"]):
                        ctl = page.locator("#home-tf-%d" % i)
                        kind = slot["type"]
                        if kind == "file":
                            val = "合成  表%d.csv" % i
                            (Path(self.e.root)/val).write_bytes(b"id,07")
                            files.append(val)
                            ctl.fill(val)
                            expect(dlg.locator(".tf-files:visible")).to_contain_text(val)
                        elif kind == "choice":
                            val = slot["options"][-1]
                            ctl.select_option(val)
                        else:
                            val = {"month": "2026-10", "date": "2026-10-07", "number": "12"}.get(kind, "研发  {{二}}组")
                            ctl.fill(val)
                        vals[slot["name"]] = val
                    expected = templates.render_item(t, vals)["text"]
                    expect(dlg.locator(".tf-preview")).to_have_value(expected)
                    dlg.locator("button[type=submit]").click()
                    expect(dlg).to_be_hidden()
                    expect(field).to_have_value(expected)
                    expect(page.locator("#home-files .att")).to_have_count(len(files))
                    for filename in files:
                        page.locator("#home-files .att").filter(has_text=filename).locator(".att-x").click()
                    field.fill("")
                    self.assertFalse(self.e.rt.store.sessions())
                    self.assertFalse(self.e.mock.calls)
        self.assertEqual(self.errors, [])

    def test_both_stale_sends_keep_the_mode_seen_at_click_and_all_drafts(self):
        page, expect = self.page, self.expect
        page.locator("#home-input").fill("先建原会话")
        page.locator("#home-input").press("Enter")
        field = page.locator("#composer-input")
        expect(field).to_be_visible()
        sid = page.url.split("/")[-1]
        self.assertTrue(self.e.rt.wait_idle(sid, 10))
        held, statuses = [], []
        def intercept(route):
            held.append(route)
            if len(held) > 1:
                route.continue_()
        page.route("**/api/sessions/*/message", intercept)
        page.on("response", lambda resp: statuses.append(resp.status) if resp.url.endswith("/message") else None)
        field.fill("第一条")
        with page.expect_request(lambda r: r.url.endswith("/message")):
            field.press("Enter")
        field.fill("第二条")
        field.press("Enter")
        field.fill("手头的草稿")
        self.assertEqual(len(held), 1)
        self.req("POST", "/api/settings", {"approval_mode": "full"})
        expect(page.locator("#composer-mode")).to_contain_text("全放行")
        with page.expect_response(lambda r: r.url.endswith("/message") and r.request.post_data_json.get("text") == "第二条"):
            held[0].continue_()
        self.assertEqual(len(held), 2)
        self.assertEqual([r.request.headers.get("x-approval-mode") for r in held], ["auto", "auto"])
        self.assertEqual(statuses, [409, 409])
        recover = page.locator("#composer-recover")
        expect(recover).to_contain_text("2 条")
        expect(field).to_have_value("手头的草稿")
        for i, draft in enumerate(("第一条", "第二条", "手头的草稿")):
            if i:
                field.fill("")
            recover.get_by_role("button", name="取回草稿").click()
            expect(field).to_have_value(draft)
        expect(recover).to_be_hidden()
        self.assertEqual(len(self.e.events(sid, ("user_message",))), 1)
        self.assertEqual(self.errors, [])

    def test_mode_follows_another_window_and_rejects_stale_post(self):
        page, expect = self.page, self.expect
        other = page.context.new_page()
        other.goto(self.srv.url())
        expect(other.locator("#home-mode")).to_contain_text("自动")
        page.locator("#home-mode").click()
        page.locator("#mode-menu").get_by_text("全放行", exact=True).click()
        expect(other.locator("#home-mode")).to_contain_text("全放行")
        other.evaluate("location.hash='#/settings/approval'")
        expect(other.locator('[name="approval_mode"][value="full"]')).to_be_checked()
        page.locator("#home-input").fill("/mode manual")
        page.locator("#home-input").press("Enter")
        expect(other.locator('[name="approval_mode"][value="manual"]')).to_be_checked()
        expect(page.locator("#home-mode")).to_contain_text("每步都问")
        held = []
        page.route("**/api/sessions", lambda route: held.append(route))
        draft = "不能在权限更改后自动提交"
        page.locator("#home-input").fill(draft)
        with page.expect_request(lambda req: req.url.endswith("/api/sessions")):
            page.locator("#home-send").click()
        self.assertEqual(held[0].request.headers.get("x-approval-mode"), "manual")
        other.locator('[name="approval_mode"][value="full"]').click()
        expect(other.locator('[name="approval_mode"][value="full"]')).to_be_checked()
        expect(page.locator("#home-mode")).to_contain_text("全放行")
        with page.expect_response(lambda r: r.url.endswith("/api/sessions")) as response:
            held[0].continue_()
        self.assertEqual(response.value.status, 409)
        expect(page.locator("#home-input")).to_have_value(draft)
        self.assertFalse(self.e.rt.store.sessions())
        self.assertEqual(self.errors, [])

    def test_disabling_tool_in_another_window_revokes_pending_card(self):
        page, expect = self.page, self.expect
        other = page.context.new_page()
        other.goto(self.srv.url() + "#/settings/approval")
        self.e.write("复核.txt", "SYNTHETIC-2314")
        self.e.mock.script[:] = [{"tool_calls": [("read_file", {"path": "复核.txt"})]}, {"content": "没有读取。"}]
        page.locator("#home-mode").click()
        page.locator("#mode-menu").get_by_text("每步都问", exact=True).click()
        expect(page.locator("#home-mode")).to_contain_text("每步都问")
        field = page.locator("#home-input")
        field.fill("读复核.txt")
        field.press("Enter")
        expect(page.locator(".approve")).to_contain_text("复核.txt")
        sid = page.url.split("/")[-1]
        aid = self.e.rt.store.actions(sid, states=("awaiting",))[0]["id"]
        select = other.locator('select[data-tool-setting="read_file"]')
        with other.expect_response(lambda r: r.url.endswith("/api/settings/tool")) as saved:
            select.select_option("deny")
        self.assertTrue(saved.value.ok)
        expect(page.locator(".approve")).to_have_count(0)
        self.assertEqual(self.req("POST", "/api/actions/%s/decide" % aid, {"allow": True, "always": True})[0], 409)
        self.assertTrue(self.e.rt.wait_idle(sid, 10))
        self.assertEqual(self.e.rt.store.tool_setting("read_file"), "deny")
        self.assertEqual(self.e.rt.store.action(aid)["state"], "denied")
        self.assertFalse(self.e.events(sid, ("tool_started",)))
        self.assertNotIn("SYNTHETIC-2314", str(self.e.mock.calls))
        self.assertFalse(self.errors)

    def test_create_in_both_modes_and_attach_existing(self):
        page, expect = self.page, self.expect
        for mode, name in (("cariai", "招聘项目"), ("hspace", "合成劳保统计")):
            page.locator("#ms-" + mode).click()
            page.locator("#folder-create").click()
            expect(page.locator("#folder-name")).to_be_focused()
            expect(page.locator("#folder-dialog-title")).to_have_text("新建文件夹")
            page.locator("#folder-name").fill("重名")
            page.locator("#folder-path").fill(self.e.root)
            (Path(self.e.root) / "重名").mkdir(exist_ok=True)
            page.locator("#folder-submit").click()
            expect(page.locator("#folder-error")).to_contain_text("已存在")
            page.locator("#folder-name").fill(name)
            page.locator("#folder-submit").click()
            expect(page.locator("#folder-dialog")).to_be_hidden()
            expect(page.locator("#home-folder")).to_contain_text(name)
            expect(page.locator(".folder-item.is-current")).to_contain_text(name)
            expect(page.locator("#ms-" + mode)).to_have_attribute("aria-selected", "true")
            self.assertEqual(list((Path(self.e.root) / name).iterdir()), [])
            page.reload()
            expect(page.locator("#folder-list")).to_contain_text(name)
        other = Path(self.e.tmp) / "行政共享"
        other.mkdir()
        with mock.patch("agent.picker.pick_folder", return_value={"supported": True, "path": str(other)}):
            page.locator(".folder-add").click()
            expect(page.locator("#home-folder")).to_contain_text(other.name)
        page.locator(".folder-item.is-current .folder-more").click()
        page.locator("#folder-menu").get_by_text("新建子文件夹", exact=True).click()
        expect(page.locator("#folder-path")).to_have_value(str(other.resolve()))
        page.locator("#folder-name").press("Escape")
        expect(page.locator("#folder-dialog")).to_be_hidden()
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(self.errors, [])

    def test_model_card_direct_id_ambiguous_and_offline_cancel(self):
        from fake_openai import FakeOpenAI
        page, expect = self.page, self.expect
        field, card = page.locator("#home-input"), page.locator("#slash-card")
        first = FakeOpenAI("合成服务甲", model="plain")
        second = FakeOpenAI("合成服务乙", model="other")
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        first.extra_models = ["extra", "same"]
        second.extra_models = ["same"]
        self.e.cfg.update({"endpoints": [first.endpoint(), second.endpoint()]})
        expect(page.locator("#home-model")).to_contain_text("plain")

        def command(text):
            field.fill(text)
            field.press("Enter")

        command("/model")
        expect(card).to_contain_text("extra")
        page.keyboard.press("Escape")
        command("/model extra")
        expect(page.locator("#home-model")).to_contain_text("extra")
        self.assertEqual(self.e.cfg.get("endpoints")[0]["model"], "extra")
        command("/model same")
        expect(page.locator("#toasts")).to_contain_text("多个同名")
        self.assertEqual(self.e.cfg.get("endpoints")[0]["model"], "extra")
        second.down = True
        notices = []

        def cancel(dialog):
            notices.append(dialog.message)
            dialog.dismiss()
        page.once("dialog", cancel)
        with page.expect_event("dialog"):
            command("/model 服务乙")
        self.assertIn("其他服务", notices[0])
        self.assertEqual(self.e.cfg.get("endpoints")[0]["model"], "extra")
        self.assertFalse(self.e.rt.store.sessions())
        self.assertFalse(self.errors)

    def test_dispatch_strategy_and_parallel_limits_persist_independently(self):
        page, expect = self.page, self.expect
        page.goto(self.srv.url() + "#/settings/chat")
        strategy, groups, width = [page.get_by_label(label, exact=True)
                                   for label in ("附件分工策略", "同时运行的子任务上限", "同一批最多同时读几份")]
        expect(strategy).to_have_value("0")
        expect(groups).to_have_value("3")
        expect(width).to_have_value("10")
        for field, value in ((strategy, "1"), (groups, "2"), (width, "1")):
            with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST") as response:
                field.select_option(value)
            self.assertTrue(response.value.ok)
        page.reload()
        for field, value in ((strategy, "1"), (groups, "2"), (width, "1")):
            expect(field).to_have_value(value)
        from agent import toolbatch
        self.assertEqual(self.e.cfg.get("subagents", "strategy"), "groups")
        self.assertEqual(self.e.rt.sub_limits()["max_parallel"], 2)
        self.assertEqual(toolbatch.width(self.e.cfg), 1)
        self.assertFalse(self.errors)

    def test_service_budget_controls_persist_and_follow_the_selected_model(self):
        from fake_openai import FakeOpenAI
        fake = FakeOpenAI("合成服务", model="on-site", vision=True)
        self.addCleanup(fake.close)
        self.e.cfg.update({"endpoints": [fake.endpoint(kind="vllm", caps={"vision": True}, context_window=32768)]})
        page, expect = self.page, self.expect
        page.goto(self.srv.url() + "#/settings/model")
        area = page.locator("#settings-model")
        count = area.get_by_role("textbox", name="每次最多图片")
        policy = area.get_by_role("combobox", name="上下文来源")
        expect(policy).to_have_value("catalog")          # 版本 37：默认"服务没报时按模型名认"
        # 版本 38：这几项收在"更多设置"里。这条服务手填过上下文大小和看图，所以默认展开，标题上写着改了几项
        more = area.locator("details.ep-adv").first
        tag = more.locator(".ep-adv-tag")
        expect(more).to_have_attribute("open", "")
        expect(tag).to_have_text("已改 2 项")
        count.fill("2")
        expect(tag).to_have_text("已改 3 项")
        weight = area.get_by_role("textbox", name="每张图预留")
        mode = area.get_by_role("combobox", name="思考参数")
        weight.fill("1500")
        mode.select_option("deepseek_off")
        policy.select_option("service")
        save = area.get_by_role("button", name="保存", exact=True).first
        with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
            save.click()
        page.reload()
        expect(more).to_have_attribute("open", "")
        expect(tag).to_have_text("已改 6 项")
        expect(policy).to_have_value("service")
        self.assertIs(self.e.cfg.get("endpoints")[0]["context_from_name"], False)
        expect(count).to_have_value("2")
        expect(weight).to_have_value("1500")
        expect(mode).to_have_value("deepseek_off")
        area.locator("input[list]").first.fill("next-model")
        with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
            save.click()
        page.reload()
        expect(tag).to_have_text("已改 1 项")             # 换了模型：给原来那个模型填的数跟着清掉，"上下文来源"是这台服务的，留着
        expect(count).to_have_value("")
        expect(weight).to_have_value("")
        expect(mode).to_have_value("auto")
        endpoint = self.e.cfg.get("endpoints")[0]
        self.assertEqual(endpoint["model"], "next-model")
        self.assertNotIn("max_images", endpoint)
        self.assertNotIn("caps", endpoint)
        self.assertNotIn("context_window", endpoint)
        page.locator("#new-task").click()
        expect(page.locator("#home-model")).to_contain_text("next-model")
        self.assertEqual(self.errors, [])

    def test_untouched_model_card_keeps_the_rarely_used_settings_folded(self):
        """版本 38：模型卡片上平时不用动的 7 项默认收起，点"更多设置"才展开；收起时照样保存，不丢东西。"""
        from fake_openai import FakeOpenAI
        fake = FakeOpenAI("合成服务", model="on-site", vision=True)
        self.addCleanup(fake.close)
        self.e.cfg.update({"endpoints": [fake.endpoint()]})
        page, expect = self.page, self.expect
        page.goto(self.srv.url() + "#/settings/model")
        area = page.locator("#settings-model")
        more = area.locator("details.ep-adv").first
        size = area.get_by_role("textbox", name="上下文大小")
        expect(more.locator("summary")).to_contain_text("更多设置")
        expect(more).not_to_have_attribute("open", "")
        expect(size).to_be_hidden()
        expect(more.locator(".ep-adv-tag")).to_be_hidden()
        expect(area.locator(".ep-facts").first).to_be_visible()          # 现在按多大算、能不能看图，这一行一直在
        save = area.get_by_role("button", name="保存", exact=True).first
        with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
            save.click()
        endpoint = self.e.cfg.get("endpoints")[0]
        for key in ("context_window", "max_output", "max_images", "image_tokens", "thinking_request", "context_from_name"):
            self.assertNotIn(key, endpoint)
        more.locator("summary").click()
        expect(size).to_be_visible()
        size.fill("65536")
        expect(more.locator(".ep-adv-tag")).to_have_text("已改 1 项")
        more.locator("summary").click()                                  # 收起来再保存：填的数照样存下
        expect(size).to_be_hidden()
        with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
            save.click()
        self.assertEqual(self.e.cfg.get("endpoints")[0]["context_window"], 65536)
        self.assertEqual(self.errors, [])

    def test_trace_selects_one_turn_and_never_submits_or_reads_documents(self):
        page, expect, store = self.page, self.expect, self.e.rt.store
        for mode, width in (("cariai", 1260), ("hspace", 390)):
            sid = store.add_session(self.e.ws["id"], mode + " 合成交接", mode=mode)["id"]
            first = store.add_event(sid, "user_message", {"text": "不在轨迹显示的内容", "files": ["合成/交接表.xlsx"]})["seq"]
            store.add_event(sid, "model_retry", {"reason": "reconnect", "http_status": 503})
            store.add_event(sid, "summary", {"text": "摘要原文不外显", "automatic": True})
            store.add_event(sid, "status", {"status": "done", "verification_gap": "file"})
            store.add_event(sid, "user_message", {"text": "回执甲"})
            store.add_event(sid, "assistant_message", {"content": "已收到"})
            store.set_session(sid, status="done")
            before = store.last_seq()
            page.set_viewport_size({"width": width, "height": 850})
            page.goto(self.srv.url() + "#/" + mode + "/task/" + sid)
            expect(page.locator("#task-title")).to_contain_text(mode)
            page.locator("#btn-trace").click()
            trace = page.locator("#trace-dialog")
            expect(trace.locator("#trace-turn option")).to_have_count(2)
            expect(trace.locator("#trace-files .trace-badge")).to_have_text("0")
            trace.locator("#trace-turn").select_option(str(first))
            expect(trace.locator("#trace-files .trace-badge")).to_have_text("1")
            trace.locator("#trace-filter").select_option("attention")
            trace.locator("#trace-search").fill("503")
            expect(trace.locator(".trace-point")).to_have_count(1)
            trace.locator(".trace-point").click()
            expect(trace.locator(".trace-inspect")).to_contain_text("HTTP 503")
            trace.locator("#trace-files").click()
            expect(trace.locator(".trace-file")).to_contain_text("未见读取记录")
            expect(trace).not_to_contain_text("不在轨迹显示的内容")
            expect(trace).not_to_contain_text("摘要原文不外显")
            self.assertTrue(trace.evaluate("d => d.scrollWidth <= d.clientWidth + 1"))
            page.keyboard.press("Escape")
            expect(trace).not_to_be_visible()
            self.assertEqual(store.last_seq(), before)
        self.assertFalse(self.e.mock.calls)
        self.assertFalse(self.errors)

    def test_archive_keeps_threads_findable_and_reversible_in_both_modes(self):
        rt, page, expect = self.e.rt, self.page, self.expect
        for mode in ("cariai", "hspace"):
            sid = rt.store.add_session(self.e.ws["id"], mode + " 归档样本", mode=mode)["id"]
            rt.store.set_session(sid, status="done")
        page.reload()
        group = page.locator("#task-list .task-archive")
        for mode in ("cariai", "hspace"):
            page.locator("#ms-" + mode).click()
            page.locator("#task-list > a").click()
            title = mode + " 归档样本"
            expect(page.locator("#task-title")).to_have_text(title)
            page.locator("#btn-more").click()
            page.locator("#task-menu").get_by_text("归档对话", exact=True).click()
            expect(group.locator("a")).to_contain_text(title)
            expect(page.locator("#toasts .toast-info").last).to_contain_text("已归档")
            expect(page.locator("#task-list > a")).to_have_count(0)
            page.locator("#new-task").click()
            expect(page.locator("#home-model")).to_be_visible()
            page.reload()
            expect(group.locator("summary")).to_contain_text("已归档")
            expect(group.locator("a")).to_be_hidden()
            page.locator("#search-toggle").click()
            page.locator("#task-search").fill("归档样本")
            expect(page.locator("#task-list .search-hit")).to_contain_text(title)
            page.locator("#task-search").press("Escape")
            group.locator("summary").click()
            group.locator("a").click()
            expect(page.locator("#task-title")).to_have_text(title)
            page.locator("#btn-more").click()
            page.locator("#task-menu").get_by_text("移回对话列表", exact=True).click()
            expect(page.locator("#task-list > a")).to_contain_text(title)
            expect(group).to_have_count(0)
        page.locator("#btn-more").click()
        page.locator("#task-menu").get_by_text("归档对话", exact=True).click()
        expect(group).to_have_count(1)
        page.locator("#toasts").get_by_role("button", name="撤销").click()
        expect(group).to_have_count(0)
        self.assertEqual(self.errors, [])

    def test_workspace_tree_search_model_and_mode_isolation(self):
        page, expect = self.page, self.expect
        for mode in ("cariai", "hspace"):
            sid = self.e.rt.store.add_session(self.e.ws["id"], mode + " 办公台账", mode=mode)["id"]
            self.e.rt.store.set_session(sid, status="done")
        page.reload()
        for mode in ("cariai", "hspace"):
            page.locator("#ms-" + mode).click()
            expect(page.locator("#folder-list #task-list a")).to_have_count(1)
            expect(page.locator("#task-list")).to_contain_text(mode + " 办公台账")
            page.locator("#search-toggle").click()
            expect(page.locator("#task-search")).to_be_focused()
            page.locator("#task-search").press("Escape")
            expect(page.locator("#task-search")).to_be_hidden()
            page.locator("#task-list a").first.click()
            expect(page.locator("#task-title")).to_have_text(mode + " 办公台账")
            expect(page.locator("#composer-model")).to_be_visible()
            page.locator("#new-task").click()
            expect(page.locator("#home-model")).to_be_visible()
        self.assertEqual(self.errors, [])

    def test_hspace_citation_links_to_the_original_section_on_narrow_layout(self):
        from agent import kb
        from agent.loop import Runner, write_result
        from agent.tools import REGISTRY
        rt, page, expect = self.e.rt, self.page, self.expect
        library = Path(self.e.root) / "合成制度"
        library.mkdir()
        (library / "入职指引.md").write_text("# 新员工入职指引\n\n请在第一周登记物品，签收门禁卡。\n", encoding="utf-8")
        lib = kb.create_library(rt.store, "员工手册")
        kb.add_source(rt.store, lib["id"], str(library))
        rt.kb.indexer.enqueue(lib["id"])
        self.assertTrue(rt.kb.indexer.wait_idle(15))
        sid = rt.store.add_session(self.e.ws["id"], "查入职流程", mode="hspace")["id"]
        ctx = Runner(rt, sid, self.e.mock).ctx
        call = {"id": "s1", "name": "kb_search", "arguments": {"query": "新员工入职指引"}}
        rt.emit(sid, "user_message", {"text": "入职时要领什么？"})
        rt.emit(sid, "assistant_message", {"content": "", "tool_calls": [call]})
        result = REGISTRY["kb_search"].handler(ctx, **call["arguments"])
        self.assertIn("门禁卡", str(result))
        write_result(rt, sid, call, True, str(result), extra=result.extra)
        rt.emit(sid, "assistant_message", {"content": "第一周签收门禁卡。[1]", "tool_calls": []})
        rt.store.set_session(sid, status="done")
        page.reload()
        page.locator("#ms-hspace").click()
        page.locator("#task-list a").filter(has_text="查入职流程").click()
        expect(page.locator("button.cite")).to_be_visible()
        page.set_viewport_size({"width": 360, "height": 752})
        page.locator("button.cite").click()
        expect(page.locator("#rp-sources")).to_contain_text("入职指引.md")
        page.locator("#rp-sources").get_by_text("看整节").click()
        expect(page.locator(".pv-section")).to_contain_text("第一周登记物品")
        self.assertTrue(page.locator("#rightpane").evaluate("e => e.scrollWidth <= e.clientWidth + 1"))
        self.assertFalse(self.errors)

    def test_at_attaches_original_once_no_copy_or_cross_workspace_leak(self):
        page, expect = self.page, self.expect
        folder = Path(self.e.root) / "合成 材料"
        folder.mkdir()
        orig = folder / "入职表.csv"
        orig.write_bytes(b"record,id\nfake,42\n")
        home = page.locator("#home-input")
        home.fill("联系 hr@example.test")
        expect(page.locator("#hash-menu")).to_be_hidden()
        for mode in ("cariai", "hspace"):
            page.locator("#ms-" + mode).click()
            home.fill("请核对 @合成")
            expect(page.locator("#hash-menu")).to_contain_text("合成 材料")
            home.press("Tab")
            expect(page.locator("#hash-menu")).to_contain_text(orig.name)
            home.press("Enter")
            expect(page.locator("#home-files")).to_contain_text(orig.name)
            expect(home).to_have_value("请核对 ")
            home.fill("请核对 @合成 材料/入职")
            expect(page.locator("#hash-menu")).to_contain_text(orig.name)
            home.press("Enter")
            expect(page.locator("#home-files .att")).to_have_count(1)
            page.locator("#home-send").click()
            page.locator("#composer-input").wait_for()
            sid = page.url.split("/")[-1]
            self.assertTrue(wait_until(lambda: self.e.events(sid, ("user_message",))))
            event = self.e.events(sid, ("user_message",))[0]
            self.assertEqual(event["payload"]["files"], ["合成 材料/入职表.csv"])
            self.assertEqual(self.e.rt.store.session(sid)["mode"], mode)
            self.assertEqual(orig.read_bytes(), b"record,id\nfake,42\n")
            self.assertFalse((Path(self.e.root)/"上传").exists())
            page.locator("#new-task").click()
        self.assertEqual(self.errors, [])

    def test_local_drafts_stay_in_their_project_and_mode(self):
        import base64
        self.e.cfg.update({"model": {"caps": {"vision": True}}})
        page, expect = self.page, self.expect
        page.reload()
        home, images = page.locator("#home-input"), page.locator("#home-images img")
        home.fill("仅限招聘项目的合成草稿")
        picker = page.locator("#file-any")
        picker.evaluate("(e) => e.setAttribute('data-for','home')")
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        picker.set_input_files({"name": "合成图片.png", "mimeType": "image/png", "buffer": png})
        expect(images).to_have_count(1)
        page.locator("#folder-create").click()
        page.locator("#folder-path").fill(self.e.root)
        page.locator("#folder-name").fill("另一项目")
        page.locator("#folder-submit").click()
        expect(page.locator("#home-folder")).to_contain_text("另一项目")
        self.assertEqual([home.input_value(), images.count()], ["", 0])
        home.fill("仅限另一项目")
        page.locator("#ms-hspace").click()
        expect(home).to_have_value("")
        home.fill("Hspace 草稿")
        page.locator("#ms-cariai").click()
        expect(home).to_have_value("仅限另一项目")
        page.locator('.folder-open').filter(has_text=self.e.ws["name"]).first.click()
        expect(home).to_have_value("仅限招聘项目的合成草稿")
        expect(images).to_have_count(1)
        # 草稿只保存在本次页面内存。切换、关闭不会把未发送的正文写入本机浏览器存储。
        self.assertNotIn("合成草稿", page.evaluate("JSON.stringify([localStorage,sessionStorage])"))
        page.reload()
        expect(home).to_have_value("")
        expect(images).to_have_count(0)
        self.assertEqual(self.errors, [])

    def test_thread_drafts_do_not_cross_sessions(self):
        page, expect = self.page, self.expect
        for title in ("入职核对", "报销登记"):
            sid = self.e.rt.store.add_session(self.e.ws["id"], title, mode="cariai")["id"]
            self.e.rt.store.set_session(sid, status="done")
        page.reload()
        def select(title):
            page.locator("#task-list a").filter(has_text=title).click()
            expect(page.locator("#task-title")).to_have_text(title)
        field = page.locator("#composer-input")
        select("入职核对")
        field.fill("只发给入职任务的合成文字")
        select("报销登记")
        self.assertEqual(field.input_value(), "")
        field.fill("第二条合成草稿")
        select("入职核对")
        expect(field).to_have_value("只发给入职任务的合成文字")
        self.assertEqual(self.errors, [])

    def test_late_new_session_receipt_does_not_overwrite_another_mode(self):
        page, expect = self.page, self.expect
        held = []
        page.route("**/api/sessions", lambda route: held.append(route) if route.request.method == "POST" else route.continue_())
        field = page.locator("#home-input")
        field.fill("发送合成记录")
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/sessions")):
            page.locator("#home-send").click()
        page.locator("#ms-hspace").click()
        field.fill("Hspace 待发内容")
        self.assertEqual(len(held), 1)
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/sessions")):
            held[0].continue_()
        expect(page.locator("#home-send")).to_be_enabled()
        expect(page.locator("#ms-hspace")).to_have_attribute("aria-selected", "true")
        expect(field).to_have_value("Hspace 待发内容")
        page.locator("#ms-cariai").click()
        expect(field).to_have_value("")
        expect(page.locator("#task-list")).to_contain_text("发送合成记录")
        self.assertEqual(self.errors, [])
