"""装成 app 用（版本 32，agent/appwin.py，docs/安装到公司电脑.md）：
独立窗口、启动页、再点一次图标只把窗口叫出来、没人用时自己退出、--stop。

真的浏览器只在"启动页"那一组里用（无界面）；其余用一个假的浏览器程序（把收到的参数记下来、然后睡着），不会弹窗口。"""
from __future__ import annotations
import importlib.util, json, os, shutil, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import ApiCase, Case, wait_until
from agent import appwin, instance, config as config_mod
from agent import browser as bmod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAS_PW = importlib.util.find_spec("playwright") is not None
WINDOWS = os.name == "nt"


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def ready_state(home):
    """启动页旁边那个文件里现在写的状态。"""
    t = read(os.path.join(home, appwin.DIR, "start", appwin.READY_FILE))
    i, j = t.find("{"), t.rfind("}")
    return json.loads(t[i:j + 1]) if 0 <= i < j else None


def fake_browser(d):
    """假的浏览器：把参数追加到 d/browser-args.txt，然后睡 60 秒。返回 (可执行文件, 记录文件)。"""
    log = os.path.join(d, "browser-args.txt")
    if WINDOWS:
        exe = os.path.join(d, "fake-browser.cmd")
        with open(exe, "w", encoding="ascii") as f:
            f.write('@echo off\r\necho %%* >> "%s"\r\nping -n 60 127.0.0.1 >nul\r\n' % log)
    else:
        exe = os.path.join(d, "fake-browser.sh")
        with open(exe, "w", encoding="utf-8") as f:
            # 不用 exec：进程的命令行里要留着收到的参数（关窗口时靠 --user-data-dir 认出它）
            f.write('#!/bin/sh\necho "$@" >> "%s"\ntrap \'kill $!; exit 0\' TERM INT\nsleep 60 &\nwait\n' % log)
        os.chmod(exe, 0o755)
    return exe, log


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ca-app-")
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        self.procs = []
        self.addCleanup(self._clean)

    def _clean(self):
        for p in self.procs:
            try:
                if p.poll() is None:
                    instance.stop_pid(p.pid, wait=1.0)
                p.wait(5)
            except Exception:
                pass
        for pid in getattr(self, "extra_pids", []):
            instance.stop_pid(pid, wait=1.0)
        shutil.rmtree(self.dir, ignore_errors=True)


class Marks(Tmp):
    """连点两次图标：第二次看到"正在启动"的记号就不再启动。"""

    def test_starting_mark(self):
        self.assertIsNone(appwin.starting_elsewhere(self.home))
        appwin.mark_starting(self.home)
        self.assertIsNone(appwin.starting_elsewhere(self.home))              # 自己做的记号不算"别人"
        p = os.path.join(self.home, appwin.DIR, appwin.STARTING_FILE)
        with open(p, "w") as f:
            json.dump({"pid": 4242, "at": time.time()}, f)
        self.assertEqual(appwin.starting_elsewhere(self.home, alive=lambda pid: True), 4242)
        self.assertIsNone(appwin.starting_elsewhere(self.home, alive=lambda pid: False))      # 那个进程已经没了
        with open(p, "w") as f:
            json.dump({"pid": 4242, "at": time.time() - appwin.STARTING_MAX_AGE - 5}, f)
        self.assertIsNone(appwin.starting_elsewhere(self.home, alive=lambda pid: True))       # 太久了：当它卡死了
        appwin.clear_starting(self.home)
        self.assertTrue(os.path.exists(p))                                   # 不是自己的记号不删
        appwin.mark_starting(self.home)
        appwin.clear_starting(self.home)
        self.assertFalse(os.path.exists(p))

    def test_broken_mark_is_ignored(self):
        p = os.path.join(appwin.window_dir(self.home), appwin.STARTING_FILE)
        for text in ("", "{", "[]", '{"pid": "x", "at": 1}', '{"pid": 5}'):
            with open(p, "w") as f:
                f.write(text)
            self.assertIsNone(appwin.starting_elsewhere(self.home, alive=lambda pid: True), text)


class Window(Tmp):
    """独立窗口：命令行参数、记下窗口的进程号、找不到浏览器时的退路。"""

    def test_window_args(self):
        args = appwin.window_args("/x/msedge", "http://127.0.0.1:8765/?t=abc", self.home)
        self.assertEqual(args[0], "/x/msedge")
        self.assertIn("--app=http://127.0.0.1:8765/?t=abc", args)
        prof = [a for a in args if a.startswith("--user-data-dir=")]
        self.assertEqual(len(prof), 1)
        # 单独的资料目录，在数据目录里面：不碰用户平时用的浏览器，也不是 Agent 操作网页用的那个资料目录
        self.assertTrue(prof[0].split("=", 1)[1].startswith(os.path.join(self.home, appwin.DIR)))
        self.assertNotIn("browser-profile", prof[0])
        self.assertIn("--no-first-run", args)
        self.assertIn("--disable-features=Translate", args)                  # 英文系统上不弹"要不要翻译这个页面"
        # 版本 38：这个窗口只显示本机界面，浏览器自己的后台联网（查更新、同步、上报）全部关掉
        for flag in ("--disable-background-networking", "--disable-component-update", "--disable-sync",
                     "--disable-domain-reliability", "--no-pings", "--metrics-recording-only"):
            self.assertIn(flag, args)
        self.assertEqual(len(args), len(set(args)))                          # 没有重复的开关
        self.assertFalse([a for a in args[1:] if not a.startswith("--")])    # 除了程序路径都是开关：地址只出现在 --app= 里

    def test_open_window_records_pid(self):
        seen = {}

        class P:
            pid = 31337

        def popen(args, **kw):
            seen["args"], seen["kw"] = args, kw
            return P()

        info = appwin.open_window(self.home, "http://127.0.0.1:1/?t=x", finder=lambda: ("/x/chrome", "chrome"), popen=popen)
        self.assertEqual(info["pid"], 31337)
        self.assertEqual(info["kind"], "chrome")
        self.assertEqual(appwin.window_pid(self.home), 31337)
        self.assertEqual(seen["kw"]["stdout"], subprocess.DEVNULL)
        # 窗口不跟着本程序一起被 Ctrl+C 带走
        self.assertTrue(seen["kw"].get("start_new_session") or seen["kw"].get("creationflags"))

    def test_no_browser(self):
        self.assertIsNone(appwin.open_window(self.home, "http://127.0.0.1:1/", finder=lambda: (None, None)))
        self.assertIsNone(appwin.window_pid(self.home))

        def boom(*a, **kw):
            raise OSError("拒绝访问")
        self.assertIsNone(appwin.open_window(self.home, "http://127.0.0.1:1/", finder=lambda: ("/x/chrome", "chrome"), popen=boom))

    def test_browser_override(self):
        exe, _ = fake_browser(self.dir)
        old = os.environ.get(appwin.BROWSER_ENV)
        os.environ[appwin.BROWSER_ENV] = exe
        try:
            self.assertEqual(appwin.find_browser(), (exe, "custom"))
            os.environ[appwin.BROWSER_ENV] = os.path.join(self.dir, "没有这个文件")
            self.assertNotEqual(appwin.find_browser()[1], "custom")
        finally:
            if old is None:
                os.environ.pop(appwin.BROWSER_ENV, None)
            else:
                os.environ[appwin.BROWSER_ENV] = old

    def test_show_falls_back(self):
        import webbrowser
        opened = []
        old = webbrowser.open
        webbrowser.open = lambda url, *a, **kw: opened.append(url) or True
        try:
            # 没有记下过窗口：叫不出来 → 开一个
            self.assertEqual(appwin.show(self.home, "http://127.0.0.1:1/?t=a", opener=lambda h, u: {"pid": 1}), "opened")
            self.assertEqual(opened, [])
            # 电脑上没有 Edge 也没有 Chrome → 用默认浏览器
            self.assertEqual(appwin.show(self.home, "http://127.0.0.1:1/?t=a", opener=lambda h, u: None), "default")
            self.assertEqual(opened, ["http://127.0.0.1:1/?t=a"])
        finally:
            webbrowser.open = old

    def test_raise_without_window(self):
        self.assertFalse(appwin.raise_window(self.home))
        with open(os.path.join(appwin.window_dir(self.home), appwin.WINDOW_FILE), "w") as f:
            json.dump({"pid": 999999}, f)
        self.assertFalse(appwin.raise_window(self.home))                    # 那个进程没有窗口（或者这个系统做不到）


class SplashFiles(Tmp):
    """启动页旁边的 ready.js：程序用它告诉启动页"好了 / 没启动起来"。"""

    def test_states(self):
        url = appwin.begin_splash(self.home, ROOT)
        self.assertTrue(url.startswith("file://"))
        self.assertTrue(url.endswith("/" + appwin.START_PAGE))
        d = os.path.join(self.home, appwin.DIR, "start")
        self.assertTrue(os.path.isfile(os.path.join(d, appwin.START_PAGE)))
        st = ready_state(self.home)
        self.assertEqual(st["s"], "starting")
        self.assertEqual(st["log"], appwin.log_path(self.home))
        self.assertTrue(appwin.splash_ready(self.home, "http://127.0.0.1:8765/?t=tok", forget_after=0.2))
        self.assertEqual(ready_state(self.home), {"s": "ready", "url": "http://127.0.0.1:8765/?t=tok"})
        # 过一会儿把地址抹掉：里面有令牌
        self.assertTrue(wait_until(lambda: ready_state(self.home) == {"s": "gone"}, 5))
        self.assertNotIn("tok", read(os.path.join(d, appwin.READY_FILE)))

    def test_failed_text_is_safe(self):
        appwin.begin_splash(self.home, ROOT)
        msg = '找不到 "模型"\n</script><script>alert(1)</script>   ' + "很长" * 800
        self.assertTrue(appwin.splash_failed(self.home, msg))
        raw = read(os.path.join(self.home, appwin.DIR, "start", appwin.READY_FILE))
        self.assertEqual(raw.count("\n"), 1)                                 # 一句话，一行
        self.assertTrue(all(ord(c) < 128 for c in raw))                     # 中文和特殊字符都转成了 \uXXXX
        st = ready_state(self.home)
        self.assertEqual(st["s"], "failed")
        self.assertTrue(st["msg"].startswith('找不到 "模型"'))
        self.assertLessEqual(len(st["msg"]), 600)

    def test_no_splash_dir(self):
        self.assertFalse(appwin.splash_ready(self.home, "http://127.0.0.1:1/"))      # 没开过启动页：不建文件
        self.assertFalse(os.path.exists(os.path.join(self.home, appwin.DIR, "start")))
        self.assertIsNone(appwin.begin_splash(self.home, os.path.join(self.dir, "没有这个程序目录")))


class Quiet(Tmp):
    """没有命令行窗口时：输出记到日志文件。"""

    def test_log_file_and_rotation(self):
        old = sys.stdout, sys.stderr
        try:
            p = appwin.setup_log(self.home)
            self.assertEqual(p, appwin.log_path(self.home))
            print("第一行")
            sys.stderr.write("出错了\n")
            sys.stdout.close()
        finally:
            sys.stdout, sys.stderr = old
        text = read(p)
        self.assertIn("启动（进程 %d）" % os.getpid(), text)
        self.assertIn("第一行", text)
        self.assertIn("出错了", text)
        with open(p, "a", encoding="utf-8") as f:
            f.write("x" * (appwin.LOG_MAX + 10))
        try:
            appwin.setup_log(self.home)
            sys.stdout.close()
        finally:
            sys.stdout, sys.stderr = old
        self.assertTrue(os.path.isfile(p + ".1"))                           # 太大了：旧的留一份，新的从头记
        self.assertLess(os.path.getsize(p), 1000)

    def test_has_console(self):
        self.assertTrue(appwin.has_console())
        old = sys.stdout
        sys.stdout = None
        try:
            self.assertFalse(appwin.has_console())
        finally:
            sys.stdout = old

    @unittest.skipIf(WINDOWS, "Windows 上的行为在下面那个测试里")
    def test_hide_consoles_only_on_windows(self):
        self.assertFalse(appwin.hide_child_consoles())
        self.assertFalse(getattr(subprocess.Popen, "_ca_no_window", False))

    @unittest.skipUnless(WINDOWS, "只有 Windows 会闪黑窗口")
    def test_hide_consoles_in_child(self):
        # 在子进程里试（会改 subprocess.Popen，不在测试进程里改）：加上之后，调用命令行程序照样拿得到输出
        code = ("import subprocess, sys\n"
                "from agent import appwin\n"
                "assert appwin.hide_child_consoles() is True\n"
                "assert appwin.hide_child_consoles() is False\n"
                "r = subprocess.run(['cmd', '/c', 'echo ok'], stdout=subprocess.PIPE)\n"
                "p = subprocess.Popen(['cmd', '/c', 'echo two'], stdout=subprocess.PIPE, creationflags=0x200)\n"
                "print(r.stdout.decode().strip(), p.communicate()[0].decode().strip())\n")
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertEqual(r.stdout.decode().strip(), "ok two")


class Idle(Case):
    """窗口关了、又没有事情在做：过一会儿自己退出。有事情在做就不退。"""

    def test_default_minutes(self):
        e = self.env()
        self.assertEqual(appwin.idle_minutes(e.cfg), 10)
        self.assertEqual(config_mod.DEFAULTS["app"]["idle_exit_minutes"], appwin.IDLE_MINUTES)
        e.cfg.data["app"] = {"idle_exit_minutes": 0}
        self.assertEqual(appwin.idle_minutes(e.cfg), 0)
        e.cfg.data["app"] = {"idle_exit_minutes": "乱写"}
        self.assertEqual(appwin.idle_minutes(e.cfg), 10)
        e.cfg.data["app"] = {"idle_exit_minutes": -3}
        self.assertEqual(appwin.idle_minutes(e.cfg), 0)

    def test_busy_reasons(self):
        e = self.env()
        rt = e.rt
        self.assertEqual(appwin.busy_reason(rt), "")
        rt.ui_enter()
        self.assertEqual(appwin.busy_reason(rt), "界面开着")
        rt.ui_leave()
        rt.ui_leave()                                                        # 多减一次不会变成负数
        self.assertEqual(rt.ui_count, 0)
        self.assertEqual(appwin.busy_reason(rt), "")
        sid = e.new_session()
        with rt.cv:
            from agent.runtime import Live
            lv = rt.lives[sid] = Live()
            lv.alive = True
        self.assertEqual(appwin.busy_reason(rt), "有任务在做")
        with rt.cv:
            rt.lives.pop(sid)
        rt.store.x("INSERT INTO schedules(id, workspace_id, prompt, spec, next_run, enabled, created) VALUES(?,?,?,?,?,?,?)",
                   ("s1", e.ws["id"], "每天看一眼", "每天 09:00", time.time() + 3600, 1, time.time()))
        self.assertEqual(appwin.busy_reason(rt), "有定时任务")
        rt.store.x("UPDATE schedules SET enabled=0")
        self.assertEqual(appwin.busy_reason(rt), "")                        # 停用的定时任务不算
        e.cfg.data["gateway"] = dict(e.cfg.data.get("gateway") or {}, enabled=True)
        self.assertEqual(appwin.busy_reason(rt), "开着多端接入")

    def test_unknown_counts_as_busy(self):
        class Broken:
            ui_count = 0

            @property
            def cv(self):
                raise RuntimeError("坏了")
        self.assertIn("查不出来", appwin.busy_reason(Broken()))

    def test_exits_after_limit(self):
        e = self.env()
        clock = [1000.0]
        quit_calls = []
        idle = appwin.IdleExit(e.rt, lambda: quit_calls.append(1), minutes=10, now=lambda: clock[0])
        e.rt.ui_last = None
        self.assertFalse(idle.check())                                       # 刚开始算
        clock[0] += 9 * 60
        self.assertFalse(idle.check())
        e.rt.ui_enter()                                                      # 窗口开了：重新算
        clock[0] += 60 * 60
        self.assertFalse(idle.check())
        self.assertEqual(idle.why, "界面开着")
        e.rt.ui_leave()
        e.rt.ui_last = clock[0]                                              # 窗口这时候才关
        self.assertFalse(idle.check())
        clock[0] += 9 * 60 + 59
        self.assertFalse(idle.check())
        clock[0] += 2
        self.assertTrue(idle.check())
        self.assertEqual(quit_calls, [])                                     # check 只是看，run 才会请程序退出

    def test_recent_request_delays_exit(self):
        e = self.env()
        clock = [5000.0]
        idle = appwin.IdleExit(e.rt, lambda: None, minutes=10, now=lambda: clock[0])
        e.rt.ui_last = clock[0]
        self.assertFalse(idle.check())
        clock[0] += 8 * 60
        e.rt.ui_last = clock[0]                                              # 没连着事件流，但有请求进来（比如又点了一次图标）
        clock[0] += 8 * 60
        self.assertFalse(idle.check())
        clock[0] += 3 * 60
        self.assertTrue(idle.check())

    def test_thread_quits(self):
        e = self.env()
        done = threading.Event()
        idle = appwin.IdleExit(e.rt, done.set, minutes=0.001, tick=0.05)
        e.rt.ui_last = time.time() - 60
        idle.start()
        self.assertTrue(done.wait(5))
        never = appwin.IdleExit(e.rt, lambda: self.fail("0 表示不退"), minutes=0, tick=0.01)
        never.start()
        never.join(2)
        self.assertFalse(never.is_alive())                                   # 0：线程直接结束，什么都不做


class UiCount(ApiCase):
    """界面连着事件流的时候算"界面开着"；断开就不算了。"""

    def test_event_stream_counts(self):
        import http.client
        rt = self.e.rt
        self.assertEqual(getattr(rt, "ui_count", 0), 0)
        c = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
        c.request("GET", "/api/events?t=" + self.srv.token, headers={"Host": "127.0.0.1:%d" % self.srv.port})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertTrue(wait_until(lambda: rt.ui_count == 1, 5))
        self.assertEqual(appwin.busy_reason(rt), "界面开着")
        r.close()
        c.close()

        def gone():
            # 断开之后，服务端要到下一次往这条连接写东西时才发现；发一个不进账本的事件催它
            rt.emit(None, "stream_tick", {}, store=False)
            return rt.ui_count == 0
        self.assertTrue(wait_until(gone, 25, 0.3))
        self.assertEqual(appwin.busy_reason(rt), "")

    def test_requests_mark_activity(self):
        rt = self.e.rt
        rt.ui_last = 0
        self.req("GET", "/api/state")
        self.assertGreater(rt.ui_last, time.time() - 5)
        rt.ui_last = 0
        self.req("GET", "/app.css", token=False, raw=True)                   # 界面文件不算"有人在用"
        self.assertEqual(rt.ui_last, 0)

    def test_running_url(self):
        home = self.e.home
        self.assertIsNone(appwin.running_url(home))                          # 没有 instance.json
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait(5)))
        path = os.path.join(home, instance.INSTANCE_FILE)
        with open(path, "w") as f:
            json.dump({"pid": p.pid, "port": self.srv.port}, f)
        self.assertEqual(appwin.running_url(home), self.srv.url())
        with open(path, "w") as f:
            json.dump({"pid": os.getpid(), "port": self.srv.port}, f)
        self.assertIsNone(appwin.running_url(home))                          # 记的是自己：不算"已经开着"
        with open(path, "w") as f:
            json.dump({"pid": p.pid, "port": 1}, f)
        self.assertIsNone(appwin.running_url(home, timeout=1))               # 那个端口没人答应
        with open(path, "w") as f:
            json.dump({"pid": p.pid, "port": self.srv.port}, f)
        tok = os.path.join(home, "token")
        keep = read(tok)
        with open(tok, "w") as f:
            f.write("不对的令牌")
        self.assertIsNone(appwin.running_url(home))                          # 令牌不对：不是这个数据目录的程序
        with open(tok, "w") as f:
            f.write(keep)
        p.kill()
        p.wait(5)
        self.assertTrue(wait_until(lambda: appwin.running_url(home) is None, 5))     # 进程没了


class Program(Tmp):
    """整个过程：python -m agent --app。用假的浏览器，看它被叫起来几次、带的什么地址。"""

    def env(self, exe=None):
        env = dict(os.environ, COMPANYAGENT_SITE="", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        env.pop("COMPANYAGENT_HOME", None)
        if exe:
            env[appwin.BROWSER_ENV] = exe
        return env

    def launch(self, *args, exe=None, wait=None):
        log = open(os.path.join(self.dir, "run-%d.log" % len(self.procs)), "w", encoding="utf-8")
        self.addCleanup(log.close)
        p = subprocess.Popen([sys.executable, "-m", "agent", "--home", self.home] + list(args), cwd=ROOT, env=self.env(exe),
                             stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(p)
        p.logpath = log.name
        if wait is not None:
            try:
                p.wait(wait)
            except subprocess.TimeoutExpired:
                self.fail("没有在 %s 秒内结束：%s" % (wait, read(log.name)))
        return p

    def wait_running(self, p, timeout=60):
        path = os.path.join(self.home, instance.INSTANCE_FILE)
        ok = wait_until(lambda: (instance._read_json(path) or {}).get("pid") == p.pid or p.poll() is not None, timeout, 0.1)
        self.assertTrue(ok and p.poll() is None, read(p.logpath))
        return instance._read_json(path)

    def test_second_launch_does_not_restart(self):
        a = self.launch("--app", "--mock", "--no-open", "--port", "18520")
        info = self.wait_running(a)
        t0 = time.time()
        b = self.launch("--app", "--mock", "--no-open", "--port", "18520", wait=30)
        self.assertEqual(b.returncode, 0, read(b.logpath))
        self.assertIn("已经在运行", read(b.logpath))
        self.assertLess(time.time() - t0, 20)
        self.assertIsNone(a.poll())                                          # 第一个没被重启
        self.assertEqual(instance._read_json(os.path.join(self.home, instance.INSTANCE_FILE)), info)
        self.assertNotIn("正在退出", read(a.logpath))
        # --stop：请它退出
        c = self.launch("--stop", wait=40)
        self.assertEqual(c.returncode, 0, read(c.logpath))
        self.assertEqual(a.wait(20), 0)
        self.assertFalse(os.path.exists(os.path.join(self.home, instance.INSTANCE_FILE)))

    def test_stop_when_nothing_runs(self):
        missing = os.path.join(self.dir, "没用过")
        r = subprocess.run([sys.executable, "-m", "agent", "--stop", "--home", missing], cwd=ROOT, env=self.env(),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout.decode("utf-8", "replace"))
        self.assertFalse(os.path.exists(missing))                           # 没用过的电脑上卸载：不留下一个空的数据目录
        c = self.launch("--stop", wait=40)
        self.assertEqual(c.returncode, 0)

    def test_window_flow(self):
        exe, args_log = fake_browser(self.dir)
        a = self.launch("--app", "--mock", "--port", "18530", exe=exe)
        # 1. 马上开窗口，先到启动页
        self.assertTrue(wait_until(lambda: "--app=file://" in read(args_log) or a.poll() is not None, 30, 0.1), read(a.logpath))
        first = read(args_log).strip().splitlines()[0]
        self.assertIn(appwin.START_PAGE, first)
        self.assertIn("--user-data-dir=", first)
        # 2. 程序好了：启动页旁边的文件里写上界面地址
        self.wait_running(a)
        self.assertTrue(wait_until(lambda: (ready_state(self.home) or {}).get("s") == "ready", 20, 0.1), read(a.logpath))
        url = ready_state(self.home)["url"]
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/\?t=[\w-]{20,}$")        # 端口被占时会往后找，不写死
        self.assertEqual(len(read(args_log).strip().splitlines()), 1)       # 没有再开第二个窗口
        self.assertFalse(os.path.exists(os.path.join(self.home, appwin.DIR, appwin.STARTING_FILE)))
        # 3. 再点一次图标：不重启，直接开到界面（假浏览器没有窗口可以叫到前面，所以是再开一个）
        b = self.launch("--app", "--mock", "--port", "18530", exe=exe, wait=30)
        self.assertEqual(b.returncode, 0, read(b.logpath))
        self.assertIsNone(a.poll())
        self.assertTrue(wait_until(lambda: len(read(args_log).strip().splitlines()) == 2, 10, 0.1))
        self.assertIn("--app=" + url, read(args_log).strip().splitlines()[1])
        # 4. 退出：窗口跟着关掉，启动页的文件里不留地址
        prof = appwin.profile_dir(self.home)
        os.makedirs(prof, exist_ok=True)
        self.assertTrue(wait_until(lambda: len(instance.profile_pids(prof)) >= 1, 10, 0.2))
        self.extra_pids = instance.profile_pids(prof)
        c = self.launch("--stop", wait=40)
        self.assertEqual(c.returncode, 0, read(c.logpath))
        self.assertEqual(a.wait(30), 0)
        self.assertEqual(ready_state(self.home), {"s": "gone"})
        self.assertTrue(wait_until(lambda: not instance.profile_pids(prof), 15, 0.3))

    def test_double_click_while_starting(self):
        # 第一个还在启动（记号在、进程活着）：第二个什么都不做，马上结束
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.procs.append(sleeper)
        with open(os.path.join(appwin.window_dir(self.home), appwin.STARTING_FILE), "w") as f:
            json.dump({"pid": sleeper.pid, "at": time.time()}, f)
        exe, args_log = fake_browser(self.dir)
        b = self.launch("--app", "--mock", "--port", "18540", exe=exe, wait=30)
        self.assertEqual(b.returncode, 0, read(b.logpath))
        self.assertIn("另一个正在启动", read(b.logpath))
        self.assertEqual(read(args_log), "")                                # 没有再开窗口
        self.assertFalse(os.path.exists(os.path.join(self.home, instance.INSTANCE_FILE)))

    def test_failure_shows_on_splash(self):
        # 没启动起来（这里让账本打不开）：启动页上要说明，不能一直转
        exe, args_log = fake_browser(self.dir)
        os.makedirs(os.path.join(self.home, "ledger.db"))                   # 账本的位置上是个文件夹
        a = self.launch("--app", "--mock", "--port", "18550", exe=exe)
        ok = wait_until(lambda: (ready_state(self.home) or {}).get("s") == "failed" or a.poll() is not None, 60, 0.2)
        self.assertTrue(ok, read(a.logpath))
        self.assertNotEqual(a.wait(30), 0)
        st = ready_state(self.home) or {}
        self.assertEqual(st.get("s"), "failed", read(a.logpath))
        self.assertTrue(st.get("msg"))
        self.assertEqual(st.get("log"), appwin.log_path(self.home))
        # 写失败状态和浏览器子进程记录参数互不等待，并行回归时后者可能稍晚。
        self.assertTrue(wait_until(lambda: "--app=file://" in read(args_log), 10, 0.1), read(a.logpath))
        self.assertFalse(os.path.exists(os.path.join(self.home, appwin.DIR, appwin.STARTING_FILE)))
        self.assertFalse(os.path.exists(os.path.join(self.home, instance.INSTANCE_FILE)))


class Page(Tmp):
    """启动页本身（ui/starting.html）：用真的浏览器（无界面）打开，看它会不会跟着 ready.js 走。"""

    def browser_exe(self):
        from agent.config import Config
        try:
            return bmod.pick_browser(Config(self.home))[0]
        except Exception as e:
            self.skipTest("没有可用的浏览器：%s" % e)

    def target(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = "<title>界面</title><p id=ok>到了</p>".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/?t=tok" % srv.server_address[1]

    @unittest.skipUnless(HAS_PW, "没有安装 playwright")
    def test_page_follows_state(self):
        from playwright.sync_api import sync_playwright
        exe = self.browser_exe()
        url = appwin.begin_splash(self.home, ROOT)
        with sync_playwright() as pw:
            chrome = pw.chromium.launch(headless=True, executable_path=exe)
            try:
                page = chrome.new_page(viewport={"width": 1280, "height": 860})
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(url)
                self.assertEqual(page.locator("#title").inner_text(), "正在启动")
                page.wait_for_timeout(1200)                                  # 读了几遍 ready.js，还在等
                self.assertEqual(page.locator("#title").inner_text(), "正在启动")
                self.assertTrue(page.url.startswith("file://"))
                # 没启动起来：说明原因、告诉用户把哪个文件发给管理员
                appwin.splash_failed(self.home, "找不到可用端口 <b>x</b>")
                page.wait_for_function("document.getElementById('title').textContent === '没有启动起来'", timeout=5000)
                self.assertEqual(page.locator("#hint").inner_text(), "找不到可用端口 <b>x</b>")     # 当文字显示，不当网页
                self.assertEqual(page.locator("#hint b").count(), 0)
                self.assertIn(appwin.log_path(self.home), page.locator("#detail").inner_text())
                self.assertFalse(page.locator(".bar").is_visible())
                # 好了：自动进界面
                appwin.begin_splash(self.home, ROOT)
                page2 = chrome.new_page()
                page2.goto(url)
                target = self.target()
                appwin.splash_ready(self.home, target, forget_after=None)
                page2.wait_for_url(target, timeout=8000)
                self.assertEqual(page2.locator("#ok").inner_text(), "到了")
                # 以前留下的窗口：提示关掉重开，不会跳去一个早就不在的地址
                appwin.splash_state(self.home, {"s": "gone"})
                page3 = chrome.new_page()
                page3.goto(url)
                page3.wait_for_function("document.getElementById('title').textContent === '这个窗口已经过期'", timeout=5000)
                self.assertEqual(errors, [])
            finally:
                chrome.close()


class Docs(unittest.TestCase):
    def test_start_page_is_self_contained(self):
        t = read(os.path.join(ROOT, "ui", appwin.START_PAGE))
        # 启动页不经过程序：不能引用 /app.css 这类要程序提供的文件，也不能去外网拿东西
        self.assertNotIn('src="/', t)
        self.assertNotIn('href="/', t)
        self.assertNotIn("https://", t)
        self.assertIn("ready.js", t)
        self.assertIn("__caState", t)


if __name__ == "__main__":
    unittest.main()
