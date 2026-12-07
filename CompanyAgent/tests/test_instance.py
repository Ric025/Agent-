"""同一个数据目录只跑一个本程序；浏览器资料目录被上一次留下的进程占着时先清掉（agent/instance.py，docs/操控电脑.md 9.9）。

起因：用户重启程序后，右边的网页面板报 Failed to create .../SingletonLock: File exists——上一次的无界面 Chrome 还活着。"""
from __future__ import annotations
import importlib.util, json, os, shutil, signal, subprocess, sys, tempfile, time, unittest

from helpers import wait_until
from agent import instance
from agent import browser as bmod

HAS_PW = importlib.util.find_spec("playwright") is not None
POSIX = os.name != "nt"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def sleeper(*extra):
    """一个什么都不干的进程，命令行里带着 extra（装成 Chrome 或另一个本程序）。"""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"] + list(extra),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ca-inst-")
        self.procs = []
        self.addCleanup(self._clean)

    def _clean(self):
        for p in self.procs:
            try:
                p.kill()
                p.wait(5)
            except Exception:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)

    def spawn(self, *extra):
        p = sleeper(*extra)
        self.procs.append(p)
        wait_until(lambda: instance.command_of(p.pid) != "", 5)
        return p


class Pure(unittest.TestCase):
    def test_is_agent(self):
        self.assertTrue(instance.is_agent("/x/.venv/bin/python3 -m agent --port 8765"))
        self.assertTrue(instance.is_agent("C:\\app\\.venv\\Scripts\\python.exe -m agent"))
        self.assertFalse(instance.is_agent("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless"))
        self.assertFalse(instance.is_agent("python3 -m http.server"))
        self.assertFalse(instance.is_agent(""))

    def test_profile_pids_with_spaces_and_quotes(self):
        """路径里有空格时，命令行里的写法有三种，都要认得出；别的资料目录不能认错。"""
        d = tempfile.mkdtemp(prefix="ca inst 空格 ")
        self.addCleanup(shutil.rmtree, d, True)
        prof = os.path.join(d, "app-window", "profile")
        os.makedirs(prof)
        other = os.path.join(d, "app-window", "profile2")
        me = os.getpid() + 100000         # 假的进程号：不能和这个测试进程自己的撞上（它自己会被跳过）
        procs = [
            (me + 11, 'chrome --user-data-dir=%s --no-first-run' % prof),                 # 不加引号（macOS、Linux）
            (me + 12, 'msedge.exe --type=renderer --user-data-dir="%s" --lang=zh-CN' % prof),   # 只把值引起来（浏览器自己起的子进程）
            (me + 13, '"C:\\Edge\\msedge.exe" --app=http://127.0.0.1:1/ "--user-data-dir=%s" --no-first-run' % prof),   # 整个参数引起来（Windows 上本程序起的主进程）
            (me + 14, '"C:\\Edge\\msedge.exe" "--user-data-dir=%s"' % prof),                # 同上，后面没有别的参数
            (me + 21, 'chrome --user-data-dir=%s --no-first-run' % other),
            (me + 22, 'msedge.exe "--user-data-dir=%s" --no-first-run' % other),
            (me + 23, 'python -m agent --home %s' % d),
        ]
        self.assertEqual(instance.profile_pids(prof, procs), [me + 11, me + 12, me + 13, me + 14])
        self.assertEqual(instance.profile_pids(other, procs), [me + 21, me + 22])

    def test_is_lock_error(self):
        self.assertTrue(instance.is_lock_error("ERROR:process_singleton_posix.cc:349] Failed to create /x/SingletonLock: File exists (17)"))
        self.assertTrue(instance.is_lock_error("Failed to create a ProcessSingleton for your profile directory."))
        self.assertTrue(instance.is_lock_error("The profile appears to be in use by another Chromium process"))
        self.assertFalse(instance.is_lock_error("net::ERR_NAME_NOT_RESOLVED"))

    def test_alive(self):
        self.assertTrue(instance.alive(os.getpid()))
        self.assertFalse(instance.alive(0))
        self.assertFalse(instance.alive("x"))
        p = sleeper()
        p.kill()
        p.wait(5)
        self.assertFalse(instance.alive(p.pid))

    def test_launch_error_is_short(self):
        d = tempfile.mkdtemp(prefix="ca-inst-")
        self.addCleanup(shutil.rmtree, d, True)
        prof = os.path.join(d, "browser-profile")
        raw = ("BrowserType.launch_persistent_context: Target page, context or browser has been closed\nBrowser logs:\n"
               "<launching> /Applications/Google Chrome.app/Contents/MacOS/Google Chrome " + "--disable-x " * 300 + "\n"
               "[pid=2311][err] [2311:1:1126/111659.560848:ERROR:chrome/browser/process_singleton_posix.cc:349] Failed to create "
               + prof + "/SingletonLock: File exists (17)\n"
               "[pid=2311][err] [2311:1:1126/111659.561267:ERROR:chrome/app/chrome_main_delegate.cc:635] Failed to create a ProcessSingleton for your profile directory.")
        e = bmod.launch_error(Exception(raw), prof)
        self.assertIsInstance(e, bmod.BrowserError)
        self.assertLess(len(str(e)), 120)
        self.assertIn("没启动起来", str(e))
        self.assertNotIn("--disable-x", str(e))
        self.assertNotIn("SingletonLock", str(e))                       # 给人看的那句不带内部名词
        self.assertIn("SingletonLock", e.detail)                        # 原话留着
        with open(os.path.join(d, "browser-launch-error.txt"), encoding="utf-8") as f:
            self.assertIn("ProcessSingleton", f.read())
        # 别的原因：取最后一条出错的话，不带整条命令
        e2 = bmod.launch_error(Exception("BrowserType.launch: x\n<launching> chrome " + "--a " * 200 + "\n[pid=1][err] [1:1:ERROR:gpu.cc:9] GPU process crashed"), prof)
        self.assertIn("GPU process crashed", str(e2))
        self.assertLess(len(str(e2)), 200)


@unittest.skipUnless(POSIX, "这一组用的是 POSIX 的进程和符号链接")
class Profile(Tmp):
    def test_nothing_left_no_scan(self):
        called = []
        old = instance.processes
        instance.processes = lambda: called.append(1) or []
        try:
            self.assertEqual(instance.release_profile(self.dir), {"killed": [], "removed": []})
        finally:
            instance.processes = old
        self.assertEqual(called, [])                                   # 干净的目录不去扫进程

    def test_stale_lock_removed(self):
        os.symlink("old-hostname-999999", os.path.join(self.dir, "SingletonLock"))
        os.symlink("/tmp/x/SingletonSocket", os.path.join(self.dir, "SingletonSocket"))
        open(os.path.join(self.dir, "SingletonCookie"), "w").close()
        self.assertEqual(instance.lock_owner(self.dir), ("old-hostname", 999999))
        rep = instance.release_profile(self.dir)
        self.assertEqual(sorted(rep["removed"]), ["SingletonCookie", "SingletonLock", "SingletonSocket"])
        self.assertFalse(instance.has_leftover(self.dir))

    def test_orphan_browser_is_stopped(self):
        p = self.spawn("--headless", "--user-data-dir=" + self.dir, "--remote-debugging-pipe")
        other = self.spawn("--user-data-dir=" + self.dir + "-other")       # 别的目录的不碰
        os.symlink("somehost-%d" % p.pid, os.path.join(self.dir, "SingletonLock"))
        self.assertEqual(instance.profile_pids(self.dir), [p.pid])
        rep = instance.release_profile(self.dir)
        self.assertEqual(rep["killed"], [p.pid])
        p.wait(5)
        self.assertIsNone(other.poll())
        self.assertFalse(os.path.lexists(os.path.join(self.dir, "SingletonLock")))

    def test_dir_with_spaces(self):
        d = os.path.join(self.dir, "Application Support", "browser profile")
        os.makedirs(d)
        p = self.spawn("--user-data-dir=" + d, "--no-first-run")
        self.assertEqual(instance.profile_pids(d), [p.pid])

    def test_other_running_program_is_left_alone(self):
        owner = self.spawn("-m", "agent")                                   # 另一个还在运行的本程序
        chrome = self.spawn("--user-data-dir=" + self.dir)
        with open(os.path.join(self.dir, instance.OWNER_FILE), "w") as f:
            json.dump({"pid": owner.pid}, f)
        with self.assertRaises(instance.InUse) as cm:
            instance.release_profile(self.dir)
        self.assertIn("另一个本程序", str(cm.exception))
        self.assertIsNone(chrome.poll())                                    # 没动它的浏览器
        # 那个程序不在了：它的浏览器就是孤儿，可以清
        owner.kill()
        owner.wait(5)
        rep = instance.release_profile(self.dir)
        self.assertEqual(rep["killed"], [chrome.pid])
        self.assertFalse(os.path.lexists(os.path.join(self.dir, instance.OWNER_FILE)))

    def test_owner_mark(self):
        instance.mark_profile(self.dir)
        self.assertTrue(instance.has_leftover(self.dir))
        instance.release_profile(self.dir)                                  # 自己的记号不算"另一个程序"
        instance.mark_profile(self.dir)
        instance.unmark_profile(self.dir)
        self.assertFalse(instance.has_leftover(self.dir))


@unittest.skipUnless(HAS_PW and POSIX, "没有安装 playwright")
class RealBrowser(Tmp):
    """真浏览器：复现用户遇到的那次失败，并确认现在能自己恢复。"""

    def driver(self):
        class C:
            home = self.dir

            def get(self, *k, **kw):
                return kw.get("default")
        d = bmod.PlaywrightDriver(C(), os.path.join(self.dir, "browser-profile"))
        self.addCleanup(d.close)
        return d

    def test_second_launch_takes_over_orphan(self):
        import threading
        prof = os.path.join(self.dir, "browser-profile")
        box = {}

        def first():                 # 上一次的程序：起了浏览器之后"死了"（线程停在这儿，浏览器还活着）
            a = self.driver()
            a._ensure()
            box["pids"] = instance.profile_pids(prof)
            box["a"] = a
            box["go"] = threading.Event()
            box["ready"] = True
            box["go"].wait(60)
            try:
                a.close()
            except Exception:
                pass
        t = threading.Thread(target=first, daemon=True)
        t.start()
        self.assertTrue(wait_until(lambda: box.get("ready"), 40))
        self.assertTrue(box["pids"])
        with open(os.path.join(prof, instance.OWNER_FILE), "w") as f:
            json.dump({"pid": 999999}, f)                                    # 它的主人已经不在了

        # 不清理的话就是用户看到的那句
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            with self.assertRaises(Exception) as cm:
                p.chromium.launch_persistent_context(prof, headless=True, executable_path=bmod.pick_browser(box["a"].cfg)[0] or None,
                                                     args=["--no-sandbox"] if os.geteuid() == 0 else []).close()
        self.assertTrue(instance.is_lock_error(str(cm.exception)), str(cm.exception)[-300:])

        b = self.driver()
        b._ensure()                                                           # 现在：先清掉孤儿，再起
        self.assertIsNotNone(b.ctx)
        self.assertTrue(set(instance.profile_pids(prof)).isdisjoint(box["pids"]))
        self.assertEqual((instance._read_json(os.path.join(prof, instance.OWNER_FILE)) or {}).get("pid"), os.getpid())
        b.close()
        self.assertFalse(os.path.lexists(os.path.join(prof, instance.OWNER_FILE)))
        self.assertTrue(wait_until(lambda: not instance.profile_pids(prof), 10))          # 正常关闭不留进程
        box["go"].set()
        t.join(20)


@unittest.skipUnless(POSIX, "用信号和 ps")
class Program(Tmp):
    """又启动一次：上一次的先退出。"""

    def start(self, port=0):
        env = dict(os.environ, COMPANYAGENT_SITE="", PYTHONDONTWRITEBYTECODE="1")
        log = open(os.path.join(self.dir, "server-%d.log" % len(self.procs)), "w")
        self.addCleanup(log.close)
        p = subprocess.Popen([sys.executable, "-m", "agent", "--mock", "--no-open", "--port", str(port or 18470), "--home", self.dir],
                             cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(p)
        p.logpath = log.name
        self.assertTrue(wait_until(lambda: "在浏览器打开" in read(log.name) or p.poll() is not None, 40))
        return p

    def test_second_start_replaces_first(self):
        a = self.start()
        self.assertIsNone(a.poll())
        path = os.path.join(self.dir, instance.INSTANCE_FILE)
        self.assertTrue(wait_until(lambda: instance._read_json(path), 10))      # 机器忙的时候，"已启动"那行字可能先于这个文件
        info = instance._read_json(path)
        self.assertEqual(info["pid"], a.pid)
        self.assertEqual(instance.previous(self.dir)["pid"], a.pid)
        b = self.start()
        self.assertIsNone(b.poll(), read(b.logpath))
        self.assertEqual(a.wait(20), 0)                                       # 第一个是自己正常退出的
        self.assertIn("正在退出", read(a.logpath))
        self.assertIn("上一次启动的程序还开着", read(b.logpath))
        self.assertEqual(instance._read_json(os.path.join(self.dir, instance.INSTANCE_FILE))["pid"], b.pid)
        b.send_signal(signal.SIGHUP)                                          # 关终端窗口：也走正常退出
        self.assertEqual(b.wait(20), 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir, instance.INSTANCE_FILE)))

    def test_stale_instance_file(self):
        with open(os.path.join(self.dir, instance.INSTANCE_FILE), "w") as f:
            json.dump({"pid": 999999, "port": 1}, f)
        self.assertIsNone(instance.previous(self.dir))
        other = self.spawn("-m", "http.server")                              # 进程号被别的程序用了
        with open(os.path.join(self.dir, instance.INSTANCE_FILE), "w") as f:
            json.dump({"pid": other.pid, "port": 1}, f)
        self.assertIsNone(instance.previous(self.dir))
        self.assertIsNone(instance.replace_previous(self.dir, say=lambda *_: None))
        self.assertIsNone(other.poll())


if __name__ == "__main__":
    unittest.main()
