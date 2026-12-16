"""连接器（第 10 节第 14 项）：对假 MCP 服务完成握手、列工具、调用；接进执行循环。"""
from __future__ import annotations
import os, sys, time, unittest
import threading
from helpers import Case, HAS_LG, LG_SKIP, HERE, wait_until
from agent.mcp import MCPClient, MCPError, tool_name, wrap_tools

FAKE = [sys.executable, os.path.join(HERE, "fake_mcp_server.py")]


class Client(unittest.TestCase):
    def test_cancel_while_writing_does_not_wait_for_pipe_and_skips_unsent_work(self):
        c = MCPClient("阻塞写入", FAKE, timeout=3).start()
        self.addCleanup(c.close)
        original = c.proc.stdin
        entered, unblock = threading.Event(), threading.Event()
        written, errors = [], []

        class Blocked:
            def write(self, data):
                written.append(bytes(data))
                if b"first-call" in bytes(data):
                    entered.set()
                    unblock.wait(4)
                return original.write(data)

            flush, close = original.flush, original.close

        c.proc.stdin = Blocked()
        def invoke(text, stop):
            try:
                c.call_tool("echo", {"text": text}, cancel=stop)
            except MCPError as exc:
                errors.append(str(exc))

        stop = threading.Event()
        first = threading.Thread(target=invoke, args=("first-call", stop))
        next_call = threading.Thread(target=invoke, args=("never-send", stop))
        first.start()
        self.assertTrue(entered.wait(2))
        next_call.start()
        try:
            self.assertTrue(wait_until(lambda: len(c._pending) == 2, 1))
            stop.set()
            self.assertTrue(wait_until(lambda: len(errors) == 2, .7), "连接器被卡在发送/取消通知里")
            self.assertTrue(all("中断" in e for e in errors))
        finally:
            unblock.set()
            first.join(4)
            next_call.join(4)
        self.assertTrue(c.alive())
        self.assertEqual(c.call_tool("add", {"a": 31, "b": 11}), "42")
        self.assertNotIn(b"never-send", b"".join(written))
        self.assertEqual(b"".join(written).count(b"notifications/cancelled"), 1)
        self.assertEqual(c._pending, {})

    def test_short_writes_do_not_truncate_json_rpc(self):
        c = MCPClient("短写", FAKE, timeout=3).start()
        self.addCleanup(c.close)
        original = c.proc.stdin
        class Short:
            def write(self, data):
                return original.write(data[:7])

            flush, close = original.flush, original.close

        c.proc.stdin = Short()
        r = c.request("tools/call", {"name": "echo", "arguments": {"text": "你好"}}, timeout=.8)
        self.assertEqual(r["content"][0]["text"], "回声：你好")

    def test_handshake_list_call(self):
        c = MCPClient("demo", FAKE, timeout=5).start()
        try:
            self.assertEqual(c.server_info.get("name"), "fake")
            self.assertEqual([t["name"] for t in c.tools], ["echo", "add", "fail", "slow.tool"])   # 两页都拿到了
            self.assertEqual(c.call_tool("echo", {"text": "你好"}), "回声：你好")
            self.assertEqual(c.call_tool("add", {"a": 2, "b": 3}), "5")
            with self.assertRaises(MCPError) as cm:
                c.call_tool("fail", {})
            self.assertIn("没有权限", str(cm.exception))
            with self.assertRaises(MCPError):
                c.call_tool("nope", {})
            with self.assertRaises(MCPError) as cm:
                c.request("tools/call", {"name": "slow.tool", "arguments": {}}, timeout=0.5)
            self.assertIn("超时", str(cm.exception))
            self.assertTrue(c.alive())
        finally:
            c.close()
        self.assertFalse(c.alive())

    def test_bad_command(self):
        with self.assertRaises(MCPError):
            MCPClient("bad", ["/no/such/程序"]).start()
        with self.assertRaises(MCPError):      # 进程起来就退出
            MCPClient("bad", [sys.executable, "-c", "import sys; sys.exit(3)"], timeout=3).start()

    def test_names(self):
        self.assertEqual(tool_name("工单", "get-ticket"), "mcp____get_ticket")
        self.assertEqual(tool_name("crm", "slow.tool"), "mcp_crm_slow_tool")
        self.assertEqual(len(tool_name("s", "x" * 100)), 64)
        self.assertEqual(tool_name("s", "a.b", {"mcp_s_a_b"}), "mcp_s_a_b_2")


class InLoop(Case):
    def check_denied_connector(self, factory):
        for mode in ("cariai", "hspace"):
            for lazy in ("on", "off"):
                for changed in (False, True):
                    with self.subTest(mode=mode, lazy=lazy, changed=changed):
                        tool = "mcp_demo_echo"
                        other = "mcp_demo_add"
                        sent = []

                        def action(messages, tools):
                            sent.append([t["function"]["name"] for t in tools or []])
                            if len(sent) == 1:
                                if changed:
                                    e.rt.set_tool_setting(tool, "deny")
                                return {"tool_calls": [(tool, {"text": "不可调用"})]}
                            if len(sent) == 2:
                                return {"tool_calls": [(other, {"a": 2, "b": 3})]}
                            return {"content": "核对结束。"}

                        e = factory([action] * 4, mode="full", mcp_servers={"demo": {"command": FAKE}},
                                    tools={"lazy": lazy})
                        if not changed:
                            e.rt.set_tool_setting(tool, "deny")
                        sid = e.rt.store.add_session(e.ws["id"], mode=mode)["id"]
                        e.rt.send_message(sid, "用 demo 连接器核对。")
                        self.assertTrue(e.rt.wait_idle(sid, 20))
                        self.assertEqual([r["code"] for r in e.results(sid)], ["disabled", "ok"])
                        self.assertEqual([tool in turn for turn in sent], [changed, False, False])
                        self.assertTrue(all(other in turn for turn in sent))
                        status = e.rt.status_toolset(sid)
                        self.assertNotIn(tool, status.visible_names())
                        self.assertNotIn(tool, status.groups.get("mcp:demo", []))
                        self.assertIn(other, status.visible_names())
                        e.rt.set_tool_setting(tool, "default")
                        e.rt.send_message(sid, "重新用 demo 核对。")
                        self.assertTrue(e.rt.wait_idle(sid, 20))
                        self.assertEqual(len(sent), 4)
                        self.assertIn(tool, sent[-1])

    def test_denied_connector_hidden_even_after_the_first_request(self):
        self.check_denied_connector(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_denied_connector_hidden_even_after_the_first_request_graph(self):
        self.check_denied_connector(self.lg_env)

    def test_mcp_tool_in_task(self):
        tc = lambda *c: {"content": "", "tool_calls": list(c)}   # noqa: E731
        seen = {}

        def first(messages, tools):
            seen["tools"] = [t["function"]["name"] for t in tools]
            return tc(("mcp_demo_echo", {"text": "查工单 123"}), ("mcp_demo_add", {"a": 1, "b": None}))
        # 这里测的是"连接器的工具全部交给模型"：关掉按需加载（按需加载时连接器是单独一组，见 tests/test_toolsets.py）
        e = self.env([first, {"content": "工单查到了"}], mcp_servers={"demo": {"command": FAKE}, "broken": {"command": ["/no/such"]}},
                     tools={"lazy": "off"})
        sid = e.start("查一下工单")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))    # 连接器属于对外，自动模式要问
        self.assertIn("mcp_demo_echo", seen["tools"])
        self.assertIn("mcp_demo_slow_tool", seen["tools"])
        a = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertEqual((a["tool"], a["risk"]), ("mcp_demo_echo", "external"))
        e.rt.decide(a["id"], True)
        self.assertTrue(wait_until(lambda: e.rt.store.actions(sid, states=("awaiting",)), 5))    # 第二个调用也要问
        e.rt.decide(e.rt.store.actions(sid, states=("awaiting",))[0]["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["content"] for r in e.results(sid)], ["回声：查工单 123", "1"])
        notices = [x["payload"]["text"] for x in e.events(sid, ("notice",))]
        self.assertTrue(any("broken" in n and "启动失败" in n for n in notices), notices)   # 坏的连接器跳过，不影响任务

    def test_no_servers(self):
        e = self.env([])
        self.assertEqual(e.rt.mcp_tools(None), [])


if __name__ == "__main__":
    unittest.main()
