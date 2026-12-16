"""Windows 验收用的一次性窗口。只读写当前进程新建的控件，不操作员工正在使用的软件。"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading


def exercise():
    if sys.platform != "win32":
        raise RuntimeError("Windows required")
    # UIA 供应程序和 PrintWindow 可能阻塞，给测试窗口也设置独立进程与时限。
    proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=50)
    if proc.returncode:
        raise RuntimeError("Window test failed")
    result = json.loads(proc.stdout)
    if not all(result.get(k) is True for k in ("window_only", "screenshot", "type_readback", "invoke", "key")):
        raise RuntimeError("Incomplete window test")
    return result


def _own_window():
    import win32api
    import win32con as wc
    import win32gui as gui
    from PIL import Image
    from agent.native import controls
    from agent.native.win32 import Windows

    ready, invoked = threading.Event(), threading.Event()
    state = {}

    def display():
        module = win32api.GetModuleHandle(None)
        def procedure(hwnd, msg, word, param):
            if msg == wc.WM_COMMAND and (word & 0xffff) == 3102 and (word >> 16) == 0:
                invoked.set()
                return 0
            if msg == wc.WM_DESTROY:
                gui.PostQuitMessage(0)
                return 0
            return gui.DefWindowProc(hwnd, msg, word, param)
        cls = gui.WNDCLASS()
        cls.hInstance = module
        cls.lpszClassName = "CompanyAgentIsolatedCheck_%d" % os.getpid()
        cls.lpfnWndProc = procedure
        cls.hbrBackground = wc.COLOR_WINDOW + 1
        atom = gui.RegisterClass(cls)
        hwnd = gui.CreateWindowEx(0, atom, "CompanyAgent 本地验收", wc.WS_OVERLAPPEDWINDOW,
                                  120, 120, 520, 235, 0, 0, module, None)
        flags = wc.WS_CHILD | wc.WS_VISIBLE | wc.WS_TABSTOP
        edit = gui.CreateWindowEx(wc.WS_EX_CLIENTEDGE, "EDIT", "00123", flags | wc.ES_AUTOHSCROLL,
                                  24, 25, 360, 28, hwnd, 3101, module, None)
        gui.CreateWindowEx(0, "BUTTON", "Check", flags | wc.BS_PUSHBUTTON,
                           24, 76, 120, 40, hwnd, 3102, module, None)
        state.update(hwnd=hwnd, edit=edit)
        gui.ShowWindow(hwnd, wc.SW_SHOW)
        gui.UpdateWindow(hwnd)
        try:
            gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        ready.set()
        gui.PumpMessages()

    ui = threading.Thread(target=display, daemon=True)
    ui.start()
    if not ready.wait(8):
        raise TimeoutError
    try:
        host = Windows()
        # 这里单独构造的验收实例只认识本进程。正式驱动及 worker 均不接受扩展程序名单的请求。
        host.apps = {"fixture": os.path.realpath(sys.executable)}
        host.roots = []
        win = host.window()
        if win["hwnd"] != state["hwnd"] or win["pid"] != os.getpid() or win["app"] != "fixture":
            raise RuntimeError("Wrong foreground")
        def act(op, **kw):
            return controls.execute(host, dict(op=op, window=win, **kw))
        def pick(report, role, name=None):
            matches = [c for c in report["controls"] if c["role"] == role and (not name or c["name"] == name)]
            if len(matches) != 1 or not matches[0]["enabled"]:
                raise RuntimeError("Missing control")
            return matches[0]
        first = act("look", image=True)
        with Image.open(io.BytesIO(base64.b64decode(first["png"], validate=True))) as image:
            image.verify()
        value = "核对 000345"
        act("act", action="type", target=pick(first, "Edit"), text=value)
        editor = pick(act("look"), "Edit")
        if editor["value"] != value or gui.GetWindowText(state["edit"]) != value:
            raise RuntimeError("Readback mismatch")
        gui.SendMessage(state["edit"], wc.EM_SETSEL, len(value), len(value))
        act("act", action="key", target=editor, text="home")
        # 同步向自己的窗口发消息，不读取系统键盘或其他应用。
        for _ in range(40):
            if gui.SendMessage(state["edit"], wc.EM_GETSEL, 0, 0) == 0:
                break
            threading.Event().wait(.05)
        else:
            raise RuntimeError("Caret not at start")
        act("act", action="click", target=pick(act("look"), "Button", "Check"))
        if not invoked.wait(4):
            raise TimeoutError
        return dict(window_only=True, screenshot=True, type_readback=True, invoke=True, key=True)
    finally:
        if gui.IsWindow(state["hwnd"]):
            gui.PostMessage(state["hwnd"], wc.WM_CLOSE, 0, 0)
        ui.join(5)


if __name__ == "__main__":
    if sys.platform != "win32":
        raise SystemExit(2)
    import contextlib
    sys.coinit_flags = 0
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    with contextlib.redirect_stdout(sys.stderr):
        outcome = _own_window()
    sys.stdout.buffer.write(json.dumps(outcome).encode("ascii"))
