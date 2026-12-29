"""版本 38：模型服务出错时用户最后看到的那句话。走真实的 HTTP：一个本机的小服务按要求回错，两种内核各跑一遍。

自己部署的模型最常见的三种故障——连不上（没连公司内网、服务没开）、模型名填错、地址填错——以前在正式内核上
给用户看的是英文的异常名（OpenAIConnectionError: Connection error.）或者一段原样的 JSON。"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from helpers import APP, HAS_LG, SLOW, wait_until
from agent import modelprotocol
from agent.config import Config
from agent.runtime import Runtime

MISSING_MODEL = (404, {"object": "error", "message": "The model `deepseek-v4.1-flash` does not exist.", "type": "NotFoundError",
                       "param": None, "code": 404})
WRONG_PATH = (404, {"detail": "Not Found"})
BAD_REQUEST = (400, {"object": "error", "message": "top_k must be a positive integer", "type": "BadRequestError", "param": None,
                     "code": 400})


class UpstreamErrors(unittest.TestCase):
    def serve(self, code, body):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def reply(self, status, obj):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.reply(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.reply(code, body)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def closed_port(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_address[1]
        server.server_close()
        return port

    def shown(self, kernel, port):
        """发一句话，返回 (会话状态, 用户看到的错误那一句)。"""
        tmp = tempfile.mkdtemp(prefix="ca_upstream_")
        self.addCleanup(shutil.rmtree, tmp, True)
        os.makedirs(os.path.join(tmp, "ws"))
        cfg = Config(os.path.join(tmp, "home"))
        cfg.update({"approval_mode": "full", "kernel": kernel, "model": {"retries": 0, "retry_wait": 0.05},
                    "endpoints": [{"name": "公司模型", "base_url": "http://127.0.0.1:%d/v1" % port, "model": "m", "api_key": "",
                                   "internal": True, "caps": {"vision": False, "tools": True}, "context_window": 32768}]})
        rt = Runtime(cfg, app_dir=APP)
        self.addCleanup(rt.shutdown)
        ws = rt.store.add_workspace("测试", os.path.join(tmp, "ws"))
        sid = rt.store.add_session(ws["id"])["id"]
        rt.send_message(sid, "你好")
        self.assertTrue(wait_until(lambda: rt.store.session(sid)["status"] in ("paused", "done", "error"), 60 * SLOW))
        errors = [e["payload"].get("message") or e["payload"].get("content") or e["payload"].get("text") or json.dumps(e["payload"], ensure_ascii=False)
                  for e in rt.store.events(sid, types=("error",))]
        return rt.store.session(sid)["status"], "\n".join(errors)

    def kernels(self):
        return ("builtin", "langgraph") if HAS_LG else ("builtin",)

    def test_model_name_that_does_not_exist(self):
        for kernel in self.kernels():
            with self.subTest(kernel=kernel):
                status, text = self.shown(kernel, self.serve(*MISSING_MODEL))
                self.assertEqual(status, "paused")
                self.assertIn("模型服务上没有这个名字的模型（HTTP 404）", text)
                self.assertIn("模型名", text)
                self.assertNotIn("does not exist", text)
                self.assertNotIn("Error", text)

    def test_wrong_address(self):
        for kernel in self.kernels():
            with self.subTest(kernel=kernel):
                status, text = self.shown(kernel, self.serve(*WRONG_PATH))
                self.assertEqual(status, "paused")
                self.assertIn("模型服务的地址不对（HTTP 404）", text)
                self.assertIn("/v1", text)
                self.assertNotIn("Error", text)

    def test_service_is_not_reachable(self):
        for kernel in self.kernels():
            with self.subTest(kernel=kernel):
                status, text = self.shown(kernel, self.closed_port())
                self.assertEqual(status, "paused")
                self.assertIn("连不上模型服务", text)
                self.assertNotIn("OpenAIConnectionError", text)
                self.assertNotIn("Connection error", text)

    def test_other_rejections_show_the_sentence_not_the_raw_json(self):
        status, text = self.shown("builtin", self.serve(*BAD_REQUEST))
        self.assertEqual(status, "paused")
        self.assertIn("模型服务返回错误（HTTP 400）：top_k must be a positive integer", text)
        self.assertNotIn('"object"', text)

    def test_error_message_extraction(self):
        self.assertEqual(modelprotocol.error_message(json.dumps(BAD_REQUEST[1])), "top_k must be a positive integer")
        self.assertEqual(modelprotocol.error_message('{"error": {"message": "Incorrect API key", "type": "x"}}'), "Incorrect API key")
        self.assertEqual(modelprotocol.error_message('{"error": "engine is overloaded"}'), "engine is overloaded")
        self.assertEqual(modelprotocol.error_message('{"detail": "Not Found"}'), "Not Found")
        self.assertEqual(modelprotocol.error_message("<html>502 Bad Gateway</html>"), "")
        self.assertEqual(modelprotocol.error_message('["a"]'), "")
        self.assertEqual(modelprotocol.error_message(""), "")


if __name__ == "__main__":
    unittest.main()
