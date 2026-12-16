"""网页调用在专用线程里运行。停止以后即使马上继续，旧调用也不能补截图、重试、提交。"""
from __future__ import annotations

import threading
from types import SimpleNamespace
import unittest

from agent import browser


class BrowserStop(unittest.TestCase):
    def setUp(self):
        self.started, self.resume, self.stop = (threading.Event() for _ in range(3))
        self.ops = []
        self.driver = SimpleNamespace(new_tab=lambda sid: {}, close=lambda: None, open=self.open,
                                      snapshot=self.snapshot, act=self.act, screenshot=self.capture)
        self.m = browser.BrowserManager(SimpleNamespace(closing=False), driver_factory=lambda _: self.driver)
        self.addCleanup(self.m.close)
        self.addCleanup(self.resume.set)

    def open(self, handle, url):
        self.ops.append("open")
        self.started.set()
        self.resume.wait(3)

    def snapshot(self, handle):
        self.ops.append("snapshot")
        return {"text": "测试页"}

    def act(self, handle, action, ref, text, accept):
        self.ops.append(action)
        self.stop.set()  # 刚填好，尚未提交，也还没来得及推快照
        return 0, [], []

    def capture(self, handle):
        self.ops.append("capture")
        return b"image"

    def test_no_call_if_already_stopped(self):
        self.stop.set()
        with self.assertRaises(browser.Stopped):
            self.m.open("a", "https://example.test", self.stop.is_set)
        self.assertFalse(self.ops)

    def test_abandoned_open_does_not_take_next_snapshot_after_resume(self):
        errors = []

        def call():
            try:
                self.m.open("a", "https://example.test", self.stop.is_set)
            except browser.Stopped:
                errors.append("stopped")

        th = threading.Thread(target=call)
        th.start()
        self.assertTrue(self.started.wait(2))
        self.stop.set()
        th.join(1.5)
        self.assertEqual(errors, ["stopped"])
        self.stop.clear()  # 用户又点了继续，旧调用才返回
        self.resume.set()
        self.m.call(lambda d: None)
        self.assertEqual(self.ops, ["open"])
        self.m.look("a", self.stop.is_set)
        self.assertEqual(self.ops, ["open", "snapshot"])

    def test_stop_after_typing_skips_submit_and_snapshot(self):
        self.m.tabs["a"] = browser.Tab("a", {})
        with self.assertRaises(browser.Stopped):
            self.m.act("a", "type", None, "测试", True, self.stop.is_set)
            self.m.act("a", "enter", None, None, True, self.stop.is_set)
        self.assertEqual(self.ops, ["type"])

    def test_implicit_tool_scope_covers_screenshot_and_leaves_panel_alone(self):
        self.m.tabs["a"] = browser.Tab("a", {})
        with self.m.agent_access("a", should_stop=self.stop.is_set):
            self.stop.set()
            with self.assertRaises(browser.Stopped):
                self.m.screenshot("a")
        self.assertFalse(self.ops)
        self.m.call(lambda d: d.screenshot({}))  # 员工自己仍能操作面板
        self.assertEqual(self.ops, ["capture"])
