"""Windows 桌面驱动。主进程只保留当前窗口的引用，UIA 和 Office 对象不跨线程、进程或任务传递。"""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading

from .. import browser, cancellation
from ..desktop import Driver
from ..tools import ToolError

APPS = {"word": "word", "excel": "excel", "powerpoint": "powerpoint", "notepad": "notepad",
        "calculator": "calculator", "记事本": "notepad", "计算器": "calculator"}
KEYS = {"tab": 9, "enter": 13, "escape": 27, "left": 37, "right": 39, "up": 38, "down": 40,
        "home": 36, "end": 35, "pageup": 33, "pagedown": 34}
GATE = threading.Lock()
RESELECT = "当前任务没有有效的桌面窗口。请用 desktop_open 重新选定程序，再读取当前状态。"
STALE = "控件引用已失效。请用 desktop_look 查看原窗口，按最新的控件编号操作。"


def _worker(request, stop):
    """静态入口，数据走匿名管道。不接受命令行、脚本、宏或任意可执行文件路径。"""
    if sys.platform != "win32":
        raise ToolError("仅支持 Windows。")
    data = json.dumps(request, ensure_ascii=False, allow_nan=False).encode()
    if len(data) > 2_000_000:
        raise ToolError("单次操作内容过长，请分批处理。")
    worker = Path(__file__).with_name("worker.py").resolve()
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", str(worker)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            cwd=str(worker.parent), creationflags=subprocess.CREATE_NO_WINDOW)
    # 仅关本次启动的短进程，不按进程名结束 Office、员工的应用或系统服务。
    # 这个短进程自己启动的那个专用 Office 实例和它绑在一起（office._Owned），它一结束那个实例跟着结束。
    try:
        raw, _ = cancellation.communicate(proc, data, 120 if request["op"] == "office" else 25, stop)
    except (cancellation.Cancelled, subprocess.TimeoutExpired, OSError):
        raise ToolError("桌面操作中断或超时，结果未知。请先查看当前状态，禁止盲目重做。") from None
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.communicate(timeout=2)
    try:
        result = json.loads(raw) if not proc.returncode and len(raw) <= 16_000_000 else None
    except (UnicodeError, ValueError):
        result = None
    if not isinstance(result, dict):
        raise ToolError("未收到桌面执行进程的有效回执，结果未知。请先核实，不要重复操作。")
    if result.get("error"):
        raise ToolError(str(result["error"])[:350])
    return result


def stopped(ctx):
    if ctx.rt.closing or not ctx.cfg.get("desktop", "enabled", default=True):
        return True
    try:
        # 交接请求先撤销本轮控制权，然后等待已发出的操作退出。不要等满执行进程的超时。
        browser.get(ctx.rt).agent_epoch(None)
    except browser.EmployeeControl:
        return True
    # 接管方可能正持有 rt.cv 等待原生操作结束，不在原生调用中反向申请该锁。
    live = ctx.rt.lives.get(ctx.sid)
    return bool(live and (live.pause or live.cancel))


def _label(value, limit=120):
    return re.sub(r"\s+", " ", str(value or "")).replace("[", "［").replace("]", "］")[:limit]


class WindowsDriver(Driver):
    name = "windows-uia"
    platforms = ("win32",)
    office = True
    structured = True

    def __init__(self, transport=None):
        self.send = transport or _worker
        self._custom = transport is not None
        self.owner, self.window, self.refs = None, None, {}

    def available(self):
        if not self._custom:
            for name in ("uiautomation", "comtypes", "win32com", "win32gui", "PIL"):
                if importlib.util.find_spec(name) is None:
                    return False, "缺少 Windows 组件 " + name
        return True, ""

    def supports_office(self, app):
        """只查询桌面版应用的 COM 注册，不创建实例、读取文档或触发首次启动。"""
        if self._custom:
            return self.office
        if sys.platform != "win32" or app not in ("word", "excel"):
            return False
        import winreg
        from .office import APPS as PROGIDS
        for flag in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, PROGIDS[app] + r"\CLSID",
                                    0, winreg.KEY_READ | flag) as key:
                    if winreg.QueryValueEx(key, "")[0]:
                        return True
            except OSError:
                pass
        return False

    def preview(self, ctx, ref):
        """批准页只用本任务的上次观察。展示批准卡本身不触发新的网页或桌面调用。"""
        owner, window, item = self.owner, self.window, self.refs.get(ref)
        if not owner or not window or not item or owner[:2] != (ctx.rt.handoff_epoch, ctx.sid):
            return ""
        try:
            browser.get(ctx.rt).agent_epoch(None, owner[2])
        except browser.EmployeeControl:
            return ""
        return " · ".join(filter(None, (_label(window["app"]), _label(window["title"]),
                                        _label(item.get("role")), _label(item.get("name")))))

    @contextlib.contextmanager
    def session(self, ctx):
        # 权限和控制权在排队前后分别检查。等待锁期间不占用原生操作计数。
        if ctx.is_sub or stopped(ctx):
            raise ToolError("桌面操作已关闭或任务已停止。")
        while not GATE.acquire(timeout=0.15):
            if stopped(ctx):
                raise ToolError("任务已停止。")
        try:
            epoch = browser.get(ctx.rt).agent_epoch(None)
            yield _Bound(self, ctx, (ctx.rt.handoff_epoch, ctx.sid, epoch))
        finally:
            GATE.release()


class _Bound:
    structured = True

    def __init__(self, driver, ctx, owner):
        self.driver, self.ctx, self.owner = driver, ctx, owner

    def _request(self, op, **fields):
        if stopped(self.ctx):
            raise ToolError("任务已停止。")
        browser.get(self.ctx.rt).agent_epoch(None, self.owner[2])
        if op in ("look", "act") and not self.driver._custom:
            from .. import appwin
            fields["client_pid"] = appwin.window_pid(self.ctx.cfg.home)
        return self.driver.send({"op": op, **fields}, lambda: stopped(self.ctx))

    def open_app(self, name):
        key = re.sub(r"^(?:microsoft +|微软 *)", "", name.strip().lower())
        app = APPS.get(key)
        if not app:
            raise ToolError("只接受 Word、Excel、PowerPoint、记事本或计算器的名称，不接受路径、命令或参数。")
        d = self.driver
        d.owner, d.window, d.refs = None, None, {}
        reply = self._request("open", app=app)
        win = reply.get("window") or {}
        if win.get("app") != app or not all(win.get(k) for k in ("hwnd", "pid", "started")):
            raise ToolError("没有确认目标程序的前台窗口。")
        d.window, d.owner = win, self.owner
        return "已核对目标窗口。"

    def _window(self):
        if self.driver.owner != self.owner or not self.driver.window:
            raise ToolError(RESELECT)
        return self.driver.window

    def look(self, image=False):
        from .controls import private_title
        window = self._window()
        d = self.driver
        d.refs = {}
        reply = ({"window": window, "protected": True} if private_title(window)
                 else self._request("look", window=window, image=bool(image)))
        if reply.get("window") != window:
            raise ToolError("窗口已切换。" + RESELECT)
        if reply.get("protected"):
            return {"app": window["app"], "title": "受保护的窗口", "image": None,
                    "text": "界面含受保护的输入区域。已隐藏控件和标题，未提供截图。请让员工手动处理后再查看。"}
        lines, img = [], None
        batch = secrets.token_hex(3)
        for n, item in enumerate(reply.get("controls") or [], 1):
            if item.get("password"):
                reply["masked"] = True
                continue
            info = " ".join(_label(item.get(k)) for k in ("role", "name", "value")).strip()
            ref = "u%sx%d" % (batch, n)
            if item.get("enabled") and item.get("id"):
                d.refs[ref] = item
                lines.append("[%s] %s" % (ref, info))
            else:
                lines.append("（只读）" + info)
        if reply.get("truncated"):
            lines.append("只列出可见控件的一部分。")
        if image and not (reply.get("masked") or reply.get("truncated")) and reply.get("png"):
            img = base64.b64decode(reply["png"], validate=True)
        if image and not img:
            lines.append("未截图。界面已变化、含受保护区域、未遍历完整或窗口不支持单独捕获。")
        return {"app": window["app"], "title": _label(window["title"]), "text": "\n".join(lines),
                "image": img}

    def do(self, action, target, text):
        window = self._window()
        item = self.driver.refs.get(target)
        if not item:
            raise ToolError(STALE)
        if action not in ("click", "type", "scroll", "key"):
            raise ToolError("不支持的桌面动作。")
        if action == "key" and (text or "").lower() not in KEYS:
            raise ToolError("仅允许单个导航键、Enter 和 Escape。")
        if action == "scroll" and (text or "").lower() not in ("up", "down"):
            raise ToolError("滚动方向只能是 up 或 down。")
        if action == "type" and (not text or "\0" in text or len(text) > 8192):
            raise ToolError("请输入 1 至 8192 个有效字符。")
        # 即使响应丢失，原引用也不再有效。防止重试上一步点击或发送。
        self.driver.refs = {}
        result = self._request("act", window=window, target=item, action=action, text=text or "")
        if result.get("window") and dict(result["window"], title=window["title"]) == window:
            self.driver.window = result["window"]
        return result["message"]

    def office_call(self, job):
        return self._request("office", job=job)
