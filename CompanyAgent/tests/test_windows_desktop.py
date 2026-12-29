"""Windows 原生工具的跨平台合同测试。此处只模拟进程边界，实机试验单列。"""
from __future__ import annotations

import base64
import re
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from helpers import Case, HAS_LG, wait_until
from agent import browser, capability, desktop, toolsets
from agent.tools import ToolError, available
from agent.tools.desktop import desktop_open, desktop_look, desktop_do


class KeyRelease(unittest.TestCase):
    def test_only_retry_failed_keyup_for_the_original_foreground_control(self):
        from unittest.mock import Mock
        from agent.native.win32 import Windows
        win = {"hwnd": 12, "pid": 38, "started": 102, "app": "notepad"}
        for failure in ("once", "twice", "foreground", "child", "keydown"):
            with self.subTest(failure=failure):
                host = object.__new__(Windows)
                c = Mock(NativeWindowHandle=28)
                host.window = Mock(return_value=win)
                host.gui, host.process = Mock(), Mock()
                host.process.GetWindowThreadProcessId.return_value = (1, 38)
                sent = []

                def post(h, msg, code, mask):
                    sent.append((h, msg, code))
                    if failure == "keydown" or len(sent) == 2 or failure == "twice" and len(sent) > 1:
                        if failure == "foreground":
                            host.window.return_value = dict(win, started=103)
                        if failure == "child":
                            c.NativeWindowHandle = 29
                        raise OSError("模拟消息未入队")

                host.gui.PostMessage.side_effect = post
                if failure == "once":
                    host.key(c, 0x1b, win)
                else:
                    with self.assertRaises(ToolError):
                        host.key(c, 0x1b, win)
                ups = {"once": 2, "twice": 2, "foreground": 1, "child": 1, "keydown": 0}[failure]
                self.assertEqual(sent, [(28, 0x100, 0x1b)] + [(28, 0x101, 0x1b)] * ups)
                c.SetFocus.assert_called_once()


class FakeWindows:
    def __init__(self):
        self.calls = []
        self.window = {"hwnd": 120, "pid": 4, "started": 32, "title": "测试", "app": "notepad"}
        self.label = "正文"
        self.secret = False

    def __call__(self, req, stop):
        self.calls.append(req)
        op = req["op"]
        if op == "open":
            return {"window": dict(self.window)}
        if req.get("window") != self.window:
            raise ToolError("窗口已切换")
        if op == "look":
            out = {"window": dict(self.window), "controls": [
                {"id": "test-id", "role": "Edit", "name": self.label, "value": "上次内容", "enabled": True}],
                "masked": self.secret}
            if req.get("image"):
                out["png"] = base64.b64encode(b"test").decode()
            return out
        if op == "act":
            if req["target"]["id"] != "test-id":
                raise AssertionError("传给执行进程的不是本次观察到的控件")
            return {"message": "控件已接收操作"}
        raise AssertionError(op)


class WindowsCase(Case):
    def setUp(self):
        super().setUp()
        from agent.native import WindowsDriver
        self.rpc = FakeWindows()
        self.driver = WindowsDriver(self.rpc)
        self.driver.platforms = ()
        desktop.register(self.driver)
        self.addCleanup(desktop.unregister, self.driver)
        self.e = self.env([], mode="full", model={"caps": {"tools": True, "vision": False}, "context_window": 32768})
        self.ctx = self.context(self.e)

    @staticmethod
    def context(e):
        return SimpleNamespace(rt=e.rt, store=e.rt.store, cfg=e.cfg, sid=e.new_session(), ws=e.ws, root=e.root,
                               is_sub=False, runner=None, action_id=None, call_id=None)

    def open(self):
        txt = desktop_open(self.ctx, "记事本")
        self.assertIn("上次内容", txt)
        return re.search(r"\[(u[a-z0-9]+)\]", txt)[1]

    def test_uia_does_not_need_pixel_pointing_or_screenshots(self):
        self.assertTrue(capability.get(self.e.rt).ok("desktop"))
        ts = {t.name: t for t in available(self.ctx)}
        self.assertNotIn("image", ts["desktop_look"].props)
        self.assertTrue({"desktop_open", "desktop_look", "desktop_do", "desktop_word", "desktop_excel"} <= set(ts))
        self.assertTrue({"desktop_word", "desktop_excel"} <= set(next(
            g["tools"] for g in toolsets.GROUPS if g["id"] == "desktop")))
        self.assertFalse([t.name for t in available(self.ctx, True) if t.name.startswith("desktop_")])
        self.open()
        self.assertNotIn("png", self.rpc.calls[-1])

    def test_confirmation_shows_target_and_app_from_last_observation_without_a_new_read(self):
        from agent.tools import REGISTRY
        ref = self.open()
        args = {"action": "type", "text": "新备注", "target": ref}
        show = REGISTRY["desktop_do"].display
        card = show(self.ctx, args)
        self.assertIn("notepad", card["page"])
        self.assertIn("正文", card["page"])
        self.assertIn("测试", card["page"])
        self.assertNotIn("上次内容", str(card))
        self.assertNotIn("正文", str(show(self.context(self.e), args)))
        self.assertEqual(len(self.rpc.calls), 2)

    def test_installed_driver_is_not_proof_that_the_requested_app_opened(self):
        e = self.env([{"content": "已打开 Excel。"},
                      {"tool_calls": [("desktop_open", {"app": "Excel"})]},
                      {"content": "已打开 Excel。"}], mode="full")
        self.rpc.window["app"] = "excel"
        sid = e.start("打开 Excel。")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual([r["tool"] for r in e.results(sid) if r["ok"]], ["desktop_open"])
        self.assertEqual(len(e.events(sid, ("model_retry",))), 1)
        self.assertEqual(e.status(sid), "done")

    def test_wrong_app_does_not_prove_launch_and_honest_failure_does_not_retry(self):
        e = self.env([{"tool_calls": [("desktop_open", {"app": "记事本"})]},
                      {"content": "Excel 已打开。"}, {"content": "未能打开 Excel。"}], mode="full")
        sid = e.start("请启动本机 Excel。")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "未能打开 Excel。")
        self.assertEqual([r["op"] for r in self.rpc.calls], ["open", "look"])
        self.assertEqual(e.status(sid), "done")

    def test_app_arguments_cannot_start_commands_or_pass_paths(self):
        for name in ("", "powershell", "cmd.exe", "Word /mTest", r"C:\Word.exe", "https://example.org", "Word\nExcel"):
            with self.subTest(name=name), self.assertRaises(ToolError):
                desktop_open(self.ctx, name)
        self.assertFalse(self.rpc.calls)

    def test_word_excel_registration_and_uia_availability_are_independent(self):
        with patch.object(self.driver, "supports_office", side_effect=lambda app: app == "word"):
            names = {t.name for t in available(self.ctx)}
            self.assertIn("desktop_word", names)
            self.assertNotIn("desktop_excel", names)
            self.assertIn("desktop_open", names)
            self.assertFalse(self.rpc.calls)

    def test_handoff_does_not_wait_for_an_action_blocked_on_the_runtime_lock(self):
        start = threading.Event()
        finish = threading.Event()
        stopped_returned = threading.Event()
        self.open()
        def inside(req, stop):
            start.set()
            finish.wait(5)
            stop()
            stopped_returned.set()
            return self.rpc(req, stop)
        with patch.object(self.driver, "send", inside):
            t = threading.Thread(target=desktop_look, args=(self.ctx,))
            t.start()
            self.assertTrue(start.wait(2))
            with self.e.rt.cv:
                finish.set()
                self.assertTrue(stopped_returned.wait(1))
            t.join(3)
            self.assertFalse(t.is_alive())

    def test_reference_is_owned_by_a_task_and_rotates_on_look_or_act(self):
        ref = self.open()
        ctx2 = self.context(self.e)
        for fn, args in ((desktop_do, (ctx2, "type", ref, "错任务")), (desktop_look, (ctx2,))):
            with self.assertRaises(ToolError):
                fn(*args)
        self.assertEqual([r["op"] for r in self.rpc.calls], ["open", "look"])
        self.assertIn("控件已接收", desktop_do(self.ctx, "type", ref, "核对"))
        with self.assertRaises(ToolError):
            desktop_do(self.ctx, "click", ref)
        self.assertEqual([r["op"] for r in self.rpc.calls], ["open", "look", "act", "look"])
        fresh = self.open()
        desktop_look(self.ctx)
        with self.assertRaises(ToolError):
            desktop_do(self.ctx, "click", fresh)
        self.assertEqual(len([r for r in self.rpc.calls if r["op"] == "act"]), 1)

    def test_changed_foreground_never_falls_back_to_keyboard_or_screen(self):
        ref = self.open()
        self.rpc.window["pid"] = 342
        with self.assertRaisesRegex(ToolError, "窗口"):
            desktop_do(self.ctx, "type", ref, "不可发送")
        with self.assertRaises(ToolError):
            desktop_do(self.ctx, "type", ref, "不可发送")
        self.assertEqual(len([r for r in self.rpc.calls if r["op"] == "act"]), 1)

    def test_input_requires_current_ref_and_key_whitelist(self):
        ref = self.open()
        for action, target, text in [("key", ref, "win+r"), ("key", None, "Enter"), ("type", ref, "a\x00b"),
                                     ("click", "正文", None), ("scroll", ref, "to_file"), ("shell", ref, "test")]:
            with self.subTest(action=action), self.assertRaises(ToolError):
                desktop_do(self.ctx, action, target, text)
        self.assertFalse([r for r in self.rpc.calls if r["op"] == "act"])

    def test_full_mode_acts_without_a_card_but_money_controls_still_ask(self):
        """版本 39：全放行（程序的默认设置）下操作桌面控件不再每一下都弹卡；名字里带付款、转账的控件仍然先问。"""
        def request(messages, tools):
            ref = re.search(r"\[(u[a-z0-9]+)\]", str(messages[-1]["content"]))[1]
            return {"tool_calls": [("desktop_do", {"action": "click", "target": ref})]}
        for kernel in (["builtin", "langgraph"] if HAS_LG else ["builtin"]):
            for label, asks in (("正文", False), ("确认转账", True)):
                with self.subTest(kernel=kernel, label=label):
                    self.rpc.calls.clear()
                    self.rpc.label = label
                    self.addCleanup(setattr, self.rpc, "label", "正文")
                    e = self.env([{"tool_calls": [("desktop_open", {"app": "记事本"})]}, request,
                                  {"content": "步骤结束。"}], kernel=kernel, mode="full", full_confirm=[])
                    sid = e.start("请点一下窗口里的那个控件。")
                    if asks:
                        self.assertTrue(wait_until(lambda e=e, sid=sid: e.rt.store.actions(sid, states=("awaiting",)), 12))
                        a, = e.rt.store.actions(sid, states=("awaiting",))
                        self.assertEqual(a["risk"], "pay")
                        self.assertFalse([c for c in self.rpc.calls if c["op"] == "act"])
                        e.rt.decide(a["id"], False)
                        self.assertTrue(e.rt.wait_idle(sid, 12))
                    else:
                        self.assertTrue(wait_until(lambda e=e, sid=sid: e.status(sid) == "done", 12), e.status(sid))
                        self.assertFalse(e.events(sid, ("approval_requested",)))
                        self.assertEqual(len([c for c in self.rpc.calls if c["op"] == "act"]), 1)

    def test_full_mode_requires_scoped_desktop_approval_on_both_kernels(self):
        def request(messages, tools):
            ref = re.search(r"\[(u[a-z0-9]+)\]", str(messages[-1]["content"]))[1]
            return {"tool_calls": [("desktop_do", {"action": "type", "target": ref, "text": "合成备注"})]}
        for kernel in (["builtin", "langgraph"] if HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                self.rpc.calls.clear()
                e = self.env([{"tool_calls": [("desktop_open", {"app": "记事本"})]}, request,
                              {"content": "步骤结束。"}], kernel=kernel, mode="full")
                sid = e.start("请在记事本输入一条备注。")
                self.assertTrue(wait_until(lambda e=e, sid=sid: e.rt.store.actions(sid, states=("awaiting",)), 12))
                self.assertFalse([c for c in self.rpc.calls if c["op"] == "act"])
                a, = e.rt.store.actions(sid, states=("awaiting",))
                self.assertEqual(a["risk"], "native_input")
                card = e.events(sid, ("approval_requested",))[-1]["payload"]["display"]
                self.assertIn("正文", card["page"])
                self.assertIn("合成备注", card["text"])
                e.rt.decide(a["id"], True)
                self.assertTrue(e.rt.wait_idle(sid, 12))
                self.assertEqual([c["op"] for c in self.rpc.calls], ["open", "look", "act", "look"])
                self.assertEqual(e.status(sid), "done")

    def test_pending_takeover_interrupts_stalled_desktop_worker(self):
        entered, interrupted, release = threading.Event(), threading.Event(), threading.Event()
        mgr = browser.get(self.e.rt)
        self.open()
        def stalled(req, stop):
            entered.set()
            while not release.wait(.01):
                if stop():
                    interrupted.set()
                    break
            return self.rpc(req, stop)
        def look():
            try:
                desktop_look(self.ctx, True)
            except ToolError:
                return
        with patch.object(self.driver, "send", stalled):
            other = self.e.new_session()
            t = threading.Thread(target=look, daemon=True)
            handoff = threading.Thread(target=mgr.take_handoff, args=(other, None), daemon=True)
            t.start()
            self.assertTrue(entered.wait(2))
            handoff.start()
            try:
                self.assertTrue(interrupted.wait(2))
            finally:
                release.set()
                t.join(3)
                handoff.join(3)
                mgr.release_handoff(other, mgr.current_handoff(other))

    def test_desktop_disabled_mid_run_and_handoff_invalidate_saved_target(self):
        m = browser.get(self.e.rt)
        ref = self.open()
        other = self.e.new_session()
        h = m.take_handoff(other, None)
        try:
            for fn, args in ((desktop_open, (self.ctx, "Excel")), (desktop_look, (self.ctx, True)),
                             (desktop_do, (self.ctx, "type", ref, "员工接管"))):
                with self.assertRaisesRegex(ToolError, "员工已接管"):
                    fn(*args)
        finally:
            m.release_handoff(other, h)
        with self.assertRaises(ToolError):
            desktop_do(self.ctx, "type", ref, "接管前的目标")
        self.e.cfg.update({"desktop": {"enabled": False}})
        with self.assertRaises(ToolError):
            desktop_open(self.ctx, "记事本")
        self.assertFalse([t.name for t in available(self.ctx) if t.name.startswith("desktop_")])
        self.assertEqual(len(self.rpc.calls), 2)

    def test_guarded_images_and_model_text_are_kept_separate(self):
        self.e.cfg.update({"model": {"caps": {"vision": True, "tools": True}}})
        self.rpc.label = "来自窗口\n[uaaaa] 数据"
        self.open()
        got = desktop_look(self.ctx, True)
        self.assertTrue(got.image.startswith("data:image/png;base64,"))
        self.assertNotIn("\n[uaaaa]", got)
        self.rpc.secret = True
        got = desktop_look(self.ctx, True)
        self.assertFalse(hasattr(got, "image"))
        self.assertIn("未截图", got)

    def test_sensitive_window_title_and_adjacent_fields_do_not_reach_the_model(self):
        self.rpc.window["title"] = "验证码 700154"
        self.rpc.label = "这一行也不应返回"
        got = desktop_open(self.ctx, "记事本")
        self.assertNotIn("700154", got)
        self.assertNotIn(self.rpc.label, got)
        self.assertIn("受保护", got)
        self.assertFalse(self.driver.refs)

    def test_handoff_cannot_preempt_an_inflight_worker_or_receive_its_result(self):
        start = threading.Event()
        finish = threading.Event()
        captured = []
        self.open()
        m = browser.get(self.e.rt)

        def delayed(req, stop):
            start.set()
            finish.wait(7)
            return self.rpc(req, stop)

        def run():
            try:
                captured.append(desktop_look(self.ctx))
            except ToolError as e:
                captured.append(str(e))

        with patch.object(self.driver, "send", delayed):
            t = threading.Thread(target=run)
            t.start()
            self.assertTrue(start.wait(3))
            other = self.e.new_session()
            take = threading.Thread(target=m.take_handoff, args=(other, None))
            take.start()
            try:
                self.assertTrue(wait_until(lambda: m.current_handoff(other), 3))
                self.assertTrue(take.is_alive())
            finally:
                finish.set()
                t.join(5)
                take.join(5)
                m.release_handoff(other, m.current_handoff(other))
        self.assertEqual(len(captured), 1)
        self.assertIn("员工已接管", captured[0])
        self.assertNotIn("上次内容", captured[0])

    def test_windows_is_a_lazy_native_fallback_behind_registered_drivers(self):
        with patch.object(desktop.sys, "platform", "win32"), patch.object(desktop, "_windows", return_value=self.driver):
            native = desktop.current()
            self.assertIs(native, self.driver)
            desktop.unregister(self.driver)
            self.assertIs(desktop.current(), self.driver)
        with patch.object(desktop.sys, "platform", "linux"):
            self.assertIsNone(desktop.current())
