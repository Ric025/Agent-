"""实际本地子进程、钩子与连接器的停止测试，全程只使用临时文件。"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from helpers import Case, HAS_LG, LG_SKIP, wait_until
from test_mcp import FAKE


def call(name, **args):
    return {"content": "", "tool_calls": [(name, args)]}


LATE = """import time
with open('started.txt', 'w') as f:
    f.write('started')
time.sleep(2.5)
with open('late.txt', 'w') as f:
    f.write('late')
"""


def where_threads_are():
    """没停住时用：除主线程外每个线程现在卡在哪（最后几层调用），方便在只有日志可看的构建机上定位。"""
    import sys, traceback
    names = {t.ident: t.name for t in threading.enumerate()}
    parts = []
    for ident, frame in sys._current_frames().items():
        name = names.get(ident, "?")
        if name != "MainThread":
            parts.append("== %s\n%s" % (name, "".join(traceback.format_stack(frame)[-6:])))
    return "\n".join(parts)[:7000]


class ToolStop(Case):
    kernel = "builtin"

    def make(self, action, **kw):
        return (self.lg_env if self.kernel == "langgraph" else self.env)(
            [action, {"content": "已停，结果需核对。"}], mode="full", **kw)

    def pause(self, e, sid, limit=1.6):
        self.assertTrue(e.rt.submit(sid, "请保留本条消息")["queued"])
        before = time.monotonic()
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, limit), "停止没有中断当前工具\n" + where_threads_are())
        self.assertLess(time.monotonic() - before, limit + .05)
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.rt.mq.count(sid), 1)

    def test_stop_before_text_file_install_does_not_create_output(self):
        from agent.tools import fs
        e = self.make(call("write_file", path="中途暂停.txt", content="未交付"))
        sid, write = e.new_session(), fs._write_text

        def stop_now(path, content):
            write(path, content)
            e.rt.control(sid, "pause")

        with patch.object(fs, "_write_text", stop_now):
            e.rt.submit(sid, "生成一份测试文字")
            self.assertTrue(e.rt.wait_idle(sid, 6))
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(Path(e.root, "中途暂停.txt").exists())
        self.assertFalse(e.events(sid, ("artifact",)))
        self.assertFalse(list(Path(e.root).glob(".agent-*")))

    def test_pause_before_copy_or_approved_move_preserves_source_and_target(self):
        from agent import versions
        for tool, method, args in (
            ("save_copy", "copy_new", {"path": "原件.txt", "to": "副本.txt"}),
            ("move_file", "move_new", {"src": "原件.txt", "dst": "改名.txt"}),
            ("delete_file", "move_new", {"path": "原件.txt"}),
        ):
            with self.subTest(tool=tool):
                e = self.make(call(tool, **args))
                e.write("原件.txt", "原始内容")
                sid, move = e.new_session(), getattr(versions, method)

                def stop_before_entry(src, dst, e=e, sid=sid, move=move):
                    e.rt.control(sid, "pause")
                    return move(src, dst)

                with patch.object(versions, method, stop_before_entry):
                    e.rt.submit(sid, "核对本次合成样本")
                    if tool != "save_copy":
                        self.assertTrue(wait_until(lambda e=e, sid=sid: e.rt.store.actions(sid, states=("awaiting",)), 6))
                        e.rt.decide(e.rt.store.actions(sid, states=("awaiting",))[0]["id"], True)
                    self.assertTrue(e.rt.wait_idle(sid, 6))
                self.assertEqual(e.status(sid), "paused")
                self.assertTrue(Path(e.root, "原件.txt").is_file())
                self.assertEqual(Path(e.root, "原件.txt").read_text(encoding="utf-8"), "原始内容")
                self.assertFalse(Path(e.root, "副本.txt").exists())
                self.assertFalse(Path(e.root, "改名.txt").exists())
                self.assertFalse(e.events(sid, ("artifact",)))

    def test_stop_inside_copy_never_exposes_an_unfinished_destination(self):
        from agent import versions
        e = self.make(call("save_copy", path="大文件.bin", to="交付.bin"))
        sid = e.new_session()
        src, dst = Path(e.root, "大文件.bin"), Path(e.root, "交付.bin")
        content = bytes(range(256)) * 16384
        src.write_bytes(content)
        seen = []

        class Reader:
            def __enter__(self):
                self.file = open(src, "rb")
                return self

            def __exit__(self, *args):
                self.file.close()

            def read(self, n):
                chunk = self.file.read(n)
                seen.append((len(chunk), dst.exists()))
                if len(seen) == 1:
                    e.rt.control(sid, "pause")
                return chunk

        def interrupt(path, mode):
            return Reader() if Path(path) == src and mode == "rb" else open(path, mode)

        with patch.object(versions, "open", interrupt, create=True):
            e.rt.submit(sid, "为本轮合成文件另存一份")
            self.assertTrue(e.rt.wait_idle(sid, 8))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(len(seen), 1)
        self.assertLess(seen[0][0], len(content))
        self.assertFalse(seen[0][1])
        self.assertFalse(dst.exists())
        self.assertEqual(src.read_bytes(), content)
        self.assertFalse(e.events(sid, ("artifact",)))
        self.assertFalse(list(Path(e.root).glob(".agent-*")))

    def test_stop_python_terminates_only_this_script(self):
        e = self.make(call("run_python", code=LATE))
        original = Path(e.root, "original.txt")
        original.write_bytes(b"synthetic")
        sid = e.start("运行计算")
        self.assertTrue(wait_until(lambda: Path(e.root, "started.txt").exists(), 8), str(e.results(sid))[:150])
        self.pause(e, sid)
        self.assertEqual(len(e.results(sid)), 1)
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertIn("中断", e.results(sid)[0]["content"])
        self.assertFalse(wait_until(lambda: Path(e.root, "late.txt").exists(), 2.7))
        self.assertEqual(original.read_bytes(), b"synthetic")

    def test_stop_while_office_worker_has_not_drained_input(self):
        """真实子进程始终不读管道，模拟 Windows Python 3.12 在超时轮询前同步写 stdin。"""
        from types import SimpleNamespace
        from agent import cancellation, desktop, native
        launched = []

        def spawn(cmd, **kwargs):
            self.assertEqual(Path(cmd[-1]).name, "worker.py")
            child = subprocess.Popen([sys.executable, "-I", "-c", LATE], cwd=e.root,
                                     stdin=kwargs["stdin"], stdout=kwargs["stdout"], stderr=kwargs["stderr"])
            launched.append(child)
            send = child.communicate

            def blocking(data=None, *args, **kw):
                if data:
                    try:
                        child.stdin.write(data)
                    except BrokenPipeError:
                        pass
                return send(None, *args, **kw)

            child.communicate = blocking
            return child

        def large(req, stop):
            return native._worker(dict(req, padding="x" * 1_500_000), stop)

        bridge = native.WindowsDriver(large)
        bridge.platforms = ()
        desktop.register(bridge)
        self.addCleanup(desktop.unregister, bridge)
        e = self.make(call("desktop_word", action="create", path="核对.docx", text="中断测试"),
                      model={"caps": {"tools": True, "vision": False}})
        win = SimpleNamespace(Popen=spawn, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
                              TimeoutExpired=subprocess.TimeoutExpired, CREATE_NO_WINDOW=0)
        with patch.object(native, "sys", SimpleNamespace(platform="win32", executable=sys.executable)), \
                patch.object(native, "subprocess", win), patch.object(cancellation, "os", SimpleNamespace(name="nt")):
            sid = e.start("用 Word 创建核对文件")
            self.assertTrue(wait_until(lambda: Path(e.root, "started.txt").exists(), 8), str(e.results(sid))[:150])
            try:
                self.pause(e, sid, limit=1.2)
            finally:
                for child in launched:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=2)
                e.rt.wait_idle(sid, 5)
        self.assertEqual(len(launched), 1)
        self.assertNotEqual(launched[0].returncode, 0)
        self.assertFalse(Path(e.root, "late.txt").exists())
        self.assertFalse(Path(e.root, "核对.docx").exists())
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertIn("中断", e.results(sid)[0]["content"])
        self.assertFalse(e.rt.store.actions(sid, states=("running", "approved")))
        self.assertFalse(native.GATE.locked())

    def test_stop_converter_leaves_no_partial_copy(self):
        from agent import doctext, ocr
        e = self.make(call("read_file", path="old.ppt"))
        old = Path(e.root, "old.ppt")
        old.write_bytes(b"synthetic slides")
        cache = Path(e.root, "private-cache")
        marker = Path(e.root, "started.txt")
        commands = []
        popen = subprocess.Popen

        def spawn(cmd, *args, **kwargs):
            if cmd[0] == "test-only-converter":
                dest = Path(cmd[cmd.index("--outdir") + 1], "old.pptx")
                commands.append(cmd)
                script = ("import sys,time,pathlib; p=pathlib.Path; p(sys.argv[1]).write_bytes(b'half'); "
                          "p(sys.argv[2]).touch(); time.sleep(4); p(sys.argv[1]).write_bytes(b'done')")
                cmd = [sys.executable, "-c", script, str(dest), str(marker)]
            return popen(cmd, *args, **kwargs)

        with patch.object(ocr, "CACHE_DIR", str(cache)), patch.object(doctext, "find_soffice", return_value="test-only-converter"), \
                patch.object(subprocess, "Popen", spawn):
            sid = e.start("读旧幻灯片")
            self.assertTrue(wait_until(marker.exists, 8), str(e.results(sid))[:200])
            self.pause(e, sid)
            self.assertIn("中断", e.results(sid)[0]["content"])
        self.assertEqual(len(commands), 1)
        self.assertEqual(old.read_bytes(), b"synthetic slides")
        self.assertEqual(list(cache.rglob("*.pptx")), [])

    def test_stop_system_info_process(self):
        from agent.tools import system
        e = self.make(call("system_info"))
        marker = Path(e.root, "started.txt")
        cmd = [sys.executable, "-c", "import sys,time,pathlib; pathlib.Path(sys.argv[1]).touch(); time.sleep(4)", str(marker)]
        with patch.object(system, "collect", side_effect=lambda cfg: system._run(cmd)):
            sid = e.start("查看本机配置")
            self.assertTrue(wait_until(marker.exists, 8), str(e.results(sid))[:200])
            self.pause(e, sid)
            self.assertIn("中断", e.results(sid)[0]["content"])

    def test_stop_long_pdf_between_pages(self):
        from agent import doctext
        from types import SimpleNamespace
        e = self.make(call("read_file", path="many.pdf"))
        Path(e.root, "many.pdf").write_bytes(b"%PDF-1.4\n")
        entered = threading.Event()
        pages = []

        def slow_page(page):
            pages.append(page)
            entered.set()
            time.sleep(.15)
            return "本页测试合成文字足以不触发模型读图或本机识别。"

        with patch.object(doctext, "_pdf_reader", return_value=(SimpleNamespace(pages=range(40)), 40)), \
                patch.object(doctext, "_pdf_text", side_effect=slow_page):
            sid = e.start("读文字版资料")
            self.assertTrue(entered.wait(8), str(e.results(sid))[:200])
            self.pause(e, sid)
            self.assertIn("中断", e.results(sid)[0]["content"])
        self.assertLessEqual(len(pages), 2)
        self.assertFalse(e.rt.store.actions(sid, states=("running", "approved")))

    def test_pre_tool_hook_stops_without_granting_permission(self):
        rule = {"name": "测试审核", "event": "pre_tool", "command": [sys.executable, "-c", LATE]}
        e = self.make(call("write_file", path="copy.txt", content="新文件"), hooks={"enabled": True, "rules": [rule]})
        sid = e.start("新建文档")
        self.assertTrue(wait_until(lambda: Path(e.root, "started.txt").exists(), 7), str(e.results(sid))[:150])
        self.pause(e, sid)
        self.assertFalse(Path(e.root, "copy.txt").exists())
        self.assertFalse(e.rt.store.actions(sid, states=("approved", "running", "done")))
        self.assertFalse(wait_until(lambda: Path(e.root, "late.txt").exists(), 2.7))

    def test_stop_stalled_connector(self):
        e = self.make(call("mcp_demo_slow_tool"), tools={"lazy": "off"},
                      mcp_servers={"demo": {"command": [*FAKE, "--stall"]}})
        sid = e.start("查看测试数据")
        self.assertTrue(wait_until(lambda: e.rt.store.actions(sid, states=("running",)), 10))
        self.assertFalse(e.rt.wait_idle(sid, .25))
        # LangGraph 用的 MCP SDK 给独立 stdio 进程 2 秒正常退出，服务自身要等 10 秒。
        self.pause(e, sid, limit=2.6 if self.kernel == "langgraph" else 1.6)
        self.assertEqual(len(e.results(sid)), 1)
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertIn("未知", e.results(sid)[0]["content"])
        self.assertFalse(e.rt.store.actions(sid, states=("running", "approved")))

    def test_interrupt_remote_connector(self):
        from test_mcp_http import FakeHttpMcp
        fake = FakeHttpMcp()
        self.addCleanup(fake.close)
        waiting, release = threading.Event(), threading.Event()
        handler = fake.srv.RequestHandlerClass
        send = handler._send

        def hold(req, code, body=b"", *args, **kwargs):
            if b"slow-request" in body:
                waiting.set()
                release.wait(4)
            try:
                return send(req, code, body, *args, **kwargs)
            except OSError:
                pass

        handler._send = hold
        e = self.make(call("mcp_crm_echo", text="slow-request"), tools={"lazy": "off"},
                      mcp_servers={"crm": {"url": fake.url}})
        self.addCleanup(release.set)
        sid = e.start("只用测试连接器查询")
        self.assertTrue(waiting.wait(7))
        self.pause(e, sid)
        if self.kernel == "builtin":
            self.assertTrue(wait_until(lambda: ("notifications/cancelled", "sess-1", None) in fake.seen, 1.0))
        release.set()
        self.assertEqual(len(e.results(sid)), 1)
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertIn("未知", e.results(sid)[0]["content"])
        self.assertEqual(sum(event == "tools/call" for event, _, _ in fake.seen), 1)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphTools(ToolStop):
    kernel = "langgraph"


class WindowsPipe(unittest.TestCase):
    def test_large_input_and_output_are_both_drained_exactly_once(self):
        from types import SimpleNamespace
        from agent import cancellation
        script = ("import sys; w=sys.stdout.buffer; w.write(b'Z'*350000); w.flush(); "
                  "w.write(sys.stdin.buffer.read())")
        data = ("长文123\n" * 90000).encode()
        with subprocess.Popen([sys.executable, "-I", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            with patch.object(cancellation, "os", SimpleNamespace(name="nt")):
                output, _ = cancellation.communicate(child, data, 10, lambda: False)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(output, b"Z" * 350000 + data)

    def test_deadline_for_a_worker_that_never_reads_even_without_a_stop_callback(self):
        from types import SimpleNamespace
        from agent import cancellation
        cmd = [sys.executable, "-I", "-c", "import time;time.sleep(4)"]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                with patch.object(cancellation, "os", SimpleNamespace(name="nt")), self.assertRaises(subprocess.TimeoutExpired):
                    cancellation.communicate(child, b"x" * 1_500_000, .25)
            finally:
                child.kill()
                child.communicate(timeout=2)
        self.assertTrue(wait_until(lambda: not any(t.name == "child-stdin" for t in threading.enumerate()), 1))

    def test_already_stopped_does_not_send_any_input(self):
        from types import SimpleNamespace
        from agent import cancellation
        with patch.object(cancellation, "os", SimpleNamespace(name="nt")), self.assertRaises(cancellation.Cancelled):
            cancellation.communicate(None, b"do not write", 10, lambda: True)
