"""操作网页的浏览器层（docs/操控电脑.md 第 2 节）。

分三层：
  - 驱动接口 Driver：开页面、取结构、查元素、点、填、选、按键、后退、上传、截图、关闭。以后要换成 Playwright MCP、
    或者接到用户已经开着的浏览器，只换这一层。现在的实现是 PlaywrightDriver（Python 版 Playwright，直接用）。
  - 专用线程 Worker：Playwright 同步接口的对象只能在创建它的线程里用，所以所有浏览器操作都在这一个线程里做；
    别的线程（每个对话的运行线程、HTTP 线程）通过队列把命令交给它、等结果。每个操作都有超时，
    等待期间看一眼暂停、取消，不会被一个卡住的页面拖住。
  - BrowserManager：每个对话一个标签页、页面概况的缓存、"原地打转"的检测、空闲关闭、地址守卫。
  - 网页面板（docs/操控电脑.md 第 9 节）：界面右边实时显示这个对话的标签页（Chrome 的 screencast 推画面），
    用户在面板里点、滚、打字、输网址，都在专用线程里转成 Playwright 的鼠标键盘操作。默认 browser.view = "panel"：
    浏览器不开窗口（无界面模式），只在面板里看；"window" 是以前那样单独开一个看得见的窗口。

playwright 是可选的：没装时这个模块照样能导入，"操作网页"按缺组件处理。"""
from __future__ import annotations
import asyncio, base64, glob, hashlib, importlib.util, ipaddress, os, queue, shutil, sys, threading, time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

from . import pageview

ACTION_TIMEOUT = 10.0       # 点、填这类动作
OPEN_TIMEOUT = 30.0         # 打开页面
SETTLE = 0.4                # 动作之后等页面稳定一下
LOCAL_NAMES = ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
STALE_TEXT = "页面已经变了，先用 browser_look 看一下。"
UNKNOWN_REF_TEXT = ("最近一次的页面概况里没有编号 %s（页面变过以后，旧的编号就作废了）。用最近那份页面概况里的编号；"
                    "里面找不到要操作的元素时，用 browser_look 再看（可以带 find 找它）。")
TICK = 0.002                # 有人在看面板时，队列空着多久就去处理画面（秒）。Playwright 的同步接口只在执行它自己的调用时
PUMP_MS = 12                # 收事件（画面、弹框），所以有人在看时让它几乎一直在"等一小会儿"：每次 12 毫秒，中间看一眼队列
DIALOG_WAIT = 120.0         # 用户在面板里操作时弹出的确认框，最多等用户多久（之后按默认处理：提示框确定、确认框取消）
DRAG_TIMEOUT = 30.0         # 面板断线且没有送来松开事件时，释放原页面上的鼠标
DRAG_KINDS = ("dragstart", "dragmove", "dragend", "dragcancel")
USER_KEYS = {"Enter", "Backspace", "Delete", "Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
             "Home", "End", "PageUp", "PageDown", "ControlOrMeta+a", "ControlOrMeta+z", "ControlOrMeta+Shift+z",
             "Shift+Tab", "Shift+Enter"}


class BrowserError(Exception):
    """预期内的失败：原样告诉模型。"""


class StaleRef(BrowserError):
    """动手之前发现这个编号对应的元素不在了（还什么都没做）。"""


class TabClosed(BrowserError):
    """对话的目标标签页已关闭或已移除。"""

class EmployeeControl(BrowserError):
    """网页由员工操作，或者工具结果属于接手前的操作。"""


class Stopped(BrowserError):
    pass


# ---------------- 组件 ----------------

_comp_cache = {}


def _bundled_dirs():
    out = []
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env and env != "0":
        out.append(env)
    home = os.path.expanduser("~")
    out += [os.path.join(home, ".cache", "ms-playwright"), os.path.join(home, "Library", "Caches", "ms-playwright")]
    if os.environ.get("LOCALAPPDATA"):
        out.append(os.path.join(os.environ["LOCALAPPDATA"], "ms-playwright"))
    return out


def bundled_chromium():
    for d in _bundled_dirs():
        if glob.glob(os.path.join(d, "chromium-*")) or glob.glob(os.path.join(d, "chromium_headless_shell-*")):
            return True
    return False


def _first_file(paths):
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return None


def system_browser(kind):
    """电脑上已有的浏览器的可执行文件。kind：chrome | msedge。"""
    if kind == "msedge":
        if sys.platform == "win32":
            return _first_file([os.path.join(os.environ.get(k, ""), "Microsoft", "Edge", "Application", "msedge.exe")
                                for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")])
        if sys.platform == "darwin":
            return _first_file(["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"])
        return shutil.which("microsoft-edge") or shutil.which("microsoft-edge-stable")
    if sys.platform == "win32":
        return _first_file([os.path.join(os.environ.get(k, ""), "Google", "Chrome", "Application", "chrome.exe")
                            for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")])
    if sys.platform == "darwin":
        return _first_file(["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")])
    return (shutil.which("google-chrome") or shutil.which("google-chrome-stable")
            or _first_file(["/opt/google/chrome/chrome"]) or shutil.which("chromium") or shutil.which("chromium-browser"))


def pick_browser(cfg):
    """按设置选浏览器。返回 (可执行文件路径或 None 表示用 Playwright 自带的 Chromium, 说明) 或抛 BrowserError。"""
    exe = str(cfg.get("browser", "executable_path", default="") or "").strip()
    if exe:
        if os.path.isfile(exe):
            return exe, exe
        raise BrowserError("设置里指定的浏览器不存在：%s" % exe)
    ch = str(cfg.get("browser", "channel", default="auto") or "auto").strip().lower()
    if ch in ("chrome", "msedge"):
        p = system_browser(ch)
        if p:
            return p, ch
        raise BrowserError("找不到 %s 浏览器" % ("Chrome" if ch == "chrome" else "Edge"))
    if ch == "chromium":
        if bundled_chromium():
            return None, "chromium"
        raise BrowserError("没有下载 Playwright 自带的 Chromium")
    order = ("msedge", "chrome") if sys.platform == "win32" else ("chrome",)
    for k in order:
        p = system_browser(k)
        if p:
            return p, k
    if bundled_chromium():
        return None, "chromium"
    raise BrowserError("找不到可用的浏览器（Chrome 或 Edge）")


def headless_mode(cfg):
    """浏览器开不开窗口：网页面板模式（默认）不开，只在程序里的面板看；单独窗口模式开（测试可以用 headless 强制不开）。"""
    if str(cfg.get("browser", "view", default="panel") or "panel") != "window":
        return True
    return bool(cfg.get("browser", "headless", default=False))


def component_ok(cfg):
    """(装了浏览器组件吗, 原因)。结果缓存 60 秒。"""
    own = str(cfg.get("browser", "view", default="panel") or "panel") == "own"
    key = (str(cfg.get("browser", "channel", default="auto")), str(cfg.get("browser", "executable_path", default="")), own)
    hit = _comp_cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    if sys.version_info < (3, 10):
        res = (False, "Python %d.%d 上装不了 playwright（需要 3.10 以上）" % sys.version_info[:2])
    elif importlib.util.find_spec("playwright") is None:
        res = (False, "没有安装 playwright")
    elif own:
        # 用你自己的 Chrome（版本 30）：不用这台电脑上另找浏览器，要的是 playwright 和本机中转用的 websockets
        res = (True, "") if importlib.util.find_spec("websockets") is not None else \
            (False, "缺 websockets 这个包（用你自己的 Chrome 要用它）。重新运行一次启动脚本会装上")
    else:
        try:
            pick_browser(cfg)
            res = (True, "")
        except BrowserError as e:
            res = (False, str(e))
    _comp_cache[key] = (time.time(), res)
    return res


# ---------------- 地址守卫 ----------------

def norm_host(h):
    return (h or "").strip().strip(".").lower()


SAME_KIND = ("tag", "type", "autocomplete", "in_form", "submit_button")     # 元素信息里决定风险的那几项


def moved_ref(old, now, want):
    """网页把同一个元素重新画了一遍时，它现在的编号。old、now：编号 → (角色, 名字)；want：要找的 (角色, 名字)。
    只在新旧两份里这个角色加名字都只出现一次、而且有名字时才认；否则返回 None。"""
    if not want or not want[1]:
        return None
    if sum(1 for v in old.values() if v == want) != 1:
        return None
    same = [r for r, v in now.items() if v == want]
    return same[0] if len(same) == 1 else None


def host_of(url):
    try:
        return norm_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def domain_match(host, names):
    """名单里写 example.com，a.example.com 也算。"""
    host = norm_host(host)
    for n in names or []:
        n = norm_host(str(n))
        if n and (host == n or host.endswith("." + n)):
            return True
    return False


def is_local(host):
    host = norm_host(host).strip("[]")
    if host in LOCAL_NAMES or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def url_port(u):
    try:
        p = u.port
    except ValueError:
        return None
    if p is None:
        return 443 if u.scheme == "https" else 80
    return p


def check_url(url, cfg, own_port=None):
    """打开前的检查。返回 (规范化的网址, 拒绝的原因或 None)。"""
    url = (url or "").strip()
    if not url:
        return url, "缺少网址"
    if "://" not in url and not url.lower().startswith(("about:", "data:", "javascript:", "file:", "chrome:")):
        url = "https://" + url
    try:
        u = urlsplit(url)
    except ValueError:
        return url, "网址格式不对：%s" % url
    if u.scheme.lower() not in ("http", "https"):
        return url, "只能打开 http 或 https 的网址。"
    host = norm_host(u.hostname or "")
    if not host:
        return url, "网址里没有域名：%s" % url
    if is_local(host):
        if own_port and url_port(u) == int(own_port):
            return url, "不能打开这个程序自己的界面。"
        if not cfg.get("browser", "allow_local", default=False):
            return url, "不能打开本机地址（%s）。" % host
    if domain_match(host, cfg.get("browser", "blocked_domains") or []):
        return url, "这个网站在禁止名单里：%s" % host
    return url, None


def request_blocked(url, cfg, own_port=None):
    """浏览器发出的每个请求（含跳转、内嵌页面）都过一遍：自己的端口永远拒绝，本机地址默认拒绝，禁止名单拒绝。"""
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    if u.scheme.lower() not in ("http", "https", "ws", "wss"):
        return False
    host = norm_host(u.hostname or "")
    if is_local(host):
        if own_port and url_port(u) == int(own_port):
            return True
        if not cfg.get("browser", "allow_local", default=False):
            return True
    return domain_match(host, cfg.get("browser", "blocked_domains") or [])


# ---------------- 专用线程 ----------------

class Worker:
    """一个专用线程。call(fn) 把 fn 交给它执行并等结果；超时、或者 should_stop() 为真时不再等。"""

    def __init__(self, on_idle=None, name="browser", on_tick=None, busy=None):
        self.q = queue.Queue()
        self.on_idle = on_idle
        self.on_tick = on_tick        # 有人在看网页面板时（busy() 为真），空闲时每 TICK 秒调一次：推画面、看网址变没变
        self.busy = busy
        self.thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self.stopped = False
        self.thread.start()

    def _loop(self):
        last_idle = time.time()
        while True:
            fast = False
            try:
                fast = bool(self.busy and self.busy())
            except Exception:
                pass
            try:
                item = self.q.get(timeout=TICK if fast else 5)
            except queue.Empty:
                if fast and self.on_tick:
                    try:
                        self.on_tick()
                    except Exception:
                        pass
                if self.on_idle and time.time() - last_idle >= 5:
                    last_idle = time.time()
                    try:
                        self.on_idle()
                    except Exception:
                        pass
                continue
            if item is None:
                return
            if item == "wake":
                continue
            fn, box, done = item
            if box.get("abandoned"):
                done.set()
                continue
            try:
                box["r"] = fn()
            except BaseException as e:      # noqa: B902 —— 带回调用线程
                box["e"] = e
            finally:
                done.set()

    def call(self, fn, timeout, should_stop=None):
        if self.stopped:
            raise Stopped("浏览器已经关闭")
        box, done = {}, threading.Event()
        self.q.put((fn, box, done))
        end = time.time() + timeout
        while not done.wait(0.1):
            if should_stop is not None and should_stop():
                box["abandoned"] = True
                raise Stopped("操作被中断了，页面可能已经变了，先用 browser_look 看一下。")
            if time.time() > end:
                box["abandoned"] = True
                raise BrowserError("浏览器 %d 秒没有响应，这一步没有完成。可以稍后用 browser_look 看一下页面。" % int(timeout))
        if "e" in box:
            raise box["e"]
        return box.get("r")

    def wake(self):
        """有人开始看面板：别再等满 5 秒才开始推画面。"""
        self.q.put("wake")

    def stop(self, timeout=15):
        self.stopped = True
        self.q.put(None)
        if self.thread is not threading.current_thread():
            self.thread.join(timeout)


# ---------------- 驱动接口 ----------------

class Driver:
    """浏览器驱动的小接口。所有方法只在专用线程里调用。tab 是驱动自己的页面句柄。"""

    name = "base"

    def new_tab(self, owner):
        raise NotImplementedError

    def open(self, tab, url):
        raise NotImplementedError

    def snapshot(self, tab):
        """返回 {"text": aria 快照, "title", "url"}。"""
        raise NotImplementedError

    def inspect(self, tab, ref):
        """元素信息 {role, name, tag, type, autocomplete, label, in_form, submit_button}；编号失效返回 None。"""
        raise NotImplementedError

    def act(self, tab, action, ref, text, accept_dialogs):
        raise NotImplementedError

    def screenshot(self, tab):
        raise NotImplementedError

    def close_tab(self, tab):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


INSPECT_JS = """el => {
  const lab = [];
  if (el.labels) for (const l of el.labels) lab.push(l.innerText || '');
  const f = el.form || (el.closest ? el.closest('form') : null);
  const tag = (el.tagName || '').toLowerCase();
  const type = (el.getAttribute('type') || (tag === 'button' && f ? 'submit' : '')).toLowerCase();
  // 版本 31：这个元素点下去会去哪——链接的网址、表单提交到的网址（用你自己的 Chrome 时，去名单以外的不点）
  let href = '', form_action = '';
  try { const a = el.closest ? el.closest('a[href], area[href]') : null; href = a ? String(a.href || '') : ''; } catch (e) {}
  try {
    if (f) {
      const fa = (el.getAttribute('formaction') || f.getAttribute('action') || '');
      form_action = fa ? new URL(fa, document.baseURI).href : String(document.URL || '');
    }
  } catch (e) {}
  return {tag, type, autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
          label: [el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || '', el.getAttribute('name') || '',
                  el.id || '', el.getAttribute('title') || ''].concat(lab).join(' '),
          in_form: !!f, submit_button: !!f && ((tag === 'button' && type === 'submit') || (tag === 'input' && (type === 'submit' || type === 'image'))),
          href: href.slice(0, 2000), form_action: form_action.slice(0, 2000)};
}"""


LATE_PAGE = 3.0      # 用户点了之后这么久以内冒出来的新页面，还算是那次点击打开的

# 网页卡住（docs/操控电脑.md 9.13）。网页的主线程不答应时，Playwright 里没有超时的调用——page.title()、page.evaluate()、
# 鼠标键盘、set_viewport_size——永远不回来，专用线程就永远停在那儿，之后每一步都是"浏览器 N 秒没有响应"，重启程序才好。
# 规矩：这些调用之前先问一句"还在吗"（带超时）；不答应就不碰它。卡住的页面在下次打开网址时换成一个新的。
PING_MS = 1500              # 问一句"还在吗"，这么久不回就算这一下没答应
FROZEN_RECHECK = 3.0        # 没答应的页面隔这么久再问，别把专用线程的时间都花在等它上
FROZEN_AFTER = 4.0          # 连着这么久都不答应，才算卡住了（重的页面偶尔忙一两秒不算）
FROZEN_TEXT = ("这个网页卡住了，没有响应（页面太重，或者它的脚本卡死了）。用 browser_open 重新打开这个网址，或者换一个网址；"
               "重新打开会换成一个新的标签页，原来页面上还没提交的内容会丢。")
FROZEN_USER = "网页卡住了，没有响应。点上面的刷新重新打开它。"


def launch_error(e, profile_dir):
    """浏览器没起来时给用户看的一句话。Playwright 的原话带着整条启动命令，有几千个字，不直接给人看：
    存到资料目录旁边的 browser-launch-error.txt，界面只显示这一句。"""
    from . import instance
    raw = str(e)
    low = raw.lower()
    if instance.is_lock_error(raw):
        msg = ("浏览器没启动起来：它的资料目录还被上一次留下的浏览器占着，清理了一次还是不行。"
               "重启一下本程序再试；还不行就重启电脑。")
    elif "executable doesn't exist" in low or "failed to launch" in low and "enoent" in low:
        msg = "浏览器没启动起来：找不到浏览器程序。运行一次启动脚本让它重新检查，或在设置里指定浏览器的位置。"
    else:
        brief = ""
        for line in raw.splitlines():
            if "ERROR:" in line or "error:" in line.lower():
                brief = line.split("] ", 1)[-1].strip()
        brief = brief or (raw.splitlines()[0] if raw.strip() else "原因不明")
        msg = "浏览器没启动起来：%s" % brief[:160]
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(profile_dir)), "browser-launch-error.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("%s\n\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), raw[-6000:]))
    except Exception:
        pass
    err = BrowserError(msg)
    err.detail = raw[-6000:]
    return err


class PlaywrightDriver(Driver):
    """Python 版 Playwright。单独的资料目录（登录状态留在这里），用电脑上已有的浏览器。"""

    name = "playwright"

    def __init__(self, cfg, profile_dir, request_filter=None, on_download=None):
        self.cfg = cfg
        self.profile_dir = profile_dir
        self.check_agent = lambda: None  # 员工面板直接使用驱动时不需要 Agent 权限
        self.request_filter = request_filter
        self.pw = None
        self.ctx = None
        self.tabs = []

    def _ensure(self):
        if self.ctx is not None:
            return
        from playwright.sync_api import sync_playwright
        exe, _ = pick_browser(self.cfg)
        os.makedirs(self.profile_dir, exist_ok=True)
        args = []
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            args.append("--no-sandbox")
        from . import instance
        try:
            instance.release_profile(self.profile_dir)      # 上一次没正常退出留下的浏览器进程和锁（docs/操控电脑.md 9.9）
        except instance.InUse as e:
            raise BrowserError(str(e))
        self.pw = sync_playwright().start()
        self.headless = headless_mode(self.cfg)
        # 信号由程序自己处理（退出时先把浏览器正常关掉）；让 Playwright 也处理的话，它会抢先把浏览器强行结束，留下锁
        kw = {"headless": self.headless, "args": args, "handle_sigint": False, "handle_sigterm": False, "handle_sighup": False,
              "accept_downloads": True, "viewport": {"width": 1280, "height": 860}}
        if exe:
            kw["executable_path"] = exe
        try:
            try:
                self.ctx = self.pw.chromium.launch_persistent_context(self.profile_dir, **kw)
            except Exception as e:
                if not instance.is_lock_error(str(e)):
                    raise
                # 资料目录还被占着（比如另一个 Chrome 正在退出）：再清一次、再试一次
                instance.release_profile(self.profile_dir, force=True)
                time.sleep(0.5)
                self.ctx = self.pw.chromium.launch_persistent_context(self.profile_dir, **kw)
        except Exception as e:
            try:
                self.pw.stop()
            except Exception:
                pass
            self.pw = None
            if isinstance(e, instance.InUse):
                raise BrowserError(str(e))
            raise launch_error(e, self.profile_dir)
        instance.mark_profile(self.profile_dir)
        self.ctx.set_default_timeout(ACTION_TIMEOUT * 1000)
        self.ctx.set_default_navigation_timeout(OPEN_TIMEOUT * 1000)
        if self.request_filter is not None:
            flt = self.request_filter

            def guard(route):
                try:
                    if flt(route.request.url):
                        route.abort("blockedbyclient")
                    else:
                        route.continue_()
                except Exception:
                    pass
            self.ctx.route("**/*", guard)
        # 持久化资料目录启动时自带一个空白页：留着给第一个对话用
        self.spare = list(self.ctx.pages)

    def responsive(self, tab, fresh=0.5):
        """网页现在答不答应。fresh 秒内问过就用上次的结果；没答应的页面隔 FROZEN_RECHECK 秒才再问。"""
        page = tab["page"]
        if page.is_closed():
            return False
        last = tab.get("ping")          # (页面, 什么时候问的, 答应没有)
        now = time.time()
        if last and last[0] is page and now - last[1] < (fresh if last[2] else max(fresh, FROZEN_RECHECK)):
            return last[2]
        try:
            page.locator("html").evaluate("() => 1", timeout=PING_MS)
            ok = True
        except Exception:
            ok = False
        if page.is_closed():
            return False
        if ok:
            tab.pop("frozen_since", None)
        else:
            tab.setdefault("frozen_since", now)
        tab["ping"] = (page, time.time(), ok)
        return ok

    def frozen(self, tab, fresh=1.0):
        """连着 FROZEN_AFTER 秒都不答应：卡住了。"""
        if self.responsive(tab, fresh):
            return False
        return not tab["page"].is_closed() and time.time() - tab.get("frozen_since", time.time()) >= FROZEN_AFTER

    def _surely_frozen(self, tab):
        """现在就要个准话（打开网址、读页面之前）：没答应就等一会儿再问一次，还不答应才算卡住。"""
        if self.responsive(tab, fresh=0):
            return False
        try:
            tab["page"].wait_for_timeout(max(0, int(FROZEN_AFTER * 1000 - PING_MS)))
        except Exception:
            pass
        tab.pop("ping", None)
        return not self.responsive(tab, fresh=0) and not tab["page"].is_closed()

    def _title(self, tab):
        """标题问浏览器要，不问网页：网页卡住时 page.title() 不会回来。"""
        page = tab["page"]
        m = tab.get("meta")
        try:
            if not m or m[0] is not page:
                m = tab["meta"] = (page, page.context.new_cdp_session(page))
            t = m[1].send("Target.getTargetInfo")["targetInfo"].get("title") or ""
        except Exception:
            tab.pop("meta", None)
            return tab.get("title_seen") or ""
        u = page.url or ""
        if t and (t == u or u.split("://", 1)[-1].startswith(t)):      # 没有标题的页面，浏览器拿网址当标题
            t = ""
        tab["title_seen"] = t
        return t

    def _replace_page(self, tab):
        """卡住的页面救不回来：关掉它，给这个标签页换一个新的页面。登录状态在资料目录里，不受影响。"""
        old = tab["page"]
        self.uncast(tab)
        for k in ("drag", "ping", "meta", "mouse", "frozen_since"):
            tab.pop(k, None)
        new = self.ctx.new_page()
        try:
            vp = old.viewport_size
            if vp:
                new.set_viewport_size(vp)
        except Exception:
            pass
        self._hook(tab, new)
        tab["page"], tab["new"] = new, []
        try:
            old.close()
        except Exception:
            pass
        return new

    def _hook(self, t, page):
        def on_popup(child):
            # 由发起弹窗的页面确定归属。另一个任务主动新建的标签页不会触发这里。
            if page is not t["page"] or t not in self.tabs:
                return
            t["new"].append(child)
            self._hook(t, child)
            last = getattr(self, "user_last", None)
            if (getattr(self, "acting", None) is not t and getattr(self, "user_acting", None) is not t
                    and last and last[0] is t and time.time() - last[1] < LATE_PAGE):
                self.cancel_drag(t)
                self.uncast(t)
                t["page"] = child
                t["new"] = []

        def on_dialog(d):
            info = {"type": d.type, "message": d.message, "default": d.default_value}

            def settle(answer):
                if answer is None:
                    t["dialogs"].append({"type": d.type, "message": d.message})
                    accept, text = d.type in ("alert", "beforeunload") or t.get("accept"), None
                else:
                    accept, text = answer
                try:
                    if not accept:
                        d.dismiss()
                    elif text is not None and d.type == "prompt":
                        d.accept(text)
                    else:
                        d.accept()
                except Exception:
                    pass  # 员工可能同时关闭这个原生页面

            cb = getattr(self, "dialog_cb", None)
            if cb:
                from greenlet import greenlet  # Playwright 的同步接口使用这个依赖
                loop = asyncio.get_running_loop()

                def dispatch(answer, allowed, finished):
                    # HTTP 回答可以来自另一个线程，也可能刚好有一次点击正在等待该弹框。
                    # 回到原 Playwright 事件循环，在独立的 greenlet 里调用同步 Dialog API。
                    def reply():
                        if allowed():
                            try:
                                settle(answer)
                            finally:
                                finished()
                    loop.call_soon_threadsafe(lambda: greenlet(reply).switch())

                user_action = getattr(self, "acting", None) is not t and t.get("user_dialogs") and d.type != "beforeunload"
                if cb(t, page, info, user_action, dispatch, loop):
                    return
            settle(None)

        def on_download(dl):
            t["downloads"].append(dl)
        def on_nav(frame):
            drag = t.get("drag")
            if frame == page.main_frame and drag and drag["page"] is page:
                # 回调里的 Playwright 操作会让出控制权，清理时的忽略输入会吞掉下一次按下。
                # 先使旧手势失效，由浏览器线程在下一次输入或推画面前串行清理。
                drag["navigated"] = True
        page.on("popup", on_popup)
        page.on("framenavigated", on_nav)
        page.on("dialog", on_dialog)
        page.on("close", lambda _: self.dialog_page_closed(t, page) if getattr(self, "dialog_page_closed", None) else None)
        page.on("download", on_download)

    def new_tab(self, owner):
        self._ensure()
        page = None
        while self.spare:
            p = self.spare.pop()
            if not p.is_closed():
                page = p
                break
        if page is None:
            page = self.ctx.new_page()
        t = {"page": page, "new": [], "dialogs": [], "downloads": [], "accept": False, "owner": owner}
        self._hook(t, page)
        self.tabs.append(t)
        return t

    def alive(self, tab):
        if tab is None:
            return False
        if not tab["page"].is_closed():
            return True
        original = tab.get("handoff_page")
        if original is not None and not original.is_closed():
            # 登录弹窗已经关闭，面板回到发起接手的原网页。
            self.uncast(tab)
            tab["page"] = original
            return True
        return False

    def open(self, tab, url):
        self.cancel_drag(tab)
        page = tab["page"]
        if self._surely_frozen(tab):
            self.check_agent()
            page = self._replace_page(tab)          # 原来的页面卡住了：在它上面开新网址多半也开不了，换一个新的
        self.check_agent()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=OPEN_TIMEOUT * 1000)
        except Exception as e:
            self.check_agent()
            # 等到超时还没打开：要是原来的页面不答应了（同一个网站的新网址要在它那个进程里打开），换一个新的再开一次
            if "Timeout" not in str(e) or page.is_closed() or self.responsive(tab, fresh=0):
                raise
            self.check_agent()
            page = self._replace_page(tab)
            self.check_agent()
            page.goto(url, wait_until="domcontentloaded", timeout=OPEN_TIMEOUT * 1000)
        self.check_agent()
        try:
            page.wait_for_load_state("load", timeout=5000)
        except Exception:
            pass

    def snapshot(self, tab):
        page = tab["page"]
        original = tab.get("handoff_page")
        if original is not None and page is not original:
            if original.is_closed():
                raise TabClosed("发起接手的任务网页已经关闭。")
            raise BrowserError("正在操作弹出的页面，请返回原任务网页后再检查。")
        if not self.responsive(tab) and self._surely_frozen(tab):
            raise BrowserError(FROZEN_TEXT)
        self.check_agent()
        try:
            text = page.aria_snapshot(mode="ai", timeout=ACTION_TIMEOUT * 1000)
        except TypeError:
            self.check_agent()
            text = page.locator("body").aria_snapshot()
        except Exception:
            if not page.is_closed() and not self.responsive(tab, fresh=0):
                raise BrowserError(FROZEN_TEXT)
            raise
        self.check_agent()
        try:
            # 这一份文档的"出生时间"：网页自己改网址（Google 地图这类单页应用）时不变，真的换了一页才变。
            # 带超时：page.evaluate 没有超时，网页卡住时不会回来
            doc, title = page.locator("html").evaluate("() => [performance.timeOrigin, document.title]", timeout=2000)
        except Exception:
            doc, title = None, self._title(tab)
        self.check_agent()
        result = {"text": text or "", "title": title or "", "url": page.url, "doc": doc}
        self.check_agent()
        tab["snapshot_page"] = page
        return result

    def inspect(self, tab, ref):
        loc = tab["page"].locator("aria-ref=%s" % ref)
        try:
            if loc.count() != 1:
                return None
            self.check_agent()
            return loc.evaluate(INSPECT_JS, timeout=ACTION_TIMEOUT * 1000)
        except Exception:
            return None

    def act(self, tab, action, ref, text, accept_dialogs=False, by=None):
        """做一个动作。返回 (新开的标签页数, 弹框列表, 下载对象列表)。
        by=(角色, 名字)：这个元素会被网页重画（编号靠不住）。按角色和名字找它——Playwright 每次重试都重新找一遍，
        动手的那一下它正好又被重画，也能落到新的那个上；按编号找的话会一直等一个已经不在的元素，等到超时。"""
        self.cancel_drag(tab)
        page = tab["page"]
        if not self.responsive(tab) and self._surely_frozen(tab):
            raise BrowserError(FROZEN_TEXT)
        tab["accept"] = bool(accept_dialogs)
        tab["dialogs"], tab["new"], tab["downloads"] = [], [], []
        self.acting = tab
        loc = page.locator("aria-ref=%s" % ref) if ref else None
        try:
            if loc is not None and by and by[1]:
                try:
                    named = page.get_by_role(by[0], name=by[1], exact=True)
                    if named.count() == 1:
                        loc = named
                except Exception:
                    pass                      # 这个角色按名字找不了：照旧按编号
            if loc is not None and loc.count() != 1:
                raise StaleRef(STALE_TEXT)
            self.check_agent()
            if action == "click":
                loc.click(timeout=ACTION_TIMEOUT * 1000)
            elif action == "type":
                loc.fill(text or "", timeout=ACTION_TIMEOUT * 1000)
            elif action == "select":
                try:
                    loc.select_option(label=text, timeout=ACTION_TIMEOUT * 1000)
                except Exception:
                    self.check_agent()
                    loc.select_option(text, timeout=ACTION_TIMEOUT * 1000)
            elif action == "key":
                if loc is not None:
                    loc.press(text, timeout=ACTION_TIMEOUT * 1000)
                else:
                    page.keyboard.press(text)
            elif action == "enter":
                loc.press("Enter", timeout=ACTION_TIMEOUT * 1000)
            elif action == "back":
                page.go_back(wait_until="domcontentloaded", timeout=OPEN_TIMEOUT * 1000)
            elif action == "upload":
                loc.set_input_files(text, timeout=ACTION_TIMEOUT * 1000)
            elif action == "check":
                loc.check(timeout=ACTION_TIMEOUT * 1000)
            else:
                raise BrowserError("不认识的动作：%s" % action)
            self.check_agent()
            page.wait_for_timeout(SETTLE * 1000)     # 不能用 time.sleep：Playwright 只在等待它自己的调用时处理事件
            try:
                page.wait_for_load_state("load", timeout=5000)
            except Exception:
                pass
            if action in ("click", "key", "enter") and not tab["new"]:
                page.wait_for_timeout(300)        # 新标签页的事件可能稍晚一点到
        finally:
            tab["accept"] = False
            self.acting = None
        self.check_agent()
        new = [p for p in tab["new"] if not p.is_closed()]
        if new:
            tab["page"] = new[-1]
            try:
                new[-1].wait_for_load_state("load", timeout=10000)
            except Exception:
                pass
        return len(new), list(tab["dialogs"]), list(tab["downloads"])

    def save_download(self, dl, path, *, with_hash=False):
        # 临时文件独占，下载期间同名目标刚出现也不能覆盖。
        from . import versions
        with versions.staged(path + ".part") as tmp:
            dl.save_as(tmp)
            if with_hash:
                with open(tmp, "rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
            versions.move_new(tmp, path)
        return (path, digest) if with_hash else path

    # ---- 网页面板 ----
    def cast(self, tab, on_frame, size=None):
        """把这个标签页的画面推给 on_frame(jpeg 字节, 元数据)。已经在推同一个页面、大小也对就不动。返回是否在推。
        size：面板要的网页大小 (宽, 高)，和现在的不一样就先改（新开的页面也照这个大小）。"""
        page = tab["page"]
        if size and not page.is_closed():
            vp = page.viewport_size or {}
            if (vp.get("width"), vp.get("height")) != tuple(size) and self.responsive(tab):
                self.cancel_drag(tab)
                page.set_viewport_size({"width": int(size[0]), "height": int(size[1])})
                self.uncast(tab)
        c = tab.get("cast")
        if c is not None and c["page"] is page and c.get("size") == size and not page.is_closed():
            return True
        self.uncast(tab)
        if page.is_closed() or not self.responsive(tab):
            return False        # 卡住的页面不去要画面（要画面的命令不会回来）；面板上留着最后一帧，另有"卡住了"的提示
        cdp = page.context.new_cdp_session(page)
        vp = page.viewport_size or {"width": 1280, "height": 860}
        resize_window = None
        if size and self.headless:
            # set_viewport_size 改变 DOM 视口，但部分 Chrome 会按外窗高度裁切视频。
            # 让合成器也按内容尺寸绘制，不调整用户的可见窗口。
            try:
                resize_window = cdp.send("Browser.getWindowForTarget")
                cdp.send("Browser.setContentsSize", {"windowId": resize_window["windowId"], **vp})
                resize_window = None
            except Exception:
                pass  # 早期 Chromium 没有 setContentsSize，用第一帧测出窗框占用的空间。

        def on(ev):
            nonlocal resize_window
            try:
                cdp.send("Page.screencastFrameAck", {"sessionId": ev.get("sessionId")})
            except Exception:
                pass
            meta = ev.get("metadata") or {}
            if resize_window and meta.get("deviceWidth") and meta.get("deviceHeight"):
                dw = max(0, vp["width"] - round(meta["deviceWidth"]))
                dh = max(0, vp["height"] - round(meta["deviceHeight"]))
                if dw or dh:
                    window, resize_window = resize_window, None
                    try:
                        bounds = window["bounds"]
                        cdp.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {
                            "width": bounds["width"] + dw, "height": bounds["height"] + dh}})
                        return      # 这一帧已被裁切，等待尺寸正确的新帧。
                    except Exception:
                        pass
            try:
                jpeg = base64.b64decode(ev.get("data") or "")
                if size and self.headless:
                    # 改尺寸时 CDP 会先报新视口，实际 JPEG 可能仍被裁切，甚至晚于完整帧到达。
                    # 只查图片头，不做识别。允许等比缩放及 1 像素取整，避免按错误的比例点击。
                    from .ocr import image_size
                    w, h = image_size(jpeg)
                    if w and h and abs(w * size[1] - h * size[0]) > max(size):
                        return
                on_frame(jpeg, meta)
            except Exception:
                pass
        cdp.on("Page.screencastFrame", on)
        cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": vp["width"],
                                          "maxHeight": vp["height"], "everyNthFrame": 1})
        tab["cast"] = {"page": page, "cdp": cdp, "size": size}
        if not getattr(self, "headless", True):
            try:
                page.bring_to_front()          # 有窗口时只有最前面的标签页在画
            except Exception:
                pass
        return True

    def uncast(self, tab):
        c = tab.pop("cast", None)
        if not c:
            return
        if c["page"].is_closed() or (c["page"] is tab.get("page") and not self.responsive(tab)):
            return          # 网页不答应：让它停画面的命令也不会回来。页面关掉、换掉时自然就停了
        for fn in (lambda: c["cdp"].send("Page.stopScreencast"), lambda: c["cdp"].detach()):
            try:
                fn()
            except Exception:
                pass

    def pump(self, ms):
        """让 Playwright 处理一会儿事件（画面、弹框、下载）。Playwright 只在执行它自己的调用时处理事件。"""
        for t in self.tabs:
            p = t["page"]
            if not p.is_closed():
                p.wait_for_timeout(ms)
                return True
        return False

    def info(self, tab):
        page = tab["page"]
        return {"url": page.url, "title": self._title(tab), "frozen": self.frozen(tab)}

    @staticmethod
    def _release_pointer(tab, drag):
        """只对本次拖动的原页面松开。发送失败时保留清理责任，绝不重放按下或点击。"""
        page = drag["page"]
        try:
            if not page.is_closed():
                page.mouse.up()
        except Exception as exc:
            drag["cancel_pending"] = True
            drag["release_uncertain"] = True
            drag["retry_at"] = time.monotonic() + 0.5
            raise BrowserError("没有确认鼠标已松开，已中止拖动。下次输入前将先清理原页面。") from exc
        if tab.get("drag") is drag:
            tab.pop("drag")

    def cancel_drag(self, tab):
        drag = tab.get("drag")
        if not drag:
            return
        page = drag["page"]
        tab.pop("mouse", None)
        if page is tab["page"] and not self.responsive(tab):
            # 无响应时不能阻塞工作线程。保留待松开的状态，恢复后先放开再接收新输入。
            drag["cancel_pending"] = True
            return
        if tab.get("drag") is not drag:
            return
        drag["cancel_pending"] = True
        if page.is_closed():
            tab.pop("drag")
        else:
            outside = False
            try:
                # 取消原生拖放，在页面外松开。页面不能把清理用的 Escape 和鼠标定位
                # 当成员工的输入，否则会关闭表单、把滑块拉回零或改变文字选区。
                cdp = page.context.new_cdp_session(page)
                try:
                    cdp.send("Input.setIgnoreInputEvents", {"ignore": True})
                    try:
                        if drag.get("navigated") or drag.get("release_uncertain"):
                            # 原事件可能已经送达。仅重置浏览器输入状态，不给页面重复派发松开事件。
                            self._release_pointer(tab, drag)
                        else:
                            page.keyboard.press("Escape")
                            page.mouse.move(-1, -1)
                            outside = True
                    finally:
                        cdp.send("Input.setIgnoreInputEvents", {"ignore": False})
                finally:
                    cdp.detach()
            except BrowserError:
                raise
            except Exception as exc:
                # 通道断开时不能在未知位置派发松开事件。后台刷新稍后重试，主动输入仍先清理。
                drag["retry_at"] = time.monotonic() + 0.5
                raise BrowserError("原页面连接暂时不可用，已中止拖动。") from exc
            if outside and not drag.get("navigated"):
                self._release_pointer(tab, drag)

    def expire_drag(self, tab, *, background=False):
        drag = tab.get("drag")
        if background and drag and time.monotonic() < drag.get("retry_at", 0):
            return
        if drag and (drag.get("navigated") or drag.get("cancel_pending")
                     or time.monotonic() - drag["updated"] >= DRAG_TIMEOUT):
            self.cancel_drag(tab)

    def _drag_input(self, tab, page, kind, drag_id, px, py):
        self.expire_drag(tab)
        drag = tab.get("drag")
        if kind == "dragcancel":
            if drag and drag["id"] == drag_id:
                self.cancel_drag(tab)
            return
        if drag and drag.get("cancel_pending"):
            raise BrowserError("原页面的拖动尚未清理，稍后再试。")
        if kind == "dragstart":
            seen = tab.setdefault("drag_ids", deque(maxlen=64))
            if drag or drag_id in seen:
                raise BrowserError("这次拖动已开始或已结束，请重新拖动。")
            seen.append(drag_id)
            tab["drag"] = drag = {"id": drag_id, "page": page, "updated": time.monotonic()}
        elif not drag or drag["id"] != drag_id or drag["page"] is not page:
            raise BrowserError("这次拖动已结束，请重新拖动。")

        try:
            page.mouse.move(px, py)
            if tab.get("drag") is not drag or drag.get("navigated"):
                raise BrowserError("页面已经变化，请重新拖动。")
            tab["mouse"] = (page, round(px), round(py))
            if kind == "dragstart":
                # 面板已区分点按与拖动。Chromium 按按下时的 clickCount 决定松开是否额外派发 click。
                page.mouse.down(click_count=0)
            elif kind == "dragend":
                self._release_pointer(tab, drag)
            drag["updated"] = time.monotonic()
        except Exception:
            self.cancel_drag(tab)
            raise

    def user_input(self, tab, kind, x=0.0, y=0.0, dx=0.0, dy=0.0, text="", key="", drag_id=None):
        """用户在面板里的操作。x、y 是在画面上的位置（0 到 1）。返回有没有换到新开的页面。"""
        page = tab["page"]
        if not self.responsive(tab):
            if tab.get("drag"):
                tab["drag"]["cancel_pending"] = True
            raise BrowserError(FROZEN_USER)
        tab["user_dialogs"] = True
        vp = page.viewport_size or {"width": 1280, "height": 860}
        px = max(0.0, min(1.0, float(x))) * vp["width"]
        py = max(0.0, min(1.0, float(y))) * vp["height"]
        tab["new"] = []
        self.user_acting = tab           # 点了 target=_blank 的链接：新页面算在这个标签页头上
        may_open = kind in ("click", "dblclick", "dragstart", "dragend") or (kind == "key" and key in ("Enter", "Shift+Enter"))
        try:
            if kind not in DRAG_KINDS:
                self.cancel_drag(tab)
                if tab.get("drag"):
                    raise BrowserError("原页面的拖动尚未清理，稍后再试。")
            if kind in DRAG_KINDS:
                self._drag_input(tab, page, kind, drag_id, px, py)
            elif kind == "click":
                page.mouse.click(px, py)
                tab["mouse"] = (page, round(px), round(py))
            elif kind == "dblclick":
                page.mouse.dblclick(px, py)
                tab["mouse"] = (page, round(px), round(py))
            elif kind == "move":
                page.mouse.move(px, py)
                tab["mouse"] = (page, round(px), round(py))
            elif kind == "wheel":
                # 鼠标已经在这儿就不再移一次（每次移动都要等浏览器画一帧，连着滚的时候很明显）
                if tab.get("mouse") != (page, round(px), round(py)):
                    page.mouse.move(px, py)
                    tab["mouse"] = (page, round(px), round(py))
                page.mouse.wheel(float(dx), float(dy))
            elif kind == "text":
                page.keyboard.insert_text(text)
            elif kind == "key":
                page.keyboard.press(key)
            else:
                raise BrowserError("不认识的操作：%s" % kind)
            # 点击、回车之后稍等一下：新开的标签页、弹框在这段时间里报上来（画面不用等，专用线程一直在收）
            if may_open:
                page.wait_for_timeout(30)
        finally:
            self.user_acting = None
            if may_open:
                self.user_last = (tab, time.time())
        new = [p for p in tab["new"] if not p.is_closed()]
        if new:
            self.cancel_drag(tab)
            self.uncast(tab)
            tab["page"] = new[-1]
            return True
        return False

    def user_nav(self, tab, action, url=""):
        self.cancel_drag(tab)
        page = tab["page"]
        tab["user_dialogs"] = True
        try:
            if action in ("go", "reload", "back", "forward") and not self.responsive(tab) and self._surely_frozen(tab):
                if action in ("back", "forward"):
                    raise BrowserError(FROZEN_USER)
                # 卡住的页面：换一个新的再打开（刷新 = 重新打开原来的网址）
                url = url if action == "go" else page.url
                page, action = self._replace_page(tab), "go"
            if action == "go":
                page.goto(url, wait_until="commit", timeout=OPEN_TIMEOUT * 1000)
            elif action == "back":
                page.go_back(wait_until="commit", timeout=OPEN_TIMEOUT * 1000)
            elif action == "forward":
                page.go_forward(wait_until="commit", timeout=OPEN_TIMEOUT * 1000)
            elif action == "reload":
                page.reload(wait_until="commit", timeout=OPEN_TIMEOUT * 1000)
            elif action == "stop":
                page.context.new_cdp_session(page).send("Page.stopLoading")      # 不经过网页自己的脚本：卡住时也停得下来
            else:
                raise BrowserError("不认识的操作：%s" % action)
        except BrowserError:
            raise
        except Exception as e:
            raise BrowserError("没打开：%s" % str(e).splitlines()[0][:160])

    def take_downloads(self, tab):
        out, tab["downloads"] = list(tab.get("downloads") or []), []
        return out

    def screenshot(self, tab):
        return tab["page"].screenshot(type="jpeg", quality=60, timeout=ACTION_TIMEOUT * 1000)

    def close_tab(self, tab):
        self.uncast(tab)
        if tab in self.tabs:
            self.tabs.remove(tab)
        for p in [tab["page"]] + list(tab.get("new") or []):
            try:
                if not p.is_closed():
                    p.close()
            except Exception:
                pass

    def close(self):
        try:
            if self.ctx is not None:
                self.ctx.close()
        except Exception:
            pass
        try:
            if self.pw is not None:
                self.pw.stop()
        except Exception:
            pass
        if self.ctx is not None or self.pw is not None:
            try:
                from . import instance
                instance.unmark_profile(self.profile_dir)
            except Exception:
                pass
        self.ctx = self.pw = None
        self.tabs = []


class OwnChromeDriver(PlaywrightDriver):
    """用你自己的 Chrome（版本 30）：经扩展和本机中转（agent/chrome_relay.py）操作「助手」组里的标签页。

    和上面的区别只在接法：不启动浏览器，而是 connect_over_cdp 连中转；打开、看、点、填全都沿用上面的代码。
    不推画面（你在自己的 Chrome 里就看得到），不改标签页的大小，不拦请求（拦请求要每个请求都绕中转一圈，太慢；
    能去哪些网站由中转和工具两头按"允许的网站"名单把关）。关掉时只断开连接，不关你的 Chrome，也不关标签页。"""

    name = "own-chrome"
    own = True

    def __init__(self, cfg, relay):
        super().__init__(cfg, "")
        self.relay = relay
        self.browser = None

    def _ensure(self):
        if self.ctx is not None and self.browser is not None and self.browser.is_connected():
            return
        self._drop()
        from . import chrome_relay
        if not self.relay.connected():
            raise BrowserError(chrome_relay.NOT_CONNECTED)
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        try:
            self.browser = self.pw.chromium.connect_over_cdp(self.relay.cdp_url, timeout=15000)
        except Exception as e:
            self._drop()
            raise BrowserError("连不上你的 Chrome：%s" % (str(e).splitlines() or [""])[0][:200])
        self.ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        self.ctx.set_default_timeout(ACTION_TIMEOUT * 1000)
        self.ctx.set_default_navigation_timeout(OPEN_TIMEOUT * 1000)
        self.headless = False
        self.spare = []
        self.tabs = [t for t in self.tabs if not t["page"].is_closed()]

    def _drop(self):
        b, pw = self.browser, self.pw
        self.browser = self.ctx = self.pw = None
        for fn in ((lambda: b.close()) if b else None, (lambda: pw.stop()) if pw else None):
            if fn:
                try:
                    fn()
                except Exception:
                    pass

    def _title(self, tab):
        page = tab["page"]
        if self.responsive(tab):
            try:
                t = page.title()
                tab["title_seen"] = t
                return t
            except Exception:
                pass
        return tab.get("title_seen") or ""

    def _replace_page(self, tab):
        old = tab["page"]
        for k in ("drag", "ping", "meta", "mouse", "frozen_since"):
            tab.pop(k, None)
        new = self.ctx.new_page()
        self._hook(tab, new)
        tab["page"], tab["new"] = new, []
        try:
            old.close()
        except Exception:
            pass
        return new

    def cast(self, tab, on_frame, size=None):
        return False                    # 你在自己的 Chrome 里看得到，不推画面，也不改标签页大小

    def uncast(self, tab):
        tab.pop("cast", None)

    def close(self):
        self._drop()
        self.tabs = []


# ---------------- 管理 ----------------

@dataclass(eq=False)
class HandoffTarget:
    tab: object
    page: object


class Tab:
    """一个对话的标签页：缓存它的网址、标题、给模型看过的那份快照。"""

    def __init__(self, sid, handle):
        self.sid, self.handle = sid, handle
        self.frame_epoch = 0        # 改尺寸时立即淘汰旧回调，哪怕下一次推流前又改回原尺寸
        self.cast_epoch = None      # 以下两项只在浏览器线程更新
        self.first_frame_retry = None
        self.url = ""
        self.title = ""
        self.snap = ""            # 最近一次的原始快照
        self.doc = None           # 那一份快照属于哪个文档（performance.timeOrigin），判断编号还能不能用
        self.refs = {}            # 编号 → (role, name)：最近一次给模型看的那份
        self.more = []            # 被截掉、留给 more 的行
        self.version = 0          # 每取一次快照、做一次动作加一（风险判定的缓存靠它）
        self.last_used = time.time()
        self.history = []         # [(动作键, 动作前的页面指纹, 动作后的页面指纹)]
        self.inspect_cache = {}
        self.inspect_why = {}     # 同样的键 → 拿不到元素信息的原因（给模型看的一句话）

    def digest(self):
        return hashlib.sha1((self.url + "\n" + self.snap).encode("utf-8", "replace")).hexdigest()


class BrowserManager:
    def __init__(self, rt, driver_factory=None):
        self.rt = rt
        self.lock = threading.RLock()
        self.tabs = {}
        self.handoffs = {}          # 每个对话一份，原生页面消失后仍由员工持有
        self.epochs = {}            # 接手前启动的工具，即使结果迟到至交还后，也不能采用
        self.scope = threading.local()
        self.commands = threading.Condition(self.lock)
        self.native_calls = {}
        self.worker = None
        self.driver = None
        self.driver_factory = driver_factory
        self.assess_cache = {}
        # 网页面板：谁在看、最新一帧画面、上次推给界面的状态
        self.viewers = {}
        self.frames = {}
        self.frame_seq = 0
        self.frame_cv = threading.Condition()
        self.views = {}
        self._info_at = 0.0
        self.dialogs = {}           # sid → 该任务主页面和弹出页上尚待员工处理的原生弹框
        self.sizes = {}             # sid → 面板要的网页大小 (宽, 高)

    @property
    def cfg(self):
        return self.rt.cfg

    # ---- 线程和驱动 ----
    def _own_port(self):
        return getattr(self.rt, "http_port", None)

    def _make_driver(self):
        if self.driver_factory is not None:
            return self.driver_factory(self)
        from . import chrome_relay
        if chrome_relay.own_mode(self.cfg):
            try:
                relay = chrome_relay.get(self.rt)
            except chrome_relay.RelayError as e:
                raise BrowserError(str(e))
            return OwnChromeDriver(self.cfg, relay)
        return PlaywrightDriver(self.cfg, os.path.join(self.cfg.home, "browser-profile"),
                                request_filter=lambda u: request_blocked(u, self.cfg, self._own_port()))

    def _ensure_worker(self):
        with self.lock:
            if self.rt.closing:
                raise Stopped("程序正在关闭")
            if self.worker is None or self.worker.stopped:
                self.worker = Worker(on_idle=self._idle, name="browser", on_tick=self._tick,
                                     # 有人在看面板，或者用户刚在面板里操作过（新开的页面、弹框可能晚一点才报上来）
                                     busy=lambda: bool(self.viewers or self.dialogs) or time.time() - getattr(self, "_user_at", 0) < LATE_PAGE + 1)
                self.driver = None
            return self.worker

    def call(self, fn, timeout=ACTION_TIMEOUT + 5, should_stop=None):
        w = self._ensure_worker()

        def run():
            if self.driver is None:
                self.driver = self._make_driver()
                self.driver.dialog_cb = self._user_dialog
                self.driver.dialog_page_closed = self._dialog_page_closed
            return fn(self.driver)
        return w.call(run, timeout, should_stop)

    def current_handoff(self, sid):
        with self.lock:
            return self.handoffs.get(sid)

    def take_handoff(self, sid, tab, *, from_snapshot=False):
        """记录员工接手，不读取网页。tab=None 用于重启后恢复原卡。"""
        with self.lock:
            if sid in self.handoffs:
                return self.handoffs[sid]
            handle = getattr(tab, "handle", None)
            page = handle.get("snapshot_page" if from_snapshot else "page") if isinstance(handle, dict) else None
            target = HandoffTarget(tab, page)
            if page is not None:
                handle["handoff_page"] = page
            self.handoffs[sid] = target
            for dialog in self.dialogs.get(sid, ()):
                dialog["exclusive"] = True
            self.epochs[sid] = self.epochs.get(sid, 0) + 1
            self.epochs[None] = self.epochs.get(None, 0) + 1
            # 已经发给浏览器的单个原生操作无法收回。交出键鼠前等它结束，其结果由世代检查丢弃。
            # 唯一例外是 Chrome 正被员工的原生弹框阻塞。先显示卡，等员工选择后，
            # 原生调用必须重新检查世代才能执行后续步骤或返回结果。
            self.commands.wait_for(lambda: not self.native_calls.get(None)
                                   and (not self.native_calls.get(sid) or self.has_employee_dialog(sid)))
            if tab is not None and self.tabs.get(sid) is tab:
                self._user_changed(tab)
                self.assess_cache = {k: v for k, v in self.assess_cache.items() if k[0] != sid}
            return target

    def release_handoff(self, sid, target, *, resume_tool=False):
        """按原卡释放；另一轮的交还不能释放新卡。"""
        with self.lock:
            if target is None or self.handoffs.get(sid) is not target:
                return
            ticket = getattr(self.scope, "ticket", None)
            if resume_tool and ticket and ticket[0] == sid:
                ticket[1] = self.epochs[sid]  # 发出本卡的工具可以使用交还时的新结果
            self.handoffs.pop(sid)
            handle = getattr(target.tab, "handle", None)
            if isinstance(handle, dict) and handle.get("handoff_page") is target.page:
                handle.pop("handoff_page", None)

    def agent_epoch(self, sid, expected=None):
        with self.lock:
            epoch = self.epochs.get(sid, 0)
            ticket = getattr(self.scope, "ticket", None)
            held = bool(self.handoffs) if sid is None else sid in self.handoffs
            if held or (expected is not None and expected != epoch) or (ticket and ticket[0] == sid and ticket[1] != epoch):
                raise EmployeeControl("员工已接管网页，请等待原任务卡交还。") from None
            return epoch

    @contextmanager
    def agent_access(self, sid, should_stop=None):
        """sid=None 对应整台电脑的桌面，可能显示任何对话的网页。"""
        previous = getattr(self.scope, "ticket", None)
        previous_stop = getattr(self.scope, "should_stop", None)
        ticket = [sid, self.agent_epoch(sid)]
        self.scope.ticket = ticket
        self.scope.should_stop = should_stop or previous_stop
        try:
            yield
        finally:
            try:
                if not self.rt.closing:
                    self.agent_epoch(sid)
            finally:
                self.scope.ticket = previous
                self.scope.should_stop = previous_stop

    def _agent_call(self, sid, fn, timeout, should_stop=None):
        epoch = self.agent_epoch(sid)
        should_stop = should_stop or getattr(self.scope, "should_stop", None)
        # native_command 可能仍在 Playwright 内等待。调用方一旦放弃，这个信号永不复位，
        # 下一次继续不会让旧调用补做截图、下载、导航重试或表单提交。
        abandoned = threading.Event()

        def check():
            self.agent_epoch(sid, epoch)
            if abandoned.is_set() or self.rt.closing or (should_stop and should_stop()):
                raise Stopped("网页操作已中断，已发出的请求可能已生效。请先重新查看原网页。")

        def run(d):
            with self.native_command(sid, epoch):
                check()
                if not isinstance(d, PlaywrightDriver):
                    return fn(d, check)
                previous, d.check_agent = d.check_agent, check
                try:
                    return fn(d, check)
                finally:
                    d.check_agent = previous
        try:
            check()
            result = self.call(run, timeout, should_stop)
            check()
            return result
        finally:
            abandoned.set()
            if not self.rt.closing:
                self.agent_epoch(sid, epoch)

    @contextmanager
    def native_command(self, sid, epoch=None):
        with self.commands:
            started = self.agent_epoch(sid, epoch)
            self.native_calls[sid] = self.native_calls.get(sid, 0) + 1
        try:
            yield
        finally:
            with self.commands:
                self.native_calls[sid] -= 1
                if not self.native_calls[sid]:
                    del self.native_calls[sid]
                self.commands.notify_all()
                if not self.rt.closing:
                    self.agent_epoch(sid, started)

    def _idle(self):
        """空闲 browser.idle_minutes 分钟的标签页关掉（在专用线程里调用）。"""
        try:
            minutes = float(self.cfg.get("browser", "idle_minutes", default=30) or 30)
        except (TypeError, ValueError):
            minutes = 30
        now = time.time()
        with self.lock:
            old = [t for t in self.tabs.values() if now - t.last_used > minutes * 60
                   and not self.viewers.get(t.sid) and t.sid not in self.handoffs]
            for t in old:
                self._forget_tab(t)
        for t in old:
            if self.driver is not None:
                try:
                    self.driver.close_tab(t.handle)
                except Exception:
                    pass

    # ---- 标签页 ----
    def tab(self, sid):
        with self.lock:
            return self.tabs.get(sid)

    def _forget_tab(self, tab):
        """原标签页关闭时撤下它的画面；已换页的对话保留新画面。"""
        with self.lock:
            if self.tabs.get(tab.sid) is not tab:
                return
            self.tabs.pop(tab.sid)
            with self.frame_cv:
                self.frames.pop(tab.sid, None)
                self.frame_cv.notify_all()
            self._publish(tab.sid, {"open": False})

    def status(self, sid):
        t = self.tab(sid)
        if t is None:
            return {"open": False}
        return {"open": True, "url": t.url, "title": t.title}

    def _get_or_new(self, d, sid):
        t = self.tab(sid)
        if t is not None:
            if getattr(d, "alive", lambda h: True)(t.handle):
                return t
            self._forget_tab(t)
        h = d.new_tab(sid)
        t = Tab(sid, h)
        with self.lock:
            self.tabs[sid] = t
        return t

    def _snap(self, d, t):
        s = d.snapshot(t.handle)
        t.snap, t.title, t.url = s.get("text") or "", s.get("title") or "", s.get("url") or ""
        t.doc = s.get("doc")
        t.version += 1
        t.inspect_cache, t.inspect_why = {}, {}
        t.last_used = time.time()
        return t

    # ---- 对外：在调用方线程里调用 ----
    def open(self, sid, url, should_stop=None):
        def run(d, check):
            t = self._get_or_new(d, sid)
            check()
            d.open(t.handle, url)
            check()
            return self._snap(d, t)
        return self._agent_call(sid, run, OPEN_TIMEOUT + 10, should_stop)

    def look(self, sid, should_stop=None):
        self.agent_epoch(sid)
        t = self.tab(sid)
        if t is None:
            raise TabClosed("还没有打开网页，先用 browser_open 打开一个网址。")

        return self._agent_call(sid, lambda d, check: self._read_tab(d, t), ACTION_TIMEOUT + 5, should_stop)

    def _read_tab(self, d, tab):
        alive = getattr(d, "alive", lambda h: True)
        if self.tab(tab.sid) is tab and alive(tab.handle):
            try:
                return self._snap(d, tab)
            except Exception as exc:
                if alive(tab.handle):
                    if isinstance(exc, BrowserError):
                        raise
                    raise BrowserError("暂时无法读取当前网页。") from exc
        self._forget_tab(tab)
        raise TabClosed("这个对话的标签页已经关了，先用 browser_open 重新打开。")

    def verify_handoff(self, sid, target):
        def check():
            if target is None or self.current_handoff(sid) is not target:
                raise EmployeeControl("这张人工接手卡已经结束。")
            if self.has_employee_dialog(sid):
                raise BrowserError("请先处理原网页的弹框，再点“我做完了，继续”。")
            if target.tab is None or self.tab(sid) is not target.tab:
                raise TabClosed("原任务网页已关闭，无法核实。")
        check()
        def read(d):
            check()
            return self._read_tab(d, target.tab)
        try:
            tab = self.call(read, ACTION_TIMEOUT + 5, should_stop=lambda: self.has_employee_dialog(sid))
        except Stopped:
            check()
            raise
        check()
        if not tab.url.startswith(("https://", "http://")):
            raise BrowserError("尚未读到网站页面，请检查网页连接。")
        return tab

    def inspect(self, sid, ref):
        """元素信息（风险判定用）。拿不到时返回 None，原因用 inspect_reason 问：
        编号不在最近给模型看的那份里；页面已经变了；网页卡住或一时读不出来。"""
        epoch = self.agent_epoch(sid)
        t = self.tab(sid)
        if t is None:
            return None
        key = (t.version, ref)
        if key in t.inspect_cache:
            return t.inspect_cache[key]
        if ref not in t.refs:
            # 手里一个编号都没有：用户刚在面板里动过这个网页，那份概况作废了
            t.inspect_why[key] = (UNKNOWN_REF_TEXT % ref) if t.refs else STALE_TEXT
            return None
        want = t.refs[ref]

        def once(d, check):
            s = d.snapshot(t.handle)
            # 换了一页才算编号失效。网页自己改网址（Google 地图加上坐标、单页应用切路由）不算：
            # 两边都知道是哪个文档时按文档比，不知道时才退回比网址（2026-11-25 用户截图：地图页被误判"页面已经变了"）
            if s.get("doc") is not None and t.doc is not None:
                if s.get("doc") != t.doc:
                    return None, False
            elif (s.get("url") or "") != t.url:
                return None, False
            now = pageview.refs(pageview.parse(s.get("text") or ""))
            real = ref
            if now.get(ref) != want:
                # 同一页里网页把这个元素重新画了一遍（地图的建议列表、会刷新的表格）：编号换了，角色和名字没变。
                # 新旧两份里都只有一个这样的元素时，认它现在的编号；有重名的不认，免得点错
                real = moved_ref(t.refs, now, want)
                if real is None:
                    return None, False
            check()
            info = d.inspect(t.handle, real)
            if info is None:
                return None, True              # 取完页面到问它之间又被重画了：值得再来一次
            info = dict(info)
            info["role"], info["name"] = want
            info["_ref"] = real
            if real != ref:
                info["_by"] = want             # 这个元素会被重画：动手时按角色和名字找
            return info, False

        def run(d, check):
            info, again = once(d, check)
            if info is None and again:
                check()
                info, _ = once(d, check)
            return info
        why = None
        try:
            info = self._agent_call(sid, run, ACTION_TIMEOUT + 5)
        except EmployeeControl:
            raise
        except BrowserError as e:
            info, why = None, str(e) or STALE_TEXT     # 网页卡住、一时读不出来：把原话给模型，不说成"页面已经变了"
        self.agent_epoch(sid, epoch)
        if why is None:
            t.inspect_cache[key] = info                # 一时的错误不记，下次再问
        if info is None:
            t.inspect_why[key] = why or STALE_TEXT
        return info

    def _find_again(self, d, t, want):
        """在专用线程里：重新取一份页面，找 want（角色, 名字）现在的编号。换了页、认不出唯一的一个：None。"""
        if not want:
            return None
        s = d.snapshot(t.handle)
        if s.get("doc") is not None and t.doc is not None:
            if s.get("doc") != t.doc:
                return None
        elif (s.get("url") or "") != t.url:
            return None
        return moved_ref(t.refs, pageview.refs(pageview.parse(s.get("text") or "")), want)

    def inspect_reason(self, sid, ref):
        """inspect 返回 None 的原因（给模型看的一句话）。"""
        t = self.tab(sid)
        if t is None:
            return STALE_TEXT
        return t.inspect_why.get((t.version, ref)) or STALE_TEXT

    def act(self, sid, action, ref, text, accept_dialogs=False, should_stop=None):
        self.agent_epoch(sid)
        t = self.tab(sid)
        if t is None:
            raise BrowserError("还没有打开网页，先用 browser_open 打开一个网址。")

        # 刚才核对元素时发现它被网页重新画过（编号换了）：按它现在的编号做
        seen = t.inspect_cache.get((t.version, ref)) if ref else None
        real = (seen or {}).get("_ref") or ref
        by = (seen or {}).get("_by")
        want = t.refs.get(ref) if ref else None

        def run(d, check):
            try:
                # by 只在需要时才传：测试里的假驱动没有这个参数
                n_new, dialogs, downloads = d.act(t.handle, action, real, text, accept_dialogs, **({"by": by} if by else {}))
            except StaleRef:
                check()
                # 核对完到动手之间网页又把它重画了一遍：这时还什么都没做，按现在的编号再来一次；认不出是哪个就照旧报"页面已经变了"
                again = self._find_again(d, t, want)
                if again is None:
                    raise
                # 风险是按刚才那个元素判的（是不是密码框、是不是表单里的提交）：重画出来的这个要一模一样，才照原来的判定做
                check()
                fresh = d.inspect(t.handle, again)
                if fresh is None or seen is None or any(fresh.get(k) != seen.get(k) for k in SAME_KIND):
                    raise
                check()
                n_new, dialogs, downloads = d.act(t.handle, action, again, text, accept_dialogs,
                                                  **({"by": want} if isinstance(d, PlaywrightDriver) else {}))
            saved = []
            for dl in downloads:
                saved.append(dl)
            check()
            self._snap(d, t)
            return {"new_tabs": n_new, "dialogs": dialogs, "downloads": saved}
        return self._agent_call(sid, run, OPEN_TIMEOUT + 15, should_stop)

    def save_downloads(self, downloads, folder, *, sid=None, with_hash=False):
        """返回下载路径列表。Agent 登记成品时附上每份文件刚下载完的摘要。"""
        if not downloads:
            return []

        def run(d, check):
            out = []
            os.makedirs(folder, exist_ok=True)
            for dl in downloads:
                check()
                name = os.path.basename(getattr(dl, "suggested_filename", "") or "下载的文件") or "下载的文件"
                path = _unique(os.path.join(folder, name))
                if with_hash:
                    out.append(d.save_download(dl, path, with_hash=True))
                else:
                    d.save_download(dl, path)
                    out.append(path)
            return out
        return self._agent_call(sid, run, OPEN_TIMEOUT + 30)

    def screenshot(self, sid):
        self.agent_epoch(sid)
        t = self.tab(sid)
        if t is None:
            raise BrowserError("还没有打开网页，先用 browser_open 打开一个网址。")
        data = self._agent_call(sid, lambda d, check: d.screenshot(t.handle), ACTION_TIMEOUT + 5)
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    # ---- 网页面板（docs/操控电脑.md 第 9 节） ----
    def watch(self, sid):
        """界面开始看这个对话的标签页（每个看的连接调一次，看完调 unwatch）。"""
        with self.lock:
            self.viewers[sid] = self.viewers.get(sid, 0) + 1
            w = self.worker
        if w is not None and not w.stopped:
            w.wake()

    def unwatch(self, sid):
        with self.lock:
            n = self.viewers.get(sid, 0) - 1
            if n > 0:
                self.viewers[sid] = n
            else:
                self.viewers.pop(sid, None)
            worker = self.worker
            tab = self.tabs.get(sid)
        if n == 0 and tab and worker and not worker.stopped:
            def release():
                if not self.viewers.get(sid) and hasattr(self.driver, "cancel_drag"):
                    self.driver.cancel_drag(tab.handle)
            try:
                worker.call(release, ACTION_TIMEOUT)
            except BrowserError:
                pass

    def _frame(self, sid, data, meta, tab=None, size=None, epoch=None):
        with self.lock, self.frame_cv:
            # 切换页面或改尺寸后，旧的 CDP 回调仍可能迟到，不能拿它恢复缓存。
            if tab is not None and (self.tabs.get(sid) is not tab or size != self.sizes.get(sid)
                                    or (epoch is not None and epoch != tab.frame_epoch)):
                return
            self.frame_seq += 1
            self.frames[sid] = {"seq": self.frame_seq, "jpeg": data, "ts": time.time(),
                                "w": meta.get("deviceWidth"), "h": meta.get("deviceHeight")}
            self.frame_cv.notify_all()

    def wait_frame(self, sid, after, timeout):
        """等这个对话比 after 新的一帧；等不到返回 None。"""
        end = time.time() + timeout
        with self.frame_cv:
            while True:
                f = self.frames.get(sid)
                if f is not None and f["seq"] > after:
                    return f
                left = end - time.time()
                if left <= 0:
                    return None
                self.frame_cv.wait(left)

    def _cast_panel(self, driver, tab):
        """仅重连员工打开的面板，不刷新或额外截图。静止网页可能不再发第二帧。"""
        sid = tab.sid
        now = time.monotonic()
        with self.lock:
            if self.tabs.get(sid) is not tab or not self.viewers.get(sid):
                return
            size = self.sizes.get(sid)
            changed = tab.cast_epoch != tab.frame_epoch
            retry = (not changed and sid not in self.frames and tab.first_frame_retry is not None
                     and now >= tab.first_frame_retry)
            if retry:
                tab.frame_epoch += 1
            epoch = tab.frame_epoch
        # 不持有管理器锁调用驱动，取消订阅时也可能收到上一帧。
        if tab.cast_epoch is not None and tab.cast_epoch != epoch:
            driver.uncast(tab.handle)
        if driver.cast(tab.handle, lambda b, m: self._frame(sid, b, m, tab, size, epoch), size):
            tab.cast_epoch = epoch
            if changed:
                tab.first_frame_retry = now + 1.5
            elif retry:
                tab.first_frame_retry = None  # 同一次打开和尺寸下最多重试一次

    def _tick(self):
        """专用线程里、有人在看面板时：给在看的标签页推画面，没人看的停掉；处理事件；网址、标题、弹框变了告诉界面；
        用户自己点出来的下载存到工作区的 下载/ 里。"""
        d = self.driver
        if d is None or not hasattr(d, "cast"):
            return
        with self.lock:
            items = list(self.tabs.items())
            watched = {sid for sid, _ in items if self.viewers.get(sid)}
        for sid, t in items:
            alive = getattr(d, "alive", lambda h: True)(t.handle)
            if not alive:
                self._forget_tab(t)
                continue
            if self.dialogs.get(sid):
                continue  # 原生弹框会阻塞对这个网页的查询；其它标签页仍可使用。
            if hasattr(d, "expire_drag"):
                try:
                    d.expire_drag(t.handle, background=True)
                except BrowserError:
                    pass  # 清理失败留待重试，不能阻塞其他页面或画面刷新。
            if sid in watched:
                t.last_used = time.time()
                try:
                    self._cast_panel(d, t)
                except Exception:
                    pass
            else:
                if t.cast_epoch is not None:
                    with self.lock:
                        t.frame_epoch += 1
                        t.cast_epoch = t.first_frame_retry = None
                try:
                    d.uncast(t.handle)
                except Exception:
                    pass
        try:
            d.pump(PUMP_MS)
        except Exception:
            pass
        if time.time() - self._info_at < 0.4:
            return
        self._info_at = time.time()
        recent = getattr(self, "_user_sid", None) if time.time() - getattr(self, "_user_at", 0) < LATE_PAGE + 1 else None
        for sid, t in items:
            # 在看的，和用户刚操作过的那个（没开着画面也要知道它跳到哪儿了）
            if self.dialogs.get(sid) or (sid not in watched and sid != recent) or not getattr(d, "alive", lambda h: True)(t.handle):
                continue
            try:
                info = d.info(t.handle)
            except Exception:
                continue
            note = ""
            dls = d.take_downloads(t.handle) if hasattr(d, "take_downloads") else []
            if dls:
                note = self._save_user_downloads(d, sid, dls)
            self._publish(sid, dict(info, open=True), note)

    def _publish(self, sid, info, note=""):
        with self.lock:
            # 读标题期间可能刚好弹出确认框。只有实际待答复队列能决定弹框是否还在。
            pending = self.dialogs.get(sid)
            view = {"open": bool(info.get("open")), "url": info.get("url") or "", "title": info.get("title") or "",
                    "dialog": pending[0]["info"] if pending and info.get("open") else None}
            if info.get("frozen"):
                view["frozen"] = True       # 网页卡住了：面板上提示用户点刷新
            if view == self.views.get(sid) and not note:
                return
            self.views[sid] = view
            try:
                self.rt.emit(sid, "browser_view", dict(view, note=note) if note else view, store=False)
            except Exception:
                pass

    def _save_user_downloads(self, d, sid, dls):
        try:
            s = self.rt.store.session(sid)
            ws = self.rt.store.workspace(s["workspace_id"]) if s else None
            folder = os.path.join(ws["path"], "下载") if ws else None
        except Exception:
            folder = None
        if not folder:
            return ""
        saved = []
        os.makedirs(folder, exist_ok=True)
        for dl in dls:
            name = os.path.basename(getattr(dl, "suggested_filename", "") or "下载的文件") or "下载的文件"
            path = _unique(os.path.join(folder, name))
            try:
                d.save_download(dl, path)
                saved.append("下载/" + os.path.basename(path))
            except Exception:
                pass
        return ("下载好了：%s" % "、".join(saved)) if saved else ""

    def has_employee_dialog(self, sid):
        with self.lock:
            return any(p["exclusive"] for p in self.dialogs.get(sid, ()))

    def _show_pending_dialog(self, sid):
        # 同一会话可能刚打开新网页，上一份标题记录还停在已关闭状态。
        self._publish(sid, dict(self.views.get(sid) or {}, open=sid in self.tabs))

    def _user_dialog(self, tab, page, info, user_action, dispatch, loop):
        sid = tab.get("owner")
        with self.lock:
            exclusive = sid in self.handoffs
            if not exclusive and not (user_action and self.viewers.get(sid)):
                return False
            if self.tab(sid) is None:
                return exclusive  # 页面正在关闭，无需替员工回答弹框。
            p = {"info": dict(info, dialog_id=uuid4().hex), "page": page, "dispatch": dispatch,
                 "exclusive": exclusive, "sending": False}
            self.dialogs.setdefault(sid, []).append(p)
            self.commands.notify_all()
            self._show_pending_dialog(sid)
            if not exclusive:
                p["timer"] = loop.call_later(DIALOG_WAIT, self._send_dialog_answer, sid, p, None)
            return True

    def _send_dialog_answer(self, sid, p, answer):
        def allowed():
            with self.lock:
                if p not in self.dialogs.get(sid, ()):
                    return False
                if answer is None and p["exclusive"]:
                    p["sending"] = False
                    return False
                return True

        def finished():
            with self.lock:
                pending = self.dialogs.get(sid, [])
                if p in pending:
                    if p.get("timer"):
                        p["timer"].cancel()
                    pending.remove(p)
                    if not pending:
                        self.dialogs.pop(sid, None)
                    self._show_pending_dialog(sid)

        with self.lock:
            if p["sending"] or not allowed():
                return False
            p["sending"] = True
            p["dispatch"](answer, allowed, finished)
            return True

    def _dialog_page_closed(self, tab, page):
        sid = tab.get("owner")
        with self.lock:
            pending = self.dialogs.get(sid, [])
            if any(p["page"] is page for p in pending):
                for p in pending:
                    if p["page"] is page and p.get("timer"):
                        p["timer"].cancel()
                pending[:] = [p for p in pending if p["page"] is not page]
                if not pending:
                    self.dialogs.pop(sid, None)
                self._show_pending_dialog(sid)

    def view_state(self, sid):
        """面板要显示的：开没开、网址、标题、等用户回答的弹框、浏览器的显示方式。"""
        t = self.tab(sid)
        v = dict(self.views.get(sid) or {})
        if t is None:
            v = {"open": False, "url": "", "title": "", "dialog": None}
        elif not v:
            v = {"open": True, "url": t.url, "title": t.title, "dialog": None}
        with self.lock:
            pending = self.dialogs.get(sid)
            v["dialog"] = pending[0]["info"] if pending else None
        f = self.frames.get(sid)
        v["frame"] = f["seq"] if f else 0
        v["w"], v["h"] = (f.get("w"), f.get("h")) if f else (None, None)     # 网页的宽高（CSS 像素）：滚轮换算用
        view = str(self.cfg.get("browser", "view", default="panel"))
        v["view"] = view if view in ("window", "own") else "panel"
        return v

    def set_size(self, sid, width, height):
        """面板的大小变了（界面量的画面区域，CSS 像素）：网页按这个比例排版，宽至少 1024（再窄很多网站会换成手机版），
        最宽 1920；高按面板的比例。下一次推画面时生效。"""
        w = max(1024, min(1920, int(round(width))))
        h = max(600, min(2000, int(round(w * float(height) / max(1.0, float(width))))))
        with self.lock, self.frame_cv:
            if self.sizes.get(sid) != (w, h):
                self.sizes[sid] = (w, h)
                tab = self.tabs.get(sid)
                if tab is not None:
                    tab.frame_epoch += 1
                self.frames.pop(sid, None)
            wk = self.worker
        if wk is not None and not wk.stopped:
            wk.wake()
        return {"width": w, "height": h}

    def _user_changed(self, t):
        """用户自己在面板里点了、换了页面：Agent 手里那份页面概况作废，下次要先 browser_look。"""
        t.refs, t.snap, t.more = {}, "", []
        t.version += 1
        t.inspect_cache, t.inspect_why = {}, {}
        t.last_used = time.time()

    def user_input(self, sid, kind, **kw):
        t = self.tab(sid)
        if t is None:
            raise BrowserError("这个对话还没有打开网页。")

        def run(d):
            if self.tab(sid) is not t or not getattr(d, "alive", lambda h: True)(t.handle):
                raise BrowserError("这个标签页已经关闭，请重新打开网页。")
            if kind == "dragstart" and not self.viewers.get(sid):
                raise BrowserError("网页面板已关闭，请打开后重新拖动。")
            self._user_at, self._user_sid = time.time(), sid
            moved = d.user_input(t.handle, kind, **kw)
            if moved or kind in ("click", "dblclick", "dragstart", "dragend") or (kind == "key" and kw.get("key") in ("Enter", "Shift+Enter")):
                self._user_changed(t)
            return {"ok": True}
        return self.call(run, ACTION_TIMEOUT + 5 + DIALOG_WAIT)       # 点出了确认框：要等用户在面板里答完

    def user_nav(self, sid, action, url=""):
        if action == "go":
            url = normalize_user_url(url, self.cfg)
            if request_blocked(url, self.cfg, self._own_port()):
                raise BrowserError("这个地址不能在这里打开：%s" % url)

        def run(d):
            t = self.tab(sid)
            if t is None or not getattr(d, "alive", lambda h: True)(t.handle):
                if action != "go":
                    raise BrowserError("这个对话还没有打开网页。")
                t = self._get_or_new(d, sid)
            d.user_nav(t.handle, action, url)
            self._user_changed(t)
            try:
                self._publish(sid, dict(d.info(t.handle), open=True))
            except Exception:
                pass
            return {"ok": True, "url": url}
        r = self.call(run, OPEN_TIMEOUT + 5)
        w = self.worker
        if w is not None:
            w.wake()
        return r

    def answer_dialog(self, sid, accept, text=None, *, dialog_id=None):
        """HTTP 线程只提交员工的选择，原生弹框在浏览器事件循环中作答。"""
        with self.lock:
            pending = self.dialogs.get(sid)
            if not pending or (dialog_id is not None and pending[0]["info"].get("dialog_id") != dialog_id):
                return False
            return self._send_dialog_answer(sid, pending[0], (bool(accept), text))

    def close_tab(self, sid):
        t = self.tab(sid)
        if t is None:
            return
        self._forget_tab(t)
        if self.worker is not None and not self.worker.stopped:
            try:
                self.call(lambda d: d.close_tab(t.handle), 10)
            except Exception:
                pass

    def close(self, timeout=15):
        """关掉浏览器和专用线程（设置页的"关闭浏览器"、程序退出、测试结束）。"""
        with self.lock:
            self.dialogs.clear()
            w, self.worker = self.worker, None
            self.tabs = {}
            self.assess_cache = {}
            self.views = {}
        with self.frame_cv:
            self.frames = {}
            self.frame_cv.notify_all()
        if w is None or w.stopped:
            return

        def shut():
            if self.driver is not None:
                self.driver.close()
                self.driver = None
        try:
            w.call(shut, timeout)
        except Exception:
            pass
        w.stop(timeout)


def normalize_user_url(text, cfg=None):
    """用户在面板地址栏里输的：像网址的补上 https://；不像网址的当成要搜的词（browser.search_url）。"""
    q = (text or "").strip()
    if not q:
        raise BrowserError("地址是空的")
    low = q.lower()
    if low.startswith(("http://", "https://")):
        return q
    if " " not in q and ("." in q or low.startswith("localhost") or ":" in q) and not low.startswith(("javascript:", "file:", "data:")):
        return "https://" + q if not (low.startswith("localhost") or low.split("/")[0].replace(".", "").split(":")[0].isdigit()) else "http://" + q
    from urllib.parse import quote
    tpl = str((cfg.get("browser", "search_url", default="") if cfg else "") or "https://www.baidu.com/s?wd={q}")
    return tpl.replace("{q}", quote(q))


def _unique(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 2
    while os.path.exists("%s(%d)%s" % (base, i, ext)):
        i += 1
    return "%s(%d)%s" % (base, i, ext)


_manager_lock = threading.Lock()


def get(rt):
    with _manager_lock:
        if getattr(rt, "browser", None) is None:
            rt.browser = BrowserManager(rt)
        return rt.browser
