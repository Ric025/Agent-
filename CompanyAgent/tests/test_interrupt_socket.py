"""版本 37：点停止时，卡在"对方一直不出声"的连接上的那个线程要能马上醒过来（agent/cancellation.py 的 _interrupt）。

Linux、macOS 上 shutdown 就够；Windows 上不够，还要把句柄摘下来关掉。只用回环连接，不连任何模型。
这个测试在 Windows 构建机上跑的才是真的检验。"""
import http.client
import socket
import threading
import time
import unittest

from agent import cancellation


class Silent:
    """接进来就不出声、也不读的服务。"""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.held = []
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            self.held.append(conn)

    def close(self):
        for conn in self.held:
            try:
                conn.close()
            except OSError:
                pass
        self.srv.close()


def recv(sock):
    return sock.recv(100)


def read_line(sock):
    return sock.makefile("rb").readline()


def wait_response(sock):
    conn = http.client.HTTPConnection("127.0.0.1", 1)
    conn.sock = sock
    conn.request("POST", "/v1/chat/completions", body=b"{}")
    return conn.getresponse().status


class Interrupt(unittest.TestCase):
    def blocked(self, read, timeout=None):
        server = Silent()
        self.addCleanup(server.close)
        sock = socket.create_connection(server.srv.getsockname())
        sock.settimeout(timeout)             # 带时限时 Python 用 select 等，不带时限卡在 recv 里：两种都要醒
        self.addCleanup(sock.close)
        out = {}

        def work():
            try:
                out["value"] = read(sock)
            except Exception as exc:
                out["error"] = exc

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        time.sleep(0.4)                      # 让它真的卡在读上
        self.assertTrue(thread.is_alive(), "还没卡住就返回了：%r" % out)
        return sock, thread, out

    def test_blocked_reader_wakes_at_once(self):
        for read, timeout in [(r, t) for t in (None, 30) for r in (recv, read_line, wait_response)]:
            with self.subTest(read=read.__name__, timeout=timeout):
                sock, thread, out = self.blocked(read, timeout)
                started = time.perf_counter()
                cancellation._interrupt(sock)
                thread.join(2)
                self.assertFalse(thread.is_alive(), "停止以后读的那个线程还卡着")
                self.assertLess(time.perf_counter() - started, 1.0)
                # 读的那边要么拿到"对方关了"（空），要么是一个连接错误；不能是凭空多出来的数据
                self.assertTrue(out.get("value") in (None, b"") and (out.get("value") == b"" or isinstance(out.get("error"), (OSError, http.client.HTTPException))), out)

    def test_cancel_through_the_stop_signal(self):
        """走程序真正用的那条路：把连接登记到停止信号上，信号一响就中断。"""
        sock, thread, out = self.blocked(wait_response, 30)
        cancel = cancellation.ModelCancel()
        cancel.watch(sock)
        cancel.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        with self.assertRaises(cancellation.Cancelled):
            cancel.watch(sock)                # 停了以后再登记：当场中断，不能等到下一轮

    def test_interrupt_is_harmless_on_a_closed_socket(self):
        sock = socket.socket()
        sock.close()
        cancellation._interrupt(sock)          # 不报错


if __name__ == "__main__":
    unittest.main()
