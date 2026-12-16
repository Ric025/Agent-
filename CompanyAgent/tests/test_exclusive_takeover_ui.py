"""员工从实际网页面板发起接管，输入失败或窗口重新打开时保留原卡。"""
import importlib.util
import threading
import unittest
from unittest.mock import patch

from agent import browser
from helpers import ApiCase, wait_until
from websites import Site


@unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright 和本机浏览器")
class ManualTakeover(ApiCase):
    env_kw = {"mode": "full", "browser": {"allow_local": True, "allowed_domains": ["127.0.0.1"]}}

    def test_takeover_reconnect_and_return_original_card(self):
        from playwright.sync_api import sync_playwright

        try:
            exe, _ = browser.pick_browser(self.e.cfg)
        except browser.BrowserError as err:
            self.skipTest(str(err))
        office = Site()
        self.addCleanup(office.close)
        sid = self.e.new_session()
        path = "/api/sessions/" + sid
        manager = browser.get(self.e.rt)
        manager.open(sid, office.url("/table"))
        # 固定住“接管已生效、旧模型线程还没退出”的窗口。此时普通发言必须可以排队。
        entered, release = threading.Event(), threading.Event()
        original = self.e.rt._end

        def hold_exit(*args, **kwargs):
            entered.set()
            release.wait(25)
            return original(*args, **kwargs)

        delay = patch.object(self.e.rt, "_end", hold_exit)
        delay.start()
        self.addCleanup(delay.stop)
        self.addCleanup(release.set)
        self.e.mock.script[:] = [{"content": "第一轮仍在运行", "delay": 30}, {"content": "继续核对原清单"}, {"content": "已整理"}]
        self.e.rt.send_message(sid, "核对办公清单")
        self.assertTrue(wait_until(lambda: self.e.mock.calls, 6))

        with sync_playwright() as pw:
            chrome = pw.chromium.launch(headless=True, executable_path=exe)
            context = chrome.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.set_default_timeout(6000)
            page.goto(self.srv.url() + "#/task/" + sid)
            toggle = page.locator("#btn-web-toggle")
            if toggle.get_attribute("aria-expanded") != "true":
                toggle.click()
            with page.expect_response(lambda r: r.url.endswith(path + "/takeover")) as take:
                page.get_by_role("button", name="我来操作", exact=True).click()
            self.assertTrue(take.value.ok)
            seq = take.value.json()["question_seq"]
            card = page.locator(".hc-card")
            card.get_by_text("你正在操作原网页", exact=True).wait_for()
            self.assertTrue(entered.wait(5))
            page.reload()
            card.get_by_text("你正在操作原网页", exact=True).wait_for()
            self.assertTrue(self.e.rt.is_stopping(sid))

            field = page.locator("#composer-input")
            field.fill("另整理一份")
            self.assertTrue(page.locator("#composer-send").is_enabled(), "接管时普通发言应该排队")
            with page.expect_response(lambda r: r.url.endswith(path + "/message")) as queued:
                field.press("Enter")
            self.assertTrue(queued.value.json()["queued"])
            self.assertEqual(self.e.status(sid), "waiting_input")
            self.assertEqual(len(self.e.mock.calls), 1)
            release.set()
            self.assertEqual(page.locator("#composer-queue").get_by_role("button", name="现在就说").count(), 0)
            page.close()

            page = context.new_page()
            page.set_default_timeout(6000)
            page.goto(self.srv.url())
            home = page.locator("#home-input")
            # 原网页的第一帧晚于任务卡到达，不能把放大的 1×1 占位图交给员工点击。
            first_frame = []
            def hold_frame(route):
                first_frame.append(route)
                page.evaluate("window.waitingForTestFrame = true")
            page.route("**/api/browser/view?**", hold_frame, times=1)
            home.fill("/resume")
            home.press("Enter")
            card = page.locator(".hc-card")
            done = card.get_by_role("button", name="我做完了，继续", exact=True)
            done.wait_for()
            field = page.locator("#composer-input")
            for message in ("继续", "我做完了，继续"):
                field.fill(message)
                field.press("Enter")
            page.wait_for_function("window.waitingForTestFrame === true")
            self.assertEqual(self.e.events(sid, ("answer",)), [])
            self.assertEqual(len(self.e.mock.calls), 1)
            self.assertEqual(len(first_frame), 1)
            self.assertFalse(page.locator("#wp-img").is_visible())
            self.assertTrue(page.locator(".wp-frame-wait").is_visible())
            first_frame[0].continue_()

            # 把一次真实点击留在途，员工提前点交还。网站操作传送失败时应保留控制权。
            pending = []
            def hold_click(route):
                if route.request.post_data_json.get("kind") == "click":
                    pending.append(route)
                else:
                    route.continue_()
            page.route("**/api/browser/input", hold_click)
            with page.expect_request(lambda r: r.url.endswith("/api/browser/input") and r.post_data_json.get("kind") == "click"):
                page.locator("#wp-img").click(position={"x": 5, "y": 5})
            self.assertFalse(page.locator(".wp-frame-wait").is_visible())
            done.click()
            self.assertEqual(len(pending), 1)
            pending[0].fulfill(status=409, content_type="application/json", body='{"error":"input failed"}')
            page.locator("#toasts").get_by_text("有网页操作没能送达。请核对网页上的结果，再点交还。", exact=True).wait_for()
            self.assertEqual(self.e.events(sid, ("answer",)), [])
            self.assertEqual(self.e.status(sid), "waiting_input")

            # 员工已点交还，再到达的网页弹框要能解除等待，原点击仍然只送一次。
            with page.expect_request(lambda r: r.url.endswith("/api/browser/input") and r.post_data_json.get("kind") == "click"):
                page.locator("#wp-img").click(position={"x": 6, "y": 6})
            with page.expect_response(lambda r: "/api/browser/state?" in r.url):
                done.click()
            manager.call(lambda d: manager.tab(sid).handle["page"].evaluate(
                "() => { setTimeout(() => confirm('确认保存清单？'), 20); }"))
            dialog = page.locator("#wp-dialog")
            dialog.get_by_text("确认保存清单？", exact=True).wait_for()
            page.locator("#toasts").get_by_text("请先处理网页弹框，再点「我做完了，继续」。", exact=True).wait_for()
            self.assertEqual(self.e.events(sid, ("answer",)), [])
            # 定时查询标题可能比弹框事件晚返回。刷新页面信息不应移除员工正要按的按钮。
            confirm = dialog.get_by_role("button", name="确定", exact=True).element_handle()
            manager._publish(sid, {"open": True, "title": "办公清单", "url": office.url("/table")}, "清单信息已更新")
            page.locator("#toasts").get_by_text("清单信息已更新", exact=True).wait_for()
            self.assertTrue(confirm.evaluate("e => e.isConnected"), "普通网页状态刷新移除了待答复的弹框")
            page.route("**/api/browser/dialog", lambda route: route.fulfill(
                status=200, content_type="application/json", body='{"ok":false}'), times=1)
            with page.expect_request("**/api/browser/dialog") as attempt:
                dialog.get_by_role("button", name="确定", exact=True).click()
            self.assertEqual(attempt.value.post_data_json.get("dialog_id"), manager.view_state(sid)["dialog"]["dialog_id"])
            page.locator("#toasts").get_by_text("网页未收到这次弹框答复，请核对后重试。", exact=True).wait_for()
            dialog.get_by_role("button", name="确定", exact=True).click()
            dialog.wait_for(state="hidden")
            self.assertEqual(len(pending), 2)
            with page.expect_response(lambda r: r.url.endswith("/api/browser/input") and r.request.post_data_json.get("kind") == "click"):
                pending[1].continue_()
            self.assertEqual(self.e.events(sid, ("answer",)), [])

            with page.expect_response(lambda r: r.url.endswith(path + "/handoff-answer")) as returned:
                done.click()
            self.assertEqual(returned.value.json(), {"ok": True, "applied": True})
            self.assertTrue(wait_until(lambda: self.e.status(sid) == "done" and self.e.rt.mq.count(sid) == 0, 8),
                            [(e["type"], e["payload"]) for e in self.e.events(sid, ("status", "notice", "queue"))])
            answer, = self.e.events(sid, ("answer",))
            self.assertEqual((answer["payload"]["question_seq"], answer["payload"]["source"]), (seq, "card"))
            self.assertEqual([e["payload"]["text"] for e in self.e.events(sid, ("user_message",))],
                             ["核对办公清单", "另整理一份"])
            self.assertEqual(self.e.rt.mq.count(sid), 0)
            chrome.close()
