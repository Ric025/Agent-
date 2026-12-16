"""默认持续执行。真实内核、临时检查点和本机回环推理，无公司数据。"""
from __future__ import annotations

import importlib.util
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_openai import FakeOpenAI
from helpers import Case, HAS_LG, LG_SKIP, wait_until
from test_capability import RealEnv


def tc(name, **args):
    return {"content": "", "tool_calls": [(name, args)]}


class RetryHeader(unittest.TestCase):
    def test_deadline_is_local_to_runtime_and_model_and_cannot_be_shortened_by_a_later_reply(self):
        from agent import modelprotocol
        from types import SimpleNamespace
        clock = SimpleNamespace(monotonic=lambda: 100.0)
        cfg = SimpleNamespace()
        ep = {"base_url": "http://localhost:41012/v1", "model": "alpha"}
        with patch.object(modelprotocol, "time", clock):
            for status in (400, 401, 403, 408, 500):
                modelprotocol._record_wait(cfg, ep, status, {"retry-after": "60"})
            self.assertIsNone(modelprotocol.deferred(cfg, ep))
            modelprotocol._record_wait(cfg, ep, 503, {"retry-after": "60", "sensitive": "private"})
            modelprotocol._record_wait(cfg, ep, 429, {"Retry-After": "3"})
            self.assertEqual(modelprotocol.deferred(cfg, ep).retry_after, 60)
            self.assertNotIn("private", str(vars(cfg)))
            self.assertIsNone(modelprotocol.deferred(cfg, dict(ep, model="beta")))
            self.assertIsNone(modelprotocol.deferred(SimpleNamespace(), ep))
            clock.monotonic = lambda: 160.0
            self.assertIsNone(modelprotocol.deferred(cfg, ep))

    def test_retry_delay_handles_dates_ms_malformed_and_nonnegative_jitter(self):
        from agent import persistent
        from email.utils import formatdate
        with patch.object(persistent.time, "time", return_value=1800000000):
            self.assertEqual(persistent.retry_after({"Retry-After": formatdate(1800000040, usegmt=True)}), 40)
            self.assertEqual(persistent.retry_after({"retry-after": formatdate(1799999980, usegmt=True)}), 0)
        self.assertEqual(persistent.retry_after({"Retry-After": " 8 "}), 8)
        self.assertEqual(persistent.retry_after({"retry-after-ms": "1250"}), 1.25)
        self.assertGreater(persistent.retry_after({"retry-after": "9" * 10000}), 86400)
        for v in ("not a date", "NaN", "Inf", "-1", None, "", "1e12"):
            self.assertEqual(persistent.retry_after({"Retry-After": v}), 0)
        self.assertEqual(persistent.backoff(1, None), 1)
        with patch("random.uniform", side_effect=lambda a, b: b):
            self.assertTrue(3 < persistent.backoff(1, 3) <= 4)
            self.assertTrue(4 < persistent.backoff(4, 2) <= 5)


class Continuous(Case):
    kernel = "builtin"

    def make(self, script, **cfg):
        env = self.lg_env if self.kernel == "langgraph" else self.env
        return env(script, mode="full", **cfg)

    def test_child_stop_is_not_a_completed_check(self):
        e = self.make([tc("spawn_agent", task="核对发票编号"), tc("list_dir", path="."),
                       {"content": "全部核对完成。"}, {"content": "子任务未完成，无法确认编号。"}],
                      budgets={"sub_agent_steps": 1})
        sid = e.start("核对发票编号")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        last = e.events(sid, ("assistant_message",))[-1]["payload"]
        self.assertIn("未完成", last["content"])
        self.assertIn("子任务", last["goal_warning"])
        self.assertEqual(len(e.results(sid)), 1)

    def test_cycle_of_four_identical_results_is_detected_without_a_step_limit(self):
        e = self.make([tc("spawn_agent", task="检查证据")] +
                      [tc("read_file", path="%d.txt" % (i % 4)) for i in range(44)] +
                      [{"content": "没有结论"}] * 3)
        for i in range(4):
            e.write("%d.txt" % i, "单据 %d" % i)
        sid = e.start("检查")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        row = e.rt.store.one("SELECT id FROM sessions WHERE parent_id=?", (sid,))
        self.assertTrue(e.events(row["id"], ("loop_guard",)))
        self.assertLess(len(e.results(row["id"])), 25)

    def service(self, *, fail_count, status=503, reconnect_seconds=12, retry_after=None, retries=0, timestamps=None):
        fake = FakeOpenAI("模型断开后恢复")
        fake.retry_after = retry_after
        self.addCleanup(fake.close)
        e = RealEnv([fake.endpoint()], kernel=self.kernel,
                    model={"timeout": 8, "retries": retries}, budgets={"reconnect_seconds": reconnect_seconds})
        self.addCleanup(e.close)
        Path(e.root, "进度.txt").write_text("编号 7989", encoding="utf-8")
        requests, previous = [], fake.answer

        def respond(body):
            if not body.get("stream"):
                return previous(body)
            if timestamps is not None:
                timestamps.append(time.monotonic())
            requests.append(body["messages"][-1]["role"])
            if requests[-1] != "tool":
                return 200, {"role": "assistant", "tool_calls": [{"id": "first", "type": "function",
                             "function": {"name": "read_file", "arguments": json.dumps({"path": "进度.txt"})}}]}
            if len(requests) <= fail_count + 1:
                return status, "test disconnect"
            return 200, {"role": "assistant", "content": "已核实编号 7989"}

        fake.answer = respond
        sid = e.session()
        e.rt.submit(sid, "看一下进度.txt 的编号")
        return e, sid, requests

    def test_first_turn_waits_for_a_busy_model_without_using_a_tool(self):
        fake = FakeOpenAI("排队服务")
        self.addCleanup(fake.close)
        e = RealEnv([fake.endpoint()], kernel=self.kernel, model={"timeout": 8, "retries": 0},
                    budgets={"reconnect_seconds": 8})
        self.addCleanup(e.close)
        calls, previous = [], fake.answer
        fake.retry_after = 2

        def respond(body):
            if not body.get("stream"):
                return previous(body)
            calls.append(time.monotonic())
            if len(calls) == 1:
                return 429, "busy"
            return 200, {"role": "assistant", "content": "完成测试"}

        fake.answer = respond
        sid = e.session()
        e.rt.submit(sid, "测试服务繁忙")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1] - calls[0], 1.99)
        self.assertFalse(e.rt.store.actions(sid))
        self.assertTrue(self.retrying(e, sid))

    def test_server_retry_after_is_a_floor_on_both_retry_paths(self):
        for retries in (0, 1):
            with self.subTest(retries=retries):
                clock = []
                e, sid, req = self.service(fail_count=1, status=429, retry_after=2,
                                           retries=retries, timestamps=clock)
                self.assertTrue(e.rt.wait_idle(sid, 15))
                self.assertEqual(e.rt.store.session(sid)["status"], "done")
                self.assertEqual(req, ["user", "tool", "tool"])
                self.assertGreaterEqual(clock[2] - clock[1], 1.99)
                self.assertEqual(len(e.rt.store.actions(sid)), 1)

    def test_retry_after_longer_than_allowed_does_not_resend_early(self):
        e, sid, req = self.service(fail_count=1, status=503, retry_after=3600, retries=1, reconnect_seconds=2)
        self.assertTrue(e.rt.wait_idle(sid, 6))
        self.assertEqual(req, ["user", "tool"])
        self.assertEqual(e.rt.store.session(sid)["status"], "paused")
        self.assertEqual(len(e.rt.store.actions(sid)), 1)

    def test_cancel_during_server_throttle_stops_with_queue_and_no_duplicate_action(self):
        e, sid, req = self.service(fail_count=1, status=429, retry_after=25, retries=1, reconnect_seconds=60)
        self.assertTrue(wait_until(lambda: self.retrying(e, sid), 5))
        self.assertTrue(e.rt.submit(sid, "后续消息")["queued"])
        started = time.monotonic()
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 3))
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(e.rt.mq.count(sid), 1)
        self.assertEqual(req, ["user", "tool"])
        self.assertEqual(len(e.rt.store.actions(sid)), 1)
        retries = e.rt.store.events(sid, types=("model_retry",))
        self.assertGreaterEqual(retries[-1]["payload"]["delay"], 25)

    def test_transient_outage_recovers_in_place_after_a_committed_tool(self):
        e, sid, req = self.service(fail_count=3)
        self.assertTrue(e.rt.wait_idle(sid, 28))
        self.assertEqual(e.rt.store.session(sid)["status"], "done", req)
        self.assertEqual(req, ["user"] + ["tool"] * 4)
        self.assertEqual(len(e.rt.store.actions(sid)), 1)
        self.assertEqual(len(e.rt.store.events(sid, types=("user_message",))), 1)
        self.assertNotIn("paused", [x["payload"]["status"] for x in e.rt.store.events(sid, types=("status",))])
        self.assertTrue(self.retrying(e, sid))
        self.assertIn("7989", e.rt.store.events(sid, types=("assistant_message",))[-1]["payload"]["content"])

    @staticmethod
    def retrying(e, sid):
        return any(x["payload"].get("reason") == "reconnect"
                   for x in e.rt.store.events(sid, types=("model_retry",)))

    def test_auth_error_never_goes_into_reconnect_loop(self):
        e, sid, requests = self.service(fail_count=99, status=401)
        self.assertTrue(e.rt.wait_idle(sid, 8))
        self.assertEqual(e.rt.store.session(sid)["status"], "paused")
        self.assertFalse(self.retrying(e, sid))
        self.assertEqual(requests.count("tool"), 1)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_square_during_server_wait_shows_status_and_preserves_draft_and_queue(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright, expect
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e, sid, req = self.service(fail_count=1, status=429, retry_after=40, retries=1, reconnect_seconds=90)
            self.assertTrue(wait_until(lambda: self.retrying(e, sid), 5))
            self.assertTrue(e.rt.submit(sid, "排队的下一件事")["queued"])
            server = make_server(e.rt, 0)
            server.start()
            self.addCleanup(server.stop)
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": 1180, "height": 768})
                page.goto(server.url() + "#/task/" + sid)
                expect(page.locator("#task-status")).to_have_text("模型繁忙，重试中")
                for width in (390, 320, 1180):
                    page.set_viewport_size({"width": width, "height": 768})
                    title = page.locator("#task-title:visible, #mobile-title:visible").first.bounding_box()
                    label = page.locator("#task-status").bounding_box()
                    self.assertLessEqual(title["x"] + title["width"], label["x"])
                expect(page.get_by_text("做了 1 步，正在等模型恢复…", exact=False).first).to_be_visible()
                draft = page.locator("#composer-input")
                draft.fill("未提交的草稿")
                expect(page.locator("#composer-queue .queue-text")).to_have_text("排队的下一件事")
                page.locator("#composer-stop").click()
                self.assertTrue(e.rt.wait_idle(sid, 2))
                expect(page.locator("#task-status")).not_to_have_text("模型繁忙，重试中")
                expect(draft).to_have_value("未提交的草稿")
                self.assertEqual(e.rt.store.session(sid)["status"], "paused")
                self.assertEqual(e.rt.mq.count(sid), 1)
                self.assertEqual(req, ["user", "tool"])
            finally:
                browser.close()

    def test_stop_interrupts_reconnect_and_preserves_queue(self):
        e, sid, _ = self.service(fail_count=99)
        self.assertTrue(wait_until(lambda: self.retrying(e, sid), 6))
        self.assertTrue(e.rt.submit(sid, "下一件工作")["queued"])
        before = time.monotonic()
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 4))
        self.assertLess(time.monotonic() - before, 3.5)
        self.assertEqual(e.rt.store.session(sid)["meta"]["reason"], "用户暂停")
        self.assertEqual(e.rt.mq.count(sid), 1)

    def test_zero_disables_reconnect(self):
        e, sid, req = self.service(fail_count=99, reconnect_seconds=0)
        self.assertTrue(e.rt.wait_idle(sid, 8))
        self.assertEqual(e.rt.store.session(sid)["status"], "paused")
        self.assertFalse(self.retrying(e, sid))
        self.assertEqual(req, ["user", "tool"], "普通重试和额外重连均关闭时不得重发")

    def test_first_interrupted_stream_uses_reconnect_when_endpoint_retries_are_off(self):
        e, sid, req = self.service(fail_count=1)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(req, ["user", "tool", "tool"])
        self.assertTrue(self.retrying(e, sid))

    def test_temporary_disconnect_at_first_child_request_preserves_active_plan(self):
        fake = FakeOpenAI("子任务首个请求中断")
        self.addCleanup(fake.close)
        e = RealEnv([fake.endpoint()], kernel=self.kernel, model={"timeout": 8, "retries": 0},
                    budgets={"reconnect_seconds": 12})
        self.addCleanup(e.close)
        child_attempts = []
        previous = fake.answer
        def answer(body):
            if not body.get("stream"):
                return previous(body)
            messages = body["messages"]
            last_user = next(m for m in reversed(messages) if m["role"] == "user")
            if "子组临时核对" in str(last_user["content"]):
                child_attempts.append(True)
                if len(child_attempts) <= 2:
                    return 503, "model busy"
                return 200, {"role": "assistant", "content": "已返回核对结果。"}
            if messages[-1]["role"] == "tool":
                return 200, {"role": "assistant", "content": "结果已整理。"}
            return 200, {"role": "assistant", "tool_calls": [{"id": "plan-call", "type": "function",
                         "function": {"name": "spawn_agent", "arguments": json.dumps({"task": "子组临时核对"})}}]}
        fake.answer = answer
        sid = e.session()
        e.rt.submit(sid, "请核对本地结果")
        self.assertTrue(e.rt.wait_idle(sid, 25))
        child, = e.rt.store.sessions(kind="sub")
        self.assertEqual(child["status"], "done", child["meta"].get("reason"))
        self.assertEqual(len(child_attempts), 3)
        self.assertTrue(self.retrying(e, child["id"]))
        self.assertEqual(len(e.rt.store.actions(sid)), 1)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class Graph(Continuous):
    kernel = "langgraph"

    def test_graph_slice_rolls_over_on_progress_in_parent_and_child(self):
        from agent.lg import host
        paths = ["%d.txt" % n for n in range(40)]
        read = [tc("read_file", path=f) for f in paths]
        script = [tc("spawn_agent", task="核对前 20 张"), *read[:20],
                  {"content": "前 20 张核实"}, *read[20:], {"content": "40 张核实"}]
        e = self.make(script)
        for path in paths:
            e.write(path, path)
        with patch.object(host, "RECURSION_LIMIT", 26):
            sid = e.start("检查")
            self.assertTrue(e.rt.wait_idle(sid, 45))
        sub = e.rt.store.one("SELECT id FROM sessions WHERE parent_id=?", (sid,))["id"]
        for kid in (sub, sid):
            self.assertEqual(e.status(kid), "done", e.rt.store.session(kid)["meta"])
            self.assertTrue(e.events(kid, ("run_continued",)), kid)
        self.assertEqual([a["args"]["path"] for kid in (sub, sid) for a in e.rt.store.actions(kid)
                          if a["tool"] == "read_file"], paths)
