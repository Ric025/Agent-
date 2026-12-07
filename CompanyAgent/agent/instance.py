"""同一个数据目录只跑一个本程序；浏览器资料目录被上一次留下的进程占着时先清掉。

背景（docs/操控电脑.md 9.9）：无界面的 Chrome 发现资料目录里已经有一个活着的 Chrome，不会像有界面时那样
"在已有窗口里打开"，而是直接退出，报 Failed to create .../SingletonLock: File exists。出现这种情况有两个来源：
  1. 程序又启动了一次，上一次的还开着（两个程序抢同一个资料目录，也抢同一个账本）；
  2. 上一次的程序没有正常退出（关了终端窗口、被强行结束），它起的 Chrome 成了没人管的孤儿进程。
所以分两层：启动时让上一次的程序先退出（replace_previous）；起浏览器前把占着资料目录的孤儿进程结束、
把留下的锁文件删掉（release_profile）。做法参考了 PinchTab 的 profile_lock、browser-use 的 SingletonLock 重试。
"""
from __future__ import annotations
import json, os, signal, subprocess, sys, time

INSTANCE_FILE = "instance.json"
OWNER_FILE = ".ca-owner"
LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")
LOCK_WORDS = ("singletonlock", "processsingleton", "profile appears to be in use", "profile is already in use",
              "user data directory is already in use")
WINDOWS = os.name == "nt"


class InUse(Exception):
    """资料目录正被另一个还在运行的本程序用着。"""


# ---------------- 进程 ----------------

def alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if WINDOWS:        # Windows 上 os.kill(pid, 0) 不是"看一眼"，不能用
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return bool(ok) and code.value == 259                            # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return not _zombie(pid)


def _zombie(pid):
    """已经退出、只是父进程还没收走的进程不算活着。"""
    try:
        with open("/proc/%d/stat" % pid, encoding="utf-8", errors="replace") as f:
            return f.read().rsplit(")", 1)[-1].split()[0] == "Z"
    except (OSError, IndexError):
        pass
    if os.path.isdir("/proc/%d" % os.getpid()):       # 有 /proc 而读不到：进程没了
        return True
    return _run(["ps", "-o", "stat=", "-p", str(pid)], 4).strip().startswith("Z")


PS_UTF8 = "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; "      # 放在 powershell 命令的最前面


def ps_env():
    """调用 Windows 自带的 powershell（5.1）时用的环境变量：去掉 PSModulePath。
    从 PowerShell 7 的窗口里启动本程序时，这个变量指向的是 7 的模块目录，自带的 5.1 拿着它连自己的基本命令
    （Get-CimInstance、Get-AuthenticodeSignature）都加载不了。去掉之后它用自己默认的位置。只影响这一次调用。"""
    return {k: v for k, v in os.environ.items() if k.lower() != "psmodulepath"}


def _run(cmd, timeout=8):
    try:
        kw = {"env": ps_env()} if WINDOWS and os.path.basename(str(cmd[0])).lower().startswith("powershell") else {}
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, **kw)
        return r.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def processes():
    """[(pid, 命令行)]。拿不到时返回空列表（那就只按锁文件判断）。"""
    out = []
    if WINDOWS:
        # 输出按 UTF-8：不设的话是系统的旧编码，路径里有中文（比如用户名是中文）时命令行读出来是乱的，认不出资料目录
        text = _run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
                     "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"], 15)
        sep = "\t"
    else:
        text = _run(["ps", "-axww", "-o", "pid=,stat=,command="])
        for line in text.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and not parts[1].startswith("Z"):
                out.append((int(parts[0]), parts[2].strip()))
        return out
    for line in text.splitlines():
        parts = line.strip().split(sep, 1)
        if len(parts) == 2 and parts[0].strip().isdigit():
            out.append((int(parts[0]), parts[1].strip()))
    return out


def command_of(pid, procs=None):
    for p, c in (procs if procs is not None else processes()):
        if p == pid:
            return c
    return ""


def is_agent(cmd):
    """是不是本程序（python -m agent …）。"""
    low = (cmd or "").lower().replace("\\", "/")
    return "python" in low and (" -m agent" in low or "/agent/__main__" in low or "serve_demo" in low)


def stop_pid(pid, wait=3.0, hard=True):
    """请它退出；等 wait 秒还在就强行结束。返回它是不是已经不在了。"""
    if not alive(pid):
        return True
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/T"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:
        pass
    end = time.time() + wait
    while time.time() < end:
        if not alive(pid):
            return True
        time.sleep(0.1)
    if hard:
        try:
            if WINDOWS:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        end = time.time() + 2
        while time.time() < end:
            if not alive(pid):
                return True
            time.sleep(0.1)
    return not alive(pid)


# ---------------- 同一个数据目录只跑一个 ----------------

def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except Exception:
        return None


def _write_json(path, value):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(tmp, path)
    except Exception:
        pass


def previous(home):
    """上一次启动、现在还活着的本程序：{"pid", "port"} 或 None。"""
    v = _read_json(os.path.join(home, INSTANCE_FILE))
    if not v:
        return None
    pid = v.get("pid")
    if not isinstance(pid, int) or pid == os.getpid() or not alive(pid):
        return None
    cmd = command_of(pid)
    if cmd and not is_agent(cmd):       # 进程号被别的程序用了
        return None
    return {"pid": pid, "port": v.get("port")}


def ask_quit(home, port, timeout=3):
    """请正在运行的那个自己退出（它会把浏览器关好）。用它自己的令牌调 /api/shutdown。"""
    try:
        with open(os.path.join(home, "token"), encoding="utf-8") as f:
            tok = f.read().strip()
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:%d/api/shutdown" % int(port), data=b"{}", method="POST",
                                     headers={"X-Token": tok, "Content-Type": "application/json"})
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout).read()
        return True
    except Exception:
        return False


def replace_previous(home, say=print, wait=12.0):
    """又启动了一次：让上一次的先退出，再接着启动。返回上一次的进程号（没有就是 None）。"""
    prev = previous(home)
    if not prev:
        return None
    pid = prev["pid"]
    say("上一次启动的程序还开着（进程 %d），先让它退出……" % pid)
    asked = bool(prev.get("port")) and ask_quit(home, prev["port"])
    end = time.time() + (wait if asked else 0)
    while time.time() < end and alive(pid):
        time.sleep(0.2)
    if alive(pid):
        stop_pid(pid, wait=8.0)
    if alive(pid):
        say("没能让它退出。请先关掉那个窗口，再启动一次。")
        raise InUse("上一次启动的程序（进程 %d）还在运行，关不掉" % pid)
    return pid


def mark_running(home, port):
    _write_json(os.path.join(home, INSTANCE_FILE), {"pid": os.getpid(), "port": port, "started": int(time.time())})


def clear_running(home):
    v = _read_json(os.path.join(home, INSTANCE_FILE))
    if v and v.get("pid") == os.getpid():
        try:
            os.remove(os.path.join(home, INSTANCE_FILE))
        except OSError:
            pass


# ---------------- 浏览器资料目录 ----------------

def is_lock_error(text):
    low = (text or "").lower()
    return any(w in low for w in LOCK_WORDS)


def _same_dir(a, b):
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except Exception:
        return a == b


def profile_pids(profile_dir, procs=None):
    """命令行里带着 --user-data-dir=<这个资料目录> 的进程（Chrome 本体和它的子进程）。"""
    if procs is None:
        procs = processes()
    me = os.getpid()
    out = []
    for pid, cmd in procs:
        if pid == me or "--user-data-dir" not in cmd:
            continue
        i = cmd.find("--user-data-dir")
        rest = cmd[i + len("--user-data-dir"):].lstrip("= ").strip()
        if rest.startswith('"'):
            val = rest[1:].split('"', 1)[0]
        else:
            # 路径里可能有空格：往后一段一段试，直到是这个目录。
            # Windows 上路径有空格时，整个参数会被引号包起来（"--user-data-dir=C:\Users\Zhang San\…"），
            # 所以每一段试的时候把末尾的引号去掉（版本 32：用户名带空格的电脑上，原来认不出浏览器的主进程）
            words, val, got = rest.split(" "), "", False
            for w in words:
                val = (val + " " + w) if val else w
                if _same_dir(val.rstrip('"'), profile_dir):
                    val, got = val.rstrip('"'), True
                    break
                if w.startswith("--"):
                    break
            if not got:
                val = (words[0] if words else "").rstrip('"')
        if val and _same_dir(val, profile_dir):
            out.append(pid)
    return out


def lock_owner(profile_dir):
    """SingletonLock 指向的 (主机名, 进程号)；没有、或不是这种格式返回 None。"""
    try:
        t = os.readlink(os.path.join(profile_dir, "SingletonLock"))
    except (OSError, AttributeError, NotImplementedError):
        return None
    host, _, pid = t.rpartition("-")
    return (host, int(pid)) if host and pid.isdigit() else None


def has_leftover(profile_dir):
    return any(os.path.lexists(os.path.join(profile_dir, n)) for n in LOCK_FILES + (OWNER_FILE,))


def release_profile(profile_dir, force=False):
    """起浏览器之前调用。资料目录被占着时：
       - 占着它的是另一个还在运行的本程序 → 抛 InUse（不动它）；
       - 否则都是上一次留下的：结束这些 Chrome 进程，删掉锁文件。
    没有留下东西时什么都不做（不扫进程）。返回 {"killed": [...], "removed": [...]}。"""
    rep = {"killed": [], "removed": []}
    if not force and not has_leftover(profile_dir):
        return rep
    procs = processes()
    own = _read_json(os.path.join(profile_dir, OWNER_FILE)) or {}
    opid = own.get("pid")
    if isinstance(opid, int) and opid != os.getpid() and alive(opid) and is_agent(command_of(opid, procs)):
        raise InUse("这台电脑上还开着另一个本程序（进程 %d），浏览器正被它用着。把那个关掉，再点重试。" % opid)
    pids = profile_pids(profile_dir, procs)
    lo = lock_owner(profile_dir)
    if lo and lo[1] not in pids and lo[1] != os.getpid() and alive(lo[1]):
        c = command_of(lo[1], procs).lower()
        if "chrom" in c or "msedge" in c or "edge" in c:
            pids.append(lo[1])
    for pid in pids:                       # 先一起请它们退出，再逐个确认
        try:
            if WINDOWS:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    for pid in pids:
        if stop_pid(pid, wait=2.0):
            rep["killed"].append(pid)
    for n in LOCK_FILES + (OWNER_FILE,):
        p = os.path.join(profile_dir, n)
        if os.path.lexists(p):
            try:
                os.remove(p)
                rep["removed"].append(n)
            except OSError:
                pass
    return rep


def mark_profile(profile_dir):
    _write_json(os.path.join(profile_dir, OWNER_FILE), {"pid": os.getpid(), "started": int(time.time())})


def unmark_profile(profile_dir):
    p = os.path.join(profile_dir, OWNER_FILE)
    v = _read_json(p)
    if v and v.get("pid") == os.getpid():
        try:
            os.remove(p)
        except OSError:
            pass
