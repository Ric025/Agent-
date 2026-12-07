"""用你自己的 Chrome（版本 30）：本机的中转。

浏览器扩展（CompanyAgent/chrome-extension/）用 chrome.debugger 接上你 Chrome 里「助手」那一组标签页，连到这里；
这里对内装成一个 Chrome 的调试端点，程序里原来那套 Playwright 代码（打开、看页面、点、填）不用改就能操作这些标签页。

学的是 OpenClaw 的 Chrome 扩展中转（extensions/browser/src/browser/extension-relay）：扩展负责标签页的准入和
chrome.debugger，中转负责给 Playwright 合成 Target.* 那一层。Claude in Chrome、Codex 的 Chrome 扩展也都是
"装一个扩展、在你自己的 Chrome 里操作"。没学 Hermes、pi 的"复制一份你的浏览器资料"：要读浏览器的资料目录
（cookie、保存的密码），我们的规矩是任何时候都不读（agent/policy.py 的 SECRET_DIRS）。

安全：
- 只听 127.0.0.1。
- 扩展那一头：Origin 必须是 chrome-extension://；双方用配对码里的密钥做一次挑战应答（HMAC），密钥本身不在网上传，
  占了这个端口的别的程序既冒充不了这里，也冒充不了扩展。
- Playwright 那一头：网址里带一个每次启动随机生成的口令；带 Origin 头（网页发起的连接都带）一律拒绝。
- 只给 Playwright 看这次由程序自己开的标签页；你自己的其他标签页它看不到（扩展那边还有一道：只认「助手」组里的）。
- 打开网址前核对"允许的网站"名单（browser.own.sites），名单外的不去。
- 关浏览器的命令（Browser.close）只断开这个连接，不会关你的 Chrome。"""
from __future__ import annotations
import base64, hashlib, hmac, json, os, queue, secrets, threading, time
from urllib.parse import urlsplit

PROTOCOL = 2        # 2（版本 31）：扩展自己拦去名单以外的跳转。1 的扩展不认 2 的握手，连不上——要在 chrome://extensions 里重新加载扩展
KEY_FILE = "own-chrome.json"
CODE_PREFIX = "CA1"
CONTEXT_ID = "ca-own-chrome"
BROWSER_TARGET = "ca-browser"
CALL_TIMEOUT = 30
HANDSHAKE_TIMEOUT = 10
PING_EVERY = 20
MAX_MESSAGE = 64 * 1024 * 1024
# 中转自己回答的浏览器级命令（chrome.debugger 碰不到浏览器这一层；照浏览器默认的来就行）
ACK_BROWSER = {"Browser.setDownloadBehavior", "Target.setDiscoverTargets", "Target.setRemoteLocations", "Browser.grantPermissions",
               "Browser.resetPermissions", "Target.setPauseOnStart", "Browser.setUserAgentOverride"}


class RelayError(Exception):
    pass


# ---------------- 密钥和配对码 ----------------

def _b64(b):
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def load_key(home, renew=False):
    """配对用的密钥：32 字节随机数，存在数据目录的 own-chrome.json（只有本人能读）。"""
    path = os.path.join(home, KEY_FILE)
    if not renew:
        try:
            with open(path, encoding="utf-8") as f:
                k = _unb64(json.load(f)["key"])
            if len(k) == 32:
                return k
        except (OSError, ValueError, KeyError, TypeError):
            pass
    k = secrets.token_bytes(32)
    os.makedirs(home, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"key": _b64(k), "created": time.time()}, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return k


def pairing_code(port, key):
    """贴进扩展里的那一串：CA1.端口.密钥。当密码看待。"""
    return "%s.%d.%s" % (CODE_PREFIX, int(port), _b64(key))


def parse_code(code):
    parts = (code or "").strip().split(".")
    if len(parts) != 3 or parts[0] != CODE_PREFIX or not parts[1].isdigit():
        raise ValueError("配对码不对")
    k = _unb64(parts[2])
    if len(k) != 32:
        raise ValueError("配对码不对")
    return int(parts[1]), k


def proof(key, role, nonce):
    """挑战应答：role 是 extension 或 relay（两边各证明一次），nonce 是对方出的随机数。"""
    return hmac.new(key, ("ca-own-chrome|%d|%s|%s" % (PROTOCOL, role, nonce)).encode("utf-8"), hashlib.sha256).hexdigest()


def host_ok(url, sites):
    """网址是不是在允许的网站里（about:blank 永远可以）。"""
    from . import browser as bmod
    u = (url or "").strip()
    if u in ("", "about:blank"):
        return True
    try:
        p = urlsplit(u)
    except ValueError:
        return False
    if p.scheme not in ("http", "https"):
        return False
    return bmod.domain_match(bmod.norm_host(p.hostname or ""), sites or [])


# ---------------- 中转 ----------------

class Relay:
    """一个中转：一个扩展连接（后连的顶掉先连的），任意个 Playwright 连接（实际只有程序自己那一个）。"""

    def __init__(self, home, port, sites=lambda: [], key=None):
        self.home, self.port = home, int(port)
        self.key = key or load_key(home)
        self.sites = sites
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.ext = None                 # 扩展的连接
        self.ext_info = {}              # hello 里的版本信息
        self.ext_since = None
        self.tabs = {}                  # 扩展报上来的「助手」组里的标签页：tabId → {url, title, active}
        self.targets = {}               # 已接上调试的标签页：tabId → targetId
        self.created = set()            # 这次由程序开的标签页（只把这些给 Playwright 看）
        self.created_at = {}            # tabId → 开的时间：刚开的几秒里，扩展报的标签页清单可能还没算上它
        self.pending = {}               # seq → [Event, 结果, 错误]
        self.seq = 0
        self.clients = set()
        self.server = None
        self.thread = None
        self.error = ""
        self.last_refused = ""          # 最近一次握手没通过的原因（设置页显示）
        self.blocked_host, self.blocked_at = "", None

    # ---- 起停 ----
    def start(self):
        try:
            from websockets.sync.server import serve
        except Exception:
            raise RelayError("缺 websockets 这个包。重新运行一次启动脚本会装上。")
        try:
            try:
                self.server = serve(self._handler, "127.0.0.1", self.port, process_request=self._check,
                                    max_size=MAX_MESSAGE, compression=None, ping_interval=None)
            except TypeError:           # 老一点的 websockets 同步服务没有 ping_interval
                self.server = serve(self._handler, "127.0.0.1", self.port, process_request=self._check,
                                    max_size=MAX_MESSAGE, compression=None)
        except OSError as e:
            raise RelayError("端口 %d 被占了（%s）。在设置里换一个端口。" % (self.port, e.strerror or e))
        self.port = self.server.socket.getsockname()[1]
        self.thread = threading.Thread(target=self.server.serve_forever, name="own-chrome-relay", daemon=True)
        self.thread.start()
        threading.Thread(target=self._pinger, name="own-chrome-ping", daemon=True).start()
        return self

    def stop(self):
        srv, self.server = self.server, None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
        for c in list(self.clients):
            c.close()
        ext = self.ext
        if ext is not None:
            try:
                ext.close()
            except Exception:
                pass

    @property
    def running(self):
        return self.server is not None

    @property
    def cdp_url(self):
        return "ws://127.0.0.1:%d/cdp/%s" % (self.port, self.token)

    def code(self):
        return pairing_code(self.port, self.key)

    def connected(self):
        return self.ext is not None

    def status(self):
        with self.lock:
            return {"running": self.running, "port": self.port, "connected": self.ext is not None,
                    "browser": self.ext_info.get("browserVersion") or "", "extension": self.ext_info.get("extensionVersion") or "",
                    "since": self.ext_since, "tabs": len([t for t in self.created if t in self.tabs]),
                    "refused": self.last_refused, "blocked": self.blocked_host, "blocked_at": self.blocked_at}

    def push_sites(self):
        """名单改了：告诉扩展。"""
        ext = self.ext
        if ext is not None:
            try:
                ext.send(json.dumps({"type": "sites", "sites": list(self.sites() or [])}))
            except Exception:
                pass

    def _pinger(self):
        """隔一会儿给扩展发个 ping：消息往来让 Chrome 不把扩展的后台挂起。"""
        while self.server is not None:
            time.sleep(PING_EVERY)
            ext = self.ext
            if ext is not None:
                try:
                    ext.send(json.dumps({"type": "ping"}))
                except Exception:
                    pass

    # ---- 连接 ----
    def _check(self, conn, request):
        path = request.path.split("?", 1)[0]
        origin = request.headers.get("Origin")
        if path == "/extension":
            if not (origin or "").startswith("chrome-extension://"):
                return conn.respond(403, "只接受浏览器扩展的连接\n")
            return None
        if hmac.compare_digest(path.encode("utf-8", "replace"), ("/cdp/" + self.token).encode()):
            if origin:
                return conn.respond(403, "不接受网页发起的连接\n")
            return None
        return conn.respond(404, "\n")

    def _handler(self, conn):
        path = conn.request.path.split("?", 1)[0]
        if path == "/extension":
            self._serve_extension(conn)
        else:
            client = CdpClient(self, conn)
            with self.lock:
                self.clients.add(client)
            try:
                client.run()
            finally:
                with self.lock:
                    self.clients.discard(client)
                client.close()

    # ---- 扩展那一头 ----
    def _serve_extension(self, conn):
        nonce = secrets.token_hex(16)
        conn.send(json.dumps({"type": "challenge", "protocol": PROTOCOL, "nonce": nonce}))
        try:
            hello = json.loads(conn.recv(timeout=HANDSHAKE_TIMEOUT))
        except Exception:
            self.last_refused = "扩展没有回应握手（多半是旧版本的扩展：在 chrome://extensions 里点它的“重新加载”）"
            return
        if not isinstance(hello, dict) or hello.get("type") != "hello" or hello.get("protocol") != PROTOCOL \
                or not hmac.compare_digest(str(hello.get("proof") or ""), proof(self.key, "extension", nonce)):
            self.last_refused = "配对码不对（扩展里贴的和设置页上的不一样）"
            try:
                conn.send(json.dumps({"type": "refused", "reason": "pairing"}))
                conn.close(4001, "pairing")
            except Exception:
                pass
            return
        theirs = str(hello.get("nonce") or "")
        if len(theirs) < 16:
            self.last_refused = "扩展的握手不完整"
            return
        # sites：只允许去的网站。扩展自己再守一道：整页的跳转去名单以外的，请求发出去之前就拦下（版本 31）
        conn.send(json.dumps({"type": "welcome", "protocol": PROTOCOL, "proof": proof(self.key, "relay", theirs),
                              "sites": list(self.sites() or [])}))
        with self.lock:
            old, self.ext = self.ext, conn
            self.ext_info = {k: str(hello.get(k) or "")[:200] for k in ("userAgent", "browserVersion", "extensionVersion")}
            self.ext_since = time.time()
            self.last_refused = ""
            self.targets.clear()
            self._set_tabs(hello.get("tabs"))
        if old is not None:
            try:
                old.close(4000, "replaced")
            except Exception:
                pass
        try:
            for raw in conn:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self._on_ext(msg)
        except Exception:
            pass
        finally:
            with self.lock:
                if self.ext is conn:
                    self.ext = None
                    gone = list(self.targets)
                    self.targets.clear()
                    for seq, slot in list(self.pending.items()):
                        slot[2] = "你的 Chrome 断开了"
                        slot[0].set()
                else:
                    gone = []
            for tab in gone:
                self._tab_gone(tab, "extension disconnected")

    def _on_ext(self, msg):
        t = msg.get("type")
        if t in ("result", "error"):
            with self.lock:
                slot = self.pending.get(msg.get("seq"))
            if slot:
                if t == "result":
                    slot[1] = msg.get("result")
                else:
                    slot[2] = str(msg.get("message") or "出错了")
                slot[0].set()
        elif t == "cdpEvent":
            tab, method = msg.get("tabId"), msg.get("method")
            if isinstance(tab, int) and isinstance(method, str):
                if method in ("Page.frameNavigated",) and not msg.get("sessionId"):
                    fr = (msg.get("params") or {}).get("frame") or {}
                    if not fr.get("parentId") and tab in self.tabs:
                        self.tabs[tab]["url"] = fr.get("url") or self.tabs[tab]["url"]
                for c in list(self.clients):
                    c.on_event(tab, msg.get("sessionId"), method, msg.get("params") or {})
        elif t == "tabs":
            with self.lock:
                before = dict(self.tabs)
                self._set_tabs(msg.get("tabs"))
                now = time.time()
                for tab, info in before.items():         # 刚开的标签页：清单可能是放进组之前算的，先留着
                    if tab not in self.tabs and now - self.created_at.get(tab, 0) < 3:
                        self.tabs[tab] = info
                gone = set(before) - set(self.tabs)
            for tab in gone:
                self._tab_gone(tab, "tab left the group")
        elif t == "detached":
            tab = msg.get("tabId")
            with self.lock:
                self.targets.pop(tab, None)
            self._tab_gone(tab, str(msg.get("reason") or ""))
        elif t == "blocked":
            self.blocked_host = str(msg.get("host") or "")[:200]       # 扩展拦下了一次去名单以外的跳转（设置页显示最近一次）
            self.blocked_at = time.time()
        elif t == "pong":
            pass

    def _set_tabs(self, tabs):
        out = {}
        for x in tabs if isinstance(tabs, list) else []:
            if isinstance(x, dict) and isinstance(x.get("tabId"), int):
                out[x["tabId"]] = {"url": str(x.get("url") or "")[:4000], "title": str(x.get("title") or "")[:500],
                                   "active": bool(x.get("active"))}
        self.tabs = out

    def _tab_gone(self, tab, reason):
        with self.lock:
            self.created.discard(tab)
        for c in list(self.clients):
            c.tab_gone(tab)

    def call(self, body, timeout=CALL_TIMEOUT):
        """给扩展发一条命令，等它回。扩展没连上、超时、出错都抛 RelayError（原话）。"""
        with self.lock:
            ext = self.ext
            if ext is None:
                raise RelayError("你的 Chrome 还没连上：确认 Chrome 开着、装了扩展并贴了配对码。")
            self.seq += 1
            seq = self.seq
            slot = [threading.Event(), None, None]
            self.pending[seq] = slot
        try:
            ext.send(json.dumps(dict(body, seq=seq)))
            if not slot[0].wait(timeout):
                raise RelayError("你的 Chrome %d 秒没有回应。" % timeout)
            if slot[2] is not None:
                raise RelayError(slot[2])
            return slot[1]
        except RelayError:
            raise
        except Exception as e:
            raise RelayError("发给你的 Chrome 失败：%s" % e)
        finally:
            with self.lock:
                self.pending.pop(seq, None)

    # ---- 标签页 ----
    def ensure_attached(self, tab):
        with self.lock:
            tid = self.targets.get(tab)
        if tid:
            return tid
        r = self.call({"type": "attach", "tabId": tab}) or {}
        tid = str(r.get("targetId") or "")
        if not tid:
            raise RelayError("接不上这个标签页")
        with self.lock:
            self.targets[tab] = tid
        return tid

    def create_tab(self, url):
        if not host_ok(url, self.sites()):
            raise RelayError("这个网站不在“你自己的 Chrome”允许的名单里：%s" % url)
        r = self.call({"type": "createTab", "url": url or "about:blank"}) or {}
        tab, tid = r.get("tabId"), str(r.get("targetId") or "")
        if not isinstance(tab, int) or not tid:
            raise RelayError("新标签页没开成")
        with self.lock:
            self.targets[tab] = tid
            self.created.add(tab)
            self.created_at[tab] = time.time()
            self.tabs.setdefault(tab, {"url": url or "about:blank", "title": "", "active": False})
        return tab, tid

    def tab_by_target(self, tid):
        with self.lock:
            for tab, t in self.targets.items():
                if t == tid:
                    return tab
        return None

    def visible(self):
        """给 Playwright 看的标签页：这次由程序开的、还在「助手」组里的。"""
        with self.lock:
            return [t for t in self.created if t in self.tabs]

    def target_info(self, tab):
        with self.lock:
            info = self.tabs.get(tab) or {}
            tid = self.targets.get(tab) or ""
        return {"targetId": tid, "type": "page", "title": info.get("title") or "", "url": info.get("url") or "about:blank",
                "attached": True, "canAccessOpener": False, "browserContextId": CONTEXT_ID}

    def browser_info(self):
        return {"targetId": BROWSER_TARGET, "type": "browser", "title": "", "url": "", "attached": True, "canAccessOpener": False}


class CdpClient:
    """一个 Playwright 连接。同一个会话的命令按顺序处理，不同会话之间并行（Chrome 自己也是这样）。"""

    def __init__(self, relay, conn):
        self.relay, self.conn = relay, conn
        self.auto_attach = False
        self.sessions = {}              # 我们给的会话 → {"tab": tabId, "primary": bool}
        self.browser_sessions = set()   # Target.attachToBrowserTarget 给的会话：当浏览器这一层用
        self.primary = {}               # tabId → 主会话
        self.child = {}                 # Chrome 给的子会话（iframe、worker）→ tabId
        self.queues = {}
        self.lock = threading.RLock()
        self.closed = False

    def close(self):
        self.closed = True
        for q in list(self.queues.values()):
            q.put(None)
        try:
            self.conn.close()
        except Exception:
            pass

    def send(self, obj):
        if self.closed:
            return
        try:
            self.conn.send(json.dumps(obj))
        except Exception:
            self.closed = True

    def respond(self, req, result):
        out = {"id": req.get("id"), "result": result if result is not None else {}}
        if req.get("sessionId"):
            out["sessionId"] = req["sessionId"]
        self.send(out)

    def fail(self, req, message, code=-32000):
        out = {"id": req.get("id"), "error": {"code": code, "message": message}}
        if req.get("sessionId"):
            out["sessionId"] = req["sessionId"]
        self.send(out)

    def run(self):
        for raw in self.conn:
            try:
                req = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(req, dict) or "id" not in req or not isinstance(req.get("method"), str):
                continue
            key = req.get("sessionId") or ""
            with self.lock:
                q = self.queues.get(key)
                if q is None:
                    q = self.queues[key] = queue.Queue()
                    threading.Thread(target=self._worker, args=(q,), name="own-chrome-cdp", daemon=True).start()
            q.put(req)

    def _worker(self, q):
        while not self.closed:
            req = q.get()
            if req is None:
                return
            try:
                self.handle(req)
            except RelayError as e:
                self.fail(req, str(e))
            except Exception as e:
                self.fail(req, "中转出错：%s" % e)

    # ---- 事件 ----
    def on_event(self, tab, child, method, params):
        if child:
            with self.lock:
                if child not in self.child:
                    return
                if method == "Target.attachedToTarget" and params.get("sessionId"):
                    self.child[params["sessionId"]] = tab
            self.send({"method": method, "params": params, "sessionId": child})
            if method == "Target.detachedFromTarget":
                with self.lock:
                    self.child.pop(params.get("sessionId"), None)
            return
        with self.lock:
            sid = self.primary.get(tab)
            if not sid:
                return
            if method == "Target.attachedToTarget" and params.get("sessionId"):
                self.child[params["sessionId"]] = tab
        self.send({"method": method, "params": params, "sessionId": sid})
        if method == "Target.detachedFromTarget":
            with self.lock:
                self.child.pop(params.get("sessionId"), None)

    def announce(self, tab):
        """把一个标签页告诉 Playwright（Target.attachedToTarget）。"""
        with self.lock:
            if tab in self.primary:
                return self.primary[tab]
        self.relay.ensure_attached(tab)
        sid = "ca-%d-%s" % (tab, secrets.token_hex(4))
        with self.lock:
            self.sessions[sid] = {"tab": tab, "primary": True}
            self.primary[tab] = sid
        self.send({"method": "Target.attachedToTarget",
                   "params": {"sessionId": sid, "targetInfo": self.relay.target_info(tab), "waitingForDebugger": False}})
        return sid

    def tab_gone(self, tab):
        with self.lock:
            sid = self.primary.pop(tab, None)
            tid = None
            for s, v in list(self.sessions.items()):
                if v["tab"] == tab:
                    self.sessions.pop(s, None)
            for c, t in list(self.child.items()):
                if t == tab:
                    self.child.pop(c, None)
        if sid:
            tid = self.relay.targets.get(tab) or ""
            self.send({"method": "Target.detachedFromTarget", "params": {"sessionId": sid, "targetId": tid}})

    # ---- 命令 ----
    def handle(self, req):
        sid = req.get("sessionId")
        if not sid or sid in self.browser_sessions:
            return self.browser_command(req)
        with self.lock:
            s = self.sessions.get(sid)
            child_tab = self.child.get(sid)
        if s is not None:
            return self.tab_command(req, s["tab"], None)
        if child_tab is not None:
            return self.tab_command(req, child_tab, sid)
        return self.fail(req, "Session not found: %s" % sid, -32001)

    def browser_command(self, req):
        m, p = req["method"], req.get("params") or {}
        r = self.relay
        if m == "Browser.getVersion":
            if not r.connected():
                raise RelayError("你的 Chrome 还没连上")
            info = r.ext_info
            return self.respond(req, {"protocolVersion": "1.3", "product": info.get("browserVersion") or "Chrome/0",
                                      "revision": "ca-own-chrome", "userAgent": info.get("userAgent") or "", "jsVersion": ""})
        if m in ACK_BROWSER:
            return self.respond(req, {})
        if m == "Browser.close":
            self.respond(req, {})               # 不关你的 Chrome，只断开这个连接
            return self.close()
        if m == "Target.getBrowserContexts":
            return self.respond(req, {"browserContextIds": []})
        if m == "Target.getTargetInfo":
            tid = p.get("targetId")
            if not tid or tid == BROWSER_TARGET:
                return self.respond(req, {"targetInfo": r.browser_info()})
            tab = r.tab_by_target(tid)
            if tab is None:
                return self.fail(req, "No target with given id found", -32602)
            return self.respond(req, {"targetInfo": r.target_info(tab)})
        if m == "Target.getTargets":
            return self.respond(req, {"targetInfos": [r.target_info(t) for t in r.visible()]})
        if m == "Target.setAutoAttach":
            if req.get("sessionId"):
                return self.respond(req, {})
            self.auto_attach = p.get("autoAttach") is not False
            if self.auto_attach:
                for tab in r.visible():
                    try:
                        self.announce(tab)
                    except RelayError:
                        pass
            return self.respond(req, {})
        if m == "Target.attachToBrowserTarget":
            s = "ca-browser-" + secrets.token_hex(4)
            with self.lock:
                self.browser_sessions.add(s)
            return self.respond(req, {"sessionId": s})
        if m == "Target.createTarget":
            tab, tid = r.create_tab(p.get("url") or "about:blank")
            if self.auto_attach:
                self.announce(tab)              # 先告诉 Playwright 有这个页面，再回 targetId（它拿到回答就去找这个页面）
            return self.respond(req, {"targetId": tid})
        if m in ("Target.closeTarget", "Target.activateTarget", "Target.attachToTarget"):
            tab = r.tab_by_target(p.get("targetId"))
            if tab is None or tab not in r.created:
                return self.fail(req, "No target with given id found", -32602)
            if m == "Target.closeTarget":
                r.call({"type": "closeTab", "tabId": tab})
                return self.respond(req, {"success": True})
            if m == "Target.activateTarget":
                r.call({"type": "activateTab", "tabId": tab})
                return self.respond(req, {})
            r.ensure_attached(tab)
            s = "ca-%d-%s" % (tab, secrets.token_hex(4))
            with self.lock:
                self.sessions[s] = {"tab": tab, "primary": False}
            return self.respond(req, {"sessionId": s})
        if m == "Target.detachFromTarget":
            s = p.get("sessionId")
            with self.lock:
                v = self.sessions.get(s)
                if v and not v["primary"]:
                    self.sessions.pop(s, None)
            return self.respond(req, {})
        return self.fail(req, "'%s' wasn't found" % m, -32601)

    def tab_command(self, req, tab, child):
        m, p = req["method"], req.get("params") or {}
        r = self.relay
        if child is None:
            if m == "Target.getTargetInfo":
                return self.respond(req, {"targetInfo": r.target_info(tab)})
            if m == "Page.navigate" and not host_ok(p.get("url"), r.sites()):
                return self.fail(req, "这个网站不在“你自己的 Chrome”允许的名单里：%s" % p.get("url"))
        body = {"type": "cdp", "tabId": tab, "method": m, "params": p}
        if child:
            body["sessionId"] = child
        return self.respond(req, r.call(body))


# ---------------- 在程序里的位置 ----------------

DEFAULT_PORT = 18799
_lock = threading.Lock()
NOT_CONNECTED = ("你的 Chrome 还没连上。请确认：Chrome 开着；装了“本机办公助手”扩展（设置 → 操作网页 → 你自己的 Chrome 里有步骤）；"
                 "扩展里贴了配对码。也可以先换回“程序里的网页面板”。")


def own_mode(cfg):
    return str(cfg.get("browser", "view", default="panel") or "panel") == "own"


def own_conf(cfg):
    o = cfg.get("browser", "own", default={}) or {}
    port = o.get("port", DEFAULT_PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        port = DEFAULT_PORT             # 0：让系统挑一个空的（测试用）
    sites = [str(x).strip().lower() for x in (o.get("sites") or []) if str(x).strip()]
    return {"port": port, "sites": sites}


def get(rt, start=True):
    """程序的中转（rt.own_relay）。start：没起就起。起不来抛 RelayError。"""
    with _lock:
        r = getattr(rt, "own_relay", None)
        if r is not None and r.running:
            return r
        if not start:
            return r
        conf = own_conf(rt.cfg)
        r = Relay(rt.cfg.home, conf["port"], sites=lambda: own_conf(rt.cfg)["sites"])
        try:
            r.start()
        except RelayError as e:
            r.error = str(e)
            rt.own_relay = r
            raise
        rt.own_relay = r
        return r


def stop(rt):
    with _lock:
        r = getattr(rt, "own_relay", None)
        rt.own_relay = None
    if r is not None:
        r.stop()


def sync(rt):
    """按设置起停：选了"你自己的 Chrome"就起（扩展才连得上），换走了就停。端口改了就重起。返回出错的原话或空。"""
    if not own_mode(rt.cfg):
        stop(rt)
        return ""
    r = getattr(rt, "own_relay", None)
    want = own_conf(rt.cfg)["port"]
    if r is not None and r.running and want and r.port != want:
        stop(rt)
    try:
        get(rt).push_sites()
        return ""
    except RelayError as e:
        return str(e)


def status(rt):
    """设置页要看的：开没开、连没连上、配对码、扩展的文件夹、允许的网站。"""
    conf = own_conf(rt.cfg)
    r = getattr(rt, "own_relay", None)
    st = r.status() if r is not None and r.running else {"running": False, "port": conf["port"], "connected": False,
                                                          "browser": "", "extension": "", "since": None, "tabs": 0, "refused": "",
                                                          "blocked": "", "blocked_at": None}
    st["error"] = (r.error if r is not None and not r.running else "") or ""
    st["mode"] = own_mode(rt.cfg)
    st["sites"] = conf["sites"]
    key = r.key if r is not None else load_key(rt.cfg.home)
    st["code"] = pairing_code(st["port"] or conf["port"], key)
    st["folder"] = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "chrome-extension")
    return st


def renew_key(rt):
    """换一个配对码：旧的立刻作废（扩展会断开，要重新贴）。"""
    stop(rt)
    load_key(rt.cfg.home, renew=True)
    return sync(rt)
