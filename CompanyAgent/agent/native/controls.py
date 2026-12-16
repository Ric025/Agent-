"""针对单个已核实窗口的 UI Automation 控件树。没有按屏幕坐标盲点的回退。"""
from __future__ import annotations

import base64
import hashlib
import json
import re

from . import KEYS, STALE
from ..tools import ToolError

_PRIVATE = re.compile(r"密码|验证码|校验码|口令|密钥|助记词|安全码|动态码|pass(?:word|code)|one.time.code|"
                      r"verification.code|secret|api[ _-]?key|\b(?:otp|pin|cvv|cvc)\b", re.I)
MAX_CONTROLS = 240
MAX_VISITS = 600
MAX_DEPTH = 20


def private_title(win):
    return bool(_PRIVATE.search(win.get("title") or ""))


def _check(host, window):
    if host.window() != window:
        raise ToolError("目标窗口、进程或标题已改变。请重新选择目标，避免误操作其他窗口。")


def _value(host, c, role):
    if role in ("Edit", "Document", "ComboBox", "Spinner"):
        vp = host.pattern(c, "Value")
        if vp:
            return str(vp.Value or "")[:8194]
        if role in ("Edit", "Document"):
            tp = host.pattern(c, "Text")
            if tp:
                return str(tp.DocumentRange.GetText(8194) or "")
    return ""


def _item(host, c, window):
    """先检查保密标志，再访问名称、正文和子控件。对新旧快照比较身份、位置和内容。"""
    if c.ProcessId != window["pid"]:
        return None, "foreign"
    if c.IsPassword:
        return None, "private"
    if c.IsOffscreen:
        return None, False
    name, aid = c.Name or "", c.AutomationId or ""
    if _PRIVATE.search(name + " " + aid):
        return None, "private"
    role = re.sub("Control$", "", c.ControlTypeName)
    value = _value(host, c, role)
    rid = c.GetRuntimeId()
    rect = c.BoundingRectangle
    basis = (list(rid or []), aid, c.ClassName, role, name, value, rect.left, rect.top, rect.right, rect.bottom)
    code = hashlib.sha256(json.dumps(basis, ensure_ascii=True).encode()).hexdigest()[:32] if rid else ""
    return {"id": code, "role": role, "name": name[:180], "value": value[:260],
            "enabled": bool(c.IsEnabled and rid), "long_value": len(value) > 8192}, False


def _observe(host, win):
    report = {"window": win, "controls": [], "masked": False, "truncated": False}
    if private_title(win):
        return dict(report, masked=True, protected=True), {}
    items = {}
    count = 0

    def walk(c, level):
        nonlocal count
        while c is not None and not report.get("protected"):
            if count >= MAX_VISITS or len(report["controls"]) >= MAX_CONTROLS:
                report["truncated"] = True
                return
            count += 1
            try:
                item, masked = _item(host, c, win)
                if masked:
                    report["masked"] = True
                    if masked == "private":
                        # 提示文字常与实际输入框分离，甚至排在输入框后面。撤回同一视图的旧编号与文本。
                        report["protected"] = True
                        report["controls"].clear()
                        items.clear()
                        return
                if item and (item["name"] or item["value"] or item["role"] not in ("Window", "Pane", "Group", "Custom")):
                    key = item["id"]
                    items[key] = c if key not in items else None
                    report["controls"].append(item)
                if not masked:
                    child = c.GetFirstChildControl()
                    if child is not None and level < MAX_DEPTH:
                        walk(child, level + 1)
                    elif child is not None:
                        report["truncated"] = True
                if level == 0 or report.get("protected"):
                    return   # 绝不遍历其他顶层窗口
                c = c.GetNextSiblingControl()
            except Exception:
                report["truncated"] = True
                return

    root = host.root(win["hwnd"])
    if root is None:
        raise ToolError("找不到窗口控件。")
    walk(root, 0)
    _check(host, win)
    return report, items


def _click(host, win, c):
    for pattern, verb in (("Invoke", "Invoke"), ("Toggle", "Toggle"), ("SelectionItem", "Select"),
                          ("ExpandCollapse", "Expand")):
        action = host.pattern(c, pattern)
        if action:
            _check(host, win)
            if not getattr(action, verb)():
                raise ToolError("操作没有获得确认，请重新查看界面。")
            return
    _check(host, win)
    if c.ControlTypeName == "EditControl" and c.SetFocus():
        return
    raise ToolError("控件不支持安全点击。已略过，没有向屏幕发送鼠标点击。")


def _dispatch(host, win, c, target, action, text):
    if not c or not target.get("enabled") or _item(host, c, win)[0] != target:
        raise ToolError(STALE)
    _check(host, win)
    if action == "click":
        _click(host, win, c)
    elif action == "type":
        if target.get("long_value"):
            raise ToolError("控件原文过长，无法完整核对。已阻止整体替换。")
        if "\0" in text or not 0 < len(text) <= 8192:
            raise ToolError("文字过长或含无效字符。")
        vp = host.pattern(c, "Value")
        if vp and not vp.IsReadOnly:
            _check(host, win)
            ok = vp.SetValue(text)
        elif not vp and target["role"] in ("Edit", "Document") and win["app"] == "notepad":
            ok = host.edit(c, text, win)
        else:
            raise ToolError("该控件不允许替换文字。")
        after = host.window()
        if after != win and not (win["app"] == "notepad" and dict(after, title=win["title"]) == win):
            raise ToolError("写入后窗口已切换，请核对原窗口，禁止重复输入。")
        current = _value(host, c, target["role"]).replace("\r\n", "\n").rstrip("\r")
        if not ok or current != text.replace("\r\n", "\n"):
            raise ToolError("控件未能核实全部文字，禁止直接重复输入。")
        _check(host, after)
        return {"message": "已从同一控件读回并核实文字。", "window": after}
    elif action == "key" and text.lower() in KEYS:
        host.key(c, KEYS[text.lower()], win)
    elif action == "scroll" and text.lower() in ("up", "down"):
        scroll = host.pattern(c, "Scroll")
        _check(host, win)
        # UIA ScrollAmount 的水平 NoAmount、垂直 LargeDecrement / LargeIncrement。
        if not scroll or not scroll.Scroll(2, 0 if text.lower() == "up" else 3):
            raise ToolError("窗口控件无法按指定方向滚动。")
    else:
        raise ToolError("不允许的桌面动作或按键。")
    return {"message": "已将操作送到指定控件，请核对更新后的界面。"}


def execute(host, req):
    if req["op"] == "open":
        return {"window": host.open(req["app"])}
    win = req["window"]
    if req.get("client_pid"):
        host.prepare(win, req["client_pid"])
    _check(host, win)
    report, items = _observe(host, win)
    if req["op"] == "look":
        if req.get("image") and not (report["masked"] or report["truncated"]):
            png = host.image(win["hwnd"])
            _check(host, win)
            if png:
                # 前台句柄、进程和标题都不变时，弹出的表单仍可能改变。不能把旧树配上新画面。
                latest, _ = _observe(host, win)
                if latest != report:
                    return latest
                report["png"] = base64.b64encode(png).decode()
        return report
    if req["op"] != "act":
        raise ToolError("不支持的桌面请求。")
    target = req["target"]
    return _dispatch(host, win, items.get(target["id"]), target, req["action"], req.get("text", ""))
