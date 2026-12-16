#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""钩子例子：做完了、或者有事等你处理的时候，在电脑上弹一条通知。

时机：一轮做完（task_end）、等你处理（needs_you）。各加一条，命令都是：
    macOS / Linux：  "$CA_PYTHON" "$CA_APP_DIR/examples/hooks/notify.py"
    Windows：        "%CA_PYTHON%" "%CA_APP_DIR%\\examples\\hooks\\notify.py"

通知里只有对话标题和一句状态，不带回答的内容。
"""
import json
import os
import platform
import shutil
import subprocess
import sys

NEEDS = {"approval": "有一步等你批准", "question": "有个问题等你回答", "paused": "停下来了，等你看一眼"}
ENDS = {"done": "做完了", "failed": "没做成", "cancelled": "已取消"}


def text_for(d):
    title = str(d.get("session_title") or "Agent")[:60]
    if d.get("event") == "needs_you":
        return title, NEEDS.get(d.get("kind"), "等你处理")
    if d.get("event") == "task_end":
        body = ENDS.get(d.get("status"), "结束了")
        if d.get("status") == "failed" and d.get("reason"):
            body += "：" + str(d["reason"])[:80]
        return title, body
    return title, "有新动静"


def notify(title, body):
    """文字只当参数、环境变量传，不拼进脚本里。"""
    system = platform.system()
    if system == "Darwin":
        script = ["-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run"]
        return subprocess.call(["osascript"] + script + [title, body], timeout=10)
    if system == "Windows":
        ps = ("Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
              "$n = New-Object System.Windows.Forms.NotifyIcon; $n.Icon = [System.Drawing.SystemIcons]::Information; "
              "$n.Visible = $true; $n.ShowBalloonTip(8000, $env:CA_NOTIFY_TITLE, $env:CA_NOTIFY_BODY, 'Info'); "
              "Start-Sleep -Seconds 9; $n.Dispose()")
        env = dict(os.environ, CA_NOTIFY_TITLE=title, CA_NOTIFY_BODY=body)
        return subprocess.call(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], env=env, timeout=20)
    if shutil.which("notify-send"):
        return subprocess.call(["notify-send", title, body], timeout=10)
    print("这台电脑上没有找到发通知的工具（notify-send）。")
    return 0


def main():
    try:
        d = json.load(sys.stdin)
    except Exception:
        d = {}
    title, body = text_for(d if isinstance(d, dict) else {})
    try:
        notify(title, body)
    except Exception as e:           # 通知发不出去不算事，别让它在记录里一直报错
        print("通知没有发出去：%s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
