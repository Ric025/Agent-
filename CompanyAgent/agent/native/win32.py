"""仅在 Windows 执行进程中导入 Win32、UIA 和 Pillow。所有输入均限定到已核对的窗口。"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import io
import ntpath
import os
import re
import subprocess
import time

from ..tools import ToolError

OFFICE = {"word": "WINWORD.EXE", "excel": "EXCEL.EXE", "powerpoint": "POWERPNT.EXE"}
PACKAGES = {"notepad": ("Microsoft.WindowsNotepad", "Notepad.exe"),
            "calculator": ("Microsoft.WindowsCalculator", "CalculatorApp.exe")}


def trusted(path, known, roots):
    """绝对安装路径或微软系统应用包。不按窗口标题、进程名、PATH 搜索结果认领。"""
    path = ntpath.normcase(ntpath.normpath(path))
    for name, exe in known.items():
        if exe and path == ntpath.normcase(ntpath.normpath(exe)):
            return name
    for root in roots:
        prefix = ntpath.normcase(ntpath.join(root, "WindowsApps", ""))
        if path.startswith(prefix):
            parts = path[len(prefix):].split("\\")
            for name, (pkg, exe) in PACKAGES.items():
                if (len(parts) >= 2 and parts[-1] == exe.lower() and
                        re.fullmatch(re.escape(pkg.lower()) + r"_[0-9.]+_[a-z0-9]+__8wekyb3d8bbwe", parts[0])):
                    return name
    return None


def _installations(roots):
    import win32api
    import winreg
    system = win32api.GetSystemDirectory()
    known = {"notepad": os.path.join(system, "notepad.exe"), "calculator": os.path.join(system, "calc.exe")}
    for app, exe in OFFICE.items():
        candidates = []
        for flag in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths" +
                                    "\\" + exe, 0, winreg.KEY_READ | flag) as key:
                    candidates.append(os.path.expandvars(winreg.QueryValueEx(key, "")[0].strip('"')))
            except OSError:
                pass
        for root in roots:
            for office in ("Microsoft Office\\root\\Office16", "Microsoft Office\\Office16"):
                candidates.append(os.path.join(root, office, exe))
        for candidate in candidates:
            p = os.path.realpath(candidate)
            if (os.path.basename(p).lower() == exe.lower() and os.path.isfile(p) and
                    any(os.path.normcase(p).startswith(os.path.normcase(root + os.sep)) for root in roots)):
                known[app] = p
                break
    return known


def _process(pid):
    """同号窗口句柄和进程号可能被复用，同时核对进程创建时间。"""
    import win32api
    k = C.WinDLL("kernel32", use_last_error=True)
    handle = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        h = W.HANDLE(int(handle))
        buf = C.create_unicode_buffer(32768)
        size = W.DWORD(len(buf))
        stamps = [W.FILETIME() for _ in range(4)]
        if (not k.QueryFullProcessImageNameW(h, 0, buf, C.byref(size))
                or not k.GetProcessTimes(h, *(C.byref(t) for t in stamps))):
            raise ToolError("无法核对窗口所属的程序。")
        created = stamps[0]
        return buf.value, (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        handle.Close()


class Windows:
    def __init__(self):
        import win32gui
        import win32process
        import uiautomation
        self.gui, self.process, self.auto = win32gui, win32process, uiautomation
        self.user = C.WinDLL("user32", use_last_error=True)
        self.roots = sorted({os.path.realpath(os.environ[k])
                             for k in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)") if os.environ.get(k)})
        self.apps = _installations(self.roots)

    def _identity(self, hwnd):
        if not hwnd or not self.gui.IsWindowVisible(hwnd):
            return None
        try:
            _, pid = self.process.GetWindowThreadProcessId(hwnd)
            image, born = _process(pid)
        except Exception:
            return None
        app = trusted(image, self.apps, self.roots)
        if app is None or self.gui.GetClassName(hwnd) in ("#32770", "MsoSplash", "SplashScreenClass"):
            return None
        return {"hwnd": hwnd, "pid": pid, "started": born, "app": app}

    def window(self):
        hwnd = self.gui.GetForegroundWindow()
        current = self._identity(hwnd)
        if not current or self.gui.IsIconic(hwnd) or not self.gui.IsWindowEnabled(hwnd):
            raise ToolError("没有可核实的前台窗口。请确认已登录、桌面未锁定且没有对话框遮挡。")
        return dict(current, title=self.gui.GetWindowText(hwnd))

    def prepare(self, win, client_pid):
        """仅从本应用的批准窗口切回原目标，随后照常再次核实前台。Windows 拒绝时不模拟按键。"""
        foreground, hwnd = self.gui.GetForegroundWindow(), win["hwnd"]
        if not foreground or foreground == hwnd or not client_pid:
            return
        if self.process.GetWindowThreadProcessId(foreground)[1] != client_pid:
            return
        identity = self._identity(hwnd)
        if (identity and dict(identity, title=self.gui.GetWindowText(hwnd)) == win
                and not self.gui.IsIconic(hwnd) and self.gui.IsWindowEnabled(hwnd)
                and self.gui.GetForegroundWindow() == foreground):
            try:
                self.gui.SetForegroundWindow(hwnd)
            except Exception:
                raise ToolError("无法从批准窗口切回原程序。请切回原窗口后重新查看。") from None

    def open(self, app):
        path = self.apps.get(app)
        if not path or not os.path.isfile(path):
            raise ToolError("找不到此程序的本机安装。请检查桌面版 Office 或 Windows 可选组件。")
        front = self._identity(self.gui.GetForegroundWindow())
        if front and front["app"] == app:
            return self.window()
        found = []

        def collect(hwnd, _):
            item = self._identity(hwnd)
            if item and item["app"] == app and not self.gui.GetWindow(hwnd, 4):  # GW_OWNER
                found.append(hwnd)
            return True

        self.gui.EnumWindows(collect, None)
        if len(found) > 1:
            raise ToolError("该程序有多个窗口。请将目标窗口切到前台再选择，不能按标题猜测。")
        if found:
            hwnd = found[0]
            if self.gui.IsIconic(hwnd):
                self.gui.ShowWindow(hwnd, 9)  # SW_RESTORE
            try:
                self.gui.SetForegroundWindow(hwnd)
            except Exception:
                raise ToolError("Windows 未允许切换焦点。请把目标窗口切到前台后重试。") from None
        else:
            subprocess.Popen([path], shell=False, cwd=os.path.dirname(path), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                active = self.window()
                if active["app"] == app and (not found or active["hwnd"] == found[0]):
                    return active
            except ToolError:
                pass
            time.sleep(0.15)
        raise ToolError("未核实目标程序已在前台。请检查窗口和弹框，不要重复启动。")

    def root(self, hwnd):
        return self.auto.ControlFromHandle(hwnd)

    def pattern(self, c, name):
        return c.GetPattern(getattr(self.auto.PatternId, name + "Pattern"))

    def _handle(self, c, window):
        h = c.NativeWindowHandle
        if (not h or self.window() != window or self.process.GetWindowThreadProcessId(h)[1] != window["pid"]
                or (h != window["hwnd"] and not self.gui.IsChild(window["hwnd"], h))):
            raise ToolError("焦点或控件句柄无法确认，未发送输入。")
        return h

    def key(self, c, virtual_key, window):
        self._handle(c, window)
        if not c.SetFocus():
            raise ToolError("控件不接受焦点，未发送按键。")
        h = self._handle(c, window)
        # 发往单一 HWND，绝不向全局键盘队列或剪贴板注入。
        try:
            self.gui.PostMessage(h, 0x100, virtual_key, 1)          # WM_KEYDOWN
        except Exception as exc:
            raise ToolError("按键消息未能发送，已停止。请复查窗口。") from exc
        try:
            self.gui.PostMessage(h, 0x101, virtual_key, -1073741823)  # WM_KEYUP
        except Exception:
            # 松开消息入队失败时只补发一次松开。不能重新聚焦、重复按下或发往新的句柄。
            try:
                if self._handle(c, window) != h:
                    raise ToolError("控件已变化。")
                self.gui.PostMessage(h, 0x101, virtual_key, -1073741823)
            except Exception as exc:
                raise ToolError("按键已发出，松开消息未确认。请检查原窗口，不要重复按键。") from exc

    def edit(self, c, text, window):
        h = self._handle(c, window)
        if not re.fullmatch(r"edit|richedit[a-z0-9_.]*", self.gui.GetClassName(h), re.I):
            raise ToolError("没有可安全写入的记事本编辑控件。")
        out = C.c_size_t()
        # 只对本地记事本的真实编辑控件使用 WM_SETTEXT，结果还会从 UIA 重新读取。
        ok = self.user.SendMessageTimeoutW(W.HWND(h), 0x000C, 0, W.LPCWSTR(text), 0x0002, 2000, C.byref(out))
        return bool(ok and out.value)

    def image(self, hwnd):
        """PrintWindow 只要求目标程序绘制自己，失败时不截整屏，也不从桌面矩形裁切。"""
        import struct
        from PIL import Image
        left, top, right, bottom = self.gui.GetWindowRect(hwnd)
        w, h = right - left, bottom - top
        if not (0 < w <= 8192 and 0 < h <= 8192 and w * h <= 16_000_000):
            return None
        # 明确声明指针宽度，不让 ctypes 将 64 位 HDC/HBITMAP 截为 32 位。
        gdi = C.WinDLL("gdi32", use_last_error=True)
        gdi.CreateCompatibleDC.argtypes, gdi.CreateCompatibleDC.restype = [W.HDC], W.HDC
        gdi.CreateDIBSection.argtypes = [W.HDC, C.c_void_p, W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD]
        gdi.CreateDIBSection.restype = W.HANDLE
        gdi.SelectObject.argtypes, gdi.SelectObject.restype = [W.HDC, W.HANDLE], W.HANDLE
        gdi.DeleteDC.argtypes, gdi.DeleteObject.argtypes = [W.HDC], [W.HANDLE]
        self.user.PrintWindow.argtypes = [W.HWND, W.HDC, W.UINT]
        # 32 位 BI_RGB，负高度表示顶行在前。没有从屏幕 BitBlt 的回退路径。
        header = struct.pack("<IiiHH6I", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        dc = self.gui.GetWindowDC(hwnd)
        if not dc:
            return None
        dst = bmp = prev = None
        try:
            dst = gdi.CreateCompatibleDC(dc)
            if not dst:
                return None
            pixels = C.c_void_p()
            bmp = gdi.CreateDIBSection(dc, header, 0, C.byref(pixels), None, 0)
            if not bmp or not pixels.value:
                return None
            prev = gdi.SelectObject(dst, bmp)
            if not prev or not self.user.PrintWindow(hwnd, dst, 2) or not gdi.GdiFlush():
                return None
            im = Image.frombytes("RGB", (w, h), C.string_at(pixels, w * h * 4), "raw", "BGRX")
            if all(a == b for a, b in im.getextrema()):
                return None
            im.thumbnail((1920, 1440))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()
        finally:
            if prev:
                gdi.SelectObject(dst, prev)
            if bmp:
                gdi.DeleteObject(bmp)
            if dst:
                gdi.DeleteDC(dst)
            self.gui.ReleaseDC(hwnd, dc)
