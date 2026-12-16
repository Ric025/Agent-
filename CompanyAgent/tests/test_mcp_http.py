"""远程的连接器（版本 21）：走网址的 MCP 服务（Streamable HTTP）。对着本机的假服务测，两个内核都接一遍。"""
from __future__ import annotations
import json, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import Case, HAS_LG, LG_SKIP
from agent.mcp import MCPHttpClient, MCPError, client_for, MCPClient

TOOLS = [{"name": "echo", "description": "回声", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
         {"name": "fail", "description": "总是失败", "inputSchema": {"type": "object", "properties": {}}}]


class FakeHttpMcp:
    """一个最小的 Streamable HTTP MCP 服务。sse=True 时用事件流回结果（两种回法客户端都得认）。"""

    def __init__(self, sse=False, token=None):
        fake = self
        self.seen, self.sse, self.token = [], sse, token

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", ctype="application/json", extra=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send(405)                      # 不提供"服务主动发消息"的长连接

            def do_DELETE(self):
                self._send(200)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                msg = json.loads(self.rfile.read(n) or b"{}")
                fake.seen.append((msg.get("method"), self.headers.get("Mcp-Session-Id"), self.headers.get("Authorization")))
                if fake.token and self.headers.get("Authorization") != "Bearer " + fake.token:
                    return self._send(401)
                if "id" not in msg:
                    return self._send(202)
                m, p = msg["method"], msg.get("params") or {}
                extra = {}
                if m == "initialize":
                    res = {"protocolVersion": p.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                           "serverInfo": {"name": "fake-http", "version": "1"}}
                    extra["Mcp-Session-Id"] = "sess-1"
                elif m == "tools/list":
                    res = {"tools": TOOLS}
                elif m == "tools/call" and p.get("name") == "echo":
                    res = {"content": [{"type": "text", "text": "回声：" + str((p.get("arguments") or {}).get("text"))}]}
                elif m == "tools/call" and p.get("name") == "fail":
                    res = {"content": [{"type": "text", "text": "没有权限"}], "isError": True}
                else:
                    out = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "没有这个方法"}}
                    return self._send(200, json.dumps(out).encode("utf-8"), extra=extra)
                out = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}, ensure_ascii=False)
                if fake.sse:
                    body = ("event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}) +
                            "\n\nevent: message\ndata: " + out + "\n\n").encode("utf-8")
                    return self._send(200, body, "text/event-stream", extra)
                self._send(200, out.encode("utf-8"), extra=extra)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d/mcp" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


class Client(unittest.TestCase):
    def check(self, sse):
        srv = FakeHttpMcp(sse=sse, token="t0k")
        self.addCleanup(srv.close)
        c = MCPHttpClient("remote", srv.url, {"Authorization": "Bearer t0k"}, timeout=5).start()
        self.assertEqual(c.server_info.get("name"), "fake-http")
        self.assertEqual([t["name"] for t in c.tools], ["echo", "fail"])
        self.assertEqual(c.call_tool("echo", {"text": "你好"}), "回声：你好")
        with self.assertRaises(MCPError) as cm:
            c.call_tool("fail", {})
        self.assertIn("没有权限", str(cm.exception))
        with self.assertRaises(MCPError) as cm:
            c.request("nope/method")
        self.assertIn("没有这个方法", str(cm.exception))
        self.assertTrue(c.alive())
        # 握手之后每次都带着服务给的会话编号
        self.assertEqual([s for m, s, a in srv.seen if m == "tools/call"], ["sess-1", "sess-1"])
        c.close()
        self.assertFalse(c.alive())

    def test_json_replies(self):
        self.check(False)

    def test_event_stream_replies(self):
        self.check(True)

    def test_errors(self):
        srv = FakeHttpMcp(token="right")
        self.addCleanup(srv.close)
        with self.assertRaises(MCPError) as cm:
            MCPHttpClient("remote", srv.url, {"Authorization": "Bearer wrong"}, timeout=5).start()
        self.assertIn("检查设置里给它的钥匙", str(cm.exception))
        with self.assertRaises(MCPError):
            MCPHttpClient("remote", "ftp://x/mcp")
        with self.assertRaises(MCPError) as cm:
            MCPHttpClient("remote", "http://127.0.0.1:9/mcp", timeout=2).start()
        self.assertIn("连不上", str(cm.exception))
        self.assertIsInstance(client_for("a", {"url": srv.url}), MCPHttpClient)
        self.assertNotIsInstance(client_for("a", {"command": ["x"]}), MCPHttpClient)
        self.assertIsInstance(client_for("a", {"command": ["x"]}), MCPClient)


class InLoopMixin:
    def make(self, script, **kw):
        raise NotImplementedError

    def test_remote_tool_in_task(self):
        srv = FakeHttpMcp()
        self.addCleanup(srv.close)
        e = self.make([call("mcp_crm_echo", {"text": "查客户"}), {"content": "查到了"}], mode="full",
                      mcp_servers={"crm": {"url": srv.url}}, tools={"lazy": "off"})
        sid = e.start("用连接器 crm 查一下客户")
        self.assertTrue(e.wait_status(sid, "done", timeout=30), e.status(sid))
        res = e.results(sid)
        self.assertEqual(len(res), 1, res)
        self.assertTrue(res[0]["ok"], res[0]["content"])
        self.assertIn("回声：查客户", res[0]["content"])


class Builtin(InLoopMixin, Case):
    def make(self, script, **kw):
        return self.env(script, **kw)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LG(InLoopMixin, Case):
    def make(self, script, **kw):
        return self.lg_env(script, **kw)


if __name__ == "__main__":
    unittest.main()
