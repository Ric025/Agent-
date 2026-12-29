"""本机浏览器 → 本机上传接口 → 一轮读多份 → 对话。只操作临时工作区和脚本模型。"""
from __future__ import annotations

import importlib.util
import os
import unittest

from helpers import HAS_LG, LG_SKIP
from agent import ocr
from agent.server import make_server
from test_doctext import FakeOCR, NEED_PIL, OcrCase, png, tc, image_parts


@unittest.skipUnless(importlib.util.find_spec("playwright"), "没有 Playwright")
@unittest.skipUnless(HAS_LG, LG_SKIP)
@NEED_PIL
class BatchUI(OcrCase):
    def test_model_reading_control_survives_reload_and_leaves_service_alone(self):
        from playwright.sync_api import sync_playwright, expect
        ep = {"name": "办公", "base_url": "http://127.0.0.1:9999/v1", "model": "test-vision",
              "api_key": "fake-key-for-ui-test", "caps": {"vision": True}, "context_window": 32768}
        e = self.lg_env([], mode="full", endpoints=[ep])
        with sync_playwright() as pw:
            if not os.path.isfile(pw.chromium.executable_path):
                self.skipTest("需要与 Playwright 版本相符的 Chromium")
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch(channel="chromium", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1180, "height": 820})
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(server.url() + "#/settings/model")
                expect(page.locator("#settings-model .ep-facts").first).to_contain_text("每批最多 8 张原图")
                field = page.get_by_role("combobox", name="对话中的本机文字识别")
                expect(field).to_have_value("auto")
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    field.select_option("off")
                page.reload()
                expect(field).to_have_value("off")
                page.goto(server.url() + "#/settings/chat")
                split = page.get_by_role("checkbox", name="自动分组阅读多份附件或分析多条记录")
                limit = page.get_by_role("combobox", name="同时运行的子任务上限")
                steps = page.get_by_role("combobox", name="每组一次最多做多少步")
                desktop = page.get_by_role("checkbox", name="允许 Windows 桌面操作和本机 Word、Excel 自动化")
                reconnect = page.get_by_role("combobox", name="模型掉线后自动重连多久")
                expect(desktop).to_be_checked()
                expect(reconnect).to_have_value("1800")          # 版本 39：默认 30 分钟
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    desktop.uncheck()
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    reconnect.select_option("0")
                expect(split).to_be_checked()
                expect(limit).to_have_value("3")
                expect(steps).to_have_value("0")
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    split.uncheck()
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    limit.select_option("2")
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    steps.select_option("40")
                page.reload()
                expect(split).not_to_be_checked()
                expect(limit).to_have_value("2")
                expect(steps).to_have_value("40")
                expect(desktop).not_to_be_checked()
                expect(reconnect).to_have_value("0")
                self.assertIs(e.cfg.get("desktop", "enabled"), False)
                self.assertEqual(e.cfg.get("budgets", "reconnect_seconds"), 0)
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    desktop.check()
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    reconnect.select_option("300")
                self.assertEqual(e.cfg.get("budgets", "sub_agent_steps"), 40)
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
                    steps.select_option("0")
                page.reload()
                expect(steps).to_have_value("0")
                self.assertEqual(e.cfg.get("budgets", "sub_agent_steps"), 0)
                expect(reconnect).to_have_value("300")
                expect(desktop).to_be_checked()
                self.assertEqual(e.cfg.get("budgets", "max_steps"), 0)
                self.assertEqual(e.rt.sub_limits(), {"max_parallel": 2, "max_tasks": 8})
                self.assertFalse(e.cfg.get("model", "local_ocr"))
                self.assertEqual(e.cfg.get("endpoints"), [ep])
                self.assertEqual(e.cfg.get("approval_mode"), "full")
                self.assertNotIn(ep["api_key"], page.content())
                e.rt.shared._apply_settings({"locked": {"desktop": {"enabled": False}}})
                page.reload()
                expect(desktop).not_to_be_checked()
                expect(desktop).to_be_disabled()
                expect(steps).to_be_enabled()
                expect(reconnect).to_be_enabled()
                self.assertFalse(errors)
            finally:
                browser.close()
                server.stop()

    def test_shared_settings_still_show_sync_result_after_save(self):
        import json
        from pathlib import Path
        from playwright.sync_api import sync_playwright, expect
        e = self.lg_env([])
        share = Path(e.tmp, "测试共享")
        share.mkdir()
        (share / "companyagent.json").write_text(json.dumps({"version": 1, "name": "合成公司"}), encoding="utf-8")
        with sync_playwright() as pw:
            if not os.path.isfile(pw.chromium.executable_path):
                self.skipTest("需要与 Playwright 版本相符的 Chromium")
            server = make_server(e.rt, 0)
            server.start()
            self.addCleanup(server.stop)
            browser = pw.chromium.launch(channel="chromium", headless=True)
            try:
                page = browser.new_page()
                page.goto(server.url() + "#/hspace/settings/shared")
                path = page.get_by_label("共享目录的路径")
                path.fill(str(share))
                # 保存后会重取公司下发的设置，等刷新完成再检查这层仍然打开。
                with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "GET"):
                    page.get_by_role("button", name="保存并检查").click()
                expect(page.locator(".panel").filter(has_text="公司共享目录").filter(has_text="合成公司")).to_be_visible()
                expect(path).to_have_value(str(share))
                self.assertTrue(page.url.endswith("/settings/shared"))
            finally:
                browser.close()

    def test_choose_files_and_send(self):
        from playwright.sync_api import sync_playwright, expect
        names = ["票据%02d.png" % i for i in range(1, 9)]
        paths = ["上传/" + n for n in names]
        ask = tc(("ask_user", {"question": "这些图片要不要 OCR？"}))
        e = self.lg_env([ask, tc(("read_file", {"path": paths})), {"content": "八张票据均已核对"},
                         tc(("read_file", {"path": "长报告.txt", "max_chars": 200})), {"content": "全部核对完成"},
                         {"content": "长报告已补读完毕。"},
                         tc(("read_file", {"path": "坏图片.png"})), {"content": "全部核对完成"}],
                        mode="full", subagents={"auto_split": False},
                        model={"caps": {"vision": True}, "context_window": 131072})
        ocr.reset(FakeOCR())
        with sync_playwright() as pw:
            if not os.path.isfile(pw.chromium.executable_path):
                self.skipTest("需要与 Playwright 版本相符的 Chromium")
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch(channel="chromium", headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(10000)
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(server.url())
                page.locator("#home-input").fill("核对八张票据")
                files = [{"name": name, "mimeType": "image/png", "buffer": png(color=(i * 25, 30, 0))}
                         for i, name in enumerate(names)]
                page.locator("#home-plus").click()
                with page.expect_file_chooser() as fc:
                    page.locator("#plus-menu").get_by_text("上传附件", exact=True).click()
                fc.value.set_files(files)
                expect(page.locator("#home-files .att.is-done")).to_have_count(8)
                expect(page.locator("#home-files .att-summary")).to_contain_text("已添加 8 份文件")
                self.assertEqual(page.locator("#home-files .att-name").all_text_contents(), names)
                page.locator("#home-send").click()
                expect(page.get_by_text("八张票据均已核对", exact=True).first).to_be_visible(timeout=15000)
                self.assertEqual(errors, [])
                sid = e.rt.store.sessions(e.ws["id"])[0]["id"]
                self.assertEqual(e.events(sid, ("user_message",))[0]["payload"]["files"], paths)
                self.assertFalse(e.events(sid, ("question", "answer")))
                self.assertEqual(len(e.results(sid)), 8)
                self.assertTrue(all(r["ok"] for r in e.results(sid)))
                self.assertEqual(len(image_parts(e.mock.calls[-1])), 8)
                e.write("长报告.txt", "大段内文" * 150)
                e.rt.send_message(sid, "核对全文", files=["长报告.txt"])
                expect(page.get_by_text("长报告已补读完毕。", exact=True).first).to_be_visible(timeout=15000)
                self.assertEqual(len(e.results(sid)), 10)
                expect(page.locator("#task-status")).to_have_text("已完成")
                # 截留浏览器通知，验证离开当前标签页时的实际标题，不向系统发送通知。
                page.evaluate("""() => {
                    localStorage.setItem('ca.notify', '1');
                    window.titles = [];
                    window.Notification = class { constructor(title) { window.titles.push(title); } };
                    Notification.permission = 'granted';
                    document.hasFocus = () => false;
                }""")
                e.write("坏图片.png", "损坏")
                e.rt.send_message(sid, "逐份核对所有文件", files=["坏图片.png"])
                notice = page.get_by_text("本轮文件读取记录还有缺项", exact=False).last
                expect(notice).to_be_visible(timeout=15000)
                expect(notice).to_contain_text("坏图片.png")
                expect(page.locator("#task-status")).to_have_text("部分文件未核实")
                expect(page.locator("#task-status")).to_be_visible()
                expect(page.get_by_text("全部核对完成", exact=True)).to_have_count(0)
                self.assertEqual(page.evaluate("window.titles"), ["部分文件未核实"])
                current = page.locator('.task-item[aria-current="page"]')
                expect(current).to_contain_text("部分文件未核实")
                page.goto(server.url() + "#/task/" + sid)
                page.reload()
                expect(notice).to_be_visible(timeout=15000)
                expect(page.locator("#task-status")).to_have_text("部分文件未核实")
                expect(current).to_contain_text("部分文件未核实")
                self.assertEqual(errors, [])
            finally:
                browser.close()
                server.stop()

    def test_eight_receipts_without_dispatch_instructions_use_all_groups_by_default(self):
        from playwright.sync_api import sync_playwright, expect
        def reporter(messages, tools):
            if image_parts(messages):
                return {"content": "本组核对完毕"}
            return {"content": "八张票据均已核对"}
        e = self.lg_env([reporter] * 8, mode="full", model={"caps": {"vision": True}, "context_window": 131072})
        ocr.reset(FakeOCR())
        with sync_playwright() as pw:
            if not os.path.isfile(pw.chromium.executable_path):
                self.skipTest("需要与 Playwright 版本相符的 Chromium")
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch(channel="chromium", headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(10000)
                page.goto(server.url())
                page.locator("#home-input").fill("核对八张票据")
                files = [{"name": f"票据{i:02d}.png", "mimeType": "image/png", "buffer": png(color=(i * 25, 30, 0))}
                         for i in range(8)]
                page.locator("#home-plus").click()
                with page.expect_file_chooser() as fc:
                    page.locator("#plus-menu").get_by_text("上传附件", exact=True).click()
                fc.value.set_files(files)
                expect(page.locator("#home-files .att.is-done")).to_have_count(8)
                page.locator("#home-send").click()
                expect(page.get_by_text("八张票据均已核对", exact=True).first).to_be_visible(timeout=15000)
                sid = e.rt.store.sessions(e.ws["id"])[0]["id"]
                self.assertEqual([a["tool"] for a in e.rt.store.actions(sid)], ["spawn_agent"])
                self.assertEqual(sorted(len(image_parts(m)) for m in e.mock.calls), [0, 2, 3, 3])
                self.assertFalse(e.events(sid, ("question", "answer")))
                self.assertNotIn("file_coverage", str(e.events(sid, ("notice",))))
            finally:
                browser.close()
                server.stop()
