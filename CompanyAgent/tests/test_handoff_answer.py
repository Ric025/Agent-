"""接手卡片只回答其对应的提问。覆盖延迟送达、重用调用编号及同时点击。"""
import importlib.util
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from helpers import ApiCase, Case, HAS_LG, LG_SKIP, SLOW, wait_until       # SLOW：慢的构建机上等久一点（CA_TEST_SLOW）
from agent.hooks import HookDenied
from agent.loop import open_question
from agent.tools import ToolError
from agent.tools.browser import handoff, HANDOFF_DONE, HANDOFF_GIVEUP


class CardAnswer(ApiCase):
    def setUp(self):
        super().setUp()
        self.sid = self.e.new_session()
        self.rt = self.e.rt

    def question(self, cid="same", **extra):
        q = self.rt.emit(self.sid, "question", {"kind": "human_check", "call_id": cid,
                         "options": [HANDOFF_DONE, HANDOFF_GIVEUP], **extra})
        self.rt.set_status(self.sid, "waiting_input")
        return {"question_seq": q["seq"], "call_id": cid, "text": HANDOFF_DONE}

    def post(self, body, sid=None):
        return self.req("POST", "/api/sessions/%s/handoff-answer" % (sid or self.sid), body)

    def test_only_current_card_can_answer_even_with_reused_legacy_id(self):
        old = self.question()
        self.rt.emit(self.sid, "answer", {"call_id": "same", "text": "", "timeout": True})
        self.rt.emit(self.sid, "tool_result", {"call_id": "same", "ok": False, "content": "等候超时"})
        new = self.question()
        self.rt.emit(self.sid, "tool_result", {"call_id": "same", "question_seq": old["question_seq"],
                                              "ok": False, "content": "旧卡片的结果"})
        self.assertEqual((open_question(self.e.events(self.sid)) or {}).get("seq"), new["question_seq"])
        other = self.e.new_session()
        with patch.object(self.rt.hooks, "user_message", wraps=self.rt.hooks.user_message) as hook:
            for sid, body in ((self.sid, old), (other, new), (self.sid, dict(new, call_id="other"))):
                self.assertEqual(self.post(body, sid), (200, {"ok": True, "applied": False}))
            self.assertEqual(hook.call_count, 0)
            self.assertEqual(self.post(new), (200, {"ok": True, "applied": True}))
            self.assertEqual(self.post(new), (200, {"ok": True, "applied": False}))
            self.assertEqual(hook.call_count, 1)
        self.assertEqual(self.e.events(self.sid, ("answer",))[-1]["payload"], dict(new, source="card"))
        self.assertEqual(self.e.events(self.sid, ("user_message",)), [])
        self.assertEqual(self.rt.mq.count(self.sid), 0)
        self.assertEqual(self.e.events(other), [])

    def test_stale_click_leaves_next_ordinary_question_and_queue_alone(self):
        old = self.question()
        self.rt.emit(self.sid, "answer", {"call_id": "same", "text": "已填写"})
        self.question("normal", kind="ordinary")
        with self.rt.cv:
            self.rt.mq.add(self.sid, "另一件事")
        before = self.e.events(self.sid), self.rt.mq.items(self.sid)
        self.assertEqual(self.post(old), (200, {"ok": True, "applied": False}))
        self.assertEqual((self.e.events(self.sid), self.rt.mq.items(self.sid)), before)

    def test_concurrent_workspace_scope_edit_cannot_erase_exclusive_owner(self):
        from agent import server
        validating, proceed = threading.Event(), threading.Event()
        check = server.check_libraries
        def delayed(*args):
            validating.set()
            self.assertTrue(proceed.wait(5 * SLOW))
            return check(*args)
        with ThreadPoolExecutor(1) as pool, patch.object(server, "check_libraries", side_effect=delayed):
            editing = pool.submit(self.req, "PATCH", "/api/sessions/" + self.sid, {"libraries": []})
            try:
                self.assertTrue(validating.wait(3 * SLOW))
                card = self.rt.create_handoff(self.sid, {"call_id": "web-check", "options": [HANDOFF_DONE]})
            finally:
                proceed.set()
            self.assertEqual(editing.result()[0], 200)
        self.assertEqual(self.rt.handoff_seq(self.sid), card["seq"])

    def test_denial_leaves_card_open_and_concurrent_clicks_run_hook_once(self):
        card = self.question()
        with patch.object(self.rt.hooks, "user_message", side_effect=HookDenied("这个选项不允许")):
            self.assertEqual(self.post(card), (409, {"error": "这个选项不允许", "code": "hook_denied"}))
        self.assertFalse(self.e.events(self.sid, ("answer",)))
        inside, release = threading.Event(), threading.Event()

        def delayed_hook(*args):
            inside.set()
            self.assertTrue(release.wait(4 * SLOW))
            return "【钩子补充】本周结账"

        with ThreadPoolExecutor(2) as pool, patch.object(self.rt.hooks, "user_message", side_effect=delayed_hook) as hook:
            first = pool.submit(self.post, card)
            try:
                self.assertTrue(inside.wait(3 * SLOW))
                second = pool.submit(self.post, dict(card, text=HANDOFF_GIVEUP))
            finally:
                release.set()
            self.assertEqual(first.result(), (200, {"ok": True, "applied": True}))
            self.assertEqual(second.result(), (200, {"ok": True, "applied": False}))
            self.assertEqual(hook.call_count, 1)
        answers = self.e.events(self.sid, ("answer",))
        self.assertEqual(len(answers), 1)
        self.assertIn("本周结账", str(answers[0]["payload"]))

    def test_page_closes_during_click_hook(self):
        card = self.question()
        inside, release = threading.Event(), threading.Event()

        def delayed_hook(*args):
            inside.set()
            self.assertTrue(release.wait(4 * SLOW))
            raise HookDenied("这张卡已自动收起，稍后完成的钩子不能再影响它")

        with ThreadPoolExecutor(1) as pool, patch.object(self.rt.hooks, "user_message", side_effect=delayed_hook):
            click = pool.submit(self.post, card)
            try:
                self.assertTrue(inside.wait(3 * SLOW))
                with self.rt.cv:
                    self.rt.emit(self.sid, "answer", {**card, "text": "", "tab_closed": True})
            finally:
                release.set()
            self.assertEqual(click.result(), (200, {"ok": True, "applied": False}))
        self.assertEqual(len(self.e.events(self.sid, ("answer",))), 1)
        self.assertFalse(self.e.events(self.sid, ("user_message",)))
        self.assertEqual(self.rt.mq.count(self.sid), 0)

    def test_invalid_fields_or_option_cannot_answer(self):
        card = self.question()
        for bad in ({"question_seq": True}, {"question_seq": "1"}, {"call_id": 4}, {"text": "随便"}, {"text": False}):
            self.assertEqual(self.post({**card, **bad})[0], 400)
        self.assertFalse(self.e.events(self.sid, ("answer",)))

    def test_outstanding_employee_dialog_preserves_original_task_card(self):
        card = self.rt.create_handoff(self.sid, {"call_id": "dialog", "options": [HANDOFF_DONE, HANDOFF_GIVEUP]})
        body = {"question_seq": card["seq"], "call_id": "dialog", "text": HANDOFF_DONE}
        self.rt.mq.add(self.sid, "后续任务")
        dialog = SimpleNamespace(has_employee_dialog=lambda sid: sid == self.sid)
        with patch.object(self.rt, "browser", dialog):
            code, error = self.post(body)
            self.assertEqual(code, 409)
            self.assertIn("请先处理原网页的弹框", error["error"])
            self.assertFalse(self.e.events(self.sid, ("answer",)))
            self.assertEqual(self.rt.store.pending_handoff(self.sid)["seq"], card["seq"])
            self.assertEqual(self.rt.mq.count(self.sid), 1)
            dialog.has_employee_dialog = lambda sid: False
            self.assertEqual(self.post(body), (200, {"ok": True, "applied": True}))
            self.assertFalse(self.post(body)[1]["applied"])

    def test_browser_closes_exact_question_despite_answer_in_earlier_turn(self):
        old = self.question()
        self.rt.emit(self.sid, "answer", {**old, "text": HANDOFF_GIVEUP})
        self.rt.emit(self.sid, "tool_result", {"call_id": "same", "ok": True, "content": "上一轮已完成"})
        ctx = SimpleNamespace(rt=self.rt, sid=self.sid, call_id="same", action_id="act_new")
        tab = SimpleNamespace(url="https://office.example/login", title="办公登录")
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(handoff, ctx, None, tab, "password")
            self.assertTrue(wait_until(lambda: len(self.e.events(self.sid, ("question",))) == 2, 1))
            q = self.e.events(self.sid, ("question",))[-1]
            self.assertEqual(q["payload"]["action_id"], "act_new")
            with self.rt.cv:
                self.rt.emit(self.sid, "answer", {"call_id": "same", "question_seq": q["seq"], "closed": True, "text": ""})
                self.rt.cv.notify_all()
            with self.assertRaisesRegex(ToolError, "无法核实"):
                result.result(2)


@unittest.skipUnless(importlib.util.find_spec("playwright"), "没有安装 playwright")
class LiveResume(ApiCase):
    env_kw = {"mode": "full", "browser": {"allow_local": True, "allowed_domains": ["127.0.0.1"]}}

    def test_employee_takes_running_task_and_returns_only_the_original_card(self):
        from agent import browser
        from websites import Site
        site = Site()
        self.addCleanup(site.close)
        thinking, finish_old_request = threading.Event(), threading.Event()
        self.addCleanup(finish_old_request.set)

        def interrupted(*args):
            thinking.set()
            finish_old_request.wait(10 * SLOW)
            return {"content": "过期回复"}

        self.e.mock.script[:] = [{"tool_calls": [("browser_open", {"url": site.url("/table")})]}, interrupted,
                                 {"content": "原任务接着处理"}, {"content": "已处理补充材料"}]
        rt = self.e.rt
        sid = self.e.start("查阅本机办公页")
        self.assertTrue(thinking.wait(10 * SLOW))
        path = "/api/sessions/" + sid
        m = browser.get(rt)
        with patch.object(m, "verify_handoff", wraps=m.verify_handoff) as read:
            code, data = self.req("POST", path + "/takeover", {})
            self.assertEqual(code, 200)
            self.assertEqual(self.req("POST", path + "/takeover", {})[1], data)
            q, = self.e.events(sid, ("question",))
            self.assertEqual((q["seq"], q["payload"]["what"]), (data["question_seq"], "manual"))
            for text in ("继续", HANDOFF_DONE):
                self.assertFalse(self.req("POST", path + "/message", {"text": text})[1]["queued"])
            self.assertTrue(self.req("POST", path + "/message", {"text": "补充材料"})[1]["queued"])
            self.assertEqual(rt.mq.count(sid), 1)
            rt.control(sid, "pause")
            rt.control(sid, "resume")
            self.assertEqual(read.call_count, 0)
            body = {"call_id": q["payload"]["call_id"], "question_seq": q["seq"], "text": HANDOFF_DONE}
            self.assertTrue(self.req("POST", path + "/handoff-answer", body)[1]["applied"])
            self.assertFalse(self.req("POST", path + "/handoff-answer", body)[1]["applied"])
            self.assertEqual(read.call_count, 1)
        finish_old_request.set()
        self.assertTrue(wait_until(lambda: self.e.status(sid) == "done" and not rt.mq.count(sid)
                                  and len(self.e.events(sid, ("user_message",))) == 2, 10))
        self.assertTrue(rt.wait_idle(sid))
        finals = [ev["payload"]["content"] for ev in self.e.events(sid, ("assistant_message",)) if not ev["payload"].get("tool_calls")]
        self.assertEqual(finals, ["原任务接着处理", "已处理补充材料"])
        self.assertIn("browser_look", self.e.mock.calls[-2][0]["content"])

    def test_reconnect_lists_only_live_unanswered_browser_card(self):
        from websites import Site
        site = Site()
        self.addCleanup(site.close)
        rt = self.e.rt
        self.e.mock.script[:] = [{"tool_calls": [("ask_user", {"question": "选哪个文件？"})]},
                                 {"tool_calls": [("browser_open", {"url": site.url("/gate")})]},
                                 {"content": "已结束"}]
        ordinary = self.e.start("挑个文件")
        self.assertTrue(self.e.wait_status(ordinary, "waiting_input"))
        abandoned = self.e.new_session()
        rt.emit(abandoned, "question", {"kind": "human_check", "call_id": "old"})
        rt.set_status(abandoned, "waiting_input")
        sid = self.e.start("打开办公网页")
        self.assertTrue(self.e.wait_status(sid, "waiting_input", timeout=30))
        q, = self.e.events(sid, ("question",))
        status, rows = self.req("GET", "/api/sessions?recoverable=1")
        self.assertEqual(status, 200)
        self.assertEqual([(r["id"], r.get("handoff_seq"), r["queue_count"]) for r in rows], [(sid, q["seq"], 0)])
        self.assertEqual(self.req("GET", "/api/sessions?recoverable=1&mode=hspace"), (200, []))
        with rt.cv:  # 回答已写下，但工作线程尚未把状态改回 running，也应从找回列表收起
            self.assertTrue(rt.answer_handoff(sid, q["seq"], q["payload"]["call_id"], HANDOFF_GIVEUP))
            self.assertEqual(self.e.status(sid), "waiting_input")
            self.assertEqual(rt.recoverable_sessions(), [])
        self.assertEqual(self.req("GET", "/api/sessions?recoverable=1"), (200, []))


@unittest.skipUnless(importlib.util.find_spec("playwright"), "没有安装 playwright")
class ShutdownRecovery(Case):
    def test_second_restart_expires_first_restored_button_and_cancel_never_reads(self):
        from agent import browser
        e = self.env()
        sid = e.new_session()
        q = e.rt.create_handoff(sid, {"what": "manual", "call_id": "employee", "options": [HANDOFF_DONE]})
        e.rt.mq.add(sid, "稍后核对")
        first = e.restart()
        first.recover()
        old_epoch = first.store.session(sid)["meta"]["handoff_epoch"]
        rt = e.restart()
        rt.recover()
        new_epoch = rt.store.session(sid)["meta"]["handoff_epoch"]
        self.assertNotEqual(old_epoch, new_epoch)
        with patch.object(browser.get(rt), "verify_handoff") as read:
            self.assertFalse(rt.answer_handoff(sid, q["seq"], "employee", HANDOFF_DONE, old_epoch))
            rt.control(sid, "pause")
            rt.control(sid, "resume")
            self.assertEqual(rt.handoff_seq(sid), q["seq"])
            self.assertFalse(e.events(sid, ("answer",)))
            rt.control(sid, "cancel")
            self.assertEqual((e.status(sid), rt.handoff_seq(sid)), ("cancelled", None))
            self.assertFalse(rt.answer_handoff(sid, q["seq"], "employee", HANDOFF_DONE, new_epoch))
            self.assertIsNone(browser.get(rt).current_handoff(sid))
            self.assertFalse(read.called)
        self.assertEqual([m["text"] for m in rt.mq.items(sid)], ["稍后核对"])
        self.assertFalse(e.mock.calls)

    def check_shutdown(self, kernel, employee_clicked=False, restored_choice=HANDOFF_DONE):
        from agent import browser as bmod
        from websites import Site
        site = Site()
        self.addCleanup(site.close)
        script = [{"content": "", "tool_calls": [("browser_open", {"url": site.url("/gate")})]}]
        e = self.env(script, kernel=kernel, mode="full", browser={"allow_local": True, "allowed_domains": ["127.0.0.1"]})
        sid = e.start("打开本机办公页")
        self.assertTrue(e.wait_status(sid, "waiting_input", timeout=30))
        q, = e.events(sid, ("question",))
        if employee_clicked:
            rt, reading = e.rt, threading.Event()

            def interrupted_read(sid, token):
                with rt.cv:
                    reading.set()
                    self.assertTrue(rt.cv.wait_for(lambda: rt.closing, 5))
                raise bmod.TabClosed("关闭程序时，浏览器也关闭了")

            with patch.object(bmod.get(rt), "verify_handoff", side_effect=interrupted_read):
                self.assertTrue(rt.answer_handoff(sid, q["seq"], q["payload"]["call_id"], HANDOFF_DONE))
                self.assertTrue(reading.wait(4 * SLOW))
                e.restart()
        else:
            e.restart()
        e.rt.recover()
        if not employee_clicked:
            self.assertEqual(e.status(sid), "waiting_input")
            self.assertFalse(e.events(sid, ("answer", "tool_result")))
            self.assertEqual(e.rt.recoverable_sessions()[0]["handoff_seq"], q["seq"])
            e.rt.control(sid, "resume")
            self.assertFalse(e.rt._live(sid).alive)
            self.assertFalse(e.rt.answer_handoff(sid, q["seq"], q["payload"]["call_id"], HANDOFF_DONE))
            epoch = e.rt.store.session(sid)["meta"]["handoff_epoch"]
            with patch.object(bmod.get(e.rt), "verify_handoff") as read:
                self.assertTrue(e.rt.answer_handoff(sid, q["seq"], q["payload"]["call_id"], restored_choice, epoch))
                read.assert_not_called()
            self.assertTrue(e.rt.wait_idle(sid))
        else:
            self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.rt.store.action(q["payload"]["action_id"])["state"], "unknown")
        answer, = e.events(sid, ("answer",))
        self.assertEqual(answer["payload"]["question_seq"], q["seq"])
        if employee_clicked:
            self.assertEqual(answer["payload"]["text"], HANDOFF_DONE)
        else:
            self.assertEqual(answer["payload"]["source"], "card")
        result, = e.results(sid)
        self.assertEqual((result["question_seq"], result["ok"]), (q["seq"], False))
        self.assertIn("无法核实", result["content"])
        if restored_choice == HANDOFF_GIVEUP:
            self.assertIn("换个办法", result["content"])

    def test_builtin_shutdown_waiting_for_employee(self):
        self.check_shutdown("builtin")

    def test_shutdown_during_manual_confirmation_read(self):
        self.check_shutdown("builtin", employee_clicked=True)

    def test_give_up_on_restored_card_keeps_original_action_unknown(self):
        self.check_shutdown("builtin", restored_choice=HANDOFF_GIVEUP)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_shutdown_waiting_for_employee(self):
        self.check_shutdown("langgraph")
