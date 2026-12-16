"""各个聊天平台的适配器。都只"往外连"（长轮询或长连接），不需要公网地址——这个程序在每个人自己的电脑上、在公司内网里跑。

- Telegram：Bot API 长轮询（getUpdates），纯 HTTPS。Hermes 默认也是长轮询。
- 钉钉：Stream 模式。先向开放平台要一个连接地址和票据，再连 WebSocket，JSON 帧。协议照官方 SDK dingtalk-stream 的源码写。
- 飞书：长连接。先向开放平台要连接地址，再连 WebSocket，帧是 protobuf（pbbp2.Frame，这里手写了编解码，字段号照官方 SDK lark-oapi）；
  发消息走开放接口（tenant_access_token + im/v1/messages）。

钉钉和飞书要用 websockets 这个包（setup/requirements-extra.txt）；没装时那个平台显示"缺包"，别的照常。
每个适配器一条线程：连不上、断了就等一会儿重连（等的时间逐步加长，最多一分钟）。"""
from __future__ import annotations
import json, re, threading, time, traceback, urllib.error, urllib.parse, urllib.request
from . import Inbound

UA = "CompanyAgent-gateway/1"


class AdapterError(Exception):
    """连不上、凭据不对之类。fatal：凭据不对，重试也没用（等的时间拉长）。"""

    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal


def http_json(url, body=None, headers=None, timeout=20, method=None):
    """发一个 JSON 请求，返回 (状态码, 解析后的 JSON 或 {})。走系统代理（公司网络出去多半要代理）。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    h = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, code = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    try:
        v = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        v = {}
    return code, v if isinstance(v, dict) else {}


class Adapter:
    NAME, LABEL, MAX_LEN = "", "", 3500
    FIELDS = []          # [{"key", "label", "secret": bool, "required": bool, "hint"}]：设置页照这个画

    @classmethod
    def api_base(cls, conf):
        """助手的回答发到哪台服务器（网址）。「资料不外传」开着时，在公司外面的平台不启动（gateway.outside）。
        真的平台都要写；只有测试里不连任何服务器的假平台留空。"""
        return ""

    def __init__(self, gw, conf):
        self.gw, self.conf = gw, dict(conf or {})
        self.state, self.error, self.detail = "off", "", ""
        self._stop = threading.Event()
        self.thread = None

    def configured(self):
        return all(self.conf.get(f["key"]) for f in self.FIELDS if f.get("required"))

    def start(self):
        self.state = "connecting"
        self.thread = threading.Thread(target=self._loop, name="gateway-" + self.NAME, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
        self.close()
        self.state = "off"

    def close(self):
        """让 run() 里正等着的那个调用尽快回来（关掉连接）。"""

    def _loop(self):
        wait = 2
        while not self._stop.is_set():
            try:
                self.run()
                wait = 2
            except AdapterError as e:
                self.state, self.error = "error", str(e)
                wait = 60 if e.fatal else min(60, wait * 2)
            except Exception as e:
                if self._stop.is_set():
                    break
                self.state, self.error = "error", "%s: %s" % (type(e).__name__, str(e)[:200])
                wait = min(60, wait * 2)
            if self._stop.wait(wait):
                break
        self.state = "off"

    def ok(self, detail=""):
        self.state, self.error, self.detail = "connected", "", detail

    def emit(self, chat_id, user_id, text, user_name="", is_group=False, msg_id=None):
        if self._stop.is_set():
            return
        self.gw.on_message(Inbound(self.NAME, chat_id, user_id, text, user_name, is_group, msg_id))

    # 子类实现
    def run(self):
        raise NotImplementedError

    def send(self, chat_id, text):
        raise NotImplementedError

    def probe(self):
        """设置页"测试连接"：只验证凭据，不收发消息。返回一句话；不对抛 AdapterError。"""
        raise NotImplementedError


# ======================= Telegram =======================
class Telegram(Adapter):
    NAME, LABEL, MAX_LEN = "telegram", "Telegram", 3800
    FIELDS = [{"key": "token", "label": "机器人的 token", "secret": True, "required": True,
               "hint": "在 Telegram 里找 @BotFather，发 /newbot 建一个机器人，它会给一串 token"},
              {"key": "base_url", "label": "接口地址", "hint": "一般不填。公司有自己的 Bot API 服务或者要走转发时才填"}]

    @classmethod
    def api_base(cls, conf):
        return (conf.get("base_url") or "https://api.telegram.org")

    def api(self, method, body=None, timeout=20):
        base = (self.conf.get("base_url") or "https://api.telegram.org").rstrip("/")
        code, v = http_json("%s/bot%s/%s" % (base, self.conf.get("token"), method), body or {}, timeout=timeout)
        if code in (401, 404):
            raise AdapterError("token 不对（Telegram 回了 %d）。到 @BotFather 那里核对一下。" % code, fatal=True)
        if code == 409:
            raise AdapterError("这个机器人已经有别的程序在收消息了（同一个 token 只能一处用）。", fatal=True)
        if not v.get("ok"):
            raise AdapterError("Telegram 回了 %d：%s" % (code, str(v.get("description") or "")[:120]))
        return v.get("result")

    def probe(self):
        me = self.api("getMe")
        return "连上了：@%s" % (me or {}).get("username", "")

    def run(self):
        me = self.api("getMe")
        self.ok("@%s" % (me or {}).get("username", ""))
        offset = self.conf.get("_offset") or 0
        while not self._stop.is_set():
            ups = self.api("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]}, timeout=40) or []
            for u in ups:
                offset = max(offset, int(u.get("update_id", 0)) + 1)
                m = u.get("message") or {}
                chat, frm = m.get("chat") or {}, m.get("from") or {}
                if not chat or frm.get("is_bot"):
                    continue
                name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or frm.get("username") or ""
                try:
                    self.emit(chat.get("id"), frm.get("id"), m.get("text") or "", name,
                              chat.get("type") in ("group", "supergroup", "channel"), "%s" % u.get("update_id"))
                except Exception:
                    traceback.print_exc()
            self.conf["_offset"] = offset

    def send(self, chat_id, text):
        self.api("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})


# ======================= WebSocket 公用 =======================
def ws_connect(url, timeout=20):
    """连一个 WebSocket（websockets 的同步接口）。没装这个包时抛 AdapterError。"""
    try:
        from websockets.sync.client import connect
    except Exception:
        raise AdapterError("缺 websockets 这个包。重新运行一次启动脚本会装上（或者在程序的环境里 pip install websockets）。", fatal=True)
    cm = connect(url, open_timeout=timeout, user_agent_header=UA, max_size=8 * 1024 * 1024)
    # 新一点的 websockets 要求当上下文管理器用；老一点的直接返回连接（它的 __enter__ 就是自己）。两种都这样取
    return cm.__enter__() if hasattr(cm, "__enter__") else cm


def ws_recv(ws, timeout):
    """等一条消息；到时间没有就返回 None。连接断了抛异常。"""
    try:
        return ws.recv(timeout=timeout)
    except TimeoutError:
        return None


# ======================= 钉钉（Stream 模式） =======================
class DingTalk(Adapter):
    NAME, LABEL, MAX_LEN = "dingtalk", "钉钉", 3500
    OPEN_API = "https://api.dingtalk.com/v1.0/gateway/connections/open"
    TOPIC = "/v1.0/im/bot/messages/get"
    FIELDS = [{"key": "client_id", "label": "Client ID（AppKey）", "required": True,
               "hint": "钉钉开放平台 → 应用开发 → 企业内部应用 → 建一个应用，加“机器人”能力，消息接收模式选 Stream"},
              {"key": "client_secret", "label": "Client Secret（AppSecret）", "secret": True, "required": True},
              {"key": "open_api", "label": "接口地址", "hint": "一般不填"}]

    @classmethod
    def api_base(cls, conf):
        return "https://api.dingtalk.com"

    def __init__(self, gw, conf):
        super().__init__(gw, conf)
        self.ws = None
        self.webhooks = {}          # 会话 → (回复用的地址, 什么时候过期)：钉钉每条消息带一个临时的回复地址

    def open(self):
        code, v = http_json(self.conf.get("open_api") or self.OPEN_API,
                            {"clientId": self.conf.get("client_id"), "clientSecret": self.conf.get("client_secret"),
                             "subscriptions": [{"type": "CALLBACK", "topic": self.TOPIC}], "ua": UA})
        if code in (400, 401, 403):
            raise AdapterError("钉钉不认这组 Client ID / Secret（回了 %d：%s）。" % (code, str(v.get("message") or "")[:100]), fatal=True)
        if code != 200 or not v.get("endpoint") or not v.get("ticket"):
            raise AdapterError("钉钉没有给连接地址（回了 %d）。" % code)
        return "%s?ticket=%s" % (v["endpoint"], urllib.parse.quote_plus(v["ticket"]))

    def probe(self):
        self.open()
        return "凭据没问题，能拿到连接地址。"

    def close(self):
        ws = self.ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def run(self):
        self.ws = ws = ws_connect(self.open())
        self.ok("Stream 已连接")
        try:
            while not self._stop.is_set():
                raw = ws_recv(ws, 5)
                if raw is None:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if self.handle(ws, msg) == "disconnect":
                    return                  # 服务端要求换一条连接：回到 _loop 重连
        finally:
            self.ws = None
            try:
                ws.close()
            except Exception:
                pass

    def handle(self, ws, msg):
        headers = msg.get("headers") or {}
        mid, topic, kind = headers.get("messageId"), headers.get("topic"), msg.get("type")
        try:
            data = json.loads(msg.get("data") or "{}")
        except ValueError:
            data = {}

        def ack(payload):
            ws.send(json.dumps({"code": 200, "headers": {"contentType": "application/json", "messageId": mid},
                                "message": "OK", "data": json.dumps(payload, ensure_ascii=False)}))
        if kind == "SYSTEM":
            ack(data)                       # ping：把它带来的数据原样回去
            return "disconnect" if topic == "disconnect" else None
        if kind == "CALLBACK" and topic == self.TOPIC:
            ack({"response": None})
            conv = data.get("conversationId") or ""
            if data.get("sessionWebhook"):
                self.webhooks[conv] = (data["sessionWebhook"], float(data.get("sessionWebhookExpiredTime") or 0) / 1000.0)
            text = ((data.get("text") or {}).get("content") or "").strip() if data.get("msgtype") == "text" else ""
            self.emit(conv, data.get("senderStaffId") or data.get("senderId") or "", text, data.get("senderNick") or "",
                      str(data.get("conversationType")) == "2", data.get("msgId") or mid)
            return None
        ack({"response": None})
        return None

    def send(self, chat_id, text):
        hook = self.webhooks.get(chat_id)
        if not hook or (hook[1] and hook[1] < time.time()):
            raise AdapterError("钉钉这个会话的回复地址过期了（它只管一阵子）。在钉钉里再发一句话就能接着收到回复。")
        code, v = http_json(hook[0], {"msgtype": "text", "text": {"content": text}})
        if code != 200 or v.get("errcode") not in (None, 0):
            raise AdapterError("钉钉没收下这条回复（%d %s）。" % (code, str(v.get("errmsg") or "")[:100]))


# ======================= 飞书（长连接） =======================
def _varint(n):
    out = bytearray()
    n &= (1 << 64) - 1
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _read_varint(buf, i):
    shift = n = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i
        shift += 7


def frame_encode(f):
    """pbbp2.Frame → 字节。字段号照官方 SDK：SeqID=1、LogID=2、service=3、method=4（这四个是必填，0 也要写）、
    headers=5（每个是 Header{key=1, value=2}）、payload_encoding=6、payload_type=7、payload=8、LogIDNew=9。"""
    out = bytearray()
    for num, key in ((1, "SeqID"), (2, "LogID"), (3, "service"), (4, "method")):
        out += _varint(num << 3) + _varint(int(f.get(key) or 0))
    for k, v in f.get("headers") or []:
        kb, vb = str(k).encode("utf-8"), str(v).encode("utf-8")
        h = _varint(1 << 3 | 2) + _varint(len(kb)) + kb + _varint(2 << 3 | 2) + _varint(len(vb)) + vb
        out += _varint(5 << 3 | 2) + _varint(len(h)) + h
    for num, key in ((6, "payload_encoding"), (7, "payload_type"), (8, "payload"), (9, "LogIDNew")):
        v = f.get(key)
        if v is None:
            continue
        b = v if isinstance(v, (bytes, bytearray)) else str(v).encode("utf-8")
        out += _varint(num << 3 | 2) + _varint(len(b)) + bytes(b)
    return bytes(out)


def frame_decode(buf):
    f = {"SeqID": 0, "LogID": 0, "service": 0, "method": 0, "headers": [], "payload": b""}
    names = {1: "SeqID", 2: "LogID", 3: "service", 4: "method", 6: "payload_encoding", 7: "payload_type", 8: "payload", 9: "LogIDNew"}
    i = 0
    while i < len(buf):
        tag, i = _read_varint(buf, i)
        num, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = _read_varint(buf, i)
            if num in names:
                f[names[num]] = v
        elif wt == 2:
            n, i = _read_varint(buf, i)
            chunk, i = bytes(buf[i:i + n]), i + n
            if num == 5:
                k = v = ""
                j = 0
                while j < len(chunk):
                    t2, j = _read_varint(chunk, j)
                    n2, j = _read_varint(chunk, j)
                    s, j = chunk[j:j + n2].decode("utf-8", "replace"), j + n2
                    if t2 >> 3 == 1:
                        k = s
                    elif t2 >> 3 == 2:
                        v = s
                f["headers"].append((k, v))
            elif num == 8:
                f["payload"] = chunk
            elif num in names:
                f[names[num]] = chunk.decode("utf-8", "replace")
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        else:
            break
    return f


class Feishu(Adapter):
    NAME, LABEL, MAX_LEN = "feishu", "飞书", 4000
    FIELDS = [{"key": "app_id", "label": "App ID", "required": True,
               "hint": "飞书开放平台 → 建一个企业自建应用，加“机器人”能力；事件订阅选“使用长连接接收事件”，订阅“接收消息”；开通读取和发送消息的权限"},
              {"key": "app_secret", "label": "App Secret", "secret": True, "required": True},
              {"key": "domain", "label": "开放平台地址", "hint": "一般不填（默认 https://open.feishu.cn；海外版 Lark 填 https://open.larksuite.com）"}]

    @classmethod
    def api_base(cls, conf):
        return (conf.get("domain") or "https://open.feishu.cn")

    def __init__(self, gw, conf):
        super().__init__(gw, conf)
        self.ws = None
        self.token, self.token_until = "", 0
        self.parts = {}             # 分片的消息：message_id → [片…]
        self.ping_every = 120

    def domain(self):
        return (self.conf.get("domain") or "https://open.feishu.cn").rstrip("/")

    def endpoint(self):
        code, v = http_json(self.domain() + "/callback/ws/endpoint",
                            {"AppID": self.conf.get("app_id"), "AppSecret": self.conf.get("app_secret")}, {"locale": "zh"})
        c = v.get("code")
        if code != 200 or c != 0:
            fatal = c not in (1, 1000040343) and code == 200          # 1 和 1000040343 是服务端忙，别的多半是凭据或权限
            raise AdapterError("飞书没有给连接地址（%s %s）。核对 App ID / Secret，并确认应用开了“使用长连接接收事件”。"
                               % (c if c is not None else code, str(v.get("msg") or "")[:100]), fatal=fatal)
        data = v.get("data") or {}
        conf = data.get("ClientConfig") or {}
        if conf.get("PingInterval"):
            self.ping_every = max(10, int(conf["PingInterval"]))
        return data.get("URL") or ""

    def tenant_token(self):
        if self.token and time.time() < self.token_until:
            return self.token
        code, v = http_json(self.domain() + "/open-apis/auth/v3/tenant_access_token/internal",
                            {"app_id": self.conf.get("app_id"), "app_secret": self.conf.get("app_secret")})
        if code != 200 or v.get("code") != 0 or not v.get("tenant_access_token"):
            raise AdapterError("飞书不认这组 App ID / Secret（%s %s）。" % (v.get("code", code), str(v.get("msg") or "")[:100]), fatal=True)
        self.token, self.token_until = v["tenant_access_token"], time.time() + max(60, int(v.get("expire") or 7200) - 120)
        return self.token

    def probe(self):
        self.tenant_token()
        self.endpoint()
        return "凭据没问题，能拿到长连接的地址。"

    def close(self):
        ws = self.ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def run(self):
        url = self.endpoint()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        service = int((q.get("service_id") or ["0"])[0] or 0)
        self.ws = ws = ws_connect(url)
        self.ok("长连接已连接")
        last_ping = 0
        try:
            while not self._stop.is_set():
                if time.time() - last_ping >= self.ping_every:
                    ws.send(frame_encode({"service": service, "method": 0, "headers": [("type", "ping")]}))
                    last_ping = time.time()
                raw = ws_recv(ws, 5)
                if raw is None:
                    continue
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
                try:
                    self.handle(ws, frame_decode(raw))
                except Exception:
                    traceback.print_exc()
        finally:
            self.ws = None
            try:
                ws.close()
            except Exception:
                pass

    def handle(self, ws, f):
        hs = dict(f.get("headers") or [])
        if f.get("method") == 0:                # 控制帧：pong 里可能带新的心跳间隔
            if hs.get("type") == "pong" and f.get("payload"):
                try:
                    conf = json.loads(f["payload"].decode("utf-8"))
                    if conf.get("PingInterval"):
                        self.ping_every = max(10, int(conf["PingInterval"]))
                except ValueError:
                    pass
            return
        payload = f.get("payload") or b""
        total, seq, mid = int(hs.get("sum") or 1), int(hs.get("seq") or 0), hs.get("message_id") or ""
        if total > 1:                           # 大消息分成几片发：收齐了再拼
            buf = self.parts.setdefault(mid, [None] * total)
            if 0 <= seq < len(buf):
                buf[seq] = payload
            if any(x is None for x in buf):
                return
            payload = b"".join(self.parts.pop(mid))
        if hs.get("type") != "event":
            return
        t0 = time.time()
        code = 200
        try:
            self.on_event(json.loads(payload.decode("utf-8")))
        except Exception:
            traceback.print_exc()
            code = 500
        # 回执：原帧加一个 biz_rt（处理用了多少毫秒），payload 换成 {"code": 200}
        f["headers"] = list(f.get("headers") or []) + [("biz_rt", str(int((time.time() - t0) * 1000)))]
        f["payload"] = json.dumps({"code": code}).encode("utf-8")
        ws.send(frame_encode(f))

    def on_event(self, ev):
        head, body = ev.get("header") or {}, ev.get("event") or {}
        if head.get("event_type") != "im.message.receive_v1":
            return
        m, sender = body.get("message") or {}, body.get("sender") or {}
        if sender.get("sender_type") not in (None, "user"):
            return
        is_group = m.get("chat_type") == "group"
        if is_group and not m.get("mentions"):
            return                              # 群里没有 @ 机器人的话不管
        text = ""
        if m.get("message_type") == "text":
            try:
                text = json.loads(m.get("content") or "{}").get("text") or ""
            except ValueError:
                text = ""
            text = re.sub(r"@_user_\d+", "", text).strip()
        uid = (sender.get("sender_id") or {}).get("open_id") or ""
        # 飞书可能重发同一个事件：用事件编号去重（网关那一层按 msg_id 去重）
        threading.Thread(target=self.emit, args=(m.get("chat_id") or "", uid, text, "", is_group, head.get("event_id") or m.get("message_id")),
                         name="gateway-feishu-msg", daemon=True).start()

    def send(self, chat_id, text):
        code, v = http_json(self.domain() + "/open-apis/im/v1/messages?receive_id_type=chat_id",
                            {"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
                            {"Authorization": "Bearer " + self.tenant_token()})
        if code != 200 or v.get("code") != 0:
            if v.get("code") in (99991663, 99991661):       # token 失效：下次重新取
                self.token = ""
            raise AdapterError("飞书没收下这条消息（%s %s）。" % (v.get("code", code), str(v.get("msg") or "")[:100]))


ADAPTERS = {"telegram": Telegram, "feishu": Feishu, "dingtalk": DingTalk}
