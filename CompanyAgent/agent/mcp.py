"""连接器：最小的 MCP stdio 客户端。

启动子进程，按行收发 JSON-RPC：initialize → notifications/initialized → tools/list → tools/call。
读线程按 id 把响应交给等待的请求；每个请求最多等 30 秒。"""
from __future__ import annotations
import json, os, re, subprocess, threading, time
import queue
from collections import deque
from .tools import Tool, ToolError

PROTOCOL_VERSION = "2025-06-18"
INTERRUPTED = "已中断等待本次连接器请求，外部处理结果未知。请先核实，不要直接重做。"


class MCPError(Exception):
    pass


class MCPClient:
    def __init__(self, name, command, env=None, cwd=None, timeout=30.0):
        if isinstance(command, str):
            command = [command]
        if not command:
            raise MCPError("没有配置启动命令")
        self.name, self.command, self.cwd, self.timeout = name, list(command), cwd, timeout
        self.env = dict(os.environ)
        self.env.update({str(k): str(v) for k, v in (env or {}).items()})
        self.proc = None
        self.tools = []
        self.server_info = {}
        self._pending = {}
        self._next = 0
        self._lock = threading.Lock()
        # 一个进程只有一个写线程。共享服务不读管道时，请求线程仍能响应取消和超时。
        self._out = queue.Queue(maxsize=64)
        self._stderr = deque(maxlen=20)
        self._dead = False
        self._threads = []

    # ---- 生命周期 ----
    def start(self):
        try:
            self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         env=self.env, cwd=self.cwd, bufsize=0)
        except OSError as e:
            raise MCPError("无法启动 %s：%s" % (self.command[0], e))
        self._threads = [threading.Thread(target=self._read, daemon=True, name="mcp-" + self.name),
                         threading.Thread(target=self._write, daemon=True, name="mcp-write-" + self.name),
                         threading.Thread(target=self._drain, daemon=True, name="mcp-err-" + self.name)]
        for t in self._threads:
            t.start()
        try:
            init = self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                               "clientInfo": {"name": "CompanyAgent", "version": "0.1.0"}})
            self.server_info = init.get("serverInfo") or {}
            self.notify("notifications/initialized")
            self.tools = self.list_tools()
        except Exception:
            self.close()
            raise
        return self

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and not self._dead

    def close(self):
        p = self.proc
        if p is None:
            return
        self._dead = True
        self._fail_all("连接器已关闭")
        try:
            p.terminate()
            p.wait(2)
        except Exception:
            try:
                p.kill()
                p.wait(2)
            except Exception:
                pass
        for t in self._threads:
            t.join(1)
        for f in (p.stdin, p.stdout, p.stderr):
            try:
                if f:
                    f.close()
            except Exception:
                pass

    # ---- 收发 ----
    def _read(self):
        try:
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue            # 服务把日志打到了 stdout：忽略
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" in msg:
                    # 服务端发来的请求：只回应 ping，其他一律说不支持
                    if msg["method"] == "ping":
                        self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}}, quiet=True)
                    else:
                        self._send({"jsonrpc": "2.0", "id": msg["id"],
                                    "error": {"code": -32601, "message": "client does not support " + str(msg["method"])}}, quiet=True)
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    with self._lock:
                        slot = self._pending.pop(msg["id"], None)
                    if slot:
                        slot["msg"] = msg
                        slot["ev"].set()
                # 通知（没有 id）不需要处理
        except Exception:
            pass
        self._dead = True
        self._fail_all("连接器进程已退出")

    def _drain(self):
        try:
            for raw in self.proc.stderr:
                self._stderr.append(raw.decode("utf-8", "replace").rstrip())
        except Exception:
            pass

    def _fail_all(self, why):
        try:
            self._out.put_nowait(None)
        except queue.Full:
            pass  # 取下一项前会看到 _dead。
        with self._lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for s in slots:
            s["why"] = why
            s["ev"].set()

    def _write(self):
        try:
            while not self._dead:
                item = self._out.get()
                if item is None or self._dead:
                    return
                rid, data = item
                if rid is not None:
                    with self._lock:
                        slot = self._pending.get(rid)
                        if slot is None or time.monotonic() >= slot["deadline"]:
                            continue
                        if slot["cancel"] is not None and slot["cancel"].is_set():
                            continue
                        data = slot.pop("out")
                        slot["sending"] = True
                        del slot
                # 进程用无缓冲管道。大请求一次 write 可能只接受前一段。
                view = memoryview(data)
                while view:
                    n = self.proc.stdin.write(view)
                    if not n:
                        raise OSError("管道已关闭")
                    view = view[n:]
                self.proc.stdin.flush()
                del view, data, item
        except (OSError, ValueError, AttributeError):
            self._dead = True
            self._fail_all("无法写入连接器管道，结果未知。请核实后再试。")

    def _send(self, obj, quiet=False, rid=None):
        try:
            data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            if self._dead or self.proc is None:
                raise OSError("进程已关闭")
            if rid is not None:
                # 队列只留请求号，用户停止时清掉 pending 即可释放并作废未下发的内容。
                with self._lock:
                    slot = self._pending.get(rid)
                    if slot is None:
                        return
                    slot["out"] = data
                data = None
            self._out.put_nowait((rid, data))
        except queue.Full:
            if not quiet:
                raise MCPError("连接器「%s」发送队列已满，本次请求未发出。" % self.name) from None
        except (OSError, TypeError, ValueError, AttributeError) as e:
            if not quiet:
                raise MCPError("连接器「%s」不可用：%s" % (self.name, e))

    def _tail(self):
        t = " | ".join(x for x in list(self._stderr)[-3:] if x)
        return ("（%s）" % t[:300]) if t else ""

    def request(self, method, params=None, timeout=None, *, cancel=None):
        if cancel is not None and cancel.is_set():
            raise MCPError("已停止，未发送连接器请求。")
        if self._dead:
            raise MCPError("连接器「%s」已退出%s" % (self.name, self._tail()))
        deadline = time.monotonic() + (timeout or self.timeout)
        with self._lock:
            self._next += 1
            rid = self._next
            slot = {"ev": threading.Event(), "msg": None, "deadline": deadline, "cancel": cancel, "sending": False}
            self._pending[rid] = slot
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg, rid=rid)
        except MCPError:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        while not slot["ev"].is_set():
            left = deadline - time.monotonic()
            if left <= 0 or (cancel is not None and cancel.is_set()):
                with self._lock:
                    pending = self._pending.pop(rid, None)
                if pending is None:
                    # 读线程已接到结果，正在唤醒本线程。
                    slot["ev"].wait(.1)
                    break
                if method == "tools/call" and pending["sending"]:
                    self._send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                "params": {"requestId": rid, "reason": "interrupted"}}, quiet=True)
                if cancel is not None and cancel.is_set():
                    raise MCPError(INTERRUPTED)
                raise MCPError("连接器「%s」响应超时（%g 秒）" % (self.name, timeout or self.timeout))
            slot["ev"].wait(min(left, .05) if cancel is not None else left)
        m = slot["msg"]
        if m is None:
            raise MCPError("连接器「%s」：%s%s" % (self.name, slot.get("why") or "没有响应", self._tail()))
        if "error" in m:
            err = m["error"] or {}
            raise MCPError("连接器「%s」报错：%s" % (self.name, err.get("message") or err))
        return m.get("result") or {}

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    # ---- MCP 方法 ----
    def list_tools(self):
        out, cursor = [], None
        for _ in range(20):         # 分页，最多 20 页
            r = self.request("tools/list", {"cursor": cursor} if cursor else {})
            out += r.get("tools") or []
            cursor = r.get("nextCursor")
            if not cursor:
                break
        return out

    def call_tool(self, name, arguments, *, cancel=None):
        r = self.request("tools/call", {"name": name, "arguments": arguments or {}}, cancel=cancel)
        parts = []
        for c in r.get("content") or []:
            t = c.get("type")
            if t == "text":
                parts.append(c.get("text") or "")
            elif t == "resource":
                res = c.get("resource") or {}
                parts.append(res.get("text") or "[资源 %s]" % res.get("uri", ""))
            elif t == "image":
                parts.append("[图片]")
            else:
                parts.append("[%s]" % t)
        text = "\n".join(parts)
        if not text and r.get("structuredContent") is not None:
            text = json.dumps(r["structuredContent"], ensure_ascii=False)
        if r.get("isError"):
            raise MCPError(text or "连接器返回了错误")
        return text


class MCPHttpClient(MCPClient):
    """远程的连接器（版本 21）：走网址的 MCP 服务，"Streamable HTTP" 传输。

    每个请求是一次 POST（JSON-RPC），服务可以直接回 JSON，也可以回一段事件流（text/event-stream），这里两种都认。
    服务在 initialize 时给的 Mcp-Session-Id 之后每次都带上。不开长连接听服务主动发来的消息（我们用不到）。
    只用标准库。配置：{"url": "https://…/mcp", "headers": {"Authorization": "Bearer …"}}。"""

    def __init__(self, name, url, headers=None, timeout=30.0):
        if not isinstance(url, str) or not re.match(r"^https?://[^\s]+$", url.strip()):
            raise MCPError("连接器的网址要以 http:// 或 https:// 开头")
        self.name, self.url, self.timeout = name, url.strip(), timeout
        self.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.tools, self.server_info = [], {}
        self.session_id = None
        self._next, self._lock, self._dead, self._started = 0, threading.Lock(), False, False

    def start(self):
        try:
            init = self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                               "clientInfo": {"name": "CompanyAgent", "version": "0.1.0"}})
            self.server_info = init.get("serverInfo") or {}
            self.notify("notifications/initialized")
            self.tools = self.list_tools()
            self._started = True
        except Exception:
            self._dead = True
            raise
        return self

    def alive(self):
        return self._started and not self._dead

    def close(self):
        self._dead = True

    def _post(self, msg, timeout=None, cancel=None):
        import urllib.error, urllib.request
        head = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": PROTOCOL_VERSION, "User-Agent": "CompanyAgent-mcp/1"}
        head.update(self.headers)
        if self.session_id:
            head["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(self.url, data=json.dumps(msg).encode("utf-8"), headers=head, method="POST")
        try:
            from .modelprotocol import opener
            with opener({"internal": False}, cancel).open(req, timeout=timeout or self.timeout) as r:
                sid = r.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                ctype = (r.headers.get("Content-Type") or "").lower()
                raw = r.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise MCPError("连接器「%s」不让连（http %d）：检查设置里给它的钥匙" % (self.name, e.code))
            raise MCPError("连接器「%s」回了一个错误（http %d）" % (self.name, e.code))
        except Exception as e:
            raise MCPError("连接器「%s」连不上：%s" % (self.name, str(getattr(e, "reason", e))[:200]))
        if "id" not in msg:
            return None                              # 通知：服务回 202，没有内容
        text = raw.decode("utf-8", "replace")
        if "text/event-stream" in ctype:
            for block in re.split(r"\r?\n\r?\n", text):
                data = "\n".join(l[5:].lstrip() for l in block.splitlines() if l.startswith("data:"))
                if not data:
                    continue
                try:
                    m = json.loads(data)
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("id") == msg["id"] and ("result" in m or "error" in m):
                    return m
            raise MCPError("连接器「%s」没有给出这次请求的结果" % self.name)
        try:
            m = json.loads(text)
        except ValueError:
            raise MCPError("连接器「%s」回的不是能看懂的数据" % self.name)
        if isinstance(m, list):
            m = next((x for x in m if isinstance(x, dict) and x.get("id") == msg["id"]), None)
        if not isinstance(m, dict):
            raise MCPError("连接器「%s」没有给出这次请求的结果" % self.name)
        return m

    def request(self, method, params=None, timeout=None, *, cancel=None):
        if cancel is not None and cancel.is_set():
            raise MCPError("已停止，未发送连接器请求。")
        if self._dead:
            raise MCPError("连接器「%s」已经断开" % self.name)
        with self._lock:
            self._next += 1
            rid = self._next
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            m = self._post(msg, timeout, cancel)
        except MCPError:
            if method != "tools/call" or cancel is None or not cancel.is_set():
                raise
            # 中断流式 HTTP 不能证明服务端已停止。通知只指向这一个普通工具请求。
            try:
                self._post({"jsonrpc": "2.0", "method": "notifications/cancelled",
                            "params": {"requestId": rid, "reason": "interrupted"}}, timeout=.5)
            except MCPError:
                pass
            raise MCPError(INTERRUPTED) from None
        if "error" in m:
            err = m["error"] or {}
            raise MCPError("连接器「%s」报错：%s" % (self.name, (err.get("message") if isinstance(err, dict) else None) or err))
        return m.get("result") or {}

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._post(msg)


def check_remote(cfg, name, conf):
    """「资料不外传」：远程连接器（写了 url 的）在公司外面的不连——调用它的工具时，参数里会带着资料。
    本机启动的连接器（command）不管：它是这台电脑上的程序。"""
    from . import egress
    url = (conf or {}).get("url")
    if url and egress.keep_inside(cfg) and not egress.is_inside_url(str(url), egress.inside_hosts(cfg)):
        raise egress.Blocked(egress.OUTSIDE_TEXT % ("连接器「%s」" % name, egress.host_of(str(url))))


def client_for(name, conf):
    """按配置造一个连接器：写了 url 的走网址，否则本机启动（command）。"""
    conf = conf or {}
    if conf.get("url"):
        return MCPHttpClient(name, conf.get("url"), conf.get("headers") or {}, timeout=float(conf.get("timeout") or 30))
    return MCPClient(name, conf.get("command") or [], conf.get("env") or {}, cwd=conf.get("cwd"))


def tool_name(server, name, taken=None):
    """mcp_<服务名>_<工具名>，只保留字母数字下划线，最长 64。"""
    base = re.sub(r"[^A-Za-z0-9_]", "_", "mcp_%s_%s" % (server, name))[:64]
    n, out = 1, base
    while taken is not None and out in taken:
        n += 1
        suffix = "_%d" % n
        out = base[:64 - len(suffix)] + suffix
    return out


def wrap_tools(server, client, rt=None):
    """把一个 MCP 服务的工具包成我们的 Tool。风险一律算"对外"，要走批准。"""
    out, taken = [], set()
    for t in client.tools:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        schema = t.get("inputSchema") or {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = [r for r in (schema.get("required") or []) if isinstance(r, str)]
        name = tool_name(server, t["name"], taken)
        taken.add(name)

        desc = "[连接器 %s] %s" % (server, (t.get("description") or t["name"]).strip())
        out.append(Tool(name, desc[:1000], props, required, _handler(client, t["name"]), "external", False, None))
    return out


def _handler(client, orig):
    # 第一个位置参数是 ctx；用 *pos 接收，避免和工具自己的参数名冲突
    def handler(*pos, **args):
        from .cancellation import tool_request
        try:
            with tool_request(pos[0] if pos else None) as cancel:
                if cancel is None:
                    return client.call_tool(orig, args)
                return client.call_tool(orig, args, cancel=cancel)
        except MCPError as e:
            raise ToolError(str(e))
    return handler
