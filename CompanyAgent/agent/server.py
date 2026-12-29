"""本机 HTTP 接口 + 事件流（SSE）+ 静态界面文件。只监听 127.0.0.1，所有 /api 请求要带令牌。"""
from __future__ import annotations
import copy, hashlib, hmac, json, mimetypes, os, queue, re, secrets, shutil, socket, threading, time, unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, quote
from . import __version__, policy
from .store import new_id, now
from .tools import REGISTRY, ToolError
from .hooks import HookDenied
from .tools import fs as fstools
from .tools import kb as kbtools
from .tools import history as historytools
from .scheduler import next_run
from . import voice, memory, export, picker, modes, feedback
from . import kb as kbm
from . import config as config_mod

STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8"), "/app.js": ("app.js", "application/javascript; charset=utf-8"),
          "/theme.js": ("theme.js", "application/javascript; charset=utf-8"),
          "/themes.css": ("themes.css", "text/css; charset=utf-8")}
INLINE_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
MAX_BODY = 60 * 1024 * 1024       # 图片以 data URL 传，留足空间
PREVIEW_CHARS = 20000
MAX_FILES = 20                    # 一条发言最多附几个文件
SETTINGS_KEYS = ("display_name", "user_location", "instructions", "endpoints", "model", "approval_mode", "budgets", "web", "mcp_servers", "asr", "memory", "ui",
                 "browser", "desktop", "embedding", "rerank", "kb", "skills", "privacy", "subagents")
INSIDE_HOST_RE = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?\Z")
DOMAIN_RE = re.compile(r"^[a-z0-9.-]{1,253}\Z")
CAPS_KEYS = ("tools", "vision", "pointing")
THEME_RE = re.compile(r"^[a-z0-9-]{1,32}\Z")      # \Z：不放过末尾的换行
# 背景照片（版本 24）
BG_VEIL = (0.6, 0.95)                    # 遮罩最浅也留六成底色：再浅字就看不清了
BG_MAX = 8 * 1024 * 1024                 # 界面上传前会先缩小，正常只有几百 KB；这里是兜底
BG_NAME = re.compile(r"^bg-[0-9]{8}-[0-9]{6}\.(jpg|png|webp)\Z")
BG_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
TITLE_MAX = 60
ASR_STR_KEYS = ("base_url", "model", "api_key", "sherpa_model_dir")
MAX_AUDIO_BODY = voice.MAX_BYTES + 64 * 1024
MASK = "••••"


class HTTPError(Exception):
    def __init__(self, code, msg, err_code=None):
        super().__init__(msg)
        self.code, self.msg, self.err_code = code, msg, err_code


def mask_key(k):
    if not k:
        return ""
    return MASK + (k[-4:] if len(k) > 8 else "")


def write_token(home):
    tok = secrets.token_urlsafe(24)
    p = os.path.join(home, "token")
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return tok


class Server(ThreadingHTTPServer):
    # 首次打开工作区或刷新设置会并发请求状态、事件流、资料库等。
    # 部分 Python 默认只允许 5 个待接收连接，本机忙时浏览器会收到连接重置。
    request_queue_size = max(32, ThreadingHTTPServer.request_queue_size)
    daemon_threads = True
    # Windows 上 SO_REUSEADDR 允许抢占正在使用的端口，所以关掉
    allow_reuse_address = False

    def __init__(self, rt, port=0, token=None):
        self.rt = rt
        self.token = token or write_token(rt.cfg.home)
        self.stopping = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._serving = False
        self.workspace_lock = threading.Lock()  # 防止添加与创建并发时重复登记同一路径
        self.pick_lock = threading.Lock()     # 选文件夹的窗口同一时间只弹一个
        super().__init__(("127.0.0.1", port), Handler)
        self.port = self.server_address[1]
        rt.http_port = self.port        # 浏览器永远不许打开这个程序自己的端口（docs/操控电脑.md 2.4）
        self.allowed_hosts = {"127.0.0.1:%d" % self.port, "localhost:%d" % self.port}
        self.allowed_origins = {"http://" + h for h in self.allowed_hosts}

    def url(self):
        return "http://127.0.0.1:%d/?t=%s" % (self.port, self.token)

    def start(self):
        t = threading.Thread(target=self.serve_forever, daemon=True, name="http")
        t.start()
        return t

    def serve_forever(self, poll_interval=0.5):
        with self._lifecycle_lock:
            if self.stopping.is_set():
                return
            self._serving = True
        try:
            super().serve_forever(poll_interval)
        finally:
            with self._lifecycle_lock:
                self._serving = False

    def stop(self):
        # shutdown 会等 serve_forever 退出。启动探测失败时可能只绑定了端口，
        # 也可能仍在等待 HTTP 线程开始运行，此时直接关闭即可。
        with self._lifecycle_lock:
            self.stopping.set()
            serving = self._serving
        if serving:
            self.shutdown()
        self.server_close()


def make_server(rt, port=8765, tries=50, token=None):
    """端口被占用时往后找。"""
    last = None
    for p in range(port, port + tries) if port else [0]:
        try:
            return Server(rt, p, token)
        except OSError as e:
            last = e
    raise OSError("找不到可用端口（从 %d 开始试了 %d 个）：%s" % (port, tries, last))


ROUTES = []


def route(method, pattern):
    rx = re.compile("^" + pattern + "$")

    def deco(fn):
        ROUTES.append((method, rx, fn))
        return fn
    return deco


def replace_route(method, pattern):
    """换掉一个已经登记的接口（同样的方法和路径）。给别的模块用：要改本文件里已有接口的行为时，
    在自己的模块里重新实现一遍并用它登记，不要回来改本文件（见 docs/借鉴开源项目.md 0.3）。"""
    rx = re.compile("^" + pattern + "$")

    def deco(fn):
        hit = [i for i, (m, r, _) in enumerate(ROUTES) if m == method and r.pattern == rx.pattern]
        if not hit:
            raise RuntimeError("replace_route：没有这个接口 %s %s" % (method, pattern))
        ROUTES[hit[0]] = (method, rx, fn)
        return fn
    return deco


# 别的模块往设置里加自己的键（docs/借鉴开源项目.md 0.3）：
#   SETTINGS_EXT["键"] = fn(h, 值) → 校验后要保存的值（不对就抛 HTTPError(400, …)）
#   KB_KEYS_EXT["键"]  = fn(值)    → 同上，用于 kb 这个对象下面新加的键
#   SETTINGS_AFTER 里的函数在保存之后被调用：fn(h, 这次改了的内容)
SETTINGS_EXT = {}
KB_KEYS_EXT = {}
SETTINGS_AFTER = []


class Handler(BaseHTTPRequestHandler):
    server_version = "CompanyAgent"
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):   # 安静：不往终端刷访问日志
        pass

    def setup(self):
        # 关掉 Nagle：回复的头和正文是分两次写的，不关的话第二次要等对方的确认，
        # 每个请求平白多等几十毫秒（macOS 上更久）。网页面板每一下点击、滚动都是一个请求，最明显（docs/操控电脑.md 9.7）
        try:
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (OSError, AttributeError):
            pass
        super().setup()

    # ---- 基础 ----
    @property
    def rt(self):
        return self.server.rt

    def _headers_common(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._headers_common()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_bytes(self, data, ctype, code=200, disposition=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self._headers_common()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise HTTPError(413, "请求太大")
        if n <= 0:
            self.check_approval_mode({})
            return {}
        raw = self.rfile.read(n)
        try:
            v = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HTTPError(400, "请求内容不是合法的 JSON")
        if not isinstance(v, dict):
            raise HTTPError(400, "请求内容应该是 JSON 对象")
        self.check_approval_mode(v)
        return v

    def check_approval_mode(self, v):
        # 新窗口带上它实际显示的批准方式。过时的请求在建会话、入队或批准前拒绝，停止和拒绝始终可用。
        expected = self.headers.get("X-Approval-Mode")
        if expected is not None and expected != self.rt.cfg.get("approval_mode"):
            path = urlsplit(self.path).path
            if ((path.startswith("/api/sessions") and not (path.endswith("/control") and v.get("op") in ("pause", "cancel")))
                    or (path.startswith("/api/actions/") and v.get("allow") is True)
                    or (path == "/api/settings" and "approval_mode" in v) or path == "/api/settings/tool"):
                raise HTTPError(409, "批准方式已在其他窗口或公司设置中更改。操作未执行，请确认最新方式后再试。", "approval_changed")

    def _guard(self, path, qs):
        """Host、Origin、令牌检查。不满足一律 403。"""
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts:
            raise HTTPError(403, "拒绝访问：地址不对")
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in self.server.allowed_origins:
            raise HTTPError(403, "拒绝访问：来源不对")
        if path.startswith("/api/"):
            tok = self.headers.get("X-Token") or (qs.get("t") or [""])[0]
            if not tok or not hmac.compare_digest(tok.encode(), self.server.token.encode()):
                raise HTTPError(403, "拒绝访问：缺少或错误的令牌")

    def _dispatch(self):
        u = urlsplit(self.path)
        path, qs = u.path, parse_qs(u.query, keep_blank_values=u.path in ("/api/file", "/api/preview"))
        try:
            self._guard(path, qs)
            if not path.startswith("/api/"):
                return self._static(path)
            self.rt.ui_last = time.time()        # 有人在用（agent/appwin.py 的"没人用时自己退出"看它）
            for method, rx, fn in ROUTES:
                m = rx.match(path)
                if m and method == self.command:
                    return fn(self, qs, *m.groups())
            if any(rx.match(path) for _, rx, _ in ROUTES):
                raise HTTPError(405, "不支持这个请求方法")
            raise HTTPError(404, "没有这个接口")
        except HTTPError as e:
            self._safe_error(e.code, e.msg, e.err_code)
        except memory.MemoryError as e:
            self._safe_error(409 if e.code == "conflict" else 400, str(e), e.code)
        except HookDenied as e:
            self._safe_error(409, str(e), "hook_denied")       # 发消息之前的钩子拦下了这条消息
        except (BrokenPipeError, ConnectionResetError):
            pass
        except KeyError as e:
            self._safe_error(404, str(e.args[0]) if e.args else "找不到")
        except (ValueError, ToolError, policy.PathError) as e:
            self._safe_error(400, str(e))
        except Exception as e:
            self._safe_error(500, "服务内部错误：%s" % e)

    def _safe_error(self, code, msg, err_code=None):
        try:
            self.send_json({"error": msg, "code": err_code} if err_code else {"error": msg}, code)
        except Exception:
            pass

    do_GET = do_POST = do_PATCH = do_DELETE = do_HEAD = lambda self: self._dispatch()

    def _static(self, path):
        if self.command not in ("GET", "HEAD") or path not in STATIC:
            raise HTTPError(404, "找不到")
        name, ctype = STATIC[path]
        p = os.path.join(self.rt.app_dir, "ui", name)
        if not os.path.isfile(p):
            raise HTTPError(404, "界面文件还没有：ui/%s" % name)
        with open(p, "rb") as f:
            self.send_bytes(f.read(), ctype)

    # ---- 参数小工具 ----
    def ws_from(self, qs=None, wid=None):
        if wid is None and qs is not None:
            wid = _q1(qs, "workspace")
        if not wid or not isinstance(wid, str):
            raise HTTPError(400, "缺少工作区 id")
        ws = self.rt.store.workspace(wid)
        if not ws:
            raise HTTPError(404, "没有这个工作区")
        return ws


def _q1(qs, k, default=None):
    v = qs.get(k)
    return v[0] if v else default


def _session_or_404(rt, sid):
    s = rt.store.session(sid)
    if not s:
        raise HTTPError(404, "没有这个任务")
    return s


# ---------------- 状态与工作区 ----------------

@route("POST", "/api/shutdown")
def api_shutdown(h, qs):
    """请程序退出。又启动一次时，新的那个用它让这一个先退出、把浏览器正常关掉（agent/instance.py）。"""
    q = getattr(h.rt, "request_quit", None)
    h.send_json({"ok": bool(q)})
    if q:
        t = threading.Timer(0.2, q)
        t.daemon = True
        t.start()


@route("GET", "/api/state")
def api_state(h, qs):
    cfg = h.rt.cfg
    asr = voice.asr_conf(cfg)
    dws = h.rt.store.default_workspace()
    h.send_json({"name": cfg.get("display_name"), "version": __version__, "approval_mode": cfg.get("approval_mode"),
                 "approval_locked": cfg.locked_value(("approval_mode",))[0], "endpoints_locked": _endpoints_locked(h.rt),
                 "tool_settings": {r["tool"]: r["setting"] for r in h.rt.store.q("SELECT tool, setting FROM tool_settings")},
                 "mock": bool(getattr(h.rt, "mock", False)), "web_enabled": bool(cfg.get("web", "enabled")),
                 "endpoints": [{"name": e.get("name"), "base_url": e.get("base_url"), "model": e.get("model")}
                               for e in cfg.get("endpoints") or []],
                 "workspaces": h.rt.store.workspaces(), "last_seq": h.rt.store.last_seq(),
                 "default_workspace_id": (dws or {}).get("id"), "upload_max_mb": _mb_num(config_mod.upload_max_bytes(cfg)),
                 "asr_engine": asr["engine"], "asr_max_seconds": asr["max_seconds"],
                 "kernel": getattr(h.rt, "kernel_name", "builtin"), "window": h.rt.window_info(),
                 "kernel_notice": getattr(h.rt, "kernel_notice", None) or None,
                 "busy_input": h.rt.mq.mode(),     # 正在做的时候又发了一句：queue 排队 / interrupt 打断（docs/进度和排队.md）
                 "features": _caps(h.rt).flags(), "modes": modes.public()})


def _caps(rt):
    from . import capability
    return capability.get(rt)


@route("GET", "/api/capabilities")
def api_capabilities(h, qs):
    """模型能力和各功能的状态（docs/操控电脑.md 1.4、7.5）。"""
    h.send_json(_caps(h.rt).report())


@route("POST", "/api/capabilities/probe")
def api_capabilities_probe(h, qs):
    """立刻重探一遍（同步，最多约 20 秒；端点并行探）。"""
    h.send_json(_caps(h.rt).probe_all(force=True, timeout=25))


@route("GET", "/api/location")
def api_location(h, qs):
    """用户在哪：设置里填的，或者按电脑时区推断的（agent/whereami.py）。设置页用。"""
    from . import whereami
    w = whereami.where(h.rt.cfg)
    w["now"] = whereami.now_text()
    h.send_json(w)


@route("POST", "/api/browser/close")
def api_browser_close(h, qs):
    h.rt.close_browser()
    h.send_json({"ok": True})


@route("POST", "/api/workspaces")
def api_ws_add(h, qs):
    b = h.body()
    path = os.path.expanduser(str(b.get("path") or "").strip())
    if not path or not os.path.isdir(path):
        raise HTTPError(400, "文件夹不存在：%s" % (b.get("path") or "（空）"))
    real = os.path.realpath(path)
    name = str(b.get("name") or "").strip() or os.path.basename(os.path.abspath(path)) or path
    with h.server.workspace_lock:
        existing = _linked_workspace(h.rt.store, real)
        ws = dict(existing, existing=True) if existing else h.rt.store.add_workspace(name, real)
    h.send_json(ws)


def _linked_workspace(store, real):
    key = os.path.normcase(real)
    # 登记时已保存真实路径。不能把被链接重定向的旧工作区与新选择的目录合并。
    return next((w for w in store.workspaces() if os.path.normcase(w["path"]) == key), None)


@route("POST", "/api/workspaces/create")
def api_ws_create(h, qs):
    """只从本机已认证的界面显式创建一个项目，和连接现有目录分开。"""
    b = h.body()
    try:
        path = policy.new_folder_path(b.get("parent"), b.get("name"), h.rt.cfg.home)
    except (policy.PathError, ValueError) as exc:
        raise HTTPError(400, str(exc))
    with h.server.workspace_lock:
        if _linked_workspace(h.rt.store, path):
            raise HTTPError(409, "这个位置已在工作区列表里，请从侧栏打开或换一个名字。")
        try:
            os.mkdir(path)
        except FileExistsError:
            raise HTTPError(409, "这里已存在同名文件或文件夹。请换个名字，或添加已有文件夹。")
        except PermissionError:
            raise HTTPError(403, "没有权限在这里创建文件夹，请换一个位置。")
        except OSError:
            raise HTTPError(400, "无法创建文件夹，请检查目录、名称和磁盘空间。")
        created = None
        try:
            created = os.lstat(path)
            ws = h.rt.store.add_workspace(b["name"], path)
        except Exception as exc:
            # 登记失败只撤回这次刚建的空目录。绝不递归删除或触碰已被替换的目录。
            try:
                if created is not None and os.path.samestat(created, os.lstat(path)):
                    os.rmdir(path)
            except OSError:
                pass
            raise HTTPError(500, "登记工作区失败，请检查文件夹后重试。") from exc
    h.send_json(ws)


@route("PATCH", "/api/workspaces/([\\w-]+)")
def api_ws_patch(h, qs, wid):
    ws = h.ws_from(wid=wid)
    b = h.body()
    fields = {}
    if "name" in b:
        if not str(b["name"]).strip():
            raise HTTPError(400, "名称不能为空")
        fields["name"] = str(b["name"]).strip()
    if "instructions" in b:
        fields["instructions"] = str(b["instructions"] or "")
    if "egress" in b:
        if b["egress"] not in ("intranet", "open"):
            raise HTTPError(400, "出站策略只能是 intranet 或 open")
        fields["egress"] = b["egress"]
    if fields:
        keys = ",".join("%s=?" % k for k in fields)
        h.rt.store.x("UPDATE workspaces SET %s WHERE id=?" % keys, tuple(fields.values()) + (ws["id"],))
    h.send_json(h.rt.store.workspace(ws["id"]))


@route("DELETE", "/api/workspaces/([\\w-]+)")
def api_ws_del(h, qs, wid):
    ws = h.ws_from(wid=wid)
    if ws.get("is_default"):
        raise HTTPError(400, "默认空间不能删除：没连文件夹时的对话都放在这里。可以改名或改指令。")
    h.rt.store.x("DELETE FROM workspaces WHERE id=?", (wid,))   # 只删记录，不动用户文件
    h.send_json({"ok": True})


# ---------------- 任务 ----------------

@route("GET", "/api/sessions")
def api_sessions(h, qs):
    wid = _q1(qs, "workspace")
    mode = _q1(qs, "mode")
    if mode and not modes.valid(mode):
        raise HTTPError(400, "mode 只能是 %s" % " 或 ".join(modes.IDS))
    if _q1(qs, "recoverable") == "1":
        rows = h.rt.recoverable_sessions(wid or None, mode or None)
    else:
        rows = h.rt.store.sessions(wid or None, kind="task", mode=mode or None)
        # 客户端会先显示运行中的任务。完整对话尚未下载时也必须用同一轮次的停止请求。
        for row in rows:
            if row["status"] in ("running", "waiting_approval"):
                try:
                    progress = h.rt.control_progress(row["id"])
                except KeyError:
                    continue  # 读列表后任务已在另一窗口删除。
                row["turn_seq"] = progress["turn_seq"]
                row["status"] = progress["status"]
                if progress["stopping"]:
                    row["stopping"] = True
    h.send_json(rows)


def check_mode(v):
    """POST /api/sessions 的 mode：不写就是 cariai，不认识的值回 400（docs/两种模式.md 1.3）。"""
    if v is None or v == "":
        return modes.DEFAULT
    if not modes.valid(v):
        raise HTTPError(400, "不认识的模式：%s。只能是 %s" % (v, " 或 ".join(modes.IDS)))
    return v


def check_libraries(rt, v):
    """对话的检索范围：资料库 id 的列表；空或不写表示全部。"""
    if v is None:
        return None
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise HTTPError(400, "libraries 应该是资料库 id 的列表")
    out = []
    for x in v:
        if not kbm.library(rt.store, x):
            raise HTTPError(400, "没有这个资料库：%s" % x)
        if x not in out:
            out.append(x)
    return out


@route("POST", "/api/sessions")
def api_session_new(h, qs):
    b = h.body()
    ws = h.ws_from(wid=b.get("workspace_id"))
    mode = check_mode(b.get("mode"))
    libs = check_libraries(h.rt, b.get("libraries"))
    text = str(b.get("text") or "")
    images = _check_images(b.get("images"), h.rt)
    files = check_files(ws, b.get("files"), h.rt.cfg.home)
    skill = check_skill(h.rt, b.get("skill"))
    s = h.rt.store.add_session(ws["id"], mode=mode, meta={"libraries": libs} if libs else None)
    if text.strip() or images or files or skill:
        send_first(h.rt, s["id"], text, images, files, skill, _depth(b))
    h.send_json(created_session(h.rt, s["id"], b))


def created_session(rt, sid, body):
    session = rt.store.session(sid)
    if session and body.get("with_turn") is True:
        # 新任务还没下载对话历史时，方块也必须绑定这条首发消息。
        first = rt.store.one("SELECT seq FROM events WHERE session_id=? AND type='user_message' "
                             "ORDER BY seq LIMIT 1", (sid,))
        if first:
            session["turn_seq"] = first["seq"]
    return session


def send_first(rt, sid, *args):
    """新对话的第一句。被钩子拦下时把刚建的空对话删掉，免得列表里留一个空壳。"""
    try:
        rt.send_message(sid, *args)
    except HookDenied:
        try:
            rt.delete_session(sid)
        except Exception:
            pass
        raise


@route("GET", "/api/sessions/([\\w-]+)")
def api_session(h, qs, sid):
    rt = h.rt
    # 一轮刚结束时下一条排队消息可能立刻出队。状态、消息、待批准项与队列必须来自同一快照。
    with rt.store.read_snapshot() as reader:
        with rt.cv:
            s = reader.session(sid)
            if not s:
                raise HTTPError(404, "没有这个任务")
            if rt.is_stopping(sid):
                s["stopping"] = True
            progress = rt.compact_progress(sid)
        events = reader.events(sid)
        pending = reader.actions(sid, states=("awaiting",))
        queued = rt.mq.items(sid, snapshot=reader)
        artifacts = reader.q("SELECT * FROM artifacts WHERE session_id=? ORDER BY created", (sid,))
    disp = {e["payload"].get("action_id"): e["payload"].get("display") for e in events
            if e["type"] == "approval_requested" and e["payload"].get("display")}
    for a in pending:
        if disp.get(a["id"]):
            a["display"] = disp[a["id"]]
    h.send_json({"session": s, "events": [_for_ui(e) for e in events],
                 "compact_progress": progress,
                 "pending": pending,
                 "queue": queued, "artifacts": artifacts})


@route("DELETE", "/api/sessions/([\\w-]+)")
def api_session_del(h, qs, sid):
    from .runtime import Busy
    _session_or_404(h.rt, sid)
    try:
        h.rt.delete_session(sid)
    except Busy as e:
        raise HTTPError(409, str(e))
    h.send_json({"ok": True})


@route("GET", "/api/sessions/([\\w-]+)/export")
def api_session_export(h, qs, sid):
    """任务记录导出成 Markdown，按附件下载（做法同 /api/file?download=1）。"""
    s = _session_or_404(h.rt, sid)
    data = export.session_markdown(h.rt.store, sid).encode("utf-8")
    h.send_bytes(data, "text/markdown; charset=utf-8",
                 disposition="attachment; filename*=UTF-8''%s" % quote(export.file_name(s["title"])))


@route("POST", "/api/sessions/([\\w-]+)/message")
def api_message(h, qs, sid):
    s = _session_or_404(h.rt, sid)
    b = h.body()
    text = str(b.get("text") or "")
    images = _check_images(b.get("images"), h.rt)
    ws = h.rt.store.workspace(s["workspace_id"])
    if b.get("files") and not ws:
        raise HTTPError(400, "这个对话所在的工作区已经删除，不能附文件")
    files = check_files(ws, b.get("files"), h.rt.cfg.home) if ws else []
    skill = check_skill(h.rt, b.get("skill"))
    if not text.strip() and not images and not files and not skill:
        raise HTTPError(400, "消息不能为空")
    # 这一轮还没做完时先排队，不打断它（docs/进度和排队.md）；等回答的提问照旧直接当回答
    from .msgqueue import QueueFull
    try:
        r = h.rt.submit(sid, text, images, files, skill, _depth(b), with_turn=b.get("with_turn") is True)
    except QueueFull as e:
        raise HTTPError(409, str(e))
    out = {"ok": True, "queued": bool(r.get("queued"))}
    if out["queued"]:
        out.update(id=r["id"], position=r["position"], queue=h.rt.mq.items(sid))
    elif r.get("turn_seq"):
        out["turn_seq"] = r["turn_seq"]
    h.send_json(out)


@route("POST", "/api/sessions/([\\w-]+)/fork")
def api_fork(h, qs, sid):
    """从某一句话那里分出一个新对话（版本 21）。{seq?: 那句用户发言的编号（不填是最后一句）, resend?: true 就在新对话里把那句话原样再发一遍}
    → {session, text, resent}。原来的对话不动。"""
    _session_or_404(h.rt, sid)
    b = h.body() or {}
    seq = b.get("seq")
    if seq is not None and not (isinstance(seq, int) and not isinstance(seq, bool)):
        raise HTTPError(400, "seq 应该是一个整数")
    try:
        new, said = h.rt.fork(sid, seq)
    except KeyError as e:
        raise HTTPError(404, str(e).strip("'"))
    except ValueError as e:
        raise HTTPError(400, str(e))
    text = str(said.get("text") or "")
    resent = False
    if b.get("resend"):
        ws = h.rt.store.workspace(new["workspace_id"])
        try:
            files = check_files(ws, said.get("files"), h.rt.cfg.home) if (ws and said.get("files")) else []
        except HTTPError:
            files = []                      # 当时附的文件现在不在了：只把话重发
        if text.strip() or files:
            h.rt.submit(new["id"], text, None, files, None, said.get("depth"))
            resent = True
    h.send_json({"session": new, "text": text, "resent": resent, "had_attachments": bool(said.get("images") or said.get("files"))})


@route("POST", "/api/sessions/([\\w-]+)/handoff-answer")
def api_handoff_answer(h, qs, sid):
    from .runtime import Busy
    _session_or_404(h.rt, sid)
    b = h.body()
    try:
        applied = h.rt.answer_handoff(sid, b.get("question_seq"), b.get("call_id"), b.get("text"), b.get("handoff_epoch"))
    except Busy as e:
        raise HTTPError(409, str(e))
    h.send_json({"ok": True, "applied": applied})


@route("POST", "/api/sessions/([\\w-]+)/takeover")
def api_takeover(h, qs, sid):
    from .runtime import Busy
    _session_or_404(h.rt, sid)
    h.body()
    try:
        seq = h.rt.takeover(sid)
    except Busy as e:
        raise HTTPError(409, str(e))
    h.send_json({"ok": True, "question_seq": seq})


def _depth(b):
    """9.4 的 depth：normal / deep 原样存进 user_message；别的值忽略（不拒绝）。"""
    v = b.get("depth")
    return v if v in ("normal", "deep") else None


def check_skill(rt, name):
    """发消息时点名的技能（docs/指令和主题.md 1.3）：可以不给；给了必须是存在的技能名。"""
    if name is None or name == "":
        return None
    if not isinstance(name, str):
        raise HTTPError(400, "skill 应该是技能名")
    name = name.strip()
    if not name:
        return None
    if rt.skills.get(name) is None:
        rt.skills.reload()           # 可能是刚存的技能
        if rt.skills.get(name) is None:
            raise HTTPError(400, "没有这个技能：%s" % name)
    return name


@route("PATCH", "/api/sessions/([\\w-]+)")
def api_session_patch(h, qs, sid):
    """改标题：{"title": "…"}，去掉首尾空白后 1 到 60 个字符；改检索范围：{"libraries": [id, …]}（空表示全部）。
    返回改过的对话记录。"""
    _session_or_404(h.rt, sid)
    b = h.body()
    if "archived" in b:
        from .runtime import Busy
        if len(b) != 1:
            raise HTTPError(400, "归档操作请单独提交。")
        try:
            return h.send_json(h.rt.archive_session(sid, b["archived"]))
        except Busy as e:
            raise HTTPError(409, str(e))
        except ValueError as e:
            raise HTTPError(400, str(e))
        except KeyError:
            raise HTTPError(404, "没有这个任务")
    if "libraries" in b:
        libs = check_libraries(h.rt, b["libraries"]) or []
        h.rt.update_session_meta(sid, libraries=libs)
        if "title" not in b:
            return h.send_json(h.rt.store.session(sid))
    if "title" not in b:
        raise HTTPError(400, "缺少 title")
    t = b["title"]
    if not isinstance(t, str):
        raise HTTPError(400, "标题应该是文字")
    t = " ".join(t.strip().splitlines()).strip()
    if not t:
        raise HTTPError(400, "标题不能为空")
    if len(t) > TITLE_MAX:
        raise HTTPError(400, "标题最多 %d 个字" % TITLE_MAX)
    h.rt.store.set_session(sid, title=t)
    h.send_json(h.rt.store.session(sid))


@route("GET", "/api/sessions/([\\w-]+)/trace")
def api_trace(h, qs, sid):
    """按用户发言查看执行记录。只读账本，不启动任务、模型或网页。"""
    from .traceview import project
    turn = _q1(qs, "turn")
    if turn is not None and (len(qs["turn"]) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", turn)):
        raise HTTPError(400, "轮次编号无效")
    try:
        data = project(h.rt.store, sid, int(turn) if turn else None)
    except LookupError:
        raise HTTPError(404, "找不到这个任务或轮次")
    h.send_json(data)


@route("GET", "/api/sessions/([\\w-]+)/status")
def api_session_status(h, qs, sid):
    """给 /状态 用：模型、内核、上下文用量、工具步数、记忆用量、批准方式。"""
    _session_or_404(h.rt, sid)
    if _q1(qs, "control") == "1":
        return h.send_json(h.rt.control_progress(sid))
    h.send_json(h.rt.session_status(sid))


def _check_images(images, rt=None):
    images = images or None
    if images is not None and (not isinstance(images, list) or not all(isinstance(x, str) and x.startswith("data:image/") for x in images)):
        raise HTTPError(400, "images 应该是图片 data URL 的列表")
    if images and rt is not None:
        # 程序自己能判断的，不经过模型：看图为"否"时直接回那句原话（"未知"时放行）
        f = _caps(rt).feature("image_input")
        if not f["ok"]:
            raise HTTPError(400, f["reason"])
    return images


def control_turn(body):
    turn = body.get("turn_seq")
    if "turn_seq" in body and (type(turn) is not int or not 0 < turn < 2**63):
        raise HTTPError(400, "任务轮次编号无效")
    return turn


@route("POST", "/api/sessions/([\\w-]+)/control")
def api_control(h, qs, sid):
    _session_or_404(h.rt, sid)
    b = h.body()
    op = b.get("op")
    if op not in ("pause", "cancel", "resume", "compact"):
        raise HTTPError(400, "op 只能是 pause、cancel、resume 或 compact")
    if op == "compact":
        focus = b.get("focus")
        if focus is not None and not isinstance(focus, str):
            raise HTTPError(400, "focus 应该是文字")
        if focus and len(focus) > 500:
            raise HTTPError(400, "要保留的重点最多 500 个字")
        from .runtime import Busy
        try:
            return h.send_json(h.rt.compact(sid, focus))
        except Busy as e:
            raise HTTPError(409, str(e))
    from .runtime import Busy
    turn = control_turn(b)
    try:
        h.rt.control(sid, op, expected_turn=turn)
    except Busy as e:
        raise HTTPError(409, str(e)) from e
    h.send_json({"ok": True, **(h.rt.control_progress(sid) if op in ("pause", "cancel") else {})})


@route("POST", "/api/actions/([\\w-]+)/decide")
def api_decide(h, qs, aid):
    b = h.body()
    if not isinstance(b.get("allow"), bool):
        raise HTTPError(400, "allow 必须是 true 或 false")
    if not h.rt.store.action(aid):
        raise HTTPError(404, "没有这个操作")
    try:
        with h.rt.cv, h.rt.cfg.sync_lock:
            h.check_approval_mode(b)
            h.rt.decide(aid, b["allow"], bool(b.get("always")))
    except ValueError as e:
        raise HTTPError(409, str(e))
    h.send_json({"ok": True})


# ---------------- 事件流 ----------------

def _for_ui(ev):
    """发给界面的一条事件：工具结果里带给模型看的原图不发（版本 38）。
    读扫描件时每个工具结果带着几页原图（一页三四百 KB 的 base64），界面从来不显示它们，以前却照发：
    读完 40 页的对话，界面一打开就要拉 17 MB；几百页的就是上百 MB，页面会卡住。现在只告诉界面有几张。
    账本里的记录不动，模型照样看得到图。用户消息里的图是界面要显示的缩略图，不在这里处理。"""
    if not isinstance(ev, dict) or ev.get("type") != "tool_result":
        return ev
    payload = ev.get("payload")
    if not isinstance(payload, dict) or not (payload.get("images") or payload.get("image")):
        return ev
    slim = {k: v for k, v in payload.items() if k not in ("images", "image")}
    images = payload.get("images")
    slim["image_count"] = len(images) if isinstance(images, list) and images else 1
    return {**ev, "payload": slim}


@route("GET", "/api/events")
def api_events(h, qs):
    rt = h.rt
    try:
        since = int(_q1(qs, "since") or -1)
    except ValueError:
        raise HTTPError(400, "since 应该是整数")
    q = rt.subscribe()           # 先订阅再补发，中间产生的事件不会丢
    rt.ui_enter()                # 界面连着：装成 app 用时，没有界面连着、又没事做才会自己退出（agent/appwin.py）
    try:
        if since < 0:
            since = rt.store.last_seq()      # 没给 since：只推之后的实时事件
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Accel-Buffering", "no")
        h.end_headers()
        last = since

        def out(ev):
            data = json.dumps(_for_ui(ev), ensure_ascii=False, default=str)
            line = ("id: %d\n" % ev["seq"] if ev.get("seq") else "") + "data: " + data + "\n\n"
            h.wfile.write(line.encode("utf-8"))
            h.wfile.flush()

        def replay(before=None):
            nonlocal last
            while not h.server.stopping.is_set():
                rows = rt.store.events_all(last, 500, before=before)
                for row in rows:
                    out(row)
                    last = row["seq"]
                if len(rows) < 500:
                    break

        replay()
        while not h.server.stopping.is_set():
            try:
                ev = q.get(timeout=15)
            except queue.Empty:
                h.wfile.write(b": ping\n\n")
                h.wfile.flush()
                continue
            if ev is None:
                break
            if ev.get("seq") is not None:
                if ev["seq"] <= last:
                    continue
                # 提交顺序和各任务通知订阅者的顺序可能不同。只补这条之前的缺口，
                # 已删除的记录可以跳过，迟到的通知由上面的游标去重。
                if ev["seq"] > last + 1:
                    replay(before=ev["seq"])
                last = ev["seq"]
            out(ev)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        rt.ui_leave()
        rt.unsubscribe(q)


# ---------------- 成品与文件 ----------------

@route("GET", "/api/artifacts")
def api_artifacts(h, qs):
    ws = h.ws_from(qs)
    h.send_json(h.rt.store.q("SELECT * FROM artifacts WHERE workspace_id=? ORDER BY path, version DESC", (ws["id"],)))


@route("GET", "/api/versions")
def api_versions(h, qs):
    """旧版本（版本 21）。不带 path：哪些文件留有旧版本；带 path：这个文件的各个旧版本。"""
    from . import versions
    ws = h.ws_from(qs)
    rel = _q1(qs, "path")
    if not rel:
        h.send_json({"files": versions.list_files(ws["path"])})
        return
    try:
        p = policy.resolve(ws["path"], rel, write=True)
    except policy.PathError as e:
        raise HTTPError(400, str(e))
    rel = policy.relpath(ws["path"], p)
    h.send_json({"path": rel, "exists": os.path.isfile(p), "versions": versions.list_versions(ws["path"], rel)})


@route("POST", "/api/versions/restore")
def api_versions_restore(h, qs):
    """把一个文件恢复成某一份旧版本（用户在界面上点的）。{path, id?}。现在这份先留一份，所以还能再撤回。"""
    from . import versions
    from .tools import fs as fstools
    ws = h.ws_from(qs)
    body = h.body() or {}
    rel = str(body.get("path") or "")

    def keep(path):
        dst = versions.slot(ws["path"], "versions", policy.relpath(ws["path"], path))
        shutil.copy2(path, dst)
        return policy.relpath(ws["path"], dst)
    try:
        r = versions.restore(ws["path"], rel, str(body.get("id") or "") or None, backup=keep)
    except versions.NoVersion as e:
        raise HTTPError(404, str(e))
    except policy.PathError as e:
        raise HTTPError(400, str(e))
    h.rt.store.audit_note("restore_file", "overwrite", "用户恢复", "完成", "%s ← %s" % (r["path"], r["from"]))
    h.send_json(r)


@route("GET", "/api/files")
def api_files(h, qs):
    ws = h.ws_from(qs)
    rel = _q1(qs, "path") or "."
    if _q1(qs, "suggest") == "1":
        from .references import Workspace
        scope = Workspace(ws["path"], h.rt.cfg.home)
        return h.send_json(scope.suggest(rel, _q1(qs, "q") or ""))
    p = policy.resolve(ws["path"], rel)
    if not os.path.isdir(p):
        raise HTTPError(400, "不是目录：%s" % rel)
    items = []
    for name in sorted(os.listdir(p)):
        if name == policy.INTERNAL_DIR or name.startswith("~$") or fstools.is_document_stage(h.rt.store, p, name):
            continue
        fp = os.path.join(p, name)
        try:
            st = os.stat(fp)
        except OSError:
            continue
        isdir = os.path.isdir(fp)
        items.append({"name": name, "dir": isdir, "size": None if isdir else st.st_size, "modified": st.st_mtime})
    h.send_json({"path": policy.relpath(ws["path"], p), "items": items})


_VERSION_MISSING = "无法核实这个版本，文件已变化或备份不可用。请在文件夹里查看当前文件。"


def _requested_file(h, qs):
    """普通文件按路径打开。成品卡片只读对应交付内容，不按时间猜版本，也不还原文件。"""
    from . import versions
    ws = h.ws_from(qs)
    root = ws["path"]
    rel = _q1(qs, "path") or ""
    p = policy.resolve(root, rel)
    version = _q1(qs, "version")
    if version is None:
        if not os.path.isfile(p):
            raise HTTPError(404, "找不到文件：%s" % rel)
        return p, os.path.basename(p), None
    if len(qs["version"]) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", version):
        raise HTTPError(400, "文件版本号无效")
    rel = policy.relpath(root, p)
    row = h.rt.store.one("SELECT id,session_id,version,hash,size FROM artifacts "
                         "WHERE workspace_id=? AND path=? AND version=?", (ws["id"], rel, int(version)))
    if not row:
        raise HTTPError(404, "找不到这个文件版本")
    if not row["hash"]:
        # 获批改过一次的原件只从交付事件取证，绝不补写成允许自动覆盖的成品。
        proof = h.rt.store.one("SELECT json_extract(payload,'$.delivered_hash') AS digest FROM events "
                               "WHERE session_id=? AND type='artifact' AND json_extract(payload,'$.id')=? "
                               "ORDER BY seq DESC LIMIT 1", (row["session_id"], row["id"]))
        if not proof or not proof["digest"]:
            raise HTTPError(409, _VERSION_MISSING)
        row["hash"] = proof["digest"]

    def candidates():
        yield p
        # 备份目录连同父目录都必须仍在原位置，不能通过链接把读取引到别处。
        for sub in ("", "versions", "trash"):
            directory = os.path.join(os.path.realpath(root), policy.INTERNAL_DIR, sub)
            if os.path.realpath(directory) != os.path.normpath(directory):
                return
        for entry in versions.list_versions(root, rel):
            if entry["size"] == row["size"]:
                yield policy.resolve(root, policy.INTERNAL_DIR + "/" + entry["id"])

    try:
        for candidate in candidates():
            try:
                digest = fstools.verified_hash(candidate, row)
            except OSError:
                continue
            if digest:
                return candidate, os.path.basename(p), digest
    except (OSError, policy.PathError):
        pass
    raise HTTPError(409, _VERSION_MISSING)


@route("GET", "/api/file")
def api_file(h, qs):
    p, name, digest = _requested_file(h, qs)
    ext = os.path.splitext(name)[1].lower()
    with open(p, "rb") as f:
        data = f.read()
    if digest and hashlib.sha256(data).hexdigest() != digest:
        raise HTTPError(409, _VERSION_MISSING)
    attach = "attachment; filename*=UTF-8''%s" % quote(name)
    if _q1(qs, "download") == "1":
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return h.send_bytes(data, ctype, disposition=attach)
    if ext in fstools.TEXT_EXT:
        # 文本一律按纯文本返回（html 也不例外），免得工作区里的网页在界面的源下执行
        return h.send_bytes(fstools._decode(data).encode("utf-8"), "text/plain; charset=utf-8")
    if ext in INLINE_IMAGES:
        return h.send_bytes(data, INLINE_IMAGES[ext])
    h.send_bytes(data, mimetypes.guess_type(name)[0] or "application/octet-stream", disposition=attach)


@route("POST", "/api/open")
def api_open(h, qs):
    """界面上点"打开"：用这台电脑上的默认程序打开工作区里的一个文件，或者在文件夹里把它指出来（agent/sysopen.py）。
    不是 Agent 的工具：只有带口令的界面调得到。程序、脚本、带宏的文件不直接打开，改成在文件夹里指出来。"""
    from . import sysopen
    b = h.body()
    ws = h.ws_from(wid=b.get("workspace"))
    rel = str(b.get("path") or "")
    p = policy.resolve(ws["path"], rel)
    if not os.path.exists(p):
        raise HTTPError(404, "找不到文件：%s" % rel)
    if policy.is_secret(os.path.realpath(p)):
        raise HTTPError(403, "这个位置不能打开。")
    want_reveal = b.get("reveal") is True or os.path.isdir(p)
    how = "reveal" if want_reveal or not sysopen.can_open(p) else "open"
    try:
        (sysopen.reveal if how == "reveal" else sysopen.open_file)(policy.strip_long_prefix(p) if policy.WINDOWS else p)
    except sysopen.OpenError as e:
        raise HTTPError(501 if str(e) == sysopen.NO_WAY else 500, str(e))
    note = ""
    if how == "reveal" and not want_reveal:
        note = "这种文件不替你直接打开，已经在文件夹里指出来了。"
    h.send_json({"ok": True, "how": how, "note": note})


@route("GET", "/api/preview")
def api_preview(h, qs):
    from . import doctext
    p, name, digest = _requested_file(h, qs)
    ext = os.path.splitext(name)[1].lower()
    page, recognize = _q1(qs, "page"), _q1(qs, "recognize", "0")
    if len(qs.get("recognize", ())) > 1 or recognize not in ("0", "1"):
        raise HTTPError(400, "文字识别参数无效")
    recognize = recognize == "1"
    if page is not None and (len(qs["page"]) != 1 or not re.fullmatch(r"[1-9][0-9]{0,6}", page)
                             or not (ext == ".pdf" or ext in doctext.IMAGE_EXT)):
        raise HTTPError(400, "预览页码无效")
    if page is None and ext in INLINE_IMAGES and not recognize:
        return h.send_json({"kind": "image", "text": "", "truncated": False})
    kind = "text" if ext in fstools.TEXT_EXT or not ext else ext.lstrip(".")
    extra = {}
    try:
        if page is not None or ext in doctext.IMAGE_EXT:
            number = int(page or 1)
            text, image, total, note, can = doctext.preview_page(p, number, recognize=recognize)
            extra.update(page=number, pages=total, image=image, can_recognize=can)
            truncated = len(text) > PREVIEW_CHARS
            if ext != ".pdf":
                kind = "image"
        else:
            # 预览不会触发后台 OCR。人工点识别才读取插图文字。
            if ext == ".docx":
                blocks = []
                doc = doctext.read_docx(p, recognize=recognize, blocks=blocks)
            elif ext in (".xlsx", ".xlsm"):
                doc = doctext.read_xlsx(p, grid_limit=PREVIEW_CHARS)
                extra["sheets"] = doc.sheets
            else:
                doc = fstools.read_doc(p, need=PREVIEW_CHARS, recognize=recognize)
            if getattr(doc, "pictures", None):
                extra["can_recognize"] = True
            text = doc.text
            if ext == ".docx" and len(text) <= PREVIEW_CHARS:
                extra["blocks"] = blocks
            note = "。".join(doc.notes)
            if ext == ".pdf" and not recognize:
                extra["pages"] = doc.pages
                empty = [n for n, (_, value) in enumerate(doc.segs, 1) if not value]
                partial = sorted(set(doc.unread) - set(empty))
                notes = []
                if empty:
                    notes.append("第 %s 页没有文字层" % doctext.ranges(empty))
                if partial:
                    notes.append("第 %s 页含大幅图片，只提取了可选文字" % doctext.ranges(partial))
                note = "。".join(notes + ["请切回原页核对。"]) if notes else ""
            truncated = len(text) > PREVIEW_CHARS or not doc.complete
    except doctext.PageRangeError as e:
        raise HTTPError(400, str(e))
    except (ToolError, doctext.DocError) as e:
        kind, text, truncated, note, extra = "unsupported", str(e) + "，可以下载后查看。", False, "", {}
    except Exception as e:
        kind, text, truncated, note, extra = "error", "预览失败：%s" % e, False, "", {}
    if digest:
        try:
            if fstools._snapshot(p)[0] != digest:
                raise HTTPError(409, _VERSION_MISSING)
        except OSError:
            raise HTTPError(409, _VERSION_MISSING)
    h.send_json({"kind": kind, "text": text[:PREVIEW_CHARS], "truncated": truncated,
                 "note": note, **extra})


# ---------------- 上传文件、选文件夹（docs/聊天为主的界面.md 1.2、1.3） ----------------

UPLOAD_DIR = "上传"
UPLOAD_CHUNK = 64 * 1024
UPLOAD_DRAIN = 1024 * 1024        # 出错时最多读掉这么多再回话，免得客户端还在发就被断开、收不到说明
UPLOAD_DRAIN_WAIT = 1.0           # 读掉时最多等几秒没有新数据就不等了
NAME_BYTES = 200                  # 文件名最长多少字节（UTF-8），各平台的上限是 255
WIN_BAD = set('<>:"|?*')          # Windows 文件名不能用的字符（":" 在 NTFS 上还会写进备用数据流）
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


def clean_upload_name(name):
    """上传的文件名清洗：只留最后一段，去掉控制字符、路径分隔符和 Windows 不认的字符。
    清洗后是空的、或者只剩点，返回 None。"""
    if not isinstance(name, str):
        return None
    name = unicodedata.normalize("NFC", name)
    name = re.split(r"[\\/]", name)[-1]
    out = []
    for ch in name:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Zl", "Zp"):       # 控制字符、看不见的格式字符（含文字方向覆盖）
            continue
        out.append("_" if ch in WIN_BAD else ch)
    name = "".join(out).strip().rstrip(". ")
    if not name.strip("."):
        return None
    stem, ext = os.path.splitext(name)
    if stem.split(".")[0].upper() in WIN_RESERVED:
        stem = "_" + stem
    # 太长就截短主名，保留扩展名
    if len(ext.encode("utf-8")) > 20:
        stem, ext = stem + ext, ""
    while stem and len((stem + ext).encode("utf-8")) > NAME_BYTES:
        stem = stem[:-1]
    name = (stem + ext).strip()
    return name if name.strip(".") else None


def _numbered(name, i):
    stem, ext = os.path.splitext(name)
    return "%s(%d)%s" % (stem, i, ext) if i > 1 else name


def _reserve_upload(root, name):
    """在工作区的 上传/ 里占一个不重名的位置：先用 O_EXCL 建一个空文件占住名字（不会覆盖已有文件），
    返回 (相对路径, 绝对路径)。每个候选路径都过路径守卫，而且必须正好落在 上传/ 里。"""
    updir = policy.resolve(root, UPLOAD_DIR, write=True)
    os.makedirs(updir, exist_ok=True)
    updir = policy.resolve(root, UPLOAD_DIR, write=True)       # 建好后再查一遍（防止中途换成符号链接）
    if not os.path.isdir(updir):
        raise HTTPError(400, "工作区里的「%s」不是文件夹" % UPLOAD_DIR)
    for i in range(1, 1000):
        cand = _numbered(name, i)
        rel = UPLOAD_DIR + "/" + cand
        full = os.path.join(updir, cand)
        if os.path.lexists(full):
            continue
        real = policy.resolve(root, rel, write=True)
        if os.path.dirname(real) != updir:
            raise policy.PathError("文件名不合法：%s" % cand)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(real, flags, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        return rel, real
    raise HTTPError(409, "同名文件太多了，换个文件名再传")


def _discard(path):
    try:
        os.remove(path)
    except OSError:
        pass


@route("POST", "/api/upload")
def api_upload(h, qs):
    """请求体是文件的原始字节，存到工作区的 上传/ 里。不覆盖已有文件，重名时加 (2)、(3)。"""
    raw_len = h.headers.get("Content-Length")
    if raw_len is None:
        raise HTTPError(411, "请求里缺少文件长度（Content-Length）")
    try:
        n = int(raw_len)
    except ValueError:
        n = -1
    if n < 0:
        raise HTTPError(400, "文件长度不对")
    box = {"left": n}         # 请求体还剩多少没读
    try:
        res = _save_upload(h, qs, n, box)
    except BaseException:
        # 出错时把没读的请求体读掉一小段再回话，客户端还在发的时候被断开会收不到说明
        # 只等很短的时间：对方不再发了就不等（连接随后关闭）
        left = min(box["left"], UPLOAD_DRAIN)
        try:
            h.connection.settimeout(UPLOAD_DRAIN_WAIT)
            while left > 0:
                chunk = h.rfile.read1(min(UPLOAD_CHUNK, left)) if hasattr(h.rfile, "read1") else h.rfile.read(min(UPLOAD_CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                h.connection.settimeout(None)
            except OSError:
                pass
        raise
    h.send_json(res)


def _save_upload(h, qs, n, box):
    ws = h.ws_from(qs)
    limit = config_mod.upload_max_bytes(h.rt.cfg)
    if n > limit:
        # 按声明的长度先拒绝，一个字节都不落盘
        raise HTTPError(413, "文件太大：上限是 %s MB。" % _mb(limit))
    name = clean_upload_name(_q1(qs, "name"))
    if not name:
        raise HTTPError(400, "文件名不能为空，也不能只有点")
    root = ws["path"]
    if not os.path.isdir(root):
        raise HTTPError(400, "工作区的文件夹不存在了：%s" % root)
    rel, final = _reserve_upload(root, name)
    tmp = None
    got = 0
    try:
        tmpdir = policy.resolve(root, policy.INTERNAL_DIR + "/tmp")
        os.makedirs(tmpdir, exist_ok=True)
        tmp = os.path.join(tmpdir, "upload-%s.part" % secrets.token_hex(8))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(fd, "wb") as f:
            while got < n:
                # 最多读到声明的长度（它已经不超过上限）；读的时候再数一遍，超了立刻停
                chunk = h.rfile.read(min(UPLOAD_CHUNK, n - got))
                if not chunk:
                    break
                got += len(chunk)
                box["left"] = n - got
                if got > limit:
                    raise HTTPError(413, "文件太大：上限是 %s MB。" % _mb(limit))
                f.write(chunk)
        if got != n:
            raise HTTPError(400, "文件没有传完整，请重试")
        os.replace(tmp, final)       # 替换的是上面占位的空文件
        tmp = None
    except BaseException:
        if tmp:
            _discard(tmp)
        _discard(final)
        raise
    h.rt.store.audit_note("upload", "create", "用户上传", "成功", "%s：%s（%d 字节）" % (ws["name"], rel, got))
    return {"path": rel, "name": os.path.basename(rel), "size": got}


def _mb_num(nbytes):
    v = nbytes / 1048576.0
    return int(v) if v == int(v) else round(v, 2)


def _mb(nbytes):
    return str(_mb_num(nbytes))


def check_files(ws, files, home=None):
    """发送、追加消息、分支和模板共用同一套引用边界。"""
    from .references import Workspace
    if files is None:
        return []
    if not isinstance(files, list) or not all(isinstance(x, str) for x in files):
        raise HTTPError(400, "files 应该是文件路径（文字）的列表")
    if len(files) > MAX_FILES:
        raise HTTPError(400, "一次最多附 %d 个文件" % MAX_FILES)
    if not files:
        return []
    scope = Workspace(ws["path"], home)
    out = []
    for rel in files:
        p = scope.resolve(rel)
        norm = os.path.relpath(p, scope.root).replace("\\", "/")
        if norm not in out:
            out.append(norm)
    return out


@route("POST", "/api/pick_folder")
def api_pick_folder(h, qs):
    """弹系统的"选择文件夹"窗口。同一时间只弹一个，已有一个开着时回 409。"""
    lock = h.server.pick_lock
    if not lock.acquire(False):
        raise HTTPError(409, "已经打开了一个选择文件夹的窗口，先在那个窗口里选好或取消")
    try:
        try:
            res = picker.pick_folder()
        except Exception:
            res = {"supported": False}
    finally:
        lock.release()
    if not isinstance(res, dict) or not res.get("supported"):
        return h.send_json({"supported": False})
    path = res.get("path")
    if not isinstance(path, str) or not path:
        return h.send_json({"supported": True, "path": None})
    name = os.path.basename(path.rstrip("/\\")) or path
    h.send_json({"supported": True, "path": path, "name": name})


# ---------------- 记忆 ----------------
# 规格见 docs/记忆设计.md 第 6 节。MemoryError 由 _dispatch 统一转成 400（撤销冲突 409），JSON 里带 error 和 code。

def _memory_ws(h, qs):
    wid = _q1(qs, "workspace")
    if wid:
        h.ws_from(wid=wid)
    return wid or None


@route("GET", "/api/memories")
def api_memories(h, qs):
    store, cfg = h.rt.store, h.rt.cfg
    wid = _memory_ws(h, qs)
    targets = ("user", "workspace") if wid else ("user",)
    st = memory.settings(cfg)
    if st["profile"] or memory.entries(store, wid, memory.PROFILE):
        targets += (memory.PROFILE,)          # 版本 27：画像（推断的）。关掉以后已有的还列着，方便删
    items, use = [], {}
    for t in targets:
        items += memory.entries(store, wid, t)
        use[t] = memory.usage(store, cfg, wid, t)
    h.send_json({"memories": items, "usage": use,
                 "settings": {"enabled": st["enabled"], "auto": st["auto"], "profile": st["profile"]}})


@route("POST", "/api/memories")
def api_memory_add(h, qs):
    b = h.body()
    wid = b.get("workspace_id") or None
    if wid is not None:
        if not isinstance(wid, str):
            raise HTTPError(400, "workspace_id 应该是文字")
        h.ws_from(wid=wid)
    target = b.get("target")
    if target is None:
        target = "workspace" if wid else "user"       # 兼容旧写法：只给 workspace_id
    if target not in ("user", "workspace"):
        raise HTTPError(400, "target 只能是 user 或 workspace")
    if target == "workspace" and not wid:
        raise HTTPError(400, "记到本工作区笔记时要给 workspace_id")
    text = b.get("text")
    if not isinstance(text, str):
        raise HTTPError(400, "text 应该是文字")
    r = memory.add(h.rt.store, h.rt.cfg, wid, target, text, "user")
    h.send_json(dict(r["entry"], log_id=r["log_id"]))


@route("POST", "/api/memories/undo")
def api_memory_undo(h, qs):
    b = h.body()
    lid = b.get("log_id")
    if isinstance(lid, bool) or not isinstance(lid, int):
        raise HTTPError(400, "log_id 应该是整数")
    r = memory.undo(h.rt.store, h.rt.cfg, lid)
    # 那次改动是某个任务里记下的：在那个任务里记一笔，时间线刷新后不再显示"撤销"按钮。不进模型上下文
    sid = r.get("session_id")
    if sid and h.rt.store.session(sid):
        h.rt.emit(sid, "memory_undo", {"log_id": r["log_id"], "memory_id": r["memory_id"]})
    h.send_json(r)


@route("GET", "/api/memories/log")
def api_memory_log(h, qs):
    wid = _memory_ws(h, qs)
    try:
        limit = max(1, min(int(_q1(qs, "limit") or 50), 500))
    except ValueError:
        raise HTTPError(400, "limit 应该是整数")
    h.send_json({"log": memory.log(h.rt.store, wid, limit)})


@route("PATCH", "/api/memories/([\\w-]+)")
def api_memory_edit(h, qs, mid):
    b = h.body()
    if not isinstance(b.get("text"), str):
        raise HTTPError(400, "text 应该是文字")
    r = memory.edit(h.rt.store, h.rt.cfg, mid, b["text"], "user")
    h.send_json(dict(r["entry"], log_id=r["log_id"]))


@route("DELETE", "/api/memories/([\\w-]+)")
def api_memory_del(h, qs, mid):
    r = memory.delete(h.rt.store, h.rt.cfg, mid, "user")
    h.send_json({"ok": True, "log_id": r["log_id"]})


# ---------------- 搜索以前的任务 ----------------

@route("GET", "/api/search")
def api_search(h, qs):
    ws = h.ws_from(qs)
    q = (_q1(qs, "q") or "").strip()
    if not q:
        raise HTTPError(400, "缺少搜索词 q")
    mode = _q1(qs, "mode")
    if mode and not modes.valid(mode):
        raise HTTPError(400, "mode 只能是 %s" % " 或 ".join(modes.IDS))
    h.send_json({"hits": historytools.sidebar_search(h.rt.store, ws["id"], q, mode=mode or None)})


# ---------------- 定时 ----------------

@route("GET", "/api/schedules")
def api_schedules(h, qs):
    wid = _q1(qs, "workspace")
    if wid:
        rows = h.rt.store.q("SELECT * FROM schedules WHERE workspace_id=? ORDER BY created", (wid,))
    else:
        rows = h.rt.store.q("SELECT * FROM schedules ORDER BY created")
    for r in rows:
        r["enabled"] = bool(r["enabled"])
    h.send_json(rows)


def _schedule(h, tid):
    r = h.rt.store.one("SELECT * FROM schedules WHERE id=?", (tid,))
    if not r:
        raise HTTPError(404, "没有这个定时任务")
    r["enabled"] = bool(r["enabled"])
    return r


@route("POST", "/api/schedules")
def api_schedule_add(h, qs):
    b = h.body()
    ws = h.ws_from(wid=b.get("workspace_id"))
    prompt = str(b.get("prompt") or "").strip()
    when = str(b.get("when") or "").strip()
    if not prompt:
        raise HTTPError(400, "要执行的指令不能为空")
    try:
        nxt = next_run(when, time.time())
    except ValueError as e:
        raise HTTPError(400, str(e))
    tid = new_id("t_")
    h.rt.store.x("INSERT INTO schedules(id,workspace_id,prompt,spec,next_run,enabled,created) VALUES(?,?,?,?,?,1,?)",
                 (tid, ws["id"], prompt, when, nxt, now()))
    h.send_json(_schedule(h, tid))


@route("PATCH", "/api/schedules/([\\w-]+)")
def api_schedule_patch(h, qs, tid):
    sc = _schedule(h, tid)
    b = h.body()
    if "enabled" in b:
        on = bool(b["enabled"])
        nxt = sc["next_run"]
        if on and (not nxt or nxt <= time.time()):
            try:
                nxt = next_run(sc["spec"], time.time())     # 重新启用时从现在算下一次，不补跑错过的
            except ValueError as e:
                raise HTTPError(400, str(e))
        h.rt.store.x("UPDATE schedules SET enabled=?, next_run=? WHERE id=?", (1 if on else 0, nxt, tid))
    h.send_json(_schedule(h, tid))


@route("DELETE", "/api/schedules/([\\w-]+)")
def api_schedule_del(h, qs, tid):
    _schedule(h, tid)
    h.rt.store.x("DELETE FROM schedules WHERE id=?", (tid,))
    h.send_json({"ok": True})


# ---------------- 技能、模板 ----------------

@route("GET", "/api/skills")
def api_skills(h, qs):
    # 每项 {name, description, source: builtin | shared | user, origin}；origin 是从外面装进来的技能的来源
    h.send_json(h.rt.skills.index())


INSTRUCTIONS_MAX = 2000


def clean_instructions(v):
    """设置里"对所有对话的要求"：一段文字，最多 2000 字。"""
    if not isinstance(v, str):
        raise HTTPError(400, "instructions 应该是一段文字")
    v = v.replace("\r\n", "\n").strip()
    if len(v) > INSTRUCTIONS_MAX:
        raise HTTPError(400, "太长了：最多 %d 字，现在 %d 字" % (INSTRUCTIONS_MAX, len(v)))
    return v


def _web_patch(cfg, v):
    """设置里的"联网"：开关、用哪家搜索、自建搜索服务的地址、钥匙、能不能搜 GitHub。只留认识的键。"""
    from . import websearch
    if not isinstance(v, dict):
        raise HTTPError(400, "web 应该是对象")
    out = {}
    for k in ("enabled", "github"):
        if k in v:
            if not isinstance(v[k], bool):
                raise HTTPError(400, "web.%s 应该是 true 或 false" % k)
            out[k] = v[k]
    if "provider" in v:
        if v["provider"] not in websearch.PROVIDERS:
            raise HTTPError(400, "web.provider 只能是 %s" % "、".join(websearch.PROVIDERS))
        out["provider"] = v["provider"]
    if "search_url" in v:
        u = str(v["search_url"] or "").strip()
        if u and not re.match(r"^https?://[^\s]+$", u):
            raise HTTPError(400, "搜索服务地址应该是 http:// 或 https:// 开头的地址")
        out["search_url"] = u[:500]
    if "api_key" in v:
        k = v["api_key"]
        if not isinstance(k, str) or len(k) > 500:
            raise HTTPError(400, "web.api_key 应该是一段不超过 500 字的文字")
        if not k.startswith(MASK):                 # 打了码的值是界面原样送回来的：不动原来的
            out["api_key"] = k.strip()
    return out


class _NotASource(Exception):
    def __init__(self, skillhub, hub, text):
        self.skillhub, self.hub, self.text = skillhub, hub, text


def _skill_source(h, body):
    """界面上"安装技能"那一栏给的来源 → (skillhub, hub, src)。电脑上的路径：存密码、密钥的地方和本程序的数据目录不读。"""
    from . import skillhub, policy
    hub = skillhub.get(h.rt)
    try:
        hub.check_enabled()
        src = skillhub.parse_source(str((body or {}).get("source") or ""), base=os.path.expanduser("~"))
    except skillhub.UnknownSource:
        raise _NotASource(skillhub, hub, str((body or {}).get("source") or ""))
    except skillhub.HubError as e:
        raise HTTPError(400, str(e))
    if src["kind"] == "path" and policy.is_secret(os.path.realpath(src["path"]), (h.rt.cfg.home,)):
        raise HTTPError(400, policy.SECRET_TEXT)
    return skillhub, hub, src


@route("POST", "/api/skills/inspect")
def api_skills_inspect(h, qs):
    """看一个来源里有哪些技能（取回来、检查，不安装）。{source} → {source, skills: [...], picks}。"""
    body = h.body() or {}
    try:
        skillhub, hub, src = _skill_source(h, body)
    except _NotASource as e:
        # 输的不是仓库、网址、路径：当成搜索词去找（技能目录 + GitHub）
        try:
            res = e.hub.search(e.text)
        except e.skillhub.HubError as err:
            raise HTTPError(400, str(err))
        h.send_json({"mode": "search", "query": res["query"], "found": res["skills"], "repos": res["repos"], "notes": res["notes"]})
        return
    try:
        entry = hub.fetch(src, fresh=bool(body.get("fresh")))
    except skillhub.HubError as e:
        raise HTTPError(400, str(e))
    h.send_json({"source": src["show"], "remote": skillhub.is_remote(src), "picks": src.get("picks") or [],
                 "skills": [skillhub.describe(sk) for sk in entry["skills"]]})


@route("POST", "/api/skills/install")
def api_skills_install(h, qs):
    """安装选中的技能（用户自己在技能页点的，点了就是同意）。{source, names} → {installed, skipped}。检查没过的照样不装。"""
    body = h.body() or {}
    try:
        skillhub, hub, src = _skill_source(h, body)
    except _NotASource:
        raise HTTPError(400, "认不出这个来源。先点“看看有哪些”。")
    names = [str(x) for x in (body.get("names") or []) if str(x).strip()]
    if not names:
        raise HTTPError(400, "没有选要装哪几个")
    try:
        entry = hub.fetch(src)
        picked, missing = hub.pick(entry, names)
        done, skipped = hub.install(entry, picked, allow_warn=True)
    except skillhub.HubError as e:
        raise HTTPError(400, str(e))
    h.send_json({"installed": done, "source": src["show"],
                 "skipped": [{"name": n, "reason": why} for n, why in skipped] + [{"name": n, "reason": "来源里没有"} for n in missing]})


def _skill_or_404(h, name):
    sk = h.rt.skills.get(name)
    if not sk:
        raise HTTPError(404, "没有这个技能：%s" % name)
    return sk


@route("GET", "/api/skills/([\\w.-]+)")
def api_skill(h, qs, name):
    sk = _skill_or_404(h, name)
    from . import skills as skmod
    u = sk.get("usage") or {}
    h.send_json({"name": sk["name"], "description": sk["description"], "source": sk["source"], "body": sk["body"],
                 "origin": sk.get("origin") or "", "installed": sk.get("installed") or None,
                 "files": h.rt.skills.files(sk["name"]),
                 # 版本 27：是不是自己学的、能不能改、用量、有没有上一份可以改回去、合不合 agentskills.io 的规范
                 "learned": bool(sk.get("learned")), "editable": bool(sk.get("editable")),
                 "usage": {"use_count": int(u.get("use_count") or 0), "last_used": u.get("last_used"),
                           "patch_count": int(u.get("patch_count") or 0), "last_patched": u.get("last_patched"),
                           "created": u.get("created"), "stale": u.get("state") == "stale", "pinned": bool(u.get("pinned"))},
                 "has_backup": bool(sk.get("editable")) and os.path.isfile(sk["path"] + ".bak"),
                 "spec": skmod.check_spec(sk["dir"])})


@route("POST", "/api/skills/([\\w.-]+)/revert")
def api_skill_revert(h, qs, name):
    """把技能改回上一份（后台回顾或对话里改之前留的那份）。再点一次又回到改过的那份。"""
    from . import skills as skmod
    sk = _skill_or_404(h, name)
    if not sk.get("editable"):
        raise HTTPError(400, "这个技能不能改，也就没有上一份")
    if not skmod.revert_skill(h.rt.skills, sk["name"]):
        raise HTTPError(400, "没有上一份可以改回去")
    h.send_json({"ok": True, "body": h.rt.skills.get(sk["name"])["body"]})


@route("POST", "/api/skills/([\\w.-]+)/pin")
def api_skill_pin(h, qs, name):
    """钉住一个自己学的技能：很久没用也不归档。"""
    sk = _skill_or_404(h, name)
    b = h.body()
    if not isinstance(b.get("pinned"), bool):
        raise HTTPError(400, "pinned 应该是 true 或 false")
    if sk["source"] != "user":
        raise HTTPError(400, "只有本机的技能可以钉住")
    h.rt.skills.set_pinned(sk["name"], b["pinned"])
    h.send_json({"ok": True, "pinned": b["pinned"]})


@route("DELETE", "/api/skills/([\\w.-]+)")
def api_skill_del(h, qs, name):
    sk = _skill_or_404(h, name)
    if sk["source"] != "user":
        raise HTTPError(400, "内置技能不能删除")
    root = h.rt.skills.dir_of("user")
    d = os.path.realpath(sk["dir"])
    # 只删数据目录 skills/ 下面的那一个技能文件夹
    if not root or os.path.dirname(d) != os.path.realpath(root):
        raise HTTPError(400, "这个技能不在数据目录的 skills 文件夹里，不能从这里删除")
    shutil.rmtree(d)
    h.rt.skills.forget(sk["name"])
    h.rt.skills.reload()
    h.send_json({"ok": True})


@route("GET", "/api/templates")
def api_templates(h, qs):
    p = os.path.join(h.rt.app_dir, "agent", "templates.json")
    items = []
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as f:
                v = json.load(f)
            items = v if isinstance(v, list) else []
        except (OSError, ValueError):
            items = []
    mode = _q1(qs, "mode")
    if mode:
        if not modes.valid(mode):
            raise HTTPError(400, "mode 只能是 %s" % " 或 ".join(modes.IDS))
        items = [t for t in items if isinstance(t, dict) and modes.norm(t.get("mode")) == mode]
    h.send_json(items)


# ---------------- 资料库（docs/两种模式.md 第 5 节） ----------------

def _svc(h):
    return kbm.get(h.rt)


def _lib_or_404(h, lid):
    lib = kbm.library(h.rt.store, lid)
    if not lib:
        raise HTTPError(404, "没有这个资料库")
    return lib


@route("GET", "/api/libraries")
def api_libraries(h, qs):
    svc = _svc(h)
    h.send_json([kbm.summary(svc, lib) for lib in kbm.libraries(h.rt.store)])


@route("POST", "/api/libraries")
def api_library_add(h, qs):
    b = h.body()
    note = b.get("note") or ""
    if not isinstance(note, str):
        raise HTTPError(400, "note 应该是文字")
    lib = kbm.create_library(h.rt.store, b.get("name"), note)
    h.send_json(kbm.summary(_svc(h), lib))


@route("PATCH", "/api/libraries/([\\w-]+)")
def api_library_patch(h, qs, lid):
    _lib_or_404(h, lid)
    b = h.body()
    lib = kbm.update_library(h.rt.store, lid, b.get("name"), b.get("note"))
    h.send_json(kbm.summary(_svc(h), lib))


@route("DELETE", "/api/libraries/([\\w-]+)")
def api_library_del(h, qs, lid):
    _lib_or_404(h, lid)
    kbm.delete_library(_svc(h), lid)          # 只删索引，不动文件
    h.send_json({"ok": True})


@route("POST", "/api/libraries/([\\w-]+)/sources")
def api_library_source_add(h, qs, lid):
    _lib_or_404(h, lid)
    b = h.body()
    kbm.add_source(h.rt.store, lid, b.get("path"))
    svc = _svc(h)
    svc.indexer.enqueue(lid)                  # 随即开始收录（后台）
    h.send_json(kbm.summary(svc, kbm.library(h.rt.store, lid)))


@route("DELETE", "/api/libraries/([\\w-]+)/sources/([\\w-]+)")
def api_library_source_del(h, qs, lid, sid):
    _lib_or_404(h, lid)
    svc = _svc(h)
    kbm.remove_source(svc, lid, sid)
    h.send_json(kbm.summary(svc, kbm.library(h.rt.store, lid)))


@route("POST", "/api/libraries/([\\w-]+)/reindex")
def api_library_reindex(h, qs, lid):
    _lib_or_404(h, lid)
    svc = _svc(h)
    svc.indexer.enqueue(lid)
    h.send_json(kbm.summary(svc, kbm.library(h.rt.store, lid)))


def _doc_row(d):
    warning = kbm.index_warning(d)
    return {"id": d["id"], "title": d["title"], "path": d["path"], "kind": d.get("kind") or "", "size": d.get("size"),
            "parts": d.get("chunks") or 0, "status": d.get("status") or "ok", "error": d.get("error") or "",
            "mtime": d.get("mtime"), "version_label": d.get("version_label") or "",
            **({"warning": warning} if warning else {})}


@route("GET", "/api/libraries/([\\w-]+)/docs")
def api_library_docs(h, qs, lid):
    _lib_or_404(h, lid)
    sql, args = "SELECT * FROM kb_docs WHERE library_id=?", [lid]
    st = _q1(qs, "status")
    if st:
        if st not in ("ok", "failed", "skipped"):
            raise HTTPError(400, "status 只能是 ok、failed 或 skipped")
        sql += " AND status=?"
        args.append(st)
    rows = h.rt.store.q(sql + " ORDER BY path", tuple(args))
    q = (_q1(qs, "q") or "").strip().lower()
    if q:
        rows = [r for r in rows if q in (r["path"] or "").lower() or q in (r["title"] or "").lower()]
    h.send_json([_doc_row(r) for r in rows])


def _doc_or_404(h, did):
    d = h.rt.store.one("SELECT * FROM kb_docs WHERE id=?", (did,))
    if not d:
        raise HTTPError(404, "没有这个文档")
    return d


@route("GET", "/api/kb/docs/([\\w-]+)/parts")
def api_kb_doc_parts(h, qs, did):
    """切片预览：这份文档切成了哪些片段（带所在的节）。"""
    _doc_or_404(h, did)
    h.send_json(h.rt.store.q("SELECT id, seq, parent, loc, heading, text, tokens FROM kb_parts WHERE doc_id=? ORDER BY seq",
                             (did,)))


@route("GET", "/api/kb/docs/([\\w-]+)/file")
def api_kb_doc_file(h, qs, did):
    """把原文件发给浏览器：文本按纯文本、图片内嵌，其余按附件下载（和 /api/file 一样）。"""
    d = _doc_or_404(h, did)
    p = kbm.doc_abs(h.rt.store, d)
    if not p or not os.path.isfile(p):
        raise HTTPError(404, "原文件已经不在了：%s" % d["path"])
    name = os.path.basename(p)
    with open(p, "rb") as f:
        data = f.read()
    ext = os.path.splitext(p)[1].lower()
    attach = "attachment; filename*=UTF-8''%s" % quote(name)
    if _q1(qs, "download") != "1" and ext in fstools.TEXT_EXT:
        return h.send_bytes(fstools._decode(data).encode("utf-8"), "text/plain; charset=utf-8",
                            disposition="inline; filename*=UTF-8''%s" % quote(name))
    if _q1(qs, "download") != "1" and ext == ".pdf":
        return h.send_bytes(data, "application/pdf", disposition="inline; filename*=UTF-8''%s" % quote(name))
    h.send_bytes(data, OFFICE_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream", disposition=attach)


OFFICE_TYPES = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
                ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}


@route("GET", "/api/kb/parts/([\\w-]+)")
def api_kb_part(h, qs, pid):
    d = kbm.part_detail(h.rt.store, pid)
    if not d:
        raise HTTPError(404, "没有这个片段")
    h.send_json(d)


@route("POST", "/api/kb/search")
def api_kb_search(h, qs):
    """检索测试：{"query", "libraries"?: [id], "top_k"?} → {"hits", "weak", "used", "ms"}。编号从 1 开始，不占对话的编号。"""
    from .kb import retrieve
    b = h.body()
    q = b.get("query")
    if not isinstance(q, str) or not q.strip():
        raise HTTPError(400, "缺少 query")
    libs = kbm.with_answers(h.rt.store, check_libraries(h.rt, b.get("libraries")) or
                            [r["id"] for r in kbm.libraries(h.rt.store)])          # 9.5：标准答案总是参与
    k = b.get("top_k", h.rt.cfg.get("kb", "top_k", default=5))
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 20:
        raise HTTPError(400, "top_k 应该是 1 到 20 的整数")
    svc = _svc(h)
    caps = _caps(h.rt)
    eps = caps.endpoints()
    cw = caps.context_of(eps[0]) if eps else 32768
    res = retrieve.search(svc, [q], libs, top_k=k, context_window=cw)
    hits = retrieve.expand(h.rt.store, res["hits"], [q])
    for i, x in enumerate(hits, 1):
        x["n"] = i
    _, kept = retrieve.render(hits, retrieve.budget(cw))
    # 弱命中（覆盖率低于 kb.min_cover）不算找到，另放在 weak 里给管理员看"差点匹配上什么"
    weak = retrieve.expand(h.rt.store, res.get("weak") or [], [q])
    for i, x in enumerate(weak, 1):
        x["n"] = i
    h.send_json({"hits": [retrieve.public(x) for x in kept], "weak": [retrieve.public(x) for x in weak],
                 "used": res["used"], "ms": res["ms"]})


# ---------------- 反馈和标准答案（docs/两种模式.md 9.5） ----------------

@route("POST", "/api/sessions/([\\w-]+)/feedback")
def api_feedback(h, qs, sid):
    """{"seq", "rating": "up" | "down" | null, "note"?} → 写一条 feedback 事件，返回它的 payload {"seq", "rating", "note"}。"""
    _session_or_404(h.rt, sid)
    h.send_json(feedback.record(h.rt, sid, h.body()))


@route("GET", "/api/kb/answers")
def api_answers(h, qs):
    h.send_json(feedback.list_answers(h.rt.store))


@route("POST", "/api/kb/answers")
def api_answer_add(h, qs):
    item, _ = feedback.save_answer(h.rt, h.body())
    h.send_json(item)


@route("PATCH", "/api/kb/answers/([\\w-]+)")
def api_answer_patch(h, qs, aid):
    h.send_json(feedback.update_answer(h.rt, aid, h.body()))


@route("DELETE", "/api/kb/answers/([\\w-]+)")
def api_answer_del(h, qs, aid):
    feedback.delete_answer(h.rt, aid)
    h.send_json({"ok": True})


# 旧的 /api/kb（按工作区）保留一版，内部转到新的实现：工作区对应的资料库
@route("GET", "/api/kb")
def api_kb(h, qs):
    ws = h.ws_from(qs)
    store = h.rt.store
    lib = store.one("SELECT * FROM kb_libraries WHERE workspace_id=? ORDER BY created LIMIT 1", (ws["id"],))
    if not lib:
        return h.send_json([])
    out = []
    for d in store.q("SELECT * FROM kb_docs WHERE library_id=? ORDER BY added DESC", (lib["id"],)):
        p = kbm.doc_abs(store, d)
        rel = policy.relpath(ws["path"], p) if p else d["path"]
        out.append({"id": d["id"], "workspace_id": ws["id"], "path": rel, "title": d["title"], "mtime": d["mtime"],
                    "chunks": d["chunks"], "added": d["added"], "library_id": lib["id"], "status": d.get("status")})
    h.send_json(out)


@route("POST", "/api/kb")
def api_kb_add(h, qs):
    b = h.body()
    ws = h.ws_from(wid=b.get("workspace_id"))
    p = policy.resolve(ws["path"], str(b.get("path") or ""))
    if not os.path.exists(p):
        raise HTTPError(404, "找不到：%s" % b.get("path"))
    h.send_json(kbtools.add_path(h.rt.store, ws, p, _svc(h)))


@route("DELETE", "/api/kb/([\\w-]+)")
def api_kb_del(h, qs, did):
    if not h.rt.store.one("SELECT id FROM kb_docs WHERE id=?", (did,)):
        raise HTTPError(404, "没有这个文档")
    svc = _svc(h)
    with svc.indexer.ingest_lock:
        try:
            svc.vectors().delete_docs([did])
        except Exception:
            pass
        with h.rt.store.tx():
            kbm.delete_doc_rows(h.rt.store, [did])
    h.send_json({"ok": True})


# ---------------- 设置与审计 ----------------

def _risk_name(t):
    if isinstance(t.risk, str):
        return t.risk
    return getattr(t.risk, "shown", None) or "overwrite"   # 按情况判定的：读文件按"只读"显示，新建或覆盖按较高的一级显示


@route("GET", "/api/settings")
def api_settings(h, qs):
    conf = copy.deepcopy(h.rt.cfg.data)
    for e in conf.get("endpoints") or []:
        e["api_key"] = mask_key(e.get("api_key"))
    for k in ("asr", "embedding", "rerank", "web"):
        if isinstance(conf.get(k), dict) and (k != "web" or conf[k].get("api_key")):
            conf[k]["api_key"] = mask_key(conf[k].get("api_key"))
    # 多端接入（版本 28）：聊天平台的 token、secret 一样打码
    from .gateway import platforms as _gp
    for name, pc in (((conf.get("gateway") or {}).get("platforms") or {}).items() if isinstance(conf.get("gateway"), dict) else []):
        cls = _gp.ADAPTERS.get(name)
        if cls is not None and isinstance(pc, dict):
            for f in cls.FIELDS:
                if f.get("secret") and pc.get(f["key"]):
                    pc[f["key"]] = mask_key(pc[f["key"]])
            pc.pop("_offset", None)
    tools = [{"name": t.name, "desc": t.desc, "risk": _risk_name(t), "setting": h.rt.store.tool_setting(t.name) or "default"}
             for t in REGISTRY.values()]
    from . import egress, capability
    outside = [capability.ep_name(e, i) for i, e in enumerate(h.rt.cfg.get("endpoints") or [])
               if isinstance(e, dict) and e.get("base_url") and not egress.endpoint_inside(e, h.rt.cfg)]
    h.send_json({"config": conf, "tools": tools, "privacy": {"outside_models": outside}})


@route("POST", "/api/settings")
def api_settings_set(h, qs):
    b = h.body()
    bad = [k for k in b if k not in SETTINGS_KEYS and k not in SETTINGS_EXT]
    if bad:
        raise HTTPError(400, "不能修改这些设置：%s" % "、".join(bad))
    for k, fn in list(SETTINGS_EXT.items()):
        if k in b:
            b[k] = fn(h, b[k])
    if "approval_mode" in b and b["approval_mode"] not in ("manual", "auto", "full"):
        raise HTTPError(400, "批准模式只能是 manual、auto 或 full")
    if "desktop" in b and (not isinstance(b["desktop"], dict) or set(b["desktop"]) != {"enabled"}
                           or type(b["desktop"]["enabled"]) is not bool):
        raise HTTPError(400, "桌面操作只接受 enabled 开关")
    if "subagents" in b:
        sub = b["subagents"]
        if not isinstance(sub, dict) or set(sub) - {"auto_split", "max_parallel", "max_tasks", "strategy"}:
            raise HTTPError(400, "分工设置只能包含自动拆分、分工策略、并行上限和分组上限")
        if "strategy" in sub and sub["strategy"] not in ("adaptive", "groups"):
            raise HTTPError(400, "分工策略只能是 adaptive 或 groups")
        if "auto_split" in sub and type(sub["auto_split"]) is not bool:
            raise HTTPError(400, "自动拆分应该是开或关")
        for key, limit in (("max_parallel", 16), ("max_tasks", 32)):
            if key in sub and (type(sub[key]) is not int or not 1 <= sub[key] <= limit):
                raise HTTPError(400, "%s 应该是 1 到 %d 的整数" % (key, limit))
    if "budgets" in b:
        bd = b["budgets"]
        if not isinstance(bd, dict):
            raise HTTPError(400, "budgets 应该是对象")
        if "sub_agent_steps" in bd and (type(bd["sub_agent_steps"]) is not int
                                        or not 0 <= bd["sub_agent_steps"] <= 1000000):
            raise HTTPError(400, "每组步数应为 0（不限）到 1000000 之间的整数")
        if "reconnect_seconds" in bd and (type(bd["reconnect_seconds"]) is not int
                                           or not 0 <= bd["reconnect_seconds"] <= 86400):
            raise HTTPError(400, "自动重连时长应为 0（关闭）到 86400 之间的整数秒数")
        for k in ("max_steps", "max_minutes"):          # 0 = 不限（版本 33）
            if k in bd and (isinstance(bd[k], bool) or not isinstance(bd[k], (int, float)) or not 0 <= bd[k] <= 1000000):
                raise HTTPError(400, "budgets.%s 应该是 0（不限）或者一个正数" % k)
    if "privacy" in b:                               # 版本 33「资料不外传」
        pv = b["privacy"]
        if not isinstance(pv, dict) or any(k not in ("keep_inside", "inside_hosts") for k in pv):
            raise HTTPError(400, "privacy 只能改 keep_inside 和 inside_hosts")
        if "keep_inside" in pv and not isinstance(pv["keep_inside"], bool):
            raise HTTPError(400, "privacy.keep_inside 应该是 true 或 false")
        if "inside_hosts" in pv:
            hosts = pv["inside_hosts"]
            if not isinstance(hosts, list) or len(hosts) > 50:
                raise HTTPError(400, "公司自己的网址最多写 50 个")
            clean = []
            for x in hosts:
                x = str(x or "").strip().lower()
                if "://" in x:
                    from . import egress
                    x = egress.host_of(x)
                x = x.rstrip(".")
                if not x:
                    continue
                if not INSIDE_HOST_RE.match(x) or "." not in x.lstrip("*."):
                    raise HTTPError(400, "「%s」不像一个网址。写域名，例如 oa.example.com；一整个公司的域名写 *.example.com" % x)
                if x not in clean:
                    clean.append(x)
            pv["inside_hosts"] = clean
    if "instructions" in b:
        b["instructions"] = clean_instructions(b["instructions"])
    if "user_location" in b:
        from . import whereami
        try:
            b["user_location"] = whereami.clean_location(b["user_location"])
        except ValueError as e:
            raise HTTPError(400, str(e))
    if "model" in b:
        if not isinstance(b["model"], dict):
            raise HTTPError(400, "model 应该是对象")
        if "caps" in b["model"]:
            raise HTTPError(400, "model.caps 只能写在配置文件里")
        if "local_ocr" in b["model"] and type(b["model"]["local_ocr"]) is not bool:
            raise HTTPError(400, "本机文字识别只能选择开启或关闭")
    if "browser" in b:
        b["browser"] = _browser_patch(b["browser"])
    if "endpoints" in b:
        if not isinstance(b["endpoints"], list) or not all(isinstance(e, dict) and e.get("base_url") for e in b["endpoints"]):
            raise HTTPError(400, "endpoints 应该是带 base_url 的对象列表")
        for e in b["endpoints"]:
            if "context_window" in e and e["context_window"] is not None:
                v = e["context_window"]
                if not isinstance(v, int) or isinstance(v, bool) or v < 4096:
                    raise HTTPError(400, "端点的 context_window 应该是 4096 以上的整数")
            if e.get("context_window") is None:
                e.pop("context_window", None)
            if "max_output" in e and e["max_output"] is not None:       # 这个模型一次最多写多少（版本 34，设置 → 模型里能填）
                v = e["max_output"]
                if not isinstance(v, int) or isinstance(v, bool) or not 256 <= v <= 1_000_000:
                    raise HTTPError(400, "端点的 max_output 应该是 256 到 1000000 之间的整数")
            if e.get("max_output") is None:
                e.pop("max_output", None)
            _endpoint_options(e)
            if "caps" in e and e["caps"] is not None:
                e["caps"] = _caps_patch(e["caps"])
            if e.get("caps") is None:
                e.pop("caps", None)
        old = h.rt.cfg.get("endpoints") or []
        for e in b["endpoints"]:
            k = e.get("api_key")
            if isinstance(k, str) and k.startswith(MASK):
                e["api_key"] = _saved_model_key(old, e["base_url"], e.get("name"), k)
    if "web" in b:
        b["web"] = _web_patch(h.rt.cfg, b["web"])
    if "mcp_servers" in b and not isinstance(b["mcp_servers"], dict):
        raise HTTPError(400, "mcp_servers 应该是对象")
    for name, conf in (b.get("mcp_servers") or {}).items():
        # 连接器：本机启动的写 command，远程的写 url（版本 21）
        if not isinstance(conf, dict) or not (conf.get("command") or conf.get("url")):
            raise HTTPError(400, "连接器「%s」要写 command（本机启动）或 url（远程）" % name)
        if conf.get("url") and not re.match(r"^https?://[^\s]+$", str(conf["url"]).strip()):
            raise HTTPError(400, "连接器「%s」的 url 要以 http:// 或 https:// 开头" % name)
        if "headers" in conf and not (isinstance(conf["headers"], dict) and all(isinstance(v, str) for v in conf["headers"].values())):
            raise HTTPError(400, "连接器「%s」的 headers 应该是 名字 → 文字 的对象" % name)
    if "asr" in b:
        b["asr"] = _asr_patch(h.rt.cfg, b["asr"])
    if "memory" in b:
        m = b["memory"]
        if not isinstance(m, dict):
            raise HTTPError(400, "memory 应该是对象")
        bad = [k for k in m if k not in ("enabled", "auto", "profile")]
        if bad:
            raise HTTPError(400, "记忆设置在这里只能改 enabled、auto 和 profile，其余写在配置文件里：%s" % "、".join(bad))
        if not all(isinstance(v, bool) for v in m.values()):
            raise HTTPError(400, "memory.enabled、memory.auto、memory.profile 应该是 true 或 false")
    if "skills" in b:
        # 版本 27：这里只能改"技能自己学不学"；装技能的来源等写在配置文件里
        k = b["skills"]
        if not isinstance(k, dict):
            raise HTTPError(400, "skills 应该是对象")
        bad = [x for x in k if x != "auto_learn"]
        if bad:
            raise HTTPError(400, "技能设置在这里只能改 auto_learn，其余写在配置文件里：%s" % "、".join(bad))
        if k.get("auto_learn") not in ("auto", "ask", "off"):
            raise HTTPError(400, "skills.auto_learn 只能是 auto、ask 或 off")
    if "ui" in b:
        u = b["ui"]
        if not isinstance(u, dict):
            raise HTTPError(400, "ui 应该是对象")
        bad = [k for k in u if k not in ("theme", "background")]
        if bad:
            raise HTTPError(400, "界面设置只能改 theme 和 background：%s" % "、".join(bad))
        if "theme" in u and not (isinstance(u["theme"], str) and THEME_RE.match(u["theme"])):
            raise HTTPError(400, "主题名只能是 1 到 32 个小写字母、数字或短横线")
        if "background" in u:
            # 背景照片（版本 24）：这里只能调"遮罩"有多实；照片本身只能经 /api/ui/background 上传、去掉
            g = u["background"]
            if not isinstance(g, dict) or [k for k in g if k != "veil"]:
                raise HTTPError(400, "背景这里只能改 veil；换照片请用“添加照片”")
            v = g.get("veil")
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not (BG_VEIL[0] <= v <= BG_VEIL[1]):
                raise HTTPError(400, "veil 应该是 %s 到 %s 之间的数" % BG_VEIL)
            u["background"] = {"veil": round(float(v), 2)}
    for k in ("embedding", "rerank"):
        if k in b:
            b[k] = _model_service_patch(h.rt.cfg, k, b[k])
    if "kb" in b:
        b["kb"] = _kb_patch(b["kb"])
    old_sig = _embed_sig(h.rt.cfg)
    # 两个窗口可能已同时读完请求体。临写入前在同一把锁下核对显示值与公司锁。
    with h.rt.cfg.sync_lock:
        if "approval_mode" in b:
            h.check_approval_mode(b)
            if h.rt.cfg.locked_value(("approval_mode",))[0]:
                raise HTTPError(409, "批准方式已由公司统一设置，请刷新。", "approval_changed")
        if "endpoints" in b and _endpoints_locked(h.rt):
            raise HTTPError(409, "模型服务已由公司统一设置，请刷新。", "models_changed")
        h.rt.cfg.update(b)
    if _embed_sig(h.rt.cfg) != old_sig:
        svc = _svc(h)
        svc.embed_alive = None
        svc.indexer.enqueue_all()           # 换了向量模型：旧向量作废，后台重新算（收录线程开头会检查）
    if "mcp_servers" in b:
        h.rt.reset_mcp()
    if "endpoints" in b or set(b.get("model", {})) - {"local_ocr"}:
        _caps(h.rt).reprobe_async()       # 改了端点或模型：后台重探
    for fn in list(SETTINGS_AFTER):
        fn(h, b)
    result = {"ok": True}
    if "endpoints" in b:
        # 供设置页在保存后刷新模型卡片和密钥占位符，不回传明文密钥。
        result["config"] = {"endpoints": [dict(e, api_key=mask_key(e.get("api_key")))
                                          for e in h.rt.cfg.get("endpoints") or []]}
    h.send_json(result)


def _served(ep, timeout=4):
    """这个模型服务上实际有哪些模型（GET {base_url}/models）。返回 (在不在线, [模型名], 说明)。"""
    from . import capability
    j = capability.ping(ep, timeout=timeout, report_http=True)
    if j in (401, 403):
        return None, [], "服务拒绝了模型列表请求（HTTP %d），请检查密钥或访问权限" % j
    if isinstance(j, int):
        if j >= 500:
            return False, [], "连不上模型服务（HTTP %d）" % j
        return None, [], "模型列表不可用（HTTP %d），可在设置里手填模型名" % j
    if j is None:
        return False, [], "连不上这个地址"
    data = j.get("data") if isinstance(j, dict) else None
    ids = []
    for d in (data if isinstance(data, list) else []):
        v = d.get("id") if isinstance(d, dict) else None
        if isinstance(v, str) and v.strip() and v not in ids:
            ids.append(v)
    return True, ids[:200], ("" if ids else "连上了，但它没给出模型列表，模型名要自己填")


def _endpoints_locked(rt):
    """模型服务是不是公司共享目录锁定的（docs/借鉴开源项目.md 5.3）。"""
    return any(path and path[0] == "endpoints" for path in rt.cfg.locked_paths())


def _same_front(rt, ep):
    now = [e for e in (rt.cfg.get("endpoints") or []) if isinstance(e, dict)]
    return bool(now) and (now[0].get("base_url"), now[0].get("name"), now[0].get("model")) == \
        (ep.get("base_url"), ep.get("name"), ep.get("model"))


def _bg_dir(rt):
    return os.path.join(rt.cfg.home, "ui")


def _bg_kind(data):
    """按文件开头认是哪种图片（不信扩展名和界面说的类型）。认不出返回 None。"""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _bg_state(rt):
    g = rt.cfg.get("ui", "background") or {}
    name = str(g.get("image") or "")
    if not BG_NAME.match(name) or not os.path.isfile(os.path.join(_bg_dir(rt), name)):
        name = ""
    v = g.get("veil")
    veil = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and BG_VEIL[0] <= v <= BG_VEIL[1] else 0.82
    return {"image": name, "veil": veil}


@route("GET", "/api/ui/background")
def api_bg_get(h, qs):
    """背景照片本身（版本 24）。没有就 404。"""
    st = _bg_state(h.rt)
    if not st["image"]:
        raise HTTPError(404, "没有背景照片")
    with open(os.path.join(_bg_dir(h.rt), st["image"]), "rb") as f:
        data = f.read()
    h.send_bytes(data, BG_TYPES[st["image"].rsplit(".", 1)[1]])


@route("POST", "/api/ui/background")
def api_bg_set(h, qs):
    """换背景照片：{data: base64}（界面已经缩小并转成 JPEG）。只认 JPEG / PNG / WebP，存在数据目录的 ui/ 下，旧的那张删掉。
    → {image, veil}。照片只在这台电脑上，不发给模型。"""
    import base64, binascii
    raw = (h.body() or {}).get("data")
    if not isinstance(raw, str) or not raw:
        raise HTTPError(400, "没有收到照片")
    if "," in raw[:80] and raw.startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPError(400, "照片的内容不对")
    if len(data) > BG_MAX:
        raise HTTPError(413, "照片太大了（超过 8 MB）")
    kind = _bg_kind(data)
    if kind is None:
        raise HTTPError(400, "只能用 JPEG、PNG 或 WebP 图片")
    d = _bg_dir(h.rt)
    os.makedirs(d, exist_ok=True)
    name = "bg-%s.%s" % (time.strftime("%Y%m%d-%H%M%S"), kind)
    tmp = os.path.join(d, name + ".part")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, os.path.join(d, name))
    for old in os.listdir(d):
        if old != name and (BG_NAME.match(old) or old.endswith(".part")):
            try:
                os.remove(os.path.join(d, old))
            except OSError:
                pass
    h.rt.cfg.update({"ui": {"background": {"image": name}}})
    h.send_json(_bg_state(h.rt))


@route("DELETE", "/api/ui/background")
def api_bg_del(h, qs):
    """去掉背景照片：文件删掉，设置清空。"""
    d = _bg_dir(h.rt)
    if os.path.isdir(d):
        for old in os.listdir(d):
            if BG_NAME.match(old) or old.endswith(".part"):
                try:
                    os.remove(os.path.join(d, old))
                except OSError:
                    pass
    h.rt.cfg.update({"ui": {"background": {"image": ""}}})
    h.send_json(_bg_state(h.rt))


@route("GET", "/api/models")
def api_models(h, qs):
    """/模型 的选择卡片（版本 23）：配了哪几个模型服务，每个服务上现在实际有哪些模型（现问，几个服务同时问）。
    → {services: [{index, name, base_url, model, alive, models: [...], note}], locked}。排在最前面的那个服务的 model 就是正在用的。"""
    import threading
    eps = [e for e in (h.rt.cfg.get("endpoints") or []) if isinstance(e, dict)]
    out = [{"index": i, "name": e.get("name") or "", "base_url": e.get("base_url") or "", "model": e.get("model") or "",
            "alive": None, "models": [], "note": "还没问到"} for i, e in enumerate(eps)]

    def one(i, ep):
        alive, ids, note = _served(ep)
        out[i].update(alive=alive, models=ids, note=note)
    ths = [threading.Thread(target=one, args=(i, e), daemon=True) for i, e in enumerate(eps)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(6)
    h.send_json({"services": out, "locked": _endpoints_locked(h.rt)})


def _saved_model_key(endpoints, url, name, masked):
    """只在原服务内复用占位符。模型卡片的位置可能已因为删除、调序或改地址而改变。"""
    candidates = [e for e in endpoints if isinstance(e, dict)
                  and str(e.get("base_url") or "").rstrip("/") == str(url).rstrip("/")
                  and mask_key(e.get("api_key")) == masked]
    named = [e for e in candidates if e.get("name") == name]
    keys = {e["api_key"] for e in (named or candidates)}
    if len(keys) != 1:
        raise HTTPError(400, "模型服务地址或密钥已变化。请重新填写这个服务的密钥，无需密钥时请留空。")
    return keys.pop()


@route("POST", "/api/models/list")
def api_models_list(h, qs):
    """设置里填模型服务时"读取模型列表"（版本 23）：按填的地址和密钥问一次，保存之前就能挑模型。
    {base_url, api_key, internal, name} → {ok, models: [...], note}。密钥是打码的就沿用已存的那个。"""
    b = h.body() or {}
    url = str(b.get("base_url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPError(400, "地址要以 http:// 或 https:// 开头，一般以 /v1 结尾。")
    key = b.get("api_key")
    if isinstance(key, str) and key.startswith(MASK):
        key = _saved_model_key(h.rt.cfg.get("endpoints") or [], url, b.get("name"), key)
    ep = {"base_url": url, "api_key": key or "", "internal": b.get("internal") is not False}
    alive, ids, note = _served(ep, timeout=6)
    h.send_json({"ok": alive, "models": ids, "note": note})


@route("POST", "/api/model")
def api_model_pick(h, qs):
    """换模型：{name: 服务名或模型名}（版本 21）把那个服务排到最前面；
    {service: 第几个或服务名, model: 模型名}（版本 23）把那个服务上的模型换成选中的，并排到最前面。→ {endpoints: [...], current}。
    几个服务都能用时，程序先用排在前面的（看图这类硬条件不够格时照旧会换别的）。"""
    body = h.body() or {}
    with h.rt.cfg.sync_lock:
        if _endpoints_locked(h.rt):
            raise HTTPError(409, "模型是公司统一配置的，这里换不了。")
        return _pick_model(h, body)


def _pick_model(h, body):
    eps = [e for e in (h.rt.cfg.get("endpoints") or []) if isinstance(e, dict)]
    if "service" in body:
        svc, model = body.get("service"), str(body.get("model") or "").strip()
        if isinstance(svc, int) and not isinstance(svc, bool):
            hit = [svc] if 0 <= svc < len(eps) else []
        else:
            hit = [i for i, e in enumerate(eps) if str(svc or "").strip() and str(svc).strip() == str(e.get("name") or "")]
        if len(hit) != 1:
            raise HTTPError(404, "没有这个模型服务。")
        if not model:
            raise HTTPError(400, "要用哪个模型？")
        i = hit[0]
        if "expected" in body and body["expected"] != {key: eps[i].get(key) or "" for key in ("name", "base_url", "model")}:
            raise HTTPError(409, "模型服务列表已变化，请重新选择。", "models_changed")
        new = copy.deepcopy(eps)
        changed = new[i].get("model") != model
        new[i]["model"] = model
        if changed:
            # 换了模型：手写的上下文大小和能力是给原来那个模型写的，不带过去（新的重新探测）
            new[i].pop("context_window", None)
            new[i].pop("max_output", None)
            new[i].pop("max_images", None)
            new[i].pop("image_tokens", None)
            new[i].pop("thinking_request", None)
            new[i].pop("caps", None)
        if i != 0 or changed:
            h.rt.cfg.update({"endpoints": [new[i]] + new[:i] + new[i + 1:]})
            if not _same_front(h.rt, new[i]):
                raise HTTPError(409, "模型是公司统一配置的，这里换不了。")
            _caps(h.rt).reprobe_async()
        cur = [e for e in (h.rt.cfg.get("endpoints") or []) if isinstance(e, dict)]
        h.send_json({"current": {"name": cur[0].get("name") or "", "model": cur[0].get("model") or ""},
                     "endpoints": [{"name": e.get("name") or "", "model": e.get("model") or ""} for e in cur]})
        return
    want = str(body.get("name") or "").strip().lower()
    if not want:
        raise HTTPError(400, "要换成哪个模型？")
    hit = [i for i, e in enumerate(eps) if want in (str(e.get("name") or "").lower(), str(e.get("model") or "").lower())]
    if not hit:
        hit = [i for i, e in enumerate(eps) if want in str(e.get("name") or "").lower() or want in str(e.get("model") or "").lower()]
    if len(hit) != 1:
        names = "、".join(str(e.get("name") or e.get("model") or "") for e in eps)
        raise HTTPError(404 if not hit else 400, ("没有叫这个名字的模型。" if not hit else "有好几个都对得上，写全一点。") + "现在配了：" + names)
    i = hit[0]
    if i != 0:
        order = [eps[i]] + eps[:i] + eps[i + 1:]
        h.rt.cfg.update({"endpoints": copy.deepcopy(order)})
        now_eps = [e for e in (h.rt.cfg.get("endpoints") or []) if isinstance(e, dict)]
        if not now_eps or (now_eps[0].get("name"), now_eps[0].get("model")) != (eps[i].get("name"), eps[i].get("model")):
            raise HTTPError(409, "模型是公司统一配置的，这里换不了。")
        _caps(h.rt).reprobe_async()
    cur = [e for e in (h.rt.cfg.get("endpoints") or []) if isinstance(e, dict)]
    h.send_json({"current": {"name": cur[0].get("name") or "", "model": cur[0].get("model") or ""},
                 "endpoints": [{"name": e.get("name") or "", "model": e.get("model") or ""} for e in cur]})


def _embed_sig(cfg):
    from .kb import embed as emb
    return emb.signature(cfg)


EMBED_KEYS = {"embedding": ("engine", "base_url", "model", "api_key", "dims", "batch", "query_prefix"),
              "rerank": ("engine", "base_url", "model", "api_key")}
ENGINES = {"embedding": ("off", "openai"), "rerank": ("off", "vllm")}


def _model_service_patch(cfg, key, p):
    """向量模型、重排模型的设置（docs/两种模式.md 2.4）。回传打码的密钥时沿用原来的。"""
    if not isinstance(p, dict):
        raise HTTPError(400, "%s 应该是对象" % key)
    bad = [k for k in p if k not in EMBED_KEYS[key]]
    if bad:
        raise HTTPError(400, "不能修改这些设置：%s" % "、".join("%s.%s" % (key, k) for k in bad))
    out = dict(p)
    if "engine" in out and out["engine"] not in ENGINES[key]:
        raise HTTPError(400, "%s.engine 只能是 %s" % (key, " 或 ".join(ENGINES[key])))
    for k in ("base_url", "model", "api_key", "query_prefix"):
        if k in out:
            if out[k] is None:
                out[k] = ""
            if not isinstance(out[k], str):
                raise HTTPError(400, "%s.%s 应该是文字" % (key, k))
            if k in ("base_url", "model"):
                out[k] = out[k].strip()
    if "dims" in out:
        v = out["dims"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 65536:
            raise HTTPError(400, "embedding.dims 应该是 0 以上的整数（0 表示用模型给的长度）")
    if "batch" in out:
        v = out["batch"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 256:
            raise HTTPError(400, "embedding.batch 应该是 1 到 256 的整数")
    if isinstance(out.get("api_key"), str) and out["api_key"].startswith(MASK):
        out["api_key"] = (cfg.get(key) or {}).get("api_key", "")
    return out


def _kb_patch(p):
    if not isinstance(p, dict):
        raise HTTPError(400, "kb 应该是对象")
    bad = [k for k in p if k not in ("top_k", "min_cover", "min_sim") and k not in KB_KEYS_EXT]
    if bad:
        raise HTTPError(400, "资料库的设置在这里只能改 top_k、min_cover、min_sim，其余写在配置文件里：%s" % "、".join(bad))
    p = dict(p)
    for k, fn in list(KB_KEYS_EXT.items()):
        if k in p:
            p[k] = fn(p[k])
    v = p.get("top_k")
    if "top_k" in p and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 20):
        raise HTTPError(400, "kb.top_k 应该是 1 到 20 的整数")
    for k in ("min_cover", "min_sim"):
        v = p.get(k)
        if k in p and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1):
            raise HTTPError(400, "kb.%s 应该是 0 到 1 之间的数" % k)
    return dict(p)


@route("POST", "/api/settings/test_embedding")
def api_settings_test_embedding(h, qs):
    """试着算一个向量：{"ok", "dims", "ms", "error"}。请求体可带 {embedding: {...}} 测还没保存的设置（不会保存）。"""
    from .kb import embed as emb
    b = h.body()
    override = None
    raw = b.get("embedding") if isinstance(b.get("embedding"), dict) else {k: b[k] for k in EMBED_KEYS["embedding"] if k in b}
    if raw:
        override = _model_service_patch(h.rt.cfg, "embedding", raw)
        override["engine"] = "openai"
    res = emb.probe(h.rt.cfg, override)
    cur, tried = emb.conf(h.rt.cfg), emb.conf(h.rt.cfg, override)
    if all(cur[k] == tried[k] for k in ("base_url", "model", "dims")):       # 测的就是现在用的那个：记下在不在线
        svc = _svc(h)
        svc.mark_embed(res["ok"], res["error"])
        if res["ok"]:
            svc.embed_dims = res["dims"]
    h.send_json(res)


def _domains(v, key):
    if not isinstance(v, list):
        raise HTTPError(400, "browser.%s 应该是域名列表" % key)
    out = []
    for x in v:
        if not isinstance(x, str):
            raise HTTPError(400, "browser.%s 里应该都是域名" % key)
        d = x.strip().strip(".").strip().lower()
        if not DOMAIN_RE.match(d) or ".." in d:
            raise HTTPError(400, "不是合法的域名：%s" % x)
        if d not in out:
            out.append(d)
    return out


def _browser_patch(p):
    """操作网页的设置（docs/操控电脑.md 2.5、第 9 节）：这里只能改 enabled、allowed_domains、blocked_domains、view，
    其余写在配置文件里。"""
    if not isinstance(p, dict):
        raise HTTPError(400, "browser 应该是对象")
    bad = [k for k in p if k not in ("enabled", "allowed_domains", "blocked_domains", "view", "own", "max_actions")]
    if bad:
        raise HTTPError(400, "操作网页的设置在这里只能改 enabled、allowed_domains、blocked_domains、view、own、max_actions，其余写在配置文件里：%s"
                        % "、".join(bad))
    out = {}
    if "max_actions" in p:              # 一次最多在网页上做多少个动作，0 = 不限（版本 33）
        n = p["max_actions"]
        if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 100000:
            raise HTTPError(400, "browser.max_actions 应该是 0（不限）或者一个正整数")
        out["max_actions"] = n
    if "view" in p:
        if p["view"] not in ("panel", "window", "own"):
            raise HTTPError(400, "browser.view 只能是 panel（在程序里的网页面板看）、window（单独的浏览器窗口）或 own（你自己的 Chrome）")
        out["view"] = p["view"]
    if "own" in p:
        o = p["own"]
        if not isinstance(o, dict) or [k for k in o if k not in ("sites", "port")]:
            raise HTTPError(400, "browser.own 只认 sites、port")
        oo = {}
        if "sites" in o:
            from . import browser as bmod
            oo["sites"] = _domains(o["sites"], "own.sites")
            local = [d for d in oo["sites"] if bmod.is_local(d)]
            if local:
                raise HTTPError(400, "本机地址不能加进“你自己的 Chrome”的网站名单：%s" % "、".join(local))
        if "port" in o:
            if not isinstance(o["port"], int) or isinstance(o["port"], bool) or not 1024 <= o["port"] <= 65535:
                raise HTTPError(400, "browser.own.port 应该是 1024 到 65535 之间的数")
            oo["port"] = o["port"]
        out["own"] = oo
    if "enabled" in p:
        if not isinstance(p["enabled"], bool):
            raise HTTPError(400, "browser.enabled 应该是 true 或 false")
        out["enabled"] = p["enabled"]
    for k in ("allowed_domains", "blocked_domains"):
        if k in p:
            out[k] = _domains(p[k], k)
    return out


def _endpoint_options(ep):
    """服务兼容选项。对本机保存和公司下发的设置做同样的校验。"""
    for key in ("max_images", "image_tokens", "context_from_name", "thinking_request"):
        if ep.get(key) is None:
            ep.pop(key, None)
    for key, label in (("max_images", "每次请求的图片上限"), ("image_tokens", "每张图预留的 token 数")):
        if key in ep and (type(ep[key]) is not int or not 1 <= ep[key] <= 2**31 - 1):
            raise HTTPError(400, label + "应为正整数，留空可自动调整。")
    if "context_from_name" in ep and type(ep["context_from_name"]) is not bool:
        raise HTTPError(400, "是否允许按公开型号估算上下文应为布尔值。")
    if ep.get("thinking_request", "auto") not in ("auto", "server", "deepseek_off", "template_off"):
        raise HTTPError(400, "请选择支持的思考参数格式。")


def _caps_patch(c):
    """端点自己的 caps：{"tools": bool, "vision": bool, "pointing": "pixel" | "norm1000" | false}，值可以是 null（不写）。"""
    if not isinstance(c, dict):
        raise HTTPError(400, "caps 应该是对象")
    bad = [k for k in c if k not in CAPS_KEYS]
    if bad:
        raise HTTPError(400, "caps 只认 tools、vision、pointing：%s" % "、".join(bad))
    out = {}
    for k, v in c.items():
        if v is None:
            continue
        if k == "pointing":
            if v not in ("pixel", "norm1000", False):
                raise HTTPError(400, "caps.pointing 只能是 pixel、norm1000 或 false")
        elif not isinstance(v, bool):
            raise HTTPError(400, "caps.%s 应该是 true 或 false" % k)
        out[k] = v
    return out


@route("POST", "/api/settings/tool")
def api_settings_tool(h, qs):
    b = h.body()
    name, setting = b.get("tool"), b.get("setting")
    if setting not in ("allow", "ask", "deny", "default") and (name, setting) != ("read_file", "allow_inside"):
        raise HTTPError(400, "setting 只能是 allow、ask、deny 或 default")
    if not isinstance(name, str) or not name:
        raise HTTPError(400, "缺少 tool")
    if name not in REGISTRY and not name.startswith("mcp_"):
        raise HTTPError(404, "没有这个工具：%s" % name)
    with h.rt.cv, h.rt.cfg.sync_lock:
        h.check_approval_mode(b)
        h.rt.set_tool_setting(name, setting)
    h.rt.emit(None, "settings_changed", {}, store=False)
    h.send_json({"ok": True})


@route("POST", "/api/settings/test")
def api_settings_test(h, qs):
    llm = h.rt.llm_factory()
    ping = getattr(llm, "ping", None)
    h.send_json(ping() if ping else [])


def _asr_patch(cfg, p):
    """校验语音识别设置的补丁。回传打码的密钥时沿用原来的密钥。"""
    if not isinstance(p, dict):
        raise HTTPError(400, "asr 应该是对象")
    bad = [k for k in p if k not in ("engine", "language", "max_seconds") + ASR_STR_KEYS]
    if bad:
        raise HTTPError(400, "不能修改这些语音识别设置：%s" % "、".join(bad))
    out = dict(p)
    if "engine" in out and out["engine"] not in voice.ENGINES:
        raise HTTPError(400, "识别方式只能是 off、vllm 或 sherpa")
    if "language" in out:
        lang = voice.norm_language(out["language"])
        if lang is None:
            raise HTTPError(400, "语言只能是自动、zh 或 en")
        out["language"] = lang
    if "max_seconds" in out:
        v = out["max_seconds"]
        if isinstance(v, bool) or not isinstance(v, int) or not 5 <= v <= 600:
            raise HTTPError(400, "max_seconds 应该是 5 到 600 之间的整数")
    for k in ASR_STR_KEYS:
        if k in out:
            if out[k] is None:
                out[k] = ""
            if not isinstance(out[k], str):
                raise HTTPError(400, "%s 应该是文字" % k)
            out[k] = out[k].strip() if k != "api_key" else out[k]
    if isinstance(out.get("api_key"), str) and out["api_key"].startswith(MASK):
        out["api_key"] = (cfg.get("asr") or {}).get("api_key", "")
    return out


@route("POST", "/api/transcribe")
def api_transcribe(h, qs):
    """请求体是原始 WAV 字节。音频只在内存里处理，不落盘、不进账本和审计。"""
    ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype not in ("audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"):
        raise HTTPError(415, "录音要以 audio/wav 格式发送")
    try:
        n = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        raise HTTPError(400, "请求长度不对")
    if n <= 0:
        raise HTTPError(400, "没有收到录音。")
    if n > MAX_AUDIO_BODY:
        raise HTTPError(400, "录音太大（超过 20 MB），请分几段说。")
    data = h.rfile.read(n)
    lang = _q1(qs, "lang")
    try:
        res = voice.transcribe(h.rt.cfg, data, lang)
    except voice.ASRError as e:
        raise HTTPError(e.code, e.msg)
    finally:
        data = None
    h.send_json(res)


@route("POST", "/api/settings/test_asr")
def api_settings_test_asr(h, qs):
    """用 1 秒静音走一遍识别引擎。请求体可带 {asr: {...}} 测试还没保存的设置（不会保存）。"""
    b = h.body()
    conf = dict(h.rt.cfg.get("asr") or {})
    if b.get("asr") is not None:
        conf.update(_asr_patch(h.rt.cfg, b["asr"]))
    h.send_json(voice.probe_engine({"asr": conf}))


@route("GET", "/api/audit")
def api_audit(h, qs):
    try:
        limit = max(1, min(int(_q1(qs, "limit") or 100), 1000))
    except ValueError:
        raise HTTPError(400, "limit 应该是整数")
    h.send_json(h.rt.store.q("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)))


# ---- 第十轮（docs/借鉴开源项目.md）新加的接口各在自己的模块里 ----
# 模块里用 route / replace_route 登记接口，用 SETTINGS_EXT 等登记设置；这里只负责把它们载进来。放在文件最后：
# 那时上面的名字都已经定义好了，模块里可以放心 from .server import …
from . import api_kbops, api_kernel, api_shared, api_browser, api_hooks, api_queue, api_gateway, api_own_chrome  # noqa: E402,F401
