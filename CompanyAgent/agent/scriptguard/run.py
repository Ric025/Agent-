"""run_python 的护栏（版本 33）：脚本在这个文件里面跑。

    python -X utf8 run.py <规矩.json> <脚本.py>

起因是用户的话："大概 6 个文件，一直弹窗，file in use，问我是 read only 还是什么的，这个不应该，还动过我的原本文档里的内容。"
读文件本来不需要脚本；模型写的脚本去开 Word / Excel（后台留下开着的 Office，用户再开那几个文件就弹"文件正在使用"），
或者把改过的内容直接存回原文件。所以脚本里：

1. 用户原有的文件改不了、删不了、挪不走。只能新建文件，或者改助手自己以前做出来的、这次脚本里新建的文件。
   只有内容仍和助手最新一版一致的成品可以接着改，员工改过的也算原件。
2. 不能启动别的程序（Office、WPS、浏览器、命令行……），不能引入操控窗口程序的库（win32com、xlwings、pyautogui……）。
   Python 自己（多进程）和几个只查系统信息的小命令除外。
3. 「资料不外传」开着时，只能连公司里面的地址（agent/egress.py 说了算）。
4. 存密码、密钥、登录状态的地方（agent/policy.py 的 SECRET_DIRS，加上程序自己的数据目录）不能读也不能写——
   读文件的工具本来就不读这些地方，脚本不能成为绕过去的路。

用的是 Python 自带的审计钩子（sys.addaudithook，PEP 578）：打开文件、删除、改名、起进程、联网、引入模块之前解释器都会先问一声，
这里不同意就抛异常，那一步不会发生。钩子加上以后脚本自己去不掉。它防的是模型写脚本时不当心，不是防存心搞破坏的人。

只用标准库；不引用 agent 包（脚本看不到程序自己的模块，也不会被它们重名的模块干扰）。"""
import atexit, hashlib, json, os, stat, sys, threading

WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
BLOCKED_IMPORTS = {"win32com", "pythoncom", "comtypes", "xlwings", "pywinauto", "pyautogui", "appscript", "docx2pdf", "pynput",
                   "win32gui", "win32ui", "uiautomation", "pywinctl", "pygetwindow"}
# 只查系统信息、不开窗口的小命令：字体表、系统版本（matplotlib、platform 会用）
HARMLESS_PROGRAMS = {"system_profiler", "fc-list", "fc-match", "uname", "sw_vers", "sysctl", "ldconfig", "lsb_release", "arch",
                     "file", "locale", "getconf"}
HARMLESS_SHELL = {"ver", "uname -p", "uname -m", "uname -a", "uname -s", "uname -r"}
SHELLS = {"cmd", "sh", "bash", "zsh", "dash", "powershell", "pwsh"}
ORIGINAL_TEXT = "这是用户原有的文件，脚本不能%s它：%s。把结果另存成新文件（例如 %s），原文件留着。"
PROGRAM_TEXT = ("脚本里不能启动别的程序（%s）：会弹窗、会占住文件。读文件用 read_file、excel_read；生成 Word、Excel、PPT 用 write_docx、"
                "write_xlsx、write_pptx，或者在脚本里用 python-docx、openpyxl 直接读写文件。")
IMPORT_TEXT = "脚本里不能用 %s 操控 Office 或别的窗口程序：会弹窗、会占住文件。用 python-docx、openpyxl、python-pptx 直接读写文件。"
NET_TEXT = "「资料不外传」开着：脚本不能连公司外面的地址（%s）。"
SECRET_TEXT = "这是存放密码、密钥或登录状态的地方，为了安全不读（任何批准方式下都一样）。"
BROWSER_TEXT = "脚本里不能打开浏览器。要看网页用 web_fetch 或 browser_open。"


def program_name(path):
    """路径 → 程序名（小写，不带 .exe）。两种斜杠都认。"""
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    name = str(path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def first_word(cmd):
    """一行命令里的程序名（路径里有空格时是带引号的）。"""
    cmd = str(cmd or "").strip()
    if cmd.startswith('"'):
        return cmd[1:].split('"', 1)[0]
    return cmd.split(None, 1)[0] if cmd else ""


def norm(path):
    try:
        return os.path.normcase(os.path.realpath(os.fsdecode(path)))
    except (TypeError, ValueError, OSError):
        return None


def fingerprint(path):
    """核对交给脚本的完整 SHA-256，文件读取失败或中途改变都算无法核验。"""
    try:
        before = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            return None
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 16), b""):
                h.update(block)
        after = os.stat(path, follow_symlinks=False)
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
                after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return h.hexdigest()
    except OSError:
        pass
    return None


class Guard:
    def __init__(self, rules):
        self.root = norm(rules.get("root") or os.getcwd())
        own = rules.get("own")
        # 父进程传来的是真实路径。不能再跟随后来才出现的链接，把权限转给另一份文件。
        self.own = {os.path.normcase(p): h for p, h in own.items() if h} if isinstance(own, dict) else {}
        import tempfile
        self.scratch = norm(rules["scratch"]) if rules.get("scratch") else None
        self.free = [d for d in (norm(p) for p in [tempfile.gettempdir(), sys.prefix, sys.base_prefix, sys.exec_prefix] if p) if d]
        self.py_dirs = tuple(os.path.normcase(os.path.abspath(p)) for p in {sys.prefix, sys.base_prefix, sys.exec_prefix} if p)
        self.secret_roots = [os.path.normcase(str(p)) for p in rules.get("secret_roots") or [] if p]
        self.secret_names = {str(n).lower() for n in rules.get("secret_names") or []}
        self.ok_ips = set()
        self.home = norm(os.path.expanduser("~"))
        self.written, self.blocked = {}, []
        self.passed = 0                 # subprocess 那一关放行了、还没真正起进程的次数（见 on_create_process）
        self.made = set()
        self.inside_only = bool(rules.get("inside_only"))
        self.inside_hosts = list(rules.get("inside_hosts") or [])
        self.is_inside = None
        if self.inside_only and rules.get("egress"):
            import importlib.util
            spec = importlib.util.spec_from_file_location("_ca_egress", rules["egress"])
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.is_inside = mod.is_inside_host
        self.python = {os.path.basename(norm(p) or "").rsplit(".", 1)[0] for p in (sys.executable, getattr(sys, "_base_executable", ""))
                       if p} | {"python", "python3", "pythonw"}
        self.done = rules.get("report")
        self.local = threading.local()

    # ---- 文件 ----
    def under(self, p, base):
        return p == base or p.startswith(base.rstrip(os.sep) + os.sep)

    def free_place(self, p):
        """不用管的地方：临时目录、程序自己的数据、Python 自己的目录、各种缓存和设置目录。"""
        parts = p.split(os.sep)
        if self.root and self.under(p, self.root):
            # 工作区里的都算数（哪怕工作区本身放在临时目录里），只有脚本自己的暂存目录除外
            return bool(self.scratch and self.under(p, self.scratch))
        if "__pycache__" in parts:
            return True
        if any(self.under(p, d) for d in self.free):
            return True
        if self.home and self.under(p, self.home):
            rel = p[len(self.home):].strip(os.sep).split(os.sep)
            if rel and (rel[0].startswith(".") or rel[0].lower() in ("appdata", "library")):
                return True                 # ~/.matplotlib、~/.cache、AppData、~/Library
        return False

    def original(self, path):
        """是用户原有的文件就返回它的路径；不是（新建的、助手自己的、不用管的地方）返回 None。"""
        p = norm(path)
        if p is None:
            return None
        if p in self.made or self.free_place(p):
            return None
        try:
            st = os.stat(p, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError:
            return p
        if stat.S_ISDIR(st.st_mode) or (p in self.own and fingerprint(p) == self.own[p]):
            return None
        return p

    def writing(self, p):
        if p and p not in self.made and self.root and self.under(p, self.root) and not self.free_place(p):
            self.made.add(p)
            self.written[p] = None

    def forget(self, p):
        """删掉、移走后，后来放到原路径的文件没有继承这次脚本的权限。"""
        self.made.discard(p)
        self.written.pop(p, None)
        self.own.pop(p, None)

    def refuse(self, kind, path, verb):
        stem, ext = os.path.splitext(os.path.basename(path))
        self.blocked.append({"what": kind, "path": path})
        raise PermissionError(ORIGINAL_TEXT % (verb, path, stem + "_修改版" + ext))

    def on_open(self, path, mode, flags):
        if isinstance(path, int):
            return
        if self.secret_roots or self.secret_names:
            try:
                p = os.path.normcase(os.path.abspath(os.fsdecode(path)))
            except (TypeError, ValueError):
                p = ""
            if p and not p.startswith(self.py_dirs):           # Python 自己的文件（引入模块时成百上千次）不用查
                if os.path.basename(p) in self.secret_names or any(self.under(p, r) for r in self.secret_roots):
                    self.blocked.append({"what": "secret", "path": p})
                    raise PermissionError(SECRET_TEXT)
        writing = any(c in mode for c in "wax+") if isinstance(mode, str) else bool((flags or 0) & WRITE_FLAGS)
        if writing:
            p = self.original(path)
            if p:
                self.refuse("write", p, "改")
            p = norm(path)
            if not p:
                return
            # 审计事件在真正打开文件之前。r+ 打不开的缺失文件、x 模式下已有的文件都不是脚本输出。
            if os.path.lexists(p):
                if (flags or 0) & os.O_EXCL:
                    return
            elif not (flags or 0) & os.O_CREAT:
                return
            self.writing(p)

    def on_remove(self, path, *_):
        p = norm(path)
        if p and self.original(p):
            self.refuse("delete", p, "删")
        self.forget(p)

    def on_rename(self, src, dst, record=True):
        s, d = norm(src), norm(dst)
        if s and self.original(s):
            self.refuse("move", s, "改名或挪走")
        if s and os.path.isdir(s) and self.root and (s == self.root or not self.free_place(s)) and s not in self.made:
            self.refuse("move", s, "改名或挪走")
        if d and self.original(d):
            self.refuse("write", d, "覆盖")
        if record and s and d and s != d and os.path.lexists(s):
            self.forget(s)
            self.writing(d)

    # ---- 程序 ----
    def program_ok(self, exe, args):
        name = program_name(exe)
        if not name and args:
            first = first_word(args) if isinstance(args, str) else (args[0] if args else "")
            name = program_name(first)
        if name in self.python or name in HARMLESS_PROGRAMS:
            return True, name
        if name in SHELLS:
            cmd = args if isinstance(args, str) else " ".join(str(a) for a in (args or [])[1:])
            cmd = cmd.strip()
            for lead in ("cmd.exe /c", "cmd /c", "/c", "-c"):
                if cmd.lower().startswith(lead):
                    cmd = cmd[len(lead):].strip()
            if cmd.strip('" ').lower() in HARMLESS_SHELL:
                return True, name
        return False, name or str(exe or args)

    def on_program(self, exe, args=None):
        ok, name = self.program_ok(exe, args)
        if not ok:
            self.blocked.append({"what": "program", "path": str(name)})
            raise PermissionError(PROGRAM_TEXT % name)
        self.passed += 1

    def on_create_process(self, app, cmd):
        """Windows 上真正起进程的那一下（_winapi.CreateProcess）。
        subprocess 走到这里之前已经在 on_program 里判过了，这里放行一次。Python 3.12 的这个审计事件有个毛病：
        命令行那一项给的是乱码（把对象的地址当成了字符串），所以没给程序路径时不能拿命令行来判——
        没有先经过 subprocess 的（直接调 _winapi 的），给了程序路径就按路径判，没给就不让起。"""
        if app:
            ok, name = self.program_ok(app, None)
        elif self.passed > 0:
            self.passed -= 1
            return
        else:
            ok, name = False, "没说是哪个程序"
        if not ok:
            self.blocked.append({"what": "program", "path": str(name)})
            raise PermissionError(PROGRAM_TEXT % name)

    # ---- 联网 ----
    def on_connect(self, address):
        if not self.inside_only or self.is_inside is None:
            return
        if not isinstance(address, tuple) or not address:
            return                          # 本机的套接字文件
        host = address[0]
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        if str(host) in self.ok_ips:
            return
        if not self.is_inside(str(host), self.inside_hosts):
            self.blocked.append({"what": "network", "path": str(host)})
            raise PermissionError(NET_TEXT % host)

    def on_resolve(self, host):
        """查一个名字的地址：名字是公司里面的（privacy.inside_hosts 里列的域名），它解析出来的地址也放行。"""
        if not self.inside_only or self.is_inside is None or not host:
            return
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        host = str(host)
        if host in self.ok_ips or not self.is_inside(host, self.inside_hosts):
            return
        import socket
        try:
            for info in socket.getaddrinfo(host, None):
                self.ok_ips.add(info[4][0])
        except OSError:
            pass
        self.ok_ips.add(host)

    def on_mkdir(self, path):
        p = norm(path)
        if p and not os.path.lexists(p):
            self.made.add(p)

    def hook(self, event, args):
        if getattr(self.local, "busy", False):
            return                          # 钩子自己干活时（查路径、写报告）触发的不管
        fn = EVENTS.get(event)
        if fn is None:
            return
        self.local.busy = True
        try:
            fn(self, args)
        finally:
            self.local.busy = False

    def on_browser(self, url):
        self.blocked.append({"what": "program", "path": "浏览器"})
        raise PermissionError(BROWSER_TEXT)

    def report(self):
        if not self.done:
            return
        self.local.busy = True
        try:
            written = {}
            for p in self.written:
                if norm(p) != p:
                    continue
                digest = fingerprint(p)
                if digest and digest != self.own.get(p):
                    written[p] = digest
                if len(written) >= 200:
                    break
            with open(self.done, "w", encoding="utf-8") as f:
                json.dump({"written": written, "blocked": self.blocked[:50]}, f, ensure_ascii=False)
        except OSError:
            pass


def _imp(g, a):
    name = str(a[0] or "").split(".")[0]
    if name in BLOCKED_IMPORTS:
        g.blocked.append({"what": "import", "path": name})
        raise ImportError(IMPORT_TEXT % name)


EVENTS = {
    "open": lambda g, a: g.on_open(a[0], a[1], a[2]),
    "os.remove": lambda g, a: g.on_remove(a[0]),
    "os.rename": lambda g, a: g.on_rename(a[0], a[1]),
    "os.truncate": lambda g, a: g.on_open(a[0], "w", 0),
    "shutil.move": lambda g, a: g.on_rename(a[0], a[1], record=False),    # 真正的 os.rename 或复制、删除时登记
    "subprocess.Popen": lambda g, a: g.on_program(a[0], a[1]),
    "os.system": lambda g, a: g.on_program(None, os.fsdecode(a[0])),
    "os.exec": lambda g, a: g.on_program(a[0], a[1]),
    "os.posix_spawn": lambda g, a: g.on_program(a[0], a[1]),
    "os.spawn": lambda g, a: g.on_program(a[1], a[2]),
    "os.startfile": lambda g, a: g.on_program(a[0], None),
    "_winapi.CreateProcess": lambda g, a: g.on_create_process(a[0], a[1]),
    "pty.spawn": lambda g, a: g.on_program(None, a[0]),
    "socket.connect": lambda g, a: g.on_connect(a[1]),
    "socket.sendto": lambda g, a: g.on_connect(a[1]),
    "socket.getaddrinfo": lambda g, a: g.on_resolve(a[0]),
    "os.mkdir": lambda g, a: g.on_mkdir(a[0]),
    "webbrowser.open": lambda g, a: g.on_browser(a[0]),
    "import": _imp,
}


def main():
    if len(sys.argv) < 3:
        sys.exit("用法：run.py <规矩.json> <脚本.py>")
    with open(sys.argv[1], encoding="utf-8") as f:
        rules = json.load(f)
    script = os.path.abspath(sys.argv[2])
    guard = Guard(rules)
    atexit.register(guard.report)
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [os.path.dirname(script)] + [p for p in sys.path if p and os.path.abspath(p) != here]
    sys.argv = [script]
    import runpy
    sys.addaudithook(guard.hook)
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
