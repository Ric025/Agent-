"""在真的 Windows 上核对成品卡片上的"打开"（版本 40，agent/sysopen.py）。

单元测试里起系统程序的那一下是换掉的，核对的只是交给系统的参数。这里真的交给 Windows：
1. open_file 一个文本文件（名字和文件夹都带中文）：应当多出一个记事本，窗口标题里有这个文件名。
2. reveal 同一个文件：应当多出一个资源管理器窗口，开的是它所在的文件夹。
3. 交给系统打不开的东西（不存在的文件）：应当得到一句人话（OpenError），不是一串报错。

python probe\\open_system.py [--strict]
"""
import os
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "CompanyAgent"))

from agent import sysopen          # noqa: E402


def ps(script, timeout=60):
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + script],
                       capture_output=True, timeout=timeout)
    return r.stdout.decode("utf-8", "replace")


def notepads():
    """[(进程号, 窗口标题)]"""
    out = ps("Get-Process notepad -ErrorAction SilentlyContinue | ForEach-Object { \"$($_.Id)`t$($_.MainWindowTitle)\" }")
    rows = []
    for line in out.splitlines():
        if "\t" in line:
            pid, title = line.split("\t", 1)
            rows.append((pid.strip(), title.strip()))
        elif line.strip().isdigit():
            rows.append((line.strip(), ""))
    return rows


def folders():
    """资源管理器现在开着的文件夹（解码以后的路径）。"""
    out = ps("(New-Object -ComObject Shell.Application).Windows() | ForEach-Object { $_.LocationURL }")
    return [unquote(line.strip()).replace("file:///", "").replace("/", "\\") for line in out.splitlines() if line.strip()]


def wait(pred, seconds=30.0, step=0.5):
    end = time.time() + seconds
    while time.time() < end:
        got = pred()
        if got:
            return got
        time.sleep(step)
    return pred()


def main():
    strict = "--strict" in sys.argv
    if sys.platform != "win32":
        print("只在 Windows 上有意义，跳过。")
        return 0
    base = tempfile.mkdtemp(prefix="ca_open_")
    folder = os.path.join(base, "成品")
    os.makedirs(folder)
    path = os.path.join(folder, "本周汇总.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("本周销售汇总\n")
    ok = True

    def check(name, passed, detail=""):
        nonlocal ok
        ok = ok and bool(passed)
        print("[%s] %s%s" % ("通过" if passed else "没过", name, ("：" + str(detail)) if detail else ""))

    print("文件：", path)
    print("会直接打开的类型：.txt", sysopen.can_open(path), "；.bat", sysopen.can_open("a.bat"), "；.xlsm", sysopen.can_open("a.xlsm"))

    # 1. 用默认程序打开
    before = {pid for pid, _ in notepads()}
    try:
        sysopen.open_file(path)
        raised = ""
    except Exception as e:                     # noqa: BLE001
        raised = "%s: %s" % (type(e).__name__, e)
    check("open_file 没有报错", not raised, raised)
    new = wait(lambda: [row for row in notepads() if row[0] not in before])
    check("多出一个记事本", bool(new), new or notepads())
    titled = wait(lambda: [row for row in notepads() if row[0] not in before and "本周汇总" in row[1]], 20)
    check("记事本的标题里有这个文件名", bool(titled), titled or notepads())

    # 2. 在文件夹里指出来
    try:
        sysopen.reveal(path)
        raised = ""
    except Exception as e:                     # noqa: BLE001
        raised = "%s: %s" % (type(e).__name__, e)
    check("reveal 没有报错", not raised, raised)
    want = os.path.normcase(os.path.realpath(folder))
    shown = wait(lambda: [p for p in folders() if os.path.normcase(os.path.realpath(p)) == want], 40)
    check("资源管理器开的是它所在的文件夹", bool(shown), shown or folders())

    # 3. 打不开的时候说人话
    try:
        sysopen.open_file(os.path.join(folder, "没有这个文件.txt"))
        said = "没有报错"
    except sysopen.OpenError as e:
        said = str(e)
    except Exception as e:                     # noqa: BLE001
        said = "%s: %s" % (type(e).__name__, e)
    check("不存在的文件：得到一句人话", said.startswith("没能打开"), said)

    # 收拾：只关这次多出来的记事本和这个文件夹的窗口
    for pid, _ in notepads():
        if pid not in before:
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True)
    ps("(New-Object -ComObject Shell.Application).Windows() | Where-Object { $_.LocationURL -like '*ca_open_*' } | ForEach-Object { $_.Quit() }")
    print("结论：", "全部通过" if ok else "有没过的")
    return 0 if ok or not strict else 1


if __name__ == "__main__":
    sys.exit(main())
