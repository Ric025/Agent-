"""停止必须让未完成的 HTTP 请求真正退场，不能只在界面上改一个状态。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import select
import socket
import threading
import time
import unittest
from unittest.mock import patch

from fake_openai import FakeOpenAI
from helpers import HAS_LG, LG_SKIP, wait_until
from test_capability import RealEnv


class Stalled:
    """真实本机 HTTP。可在响应头之前、半条 SSE、半条错误响应时停发，独立观察客户端断连。"""
    def __init__(self, fake, mode="headers", children=0, *, summaries=False):
        self.mode, self.children = mode, children
        self.waiting, self.closed = [], []
        self.release = threading.Event()
        self.hits = []
        handler = fake.srv.RequestHandlerClass
        default_send = handler.send

        def send(request, code, obj=None, raw=None, ctype="application/json"):
            if code == 200 and ((raw and b"STALLED" in raw) or (summaries and "STALLED" in str(obj))):
                return self.hang(request)
            return default_send(request, code, obj, raw, ctype)
        handler.send = send
        previous = fake.answer

        def answer(body):
            if not body.get("stream") and not summaries:
                return previous(body)
            messages = body["messages"]
            last = str(next(m["content"] for m in reversed(messages) if m["role"] == "user"))
            self.hits.append(last)
            if self.release.is_set() or "独立请求" in last:
                return 200, {"role": "assistant", "content": "收到 " + last[-30:]}
            if children and "分项核对" not in last:
                args = {"tasks": ["分项核对 %d" % i for i in range(children)]}
                return 200, {"role": "assistant", "_finish": "tool_calls", "tool_calls": [
                    {"id": "parallel", "type": "function", "function": {
                        "name": "spawn_agent", "arguments": json.dumps(args)}}]}
            return 200, {"role": "assistant", "content": "STALLED"}

        fake.answer = answer

    def hang(self, req):
        sock = req.connection
        if self.mode != "headers":
            req.send_response(400 if self.mode == "error" else 200)
            req.send_header("Content-Type", "text/event-stream" if self.mode == "stream" else "application/json")
            req.send_header("Content-Length", "2800")
            req.end_headers()
            req.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"partial-draft"}}]}\n\n'
                            if self.mode == "stream" else b'{"choices":')
            req.wfile.flush()
        self.waiting.append(req)
        while not self.release.is_set():
            try:
                if select.select([sock], [], [], .05)[0] and not sock.recv(1):
                    break
            except OSError:
                break
        else:
            return
        self.closed.append(req)


class Stop(unittest.TestCase):
    kernel = "builtin"

    def env(self, retries=0, **patch):
        fake = FakeOpenAI("停止测试")
        self.addCleanup(fake.close)
        e = RealEnv([fake.endpoint()], kernel=self.kernel, model={"timeout": 20, "retries": retries}, **patch)
        self.addCleanup(e.close)
        return fake, e

    def start(self, mode, children=0, **patch):
        fake, e = self.env(**patch)
        gate = Stalled(fake, mode, children)
        self.addCleanup(gate.release.set)
        sid = e.session()
        e.rt.submit(sid, "检查本地测试记录")
        self.assertTrue(wait_until(lambda: len(gate.waiting) >= min(3, children or 1), 10), str(gate.hits)[:260])
        return e, sid, gate

    def check_stop(self, mode, children=0, op="pause"):
        e, sid, gate = self.start(mode, children)
        for marker in ("排队甲", "排队乙"):
            self.assertTrue(e.rt.submit(sid, marker)["queued"])
        queue = e.rt.mq.items(sid)
        start = time.monotonic()
        e.rt.control(sid, op)
        self.assertTrue(e.rt.wait_idle(sid, 1.5), "模型无字节返回时任务仍在运行")
        self.assertLess(time.monotonic() - start, 1.6)
        self.assertTrue(wait_until(lambda: len(gate.closed) == len(gate.waiting), 1), "界面已停，但模型请求仍未断开")
        state = e.rt.store.session(sid)
        self.assertEqual(state["status"], "paused" if op == "pause" else "cancelled")
        if op == "pause":
            self.assertEqual(state["meta"]["reason"], "用户暂停")
        self.assertEqual(queue, e.rt.mq.items(sid))
        self.assertEqual(len(gate.hits), 1 + min(3, children))
        self.assertFalse(any(ev["type"] in ("model_retry", "error") for ev in e.rt.store.events(sid)))
        self.assertFalse(any("partial-draft" in str(ev) for ev in e.rt.store.events(sid)))
        if children:
            subs = e.rt.store.sessions(kind="sub")
            self.assertEqual({s["status"] for s in subs}, {state["status"]})
            if op == "pause":
                self.assertEqual({s["meta"].get("reason") for s in subs}, {"用户暂停"})
            self.assertEqual(len(subs), min(3, children),
                             "收到停止后不应再创建排队中的子任务")
        if op == "pause":
            gate.release.set()
            e.rt.control(sid, "resume")
            self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) and e.rt.wait_idle(sid, .1), 14))
            self.assertEqual(e.rt.store.session(sid)["status"], "done")
            sent = [ev["payload"]["text"] for ev in e.rt.store.events(sid, types=("user_message",))]
            self.assertEqual(sent, ["检查本地测试记录", "排队甲", "排队乙"])

    def test_waiting_for_headers(self):
        self.check_stop("headers")

    def test_partial_stream(self):
        self.check_stop("stream")

    def test_cancel_on_incomplete_error_response(self):
        self.check_stop("error", op="cancel")

    def test_parallel_stalled_children(self):
        self.check_stop("headers", children=5)

    def test_parallel_cancel_is_different_from_pause(self):
        self.check_stop("headers", children=5, op="cancel")

    def test_stop_during_retry_backoff_drains_model_worker(self):
        fake, e = self.env(retries=3)
        first = threading.Event()

        def answer(body):
            first.set()
            return 503, "暂时忙"

        fake.answer = answer
        sid = e.session()
        e.rt.submit(sid, "检查本地测试记录")
        self.assertTrue(first.wait(8))
        self.assertFalse(e.rt.wait_idle(sid, .12))
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, .8))
        self.assertTrue(wait_until(lambda: not any(t.name == "model-" + sid for t in threading.enumerate()), .35),
                        "任务显示已停，模型线程仍在下一次重试的等待中")
        self.assertEqual(e.rt.store.session(sid)["status"], "paused")
        self.assertEqual(len(fake.chats()), 1)

    def test_no_backoff_for_auth_denied(self):
        fake, e = self.env(retries=2)
        fake.answer = lambda body: (401, "授权已失效")
        sid = e.session()
        e.say(sid, "检查本地测试记录")
        self.assertEqual(e.rt.store.session(sid)["status"], "paused")
        self.assertEqual(len(fake.chats()), 1)

    def test_transient_failure_can_still_retry(self):
        fake, e = self.env(retries=1)
        fake.fail_chat = 1
        sid = e.session()
        e.say(sid, "检查本地测试记录")
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(len(fake.chats()), 2)

    def test_isolated_stop_does_not_close_other_session(self):
        e, sid, gate = self.start("stream")
        other = e.session()
        e.rt.submit(other, "另一个对话")
        self.assertTrue(wait_until(lambda: len(gate.waiting) == 2, 8))
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 1.5))
        self.assertTrue(wait_until(lambda: gate.closed == [gate.waiting[0]], 1))
        self.assertFalse(e.rt.wait_idle(other, .1))
        e.rt.control(other, "pause")
        self.assertTrue(e.rt.wait_idle(other, 1.5))
        self.assertTrue(wait_until(lambda: len(gate.closed) == 2, 1))

    def test_stop_while_compacting_does_not_flush_queue(self):
        fake, e = self.env()
        sid = e.session()
        e.say(sid, "记录编号 71234。" * 40)
        e.say(sid, "记录第二件事。")
        gate = Stalled(fake, "headers", summaries=True)
        self.addCleanup(gate.release.set)
        self.assertTrue(e.rt.compact(sid).get("started"))
        self.assertTrue(wait_until(lambda: len(gate.waiting) == 1, 6))
        self.assertTrue(e.rt.submit(sid, "下一项")["queued"])
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 1.5), "上下文整理没有及时退出")
        self.assertTrue(wait_until(lambda: len(gate.closed) == 1, 1))
        self.assertFalse(wait_until(lambda: len(gate.hits) > 1, .2), "整理停止后不应该继续发送排队消息")
        self.assertFalse(e.rt.store.events(sid, types=("summary",)))
        self.assertEqual(e.rt.mq.count(sid), 1)
        gate.release.set()
        e.rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) and e.rt.wait_idle(sid, .1), 6))
        self.assertEqual(len(e.rt.store.events(sid, types=("user_message",))), 3)

    def running_summary(self):
        fake, e = self.env()
        sid = e.session()
        e.say(sid, "第一项 计算 1。" * 30)
        e.say(sid, "第二项 复核 2。")
        gate = Stalled(fake, "headers", summaries=True)
        self.addCleanup(gate.release.set)
        arrived, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        stalled = fake.answer

        def answer(body):
            if not arrived.is_set():
                arrived.set()
                resume.wait(12)
                return 200, {"role": "assistant", "_finish": "tool_calls", "tool_calls": [
                    {"id": "dir", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}}]}
            return stalled(body)

        fake.answer = answer
        e.rt.submit(sid, "看一下当前目录")
        self.assertTrue(arrived.wait(6))
        self.assertTrue(e.rt.compact(sid).get("queued"))
        return fake, e, sid, gate, resume

    def test_stop_running_summary_during_dial(self):
        # DNS / TCP 尚未就绪时还没有可中断的 socket。放行旧解析后也不得发出摘要请求。
        fake, e, sid, gate, resume = self.running_summary()
        blocked, release, returned = threading.Event(), threading.Event(), threading.Event()
        original = socket.getaddrinfo
        connect, sockets = socket.create_connection, []

        def dial(address, *args, **kwargs):
            sock = connect(address, *args, **kwargs)
            if str(address[1]) == str(fake.srv.server_address[1]):
                sockets.append(sock)
            return sock

        def waiting(host, port, *args, **kwargs):
            if str(port) == str(fake.srv.server_address[1]):
                blocked.set()
                release.wait(7)
                returned.set()
            return original(host, port, *args, **kwargs)

        with patch("socket.getaddrinfo", waiting), patch("socket.create_connection", dial):
            try:
                resume.set()
                self.assertTrue(blocked.wait(6))
                self.assertTrue(e.rt._live(sid).compact_req.get("begun"))
                self.assertTrue(e.rt.submit(sid, "排队记录")["queued"])
                e.rt.control(sid, "pause")
                self.assertTrue(e.rt.wait_idle(sid, 1.5), "网络接不通时，运行中的整理不响应停止")
                self.assertEqual(e.rt.store.session(sid)["status"], "paused")
                self.assertIsNone(e.rt._live(sid).compact_req)
            finally:
                release.set()
            self.assertTrue(returned.wait(1))
            self.assertTrue(wait_until(lambda: sockets and all(s.fileno() == -1 for s in sockets), 1),
                            "迟到的 TCP 句柄没有及时关闭")
            self.assertFalse(wait_until(lambda: bool(gate.hits), .3), "较迟返回的连接发送了已取消的请求")
        self.assertFalse(e.rt.store.events(sid, types=("summary",)))
        self.assertEqual(e.rt.mq.count(sid), 1)
        gate.release.set()
        e.rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) and e.rt.wait_idle(sid, .1), 10))
        sent = [ev["payload"]["text"] for ev in e.rt.store.events(sid, types=("user_message",))]
        self.assertEqual(sent[2:], ["看一下当前目录", "排队记录"])
        self.assertEqual(e.rt.store.session(sid)["status"], "done")

    def test_stop_running_summary_before_subsequent_action(self):
        _, e, sid, gate, resume = self.running_summary()
        resume.set()
        self.assertTrue(wait_until(lambda: len(gate.waiting) == 1, 6))
        self.assertTrue(e.rt._live(sid).compact_req.get("begun"))
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 1.5), "任务内的整理没有中断")
        self.assertTrue(wait_until(lambda: len(gate.closed) == 1, 1))
        self.assertFalse(e.rt.store.events(sid, types=("summary",)))
        self.assertEqual(e.rt.store.session(sid)["status"], "paused")
        self.assertEqual(len(gate.hits), 1)
        self.assertIsNone(e.rt._live(sid).compact_req)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_click_square_in_running_session(self):
        from agent.server import make_server
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
            e, sid, gate = self.start("stream")
            server = make_server(e.rt, 0)
            server.start()
            self.addCleanup(server.stop)
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.goto(server.url() + "#/task/" + sid)
                square = page.locator("#composer-send.is-stop")
                with page.expect_response(lambda r: r.url.endswith("/%s/control" % sid)) as reply:
                    square.click()
                self.assertTrue(reply.value.ok)
                self.assertEqual(reply.value.request.post_data_json["op"], "pause")
                self.assertTrue(e.rt.wait_idle(sid, 1.5), "点击方块后仍未停下")
                self.assertEqual(e.rt.store.session(sid)["status"], "paused")
                square.wait_for(state="hidden", timeout=1800)
                self.assertTrue(wait_until(lambda: len(gate.closed) == 1, 1), "模型端仍有旧连接")
            finally:
                browser.close()


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphStop(Stop):
    kernel = "langgraph"
