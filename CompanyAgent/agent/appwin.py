"""装成 app 用（版本 32，docs/安装到公司电脑.md）：python -m agent --app

和直接运行（start.sh / start.bat）不一样的地方只有这几件，都在这个文件里：
  1. 独立窗口：用电脑上已有的 Edge 或 Chrome 的"应用窗口"（--app=地址）打开界面，没有地址栏和标签页，
     用单独的资料目录（数据目录下的 app-window/profile），和用户平时用的浏览器互不影响。
     界面本身就是在这两个浏览器里做出来、测出来的，所以不另写一个窗口程序。
  2. 启动页：点了图标马上出窗口，先显示"正在启动"，程序好了自动进界面；启动失败时在窗口里说明原因。
     启动页是数据目录里的一个本地网页，它不停地读旁边的 ready.js，程序把"好了，去这个地址"写在里面。
  3. 再点一次图标：程序已经开着时不重启（重启会打断正在做的任务），只把窗口叫到前面；窗口关了就再开一个。
  4. 没人用时自己退出：窗口关了、又没有事情在做，过一会儿程序自己退出，不在后台一直占着内存。
     有任务在跑、开着多端接入、有定时任务、资料库在整理时不退。
  5. 没有命令行窗口时（pythonw），输出记到数据目录的 logs/app.log；调用别的程序时不弹黑窗口。
"""
from __future__ import annotations
import json, os, shutil, subprocess, sys, threading, time

WINDOWS = os.name == "nt"
DIR = "app-window"
START_PAGE = "starting.html"
READY_FILE = "ready.js"
STARTING_FILE = "starting.json"
WINDOW_FILE = "window.json"
LOG_DIR, LOG_FILE = "logs", "app.log"
LOG_MAX = 2 * 1024 * 1024
STARTING_MAX_AGE = 300          # 上一个"正在启动"超过这么久还没好：当它已经不在了
WINDOW_SIZE = (1280, 860)
IDLE_MINUTES = 10               # 窗口关了、没事做，多久之后自己退出（设置里的 app.idle_exit_minutes，0 表示不退）
CREATE_NO_WINDOW = 0x08000000
NEW_CONSOLE_FLAGS = 0x00000010 | 0x00000008      # CREATE_NEW_CONSOLE | DETACHED_PROCESS：和 CREATE_NO_WINDOW 不能同时用


# ---------------- 位置 ----------------

def window_dir(home):
    d = os.path.join(home, DIR)
    os.makedirs(d, exist_ok=True)
    return d


def profile_dir(home):
    return os.path.join(window_dir(home), "profile")


def log_path(home):
    return os.path.join(home, LOG_DIR, LOG_FILE)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except Exception:
        return None


def _write_text(path, text):
    """先写到旁边再换过去：启动页不会读到写了一半的文件。"""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    for i in range(20):                 # Windows：对面正好开着这个文件在读时换不过去，等一下再试
        try:
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.05)
    try:
        os.remove(tmp)
    except OSError:
        pass
    return False


# ---------------- 没有命令行窗口时 ----------------

def has_console():
    """有没有地方显示 print 的内容。pythonw 启动时 sys.stdout 是 None。"""
    return sys.stdout is not None and sys.stderr is not None


def setup_log(home):
    """把输出记到数据目录的 logs/app.log（太大了留一份旧的）。返回日志路径；记不了返回 None。"""
    p = log_path(home)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.isfile(p) and os.path.getsize(p) > LOG_MAX:
            os.replace(p, p + ".1")
        f = open(p, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return None
    sys.stdout = sys.stderr = f
    print("\n==== %s 启动（进程 %d）====" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid()), flush=True)
    return p


def hide_child_consoles():
    """Windows 上没有命令行窗口时：程序调用 powershell、taskkill 这些命令行程序，每次都会闪一个黑窗口。
    给没有特别指定的子进程都加上"不要窗口"。只在 Windows 上生效，返回有没有加上。"""
    if not WINDOWS or getattr(subprocess.Popen, "_ca_no_window", False):
        return False
    orig = subprocess.Popen.__init__

    def init(self, *a, **kw):
        flags = kw.get("creationflags") or 0
        if not flags & NEW_CONSOLE_FLAGS:
            kw["creationflags"] = flags | CREATE_NO_WINDOW
        orig(self, *a, **kw)

    subprocess.Popen.__init__ = init
    subprocess.Popen._ca_no_window = True
    return True


# ---------------- "正在启动"的记号：连点两次图标时，第二次什么都不做 ----------------

def starting_elsewhere(home, alive=None):
    """另一个进程正在启动（点了图标、窗口已经出来、程序还没好）：返回它的进程号，否则 None。"""
    if alive is None:
        from .instance import alive
    v = _read_json(os.path.join(window_dir(home), STARTING_FILE))
    if not v:
        return None
    pid, at = v.get("pid"), v.get("at")
    if not isinstance(pid, int) or pid == os.getpid() or not isinstance(at, (int, float)):
        return None
    if time.time() - at > STARTING_MAX_AGE or not alive(pid):
        return None
    return pid


def mark_starting(home):
    _write_text(os.path.join(window_dir(home), STARTING_FILE), json.dumps({"pid": os.getpid(), "at": time.time()}))


def clear_starting(home):
    p = os.path.join(window_dir(home), STARTING_FILE)
    v = _read_json(p)
    if v and v.get("pid") == os.getpid():
        try:
            os.remove(p)
        except OSError:
            pass


# ---------------- 已经开着的那个 ----------------

def running_url(home, timeout=3):
    """这个数据目录的程序已经开着、而且答应得上：返回带令牌的界面地址；否则 None。
    只看进程号活不活、令牌对不对（都很快），不去查进程的命令行（Windows 上要一两秒）。"""
    from .instance import INSTANCE_FILE, alive
    v = _read_json(os.path.join(home, INSTANCE_FILE))
    if not v or not isinstance(v.get("pid"), int) or v["pid"] == os.getpid() or not alive(v["pid"]):
        return None
    try:
        port = int(v.get("port"))
        with open(os.path.join(home, "token"), encoding="utf-8") as f:
            tok = f.read().strip()
        if not tok:
            return None
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:%d/api/state" % port, headers={"X-Token": tok})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
            if r.status != 200:
                return None
            r.read()
    except Exception:
        return None
    return "http://127.0.0.1:%d/?t=%s" % (port, tok)


# ---------------- 独立窗口 ----------------

BROWSER_ENV = "COMPANYAGENT_APP_BROWSER"     # 指定开应用窗口用哪个浏览器（可执行文件的完整路径）；一般不用设


def find_browser():
    """开应用窗口用的浏览器：(可执行文件, 种类)。Windows 先 Edge（系统自带），别的系统先 Chrome。没有返回 (None, None)。"""
    exe = (os.environ.get(BROWSER_ENV) or "").strip()
    if exe and os.path.isfile(exe):
        return exe, "custom"
    from .browser import system_browser
    for kind in (("msedge", "chrome") if sys.platform == "win32" else ("chrome", "msedge")):
        try:
            exe = system_browser(kind)
        except Exception:
            exe = None
        if exe:
            return exe, kind
    return None, None


# 版本 38：这个窗口只用来显示本机的界面（127.0.0.1），浏览器自己的后台联网一律关掉。
# 不加这几项时，Edge / Chrome 用一份新的资料目录启动后会照常去连厂商的服务器（查组件更新、同步、登录状态、上报统计）——
# 在云端用 Chromium 实测：不加，25 秒内就去连 redirector.gvt1.com（谷歌的组件更新）；加上以后 40 秒内一次外连都没有。
# Windows 构建机上用 Edge 各开 45 秒：不加连过 6–7 个外部地址，加上以后 3 个——剩下的是 Edge 内置服务连微软自己的服务器，
# 命令行关不掉（又试过关扩展、侧栏、SmartScreen 等一批开关，没有减少），要靠 IT 的组策略。
# 这些连接不带任何资料，但公司的网络审计会看到"这个程序在往外面连"。只影响这个窗口自己的资料目录，不动用户平时用的浏览器。
# 这几个开关都是 Playwright、Puppeteer 启动 Chromium 时默认带的，Edge 和 Chrome 都认。
QUIET_ARGS = ("--disable-background-networking", "--disable-component-update", "--disable-sync",
              "--disable-domain-reliability", "--no-pings", "--disable-default-apps", "--metrics-recording-only")


def window_args(exe, url, home, size=WINDOW_SIZE):
    # --disable-features=Translate：系统语言不是中文的电脑上，浏览器每次都会弹"要不要翻译这个页面"
    return [exe, "--app=" + url, "--user-data-dir=" + profile_dir(home), "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate", "--window-size=%d,%d" % size, *QUIET_ARGS]


def open_window(home, url, finder=find_browser, popen=subprocess.Popen):
    """开一个应用窗口。返回 {"pid", "kind"}；电脑上没有 Edge 也没有 Chrome 时返回 None（调用的人改用默认浏览器）。"""
    exe, kind = finder()
    if not exe:
        return None
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if WINDOWS:
        kw["creationflags"] = 0x00000200          # CREATE_NEW_PROCESS_GROUP：本程序退出、收到 Ctrl+C 时不连带窗口
    else:
        kw["start_new_session"] = True
    try:
        p = popen(window_args(exe, url, home), **kw)
    except OSError:
        return None
    info = {"pid": p.pid, "kind": kind, "at": time.time()}
    _write_text(os.path.join(window_dir(home), WINDOW_FILE), json.dumps(info))
    return info


def window_pid(home):
    v = _read_json(os.path.join(window_dir(home), WINDOW_FILE))
    return v.get("pid") if v and isinstance(v.get("pid"), int) else None


def raise_window(home):
    """把已经开着的应用窗口叫到前面（只有 Windows 做得到）。有窗口并且叫出来了返回 True。"""
    pid = window_pid(home)
    if not WINDOWS or not pid:
        return False
    try:
        return _raise_windows_of(pid)
    except Exception:
        return False


def _raise_windows_of(pid):
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
            found.append(hwnd)
        return True

    user32.EnumWindows(proto(each), 0)
    if not found:
        return False
    hwnd = found[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)          # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True


def show(home, url, opener=open_window):
    """程序已经开着：把窗口叫出来，没有窗口就开一个。返回 raised | opened | default。"""
    if raise_window(home):
        return "raised"
    if opener(home, url):
        return "opened"
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    return "default"


def close_window(home):
    """程序退出时把应用窗口一起关掉（升级、卸载时界面不会留在那里连不上）。只关用着这个资料目录的浏览器。"""
    from . import instance
    prof = profile_dir(home)
    if not os.path.isdir(prof):
        return []
    try:
        pids = instance.profile_pids(prof)
    except Exception:
        pids = []
    done = []
    for pid in pids:
        try:
            if instance.stop_pid(pid, wait=2.0):
                done.append(pid)
        except Exception:
            pass
    try:
        os.remove(os.path.join(window_dir(home), WINDOW_FILE))
    except OSError:
        pass
    return done


# ---------------- 启动页 ----------------

def _state_js(state):
    return "window.__caState && window.__caState(%s);\n" % json.dumps(state, ensure_ascii=True)


def begin_splash(home, app_dir):
    """准备启动页，返回它的地址（file://…）。准备不了返回 None。"""
    src = os.path.join(app_dir, "ui", START_PAGE)
    d = os.path.join(window_dir(home), "start")
    try:
        os.makedirs(d, exist_ok=True)
        shutil.copyfile(src, os.path.join(d, START_PAGE))
    except OSError:
        return None
    if not _write_text(os.path.join(d, READY_FILE), _state_js({"s": "starting", "log": log_path(home)})):
        return None
    from pathlib import Path
    return Path(os.path.join(d, START_PAGE)).resolve().as_uri()


def splash_state(home, state):
    d = os.path.join(window_dir(home), "start")
    if not os.path.isdir(d):
        return False
    return _write_text(os.path.join(d, READY_FILE), _state_js(state))


def splash_ready(home, url, forget_after=20.0):
    """程序好了：让启动页跳到界面。过一会儿把这个文件里的地址抹掉（里面有令牌）。"""
    ok = splash_state(home, {"s": "ready", "url": url})
    if ok and forget_after is not None:
        t = threading.Timer(forget_after, splash_state, (home, {"s": "gone"}))
        t.daemon = True
        t.start()
    return ok


def splash_failed(home, msg):
    return splash_state(home, {"s": "failed", "msg": str(msg)[:600], "log": log_path(home)})


# ---------------- 没人用时自己退出 ----------------

def idle_minutes(cfg):
    try:
        v = float(cfg.get("app", "idle_exit_minutes", default=IDLE_MINUTES))
    except (TypeError, ValueError):
        v = IDLE_MINUTES
    return max(0.0, min(v, 24 * 60.0))


def busy_reason(rt):
    """现在不该退出的原因；可以退出返回空字符串。哪一项查不出来就当它在忙（宁可不退）。"""
    try:
        if getattr(rt, "ui_count", 0) > 0:
            return "界面开着"
        with rt.cv:
            if any(lv.alive for lv in rt.lives.values()):
                return "有任务在做"
        if rt.gateway.enabled():
            return "开着多端接入"
        if rt.store.one("SELECT COUNT(*) AS n FROM schedules WHERE enabled=1").get("n"):
            return "有定时任务"
        kb = getattr(rt, "kb", None)
        if kb is not None and any(kb.indexer.progress(l["id"])["active"] for l in rt.store.q("SELECT id FROM kb_libraries")):
            return "资料库在整理"
    except Exception as e:
        return "查不出来（%s）" % e
    return ""


class IdleExit(threading.Thread):
    """窗口关了、又没有事情在做，过 minutes 分钟请程序退出。"""

    def __init__(self, rt, quit_fn, minutes=IDLE_MINUTES, tick=20.0, now=time.time):
        super().__init__(daemon=True, name="idle-exit")
        self.rt, self.quit_fn, self.limit, self.tick, self.now = rt, quit_fn, minutes * 60.0, tick, now
        self.stop = threading.Event()
        self.idle_since = None
        self.why = ""

    def check(self):
        """看一眼。该退出了返回 True。"""
        why = busy_reason(self.rt)
        t = self.now()
        if why:
            self.idle_since, self.why = None, why
            return False
        last = getattr(self.rt, "ui_last", None) or t
        if self.idle_since is None:
            self.idle_since = t
        return t - max(self.idle_since, last) >= self.limit

    def run(self):
        if self.limit <= 0:
            return
        while not self.stop.wait(self.tick):
            if self.check():
                print("窗口关了 %d 分钟，也没有事情在做：自己退出。再点图标就重新打开。" % round(self.limit / 60), flush=True)
                self.quit_fn()
                return
