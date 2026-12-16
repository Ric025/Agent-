"""用本机黑洞服务覆盖等待 TCP/TLS、网页正文和搜索，不使用真实凭据或外部站点。"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from helpers import Case, wait_until, HAS_LG, LG_SKIP
from agent import modelprotocol, netcancel, webread
from agent.cancellation import ModelCancel
from agent.llm import Cancelled


@contextmanager
def stalled(phase):
    received, disconnected, finish = (threading.Event() for _ in range(3))
    requests = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            sock.settimeout(4)
            try:
                data = sock.recv(32768)
                if not data:
                    return
                requests.append(len(data))
                if phase == "body":
                    sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5000\r\n\r\nincomplete")
                received.set()
                while not finish.is_set():
                    if select.select([sock], [], [], .025)[0] and not sock.recv(32768):
                        disconnected.set()
                        break
            except OSError:
                disconnected.set()

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, args=(.03,), daemon=True)
        worker.start()
        try:
            yield ("https" if phase == "tls" else "http") + "://127.0.0.1:%d/" % srv.server_address[1], received, disconnected, requests
        finally:
            finish.set()
            srv.shutdown()
            worker.join(3)


class StopWeb(Case):
    def task(self, url, tool):
        args = {"url": url} if tool == "web_fetch" else {"query": "服务条款"}
        e = self.env([{"tool_calls": [(tool, args)], "content": ""}], mode="full",
                     web={"enabled": True, "provider": "searxng", "search_url": url},
                     browser={"allow_local": True, "allowed_domains": ["127.0.0.1", "example.test"]})
        return e, e.start("查看测试服务")

    def test_stop_web_without_response(self):
        self.check_web("headers", "web_fetch")

    def test_stop_incomplete_web_body_never_cached(self):
        self.check_web("body", "web_fetch")

    def test_stop_search_without_response(self):
        self.check_web("headers", "web_search")

    def check_web(self, phase, tool):
        with stalled(phase) as (url, ready, closed, requests):
            e, sid = self.task(url, tool)
            self.assertTrue(ready.wait(5), str(e.results(sid))[:150])
            self.assertTrue(e.rt.submit(sid, "下一条")["queued"])
            e.rt.control(sid, "pause")
            self.assertTrue(e.rt.wait_idle(sid, 1.3))
            self.assertTrue(closed.wait(.5))
            self.assertEqual(e.status(sid), "paused")
            self.assertEqual(len(requests), 1)
            self.assertEqual(e.rt.mq.count(sid), 1)
            self.assertIsNone(webread._cached(url))
            self.assertEqual(len(e.results(sid)), 1)
            self.assertFalse(e.results(sid)[0]["ok"])
            self.assertIn("中断", e.results(sid)[0]["content"])

    def test_stop_during_web_name_resolution(self):
        gate, end = threading.Event(), threading.Event()
        orig = socket.getaddrinfo

        def getaddrinfo(host, *args, **kwargs):
            if host == "example.test":
                gate.set()
                end.wait(4)
                return orig("127.0.0.1", *args, **kwargs)
            return orig(host, *args, **kwargs)

        with patch("socket.getaddrinfo", getaddrinfo), patch.object(webread, "download") as download:
            try:
                e, sid = self.task("http://example.test/record-test", "web_fetch")
                self.assertTrue(gate.wait(4))
                e.rt.control(sid, "pause")
                self.assertTrue(e.rt.wait_idle(sid, 1))
                self.assertEqual(e.status(sid), "paused")
            finally:
                end.set()
            self.assertFalse(wait_until(lambda: download.called, .2))


class ThreadedTest(unittest.TestCase):
    def start(self, func):
        ended, errors = threading.Event(), []

        def run():
            try:
                func()
            except Exception as exc:
                errors.append(exc)
            finally:
                ended.set()

        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.addCleanup(th.join, 2)
        return ended, errors

class ConnectionTest(ThreadedTest):
    def test_builtin_stop_during_dns_never_sends_late_request(self):
        gate, end, returned = threading.Event(), threading.Event(), threading.Event()
        orig = socket.getaddrinfo
        cancel = ModelCancel()

        def getaddrinfo(host, *args, **kwargs):
            if host == "example.test":
                gate.set()
                end.wait(4)
                returned.set()
                return orig("127.0.0.1", *args, **kwargs)
            return orig(host, *args, **kwargs)

        with stalled("headers") as (url, sent, _, _), patch("socket.getaddrinfo", getaddrinfo):
            target = url.replace("127.0.0.1", "example.test")
            ended, errors = self.start(lambda: modelprotocol.opener({}, cancel).open(target, timeout=4))
            try:
                self.assertTrue(gate.wait(3))
                cancel.set()
                self.assertTrue(ended.wait(.7))
                self.assertIsInstance(errors[0], Cancelled)
            finally:
                end.set()
            self.assertTrue(returned.wait(1))
            self.assertFalse(sent.wait(.3))

    def test_builtin_can_cancel_tls_handshake(self):
        self.check_tls(False)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_graph_can_cancel_tls_handshake(self):
        self.check_tls(True)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_graph_stop_between_tcp_and_tls_closes_handle(self):
        import httpx
        cancel, sockets = ModelCancel(), []

        def pause(event, info):
            if event == "connection.connect_tcp.complete":
                sockets.append(info["return_value"].get_extra_info("socket"))
                cancel.set()

        with stalled("tls") as (url, received, _, requests):
            with httpx.Client(trust_env=False, timeout=3) as client:
                req = client.build_request("GET", url, extensions={"trace": pause})
                cancel.bind_httpx(req)
                with self.assertRaises(Cancelled):
                    client.send(req)
                self.assertEqual(len(sockets), 1)
                self.assertEqual(sockets[0].fileno(), -1)
                self.assertFalse(received.wait(.1))
                self.assertEqual(requests, [])

    def check_tls(self, graph):
        with stalled("tls") as (url, ready, closed, requests):
            cancel = ModelCancel()
            def call():
                if graph:
                    import httpx
                    with httpx.Client(trust_env=False, timeout=4) as client:
                        req = client.build_request("GET", url)
                        cancel.bind_httpx(req)
                        client.send(req)
                else:
                    modelprotocol.opener({}, cancel).open(url, timeout=4)
            ended, errors = self.start(call)
            self.assertTrue(ready.wait(4))
            start = time.monotonic()
            cancel.set()
            self.assertTrue(ended.wait(1), "握手直到超时仍未被取消")
            self.assertTrue(closed.wait(.4), "TCP 连接仍存在")
            self.assertLess(time.monotonic() - start, 1.5)
            self.assertEqual(len(requests), 1)
            self.assertEqual(len(errors), 1)


@unittest.skipUnless(shutil.which("openssl"), "本机没有生成临时证书所需的 openssl")
class TrustedTLS(ThreadedTest):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        key, cert = (str(Path(tmp.name) / name) for name in ("key", "cert"))
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                               "-out", cert, "-days", "1", "-subj", "/CN=127.0.0.1", "-addext",
                               "subjectAltName=IP:127.0.0.1"], capture_output=True, timeout=10)
        if made.returncode:
            raise unittest.SkipTest("openssl 不支持测试证书所需的参数")
        cls.client = ssl.create_default_context(cafile=cert)
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, key)
        cls.hits = []
        cls.reading = threading.Event()
        cls.gone = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                cls.hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                if self.path == "/wait":
                    self.wfile.write(b"o")
                    cls.reading.set()
                    self.connection.settimeout(3)
                    try:
                        self.connection.recv(1)
                    except TimeoutError:
                        return
                    except OSError:
                        pass
                    cls.gone.set()
                else:
                    self.wfile.write(b"ok")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(httpd.server_close)
        httpd.socket = server.wrap_socket(httpd.socket, server_side=True)
        cls.url = "https://127.0.0.1:%d" % httpd.server_port
        threading.Thread(target=httpd.serve_forever, args=(.05,), daemon=True).start()
        cls.addClassCleanup(httpd.shutdown)

    def request(self, path, cancel, graph, verify):
        if graph:
            import httpx
            with httpx.Client(trust_env=False, timeout=4, verify=verify) as client:
                req = client.build_request("GET", self.url + path)
                cancel.bind_httpx(req)
                cancel.bind_httpx(req)
                return client.send(req).content
        import urllib.request
        opener = netcancel.build_opener(urllib.request.ProxyHandler({}), cancel=cancel, tls_context=verify)
        with opener.open(self.url + path, timeout=4) as resp:
            return resp.read()

    def exercise(self, graph):
        import urllib.error
        self.reading.clear()
        self.gone.clear()
        self.hits.clear()
        if graph:
            import httpx
            fail = httpx.ConnectError
        else:
            fail = urllib.error.URLError
        with self.assertRaises(fail):
            self.request("/forbidden", ModelCancel(), graph, ssl.create_default_context())
        cancel = ModelCancel()
        ended, errors = self.start(lambda: self.request("/wait", cancel, graph, self.client))
        self.assertTrue(self.reading.wait(3))
        self.assertEqual(self.request("/other", ModelCancel(), graph, self.client), b"ok")
        cancel.set()
        self.assertTrue(ended.wait(1))
        self.assertTrue(self.gone.wait(.6))
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.request("/next", ModelCancel(), graph, self.client), b"ok")
        self.assertEqual(self.hits, ["/wait", "/other", "/next"])

    def test_urllib_trust_and_interrupt_after_handshake(self):
        self.exercise(False)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_httpx_trust_and_interrupt_after_handshake(self):
        self.exercise(True)
