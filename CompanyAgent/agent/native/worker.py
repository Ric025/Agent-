"""一次请求一个短进程。-I 启动，只从随程序部署的包及本机依赖加载。"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.tools import ToolError


def dispatch(req):
    if sys.platform != "win32":
        raise ToolError("Windows 桌面组件只能在 Windows 的交互登录会话中运行。")
    if req.get("op") == "office":
        sys.coinit_flags = 2  # STA
        from agent.native.office import automate
        return automate(req["job"])
    if req.get("op") not in ("open", "look", "act"):
        raise ToolError("没有这个桌面操作。")
    sys.coinit_flags = 0  # MTA。与客户端窗口线程及 Office 的 STA 分开。
    from agent.native import controls
    from agent.native.win32 import Windows
    return controls.execute(Windows(), req)


def main():
    request = {}
    try:
        request = json.loads(sys.stdin.buffer.read(2_000_001))
        with contextlib.redirect_stdout(sys.stderr):
            output = dispatch(request)
    except ToolError as exc:
        output = {"error": str(exc)}
    except ImportError:
        output = {"error": "Windows 原生组件未装好。请运行安装检查，确认 pywin32、uiautomation 和 Pillow 可用。"}
    except Exception as exc:
        # 不把异常中的正文、路径或 Office 帐户信息返回给模型。
        phase = "Office" if request.get("op") == "office" else "桌面"
        output = {"error": "%s 未能确认操作结果（%s）。检查程序是否安装、窗口是否在前台、有无弹窗，不要重复提交。"
                           % (phase, type(exc).__name__)}
    sys.stdout.buffer.write(json.dumps(output, ensure_ascii=True, allow_nan=False).encode("ascii"))


if __name__ == "__main__":
    main()
