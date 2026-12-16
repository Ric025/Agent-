"""在工具动手前、收尾与队首之间、界面事件中断时准确停住。只用测试目录。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from helpers import Case, HAS_LG, LG_SKIP, wait_until
from agent.tools import REGISTRY


def write():
    return {"content": "", "tool_calls": [("write_file", {"path": "副本.txt", "content": "核对结果"})]}


class StopEdges(Case):
    kernel = "builtin"

    def make(self, script):
        return (self.env if self.kernel == "builtin" else self.lg_env)(script, mode="full")

    def test_delayed_stop_from_other_window_cannot_pause_resumed_run(self):
        from agent.runtime import Busy
        e = self.make([{"content": "旧回复", "delay": 22}, {"content": "第二轮", "delay": 22}])
        sid = e.start("第一轮")
        self.assertTrue(wait_until(lambda: e.mock.calls, 8))
        first = e.events(sid, ("user_message",))[-1]["seq"]
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 3))
        next_seq = e.events(sid, ("status",))[-1]["seq"]
        e.rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: len(e.mock.calls) == 2, 8))
        with self.assertRaises(Busy):
            e.rt.control(sid, "pause", expected_turn=first)
        self.assertEqual(e.status(sid), "running")
        e.rt.control(sid, "pause", expected_turn=next_seq)
        self.assertTrue(e.rt.wait_idle(sid, 3))
        self.assertEqual(e.status(sid), "paused")

    def test_resume_cannot_undo_stop_in_progress(self):
        from agent.runtime import Busy
        e = self.make([{"content": "迟到", "delay": 22}])
        sid = e.start("核对")
        self.assertTrue(wait_until(lambda: e.mock.calls, 8))
        with e.rt.cv:
            e.rt.control(sid, "pause")
            with self.assertRaises(Busy):
                e.rt.control(sid, "resume")
        self.assertTrue(e.rt.wait_idle(sid, 3))
        self.assertEqual(e.status(sid), "paused")

    def test_approval_and_event_commit_together(self):
        e = self.make([])
        sid = e.new_session()
        store = e.rt.store
        row = store.add_action(sid, 1, "act", "write_file", {}, "create", "awaiting")
        with patch.object(store, "set_action", side_effect=OSError("测试中断")):
            with self.assertRaises(OSError):
                e.rt.decide(row["id"], True)
        self.assertEqual(store.action(row["id"])["state"], "awaiting")
        self.assertFalse(e.events(sid, ("approval_decided",)))
        e.rt.decide(row["id"], False)
        self.assertEqual(store.action(row["id"])["state"], "denied")
        self.assertEqual(len(e.events(sid, ("approval_decided",))), 1)

    def test_stop_after_authorization_before_write(self):
        e = self.make([write(), {"content": "已保存"}])
        rt = e.rt
        sid = e.new_session()
        tool = REGISTRY["write_file"]
        original = tool.risk_of
        paused = []

        def stop_at_recheck(ctx, args):
            risk = original(ctx, args)
            if not paused and rt.store.actions(sid, states=("approved",)):
                paused.append(True)
                rt.control(sid, "pause")
            return risk

        with patch.object(tool, "risk_of", stop_at_recheck):
            rt.submit(sid, "生成副本.txt")
            self.assertTrue(rt.wait_idle(sid, 8))
        self.assertTrue(paused, "实际走到批准后的风险复核")
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(Path(e.root, "副本.txt").exists(), "用户停止时尚未开始的写入不能执行")
        self.assertEqual(rt.store.actions(sid)[0]["state"], "approved")
        rt.control(sid, "resume")
        self.assertTrue(rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.read("副本.txt"), "核对结果")
        self.assertEqual(len(e.results(sid)), 1)

    def test_stop_before_done_does_not_start_next_message(self):
        e = self.make([{"content": "已核对第一件"}, {"content": "第二件也已核对"}])
        rt, sid = e.rt, e.new_session()
        previous, first = rt._end, []
        def intercept(task, status, reason=None):
            if status == "done" and not first:
                first.append(rt.submit(sid, "核对第二件"))
                rt.control(sid, "pause")
            return previous(task, status, reason)
        with patch.object(rt, "_end", intercept):
            rt.submit(sid, "核对第一件")
            self.assertTrue(wait_until(lambda: first and rt.wait_idle(sid, .1), 8))
        self.assertTrue(first[0].get("queued"))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(rt.mq.count(sid), 1)
        rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: not rt.mq.count(sid) and rt.wait_idle(sid, .1), 8))
        self.assertEqual([x["payload"]["content"] for x in e.events(sid, ("assistant_message",))],
                         ["已核对第一件", "第二件也已核对"])

    def test_stop_between_done_and_queue_delivery_holds_fifo(self):
        e = self.make([{"content": "已核对第一件"}, {"content": "第二件也已核对"}])
        rt, sid = e.rt, e.new_session()
        previous, ready = rt.mq.after_done, threading.Event()
        def intercept(task, thread):
            if not ready.is_set():
                rt.mq.add(sid, "核对第二件")
                rt.control(sid, "pause")
                ready.set()
            return previous(task, thread)
        with patch.object(rt.mq, "after_done", intercept):
            rt.submit(sid, "核对第一件")
            self.assertTrue(ready.wait(6))
        self.assertFalse(wait_until(lambda: rt.mq.count(sid) == 0, .3))
        rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: not rt.mq.count(sid) and rt.wait_idle(sid, .1), 8))
        self.assertEqual(len(e.events(sid, ("user_message",))), 2)

    def test_late_queue_delivery_cannot_override_stop(self):
        from types import SimpleNamespace
        e = self.make([{"content": "停止前仍在等待", "delay": 18}])
        rt = e.rt
        sid = e.start("当前工作")
        self.assertTrue(wait_until(lambda: e.mock.calls, 7))
        with rt.cv:
            first = rt.mq.add(sid, "第一条", steer=True)
            second = rt.mq.add(sid, "第二条")
            action = rt.store.add_action(sid, 0, "returning", "list_dir", {}, "read", "running")
            rt.control(sid, "pause")
            # 模拟另一窗口迟到的“现在就说”、插话和停止后才返回的成功工具结果。
            self.assertFalse(rt.mq.send_now(sid, second))
            self.assertFalse(rt.mq.set_steer(sid, second))
            ctx = SimpleNamespace(sid=sid, ws=e.ws, is_sub=False)
            value = rt.mq.record_action_result(ctx, action["id"], "returning", True, "已保存", False, None)
            self.assertEqual(value, "已保存")
            self.assertEqual(rt.store.action(action["id"])["state"], "done")
            self.assertFalse(e.events(sid, ("steer",)))
            self.assertEqual([r["id"] for r in rt.mq.items(sid)], [first, second])
        self.assertTrue(rt.wait_idle(sid, 8))
        self.assertEqual(e.status(sid), "paused")

    def test_interrupt_setting_does_not_replace_work_during_stop(self):
        e = self.make([{"content": "迟到的回复", "delay": 18}])
        rt = e.rt
        sid = e.start("当前工作")
        self.assertTrue(wait_until(lambda: e.mock.calls, 7))
        with rt.cv, patch.object(rt.mq, "mode", return_value="interrupt"):
            rt.control(sid, "pause")
            next_item = rt.submit(sid, "另一窗口的新消息")
            self.assertTrue(next_item["queued"])
            self.assertEqual(rt.mq.items(sid)[0]["id"], next_item["id"])
            self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.assertTrue(rt.wait_idle(sid, 8))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(rt.mq.count(sid), 1)

    def test_compact_exit_cannot_override_an_intervening_stop(self):
        from agent.cancellation import ModelCancel
        e = self.make([{"content": "不该执行"}])
        rt = e.rt
        for status, start_after, stop in (("running", True, True), ("done", False, True),
                                          ("paused", False, False)):
            with self.subTest(status=status):
                sid = e.new_session()
                rt.store.set_session(sid, status=status)
                lv, ev = rt._live(sid), ModelCancel()
                lv.compacting, lv.start_after = True, start_after
                lv.register_model(ev, False)
                qid = rt.mq.add(sid, "保留到明确继续")
                original = rt.emit
                def intercept(session, typ, data, stop=stop, original=original, **kwargs):
                    if typ == "compact" and stop:
                        rt.control(session, "pause")
                    return original(session, typ, data, **kwargs)
                with patch("agent.context.compress", return_value=None), patch.object(rt, "emit", intercept):
                    rt._compact_run(sid, lv, {}, ev)
                self.assertTrue(rt.wait_idle(sid, 5))
                self.assertEqual(e.status(sid), "paused")
                self.assertEqual([row["id"] for row in rt.mq.items(sid)], [qid])
                self.assertFalse(e.events(sid, ("user_message",)))

    def test_returning_exclusive_session_cannot_restart_after_a_new_stop(self):
        from agent.runtime import Busy
        e = self.make([{"content": "旧回复", "delay": 20}, {"content": "不能自动重启"}])
        sid = e.start("原任务")
        rt = e.rt
        self.assertTrue(wait_until(lambda: e.mock.calls, 8))
        with rt.cv:
            lv = rt._live(sid)
            lv.pause = lv.restart_after_handback = True
            rt.control(sid, "pause")
            with self.assertRaises(Busy):
                rt.compact(sid)
        self.assertTrue(rt.wait_idle(sid, 5))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(len(e.mock.calls), 1)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_square_ack_without_status_events(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e = self.make([{"content": "迟到的片段", "delay": 28}])
            sid = e.start("核对")
            self.assertTrue(wait_until(lambda: e.mock.calls, 7))
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.set_default_timeout(4500)
                page.add_init_script("window.EventSource = undefined")
                page.goto(server.url() + "#/task/" + sid)
                square = page.locator("#composer-send.is-stop")
                pending = []
                page.route("**/api/sessions/*/control", lambda route: pending.append(route))
                with page.expect_request("**/api/sessions/*/control"):
                    square.click()
                page.locator("#task-banner").get_by_text("正在停止", exact=False).wait_for(timeout=1000)
                self.assertTrue(square.is_disabled())
                self.assertEqual(e.status(sid), "running")
                self.assertEqual(len(pending), 1)
                pending[0].continue_()
                page.locator("#task-banner button").filter(has_text="继续").wait_for(timeout=3000)
                self.assertEqual(e.status(sid), "paused")
                self.assertEqual(pending[0].request.post_data_json.get("turn_seq"),
                                 e.events(sid, ("user_message",))[-1]["seq"])
                self.assertFalse(square.is_visible())
            finally:
                browser.close()
                server.stop()

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_reload_while_stopping_keeps_confirmation_without_another_pause(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e = self.make([{"content": "不应落账", "delay": 28}])
            entered, release = threading.Event(), threading.Event()
            original = e.rt._end

            def hold_exit(*args, **kwargs):
                entered.set()
                release.wait(15)
                return original(*args, **kwargs)

            with patch.object(e.rt, "_end", hold_exit):
                sid = e.start("核对未完成的工作")
                self.assertTrue(wait_until(lambda: e.mock.calls, 7))
                queued = e.rt.submit(sid, "请核对第二项")["id"]
                server = make_server(e.rt, 0)
                server.start()
                browser = pw.chromium.launch()
                try:
                    page = browser.new_page()
                    page.set_default_timeout(4500)
                    page.add_init_script("window.EventSource = undefined")
                    stops = []
                    page.on("request", lambda req: stops.append(req) if req.url.endswith("/control") else None)
                    page.goto(server.url() + "#/task/" + sid)
                    square = page.locator("#composer-send.is-stop")
                    queue = page.locator("#composer-queue")
                    queue.get_by_role("button", name="现在就说").wait_for()
                    with page.expect_response("**/api/sessions/*/control") as ack:
                        square.click()
                    self.assertTrue(entered.wait(4))
                    self.assertTrue(ack.value.json()["stopping"])
                    self.assertFalse(queue.get_by_role("button", name="现在就说").count())
                    page.reload()
                    square.wait_for()
                    self.assertTrue(square.is_disabled())
                    page.locator("#task-banner").get_by_text("正在停止", exact=False).wait_for()
                    queue.get_by_text("请核对第二项").wait_for()
                    self.assertFalse(queue.get_by_role("button", name="插一句").count())
                    release.set()
                    page.locator("#task-banner button").filter(has_text="继续").wait_for()
                    self.assertEqual(len(stops), 1)
                    self.assertEqual([r["id"] for r in e.rt.mq.items(sid)], [queued])
                    self.assertEqual(e.status(sid), "paused")
                    self.assertFalse(e.events(sid, ("assistant_message",)))
                    queued_send = queue.get_by_role("button", name="先发队首")
                    self.assertTrue(queued_send.is_visible())
                    page.route("**/api/sessions/*/queue/send", lambda route: route.fulfill(
                        status=409, content_type="application/json", body='{"error":"已过期"}'))
                    with page.expect_request("**/api/sessions/*/queue/send") as sent:
                        queued_send.click()
                    self.assertEqual(sent.value.post_data_json["turn_seq"], e.rt.control_progress(sid)["turn_seq"])
                finally:
                    release.set()
                    browser.close()
                    server.stop()

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_home_stop_has_turn_before_the_history_arrives(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e = self.make([{"content": "不该提交的答复", "delay": 28}])
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.add_init_script("window.EventSource = undefined")
                page.goto(server.url())
                held = []
                def delay(route):
                    if held or route.request.method != "GET":
                        route.continue_()
                    else:
                        held.append((route, route.fetch()))
                page.route("**/api/sessions/*", delay)
                page.locator("#home-input").fill("请开始整理")
                with page.expect_response(lambda r: r.url.endswith("/api/sessions") and r.request.method == "POST") as created:
                    page.locator("#home-input").press("Enter")
                sid = created.value.json()["id"]
                self.assertTrue(created.value.request.post_data_json.get("with_turn"))
                self.assertEqual(created.value.json().get("turn_seq"), e.events(sid, ("user_message",))[0]["seq"])
                with page.expect_response("**/api/sessions/*/control") as ack:
                    page.locator("#composer-send.is-stop").click()
                self.assertTrue(held)
                self.assertEqual(ack.value.request.post_data_json.get("turn_seq"), e.events(sid, ("user_message",))[0]["seq"])
                self.assertTrue(ack.value.ok)
                page.locator("#task-banner button").filter(has_text="继续").wait_for()
                held[0][0].fulfill(response=held[0][1])
                page.wait_for_load_state("networkidle")
                self.assertFalse(page.locator("#composer-send.is-stop").is_visible())
                self.assertEqual(e.status(sid), "paused")
            finally:
                browser.close()
                server.stop()

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_click_immediately_on_a_new_message_with_status_stream_offline(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e = self.make([{"content": "前一个任务已结束"}, {"content": "第二轮迟到的模型答复", "delay": 28}])
            sid = e.start("上一次")
            self.assertTrue(e.rt.wait_idle(sid, 8))
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.set_default_timeout(4500)
                page.add_init_script("window.EventSource = undefined")
                page.goto(server.url() + "#/task/" + sid)
                page.locator("#timeline").get_by_text("前一个任务已结束").first.wait_for()
                field = page.locator("#composer-input")
                field.fill("继续安排另一批工作")
                with page.expect_response("**/api/sessions/*/message") as posted:
                    field.press("Enter")
                with page.expect_response("**/api/sessions/*/control") as response:
                    page.locator("#composer-send.is-stop").click()
                turn = e.events(sid, ("user_message",))[-1]["seq"]
                self.assertEqual(response.value.request.post_data_json["turn_seq"], turn)
                self.assertEqual(posted.value.json()["turn_seq"], turn)
                self.assertTrue(response.value.ok)
                page.locator("#task-banner button").filter(has_text="继续").wait_for(timeout=3000)
                self.assertEqual(e.status(sid), "paused")
                self.assertEqual(len(e.events(sid, ("assistant_message",))), 1)
            finally:
                browser.close()
                server.stop()

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_square_recovers_lost_post_or_response_without_repeating_on_new_turn(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            browser = pw.chromium.launch()
            try:
                for fault in ("request", "reply", "new_turn"):
                    with self.subTest(fault=fault):
                        self.check_square_fault(browser, fault)
            finally:
                browser.close()

    def check_square_fault(self, browser, fault):
        from agent.server import make_server
        e = self.make([{"content": "旧回复", "delay": 22}, {"content": "第二轮", "delay": 22}])
        sid = e.start("核对")
        self.assertTrue(wait_until(lambda: e.mock.calls, 7))
        self.assertTrue(e.rt.submit(sid, "保持排队")["queued"])
        server = make_server(e.rt, 0)
        server.start()
        page = browser.new_page()
        page.set_default_timeout(3500)
        try:
            page.add_init_script("window.EventSource = undefined")
            posts, progress, delayed = [], [], []
            first = e.events(sid, ("user_message",))[-1]["seq"]

            def interrupt(route):
                posts.append(route.request.post_data_json)
                if len(posts) > 1:
                    route.continue_()
                    return
                if fault != "request":
                    response = route.fetch()
                    self.assertTrue(response.ok)
                    self.assertTrue(e.rt.wait_idle(sid, 2))
                    if fault == "new_turn":
                        e.rt.control(sid, "resume")
                        self.assertTrue(wait_until(lambda: len(e.mock.calls) == 2, 5))
                route.abort("connectionreset")

            def delay_snapshot(route):
                if delayed:
                    route.continue_()
                else:
                    delayed.append((route, route.fetch()))

            if fault == "request":
                # 长任务有大量历史，列表中的“运行中”比完整事件日志更早到达。
                page.route("**/api/sessions/" + sid, delay_snapshot)
            page.route("**/api/sessions/*/control", interrupt)
            page.on("response", lambda r: progress.append(r) if r.url.endswith("/status?control=1") else None)
            page.goto(server.url() + "#/task/" + sid)
            with page.expect_request("**/api/sessions/*/control"):
                page.locator("#composer-send.is-stop").click()
            if fault == "request":
                self.assertTrue(delayed)
                self.assertTrue(posts)
                self.assertEqual(posts[0].get("turn_seq"), first, (posts, e.rt.control_progress(sid)))
            page.wait_for_function("() => !document.querySelector('#composer-send').disabled || "
                                   "document.querySelector('#task-banner button')")
            if fault == "new_turn":
                page.locator("#composer-send.is-stop:enabled").wait_for()
                self.assertEqual(e.status(sid), "running")
            else:
                page.locator("#task-banner button").filter(has_text="继续").first.wait_for()
                self.assertEqual(e.status(sid), "paused")
            self.assertTrue(progress, "回应丢失后必须查本机控制状态")
            self.assertEqual(posts, [{"op": "pause", "turn_seq": first}] * (2 if fault == "request" else 1))
            self.assertEqual(e.rt.mq.count(sid), 1)
            self.assertNotIn("未能确认", page.locator("body").inner_text())
            if delayed:
                route, result = delayed[0]
                with page.expect_response(lambda r: r.url.endswith("/api/sessions/" + sid)):
                    route.fulfill(response=result)
                page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")
                self.assertFalse(page.locator("#composer-send.is-stop").is_visible(),
                                 "较旧的事件快照把已暂停改回运行中")
                self.assertTrue(page.locator("#task-banner button").filter(has_text="继续").first.is_visible())
        finally:
            page.close()
            server.stop()
            if e.status(sid) == "running":
                e.rt.control(sid, "pause")

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_stop_with_pending_draft_and_send_stays_separate(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e = self.make([{"content": "被中断的回复", "delay": 20}])
            sid = e.start("先核对，不修改")
            self.assertTrue(wait_until(lambda: e.mock.calls, 8))
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.set_default_timeout(3500)
                page.goto(server.url() + "#/task/" + sid)
                send = page.locator("#composer-send")
                extra = page.locator("#composer-stop")
                page.locator("#composer-send.is-stop").wait_for()
                # 大批附件的入库提示会保留数秒，点停后不能挡住顶栏的继续按钮。
                page.locator("#toasts").evaluate("""host => {
                    const item = document.createElement('div');
                    item.className = 'toast toast-info';
                    item.textContent = '20 份附件按原顺序添加到工作区的「上传」文件夹，保留文件名。';
                    host.append(item);
                }""")
                self.assertFalse(extra.is_visible())
                field = page.locator("#composer-input")
                field.fill("请再核对报销编号")
                self.assertEqual(send.get_attribute("aria-label"), "发送")
                for width in (1280, 375):
                    page.set_viewport_size({"width": width, "height": 780})
                    self.assertTrue(extra.is_visible(), "草稿不能挡住停止键")
                    stop_box, send_box = extra.bounding_box(), send.bounding_box()
                    self.assertLessEqual(stop_box["x"] + stop_box["width"], send_box["x"])
                    self.assertLessEqual(send_box["x"] + send_box["width"], width)
                with page.expect_response("**/api/sessions/*/control") as sent:
                    extra.click()
                self.assertEqual(sent.value.request.post_data_json["op"], "pause")
                resume = page.locator("#task-banner button").filter(has_text="继续")
                resume.wait_for()
                for width in (375, 1440):
                    page.set_viewport_size({"width": width, "height": 780})
                    page.evaluate("() => new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(() => ok())))")
                    top = page.locator("#toasts .toast").first.bounding_box()["y"]
                    box = resume.bounding_box()
                    self.assertGreaterEqual(top, box["y"] + box["height"], "提示遮住了继续按钮")
                    resume.click(trial=True, timeout=1500)
                self.assertFalse(extra.is_visible())
                self.assertEqual(field.input_value(), "请再核对报销编号")
                self.assertEqual(len(e.events(sid, ("user_message",))), 1)
                self.assertFalse(e.rt.mq.count(sid))
            finally:
                browser.close()
                server.stop()

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_escape_in_composer_respects_ime_and_draft(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e = self.make([{"content": "迟到回复", "delay": 24}])
            sid = e.start("先核对，不修改")
            self.assertTrue(wait_until(lambda: e.mock.calls, 8))
            server = make_server(e.rt, 0)
            server.start()
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.set_default_timeout(3500)
                page.goto(server.url() + "#/task/" + sid)
                page.locator("#composer-send.is-stop").wait_for()
                field = page.locator("#composer-input")
                field.fill("/stop")
                page.locator("#slash-menu").wait_for()
                field.press("Escape")
                self.assertEqual(e.status(sid), "running")
                field.fill("尚未发送的草稿")
                field.dispatch_event("keydown", {"key": "Escape", "isComposing": True, "bubbles": True})
                with page.expect_response("**/api/sessions/*/control") as sent:
                    field.press("Escape")
                self.assertEqual(sent.value.request.post_data_json["op"], "pause")
                page.locator("#task-banner button").filter(has_text="继续").wait_for()
                self.assertEqual(e.status(sid), "paused")
                self.assertEqual(field.input_value(), "尚未发送的草稿")
                self.assertEqual(len(e.events(sid, ("user_message",))), 1)
                self.assertFalse(e.rt.mq.count(sid))
            finally:
                browser.close()
                server.stop()


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphEdges(StopEdges):
    kernel = "langgraph"
