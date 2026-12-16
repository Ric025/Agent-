"""多端接入（版本 28）：在聊天软件里和这个助手说话。照 Hermes 的 messaging gateway：
一个网关，每个平台一个适配器；按"哪个平台的哪个聊天"对应到一个对话；默认谁都不让用，要么写进白名单，要么用配对码批准；
聊天里有几条指令（/new /stop /status /approve /deny /compact /help）；要批准的步骤在聊天里问。

和 Hermes 不一样的地方：这个程序是每人一台电脑、在公司内网里跑的，所以只做"往外连"的接法（长轮询、长连接），不需要公网地址；
聊天里开的对话就是界面里的普通对话（标着来自哪个平台），回到电脑上可以接着做；只收发文字，文件和图片留在电脑上。

设置在 gateway 这一节（见 agent/config.py）。运行时持有一个 Gateway；适配器在 platforms.py。"""
from __future__ import annotations
import json, os, re, threading, time, traceback
from .pairing import Pairing, PairingError

YES = {"同意", "批准", "可以", "好", "好的", "行", "是", "yes", "y", "ok", "approve", "/approve", "/同意", "/批准"}
NO = {"不同意", "拒绝", "不行", "不", "不要", "否", "no", "n", "deny", "/deny", "/不同意", "/拒绝"}
HELP = ("可以直接说要做的事。还有几条指令：\n"
        "/new 开一个新对话\n/stop 停下正在做的事\n/status 看现在的状态\n/compact 整理上下文\n"
        "要你同意的步骤，回复“同意”或“不同意”。\n"
        "这里只收发文字；做出来的文件留在电脑上。")
PROGRESS_AFTER = 20          # 一轮做了这么多秒还没答完，先回一句"还在做"
DEDUPE_KEEP = 500


class Inbound:
    """适配器收到的一句话。"""

    def __init__(self, platform, chat_id, user_id, text, user_name="", is_group=False, msg_id=None):
        self.platform, self.chat_id, self.user_id = platform, str(chat_id), str(user_id)
        self.text, self.user_name, self.is_group, self.msg_id = text or "", user_name or "", bool(is_group), msg_id


def plain(text):
    """助手的回答是 Markdown，聊天软件里多半原样显示：去掉最扎眼的记号（标题的 #、加粗的 **、行内代码的反引号）。表格和列表留着。"""
    out = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        line = re.sub(r"__(.+?)__", r"\1", line)
        line = re.sub(r"`([^`\n]+)`", r"\1", line)
        out.append(line)
    return "\n".join(out).strip()


def chunks(text, limit):
    """一条消息太长时分成几条：尽量在空行、换行处断开。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return [text] if text else []
    out = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        out.append(text)
    return out


class Gateway:
    def __init__(self, rt):
        self.rt = rt
        self.lock = threading.RLock()
        self.adapters = {}                 # 平台名 → 适配器
        self.pairing = Pairing(rt.cfg.home)
        self.path = os.path.join(rt.cfg.home, "gateway", "chats.json")
        self.chats = self._load_chats()    # "平台:聊天" → {"sid", "user", "ts"}
        self.by_sid = {v["sid"]: k for k, v in self.chats.items() if v.get("sid")}
        self.seen = []                     # 最近处理过的消息编号（平台有时会重发）
        self.runs = {}                     # sid → {"t0", "steps", "told"}：这一轮做了多久、要不要回一句"还在做"
        self.queue = None
        self.pump = None
        self.started = False

    # ---------------- 设置 ----------------
    def conf(self):
        v = self.rt.cfg.get("gateway")
        return v if isinstance(v, dict) else {}

    def platform_conf(self, name):
        p = (self.conf().get("platforms") or {}).get(name)
        return p if isinstance(p, dict) else {}

    def enabled(self):
        return bool(self.conf().get("enabled"))

    def outside(self, name, cls, conf):
        """「资料不外传」（agent/egress.py）开着、这个聊天平台的服务器又在公司外面：返回不启动的原因；否则空串。
        自己部署在内网的（飞书私有化、自建的 Telegram 接口）地址在里面，照常用。
        确实要用外面的平台：配置里写 privacy.allow_chat_platforms = true（由公司决定）。"""
        from .. import egress
        cfg = self.rt.cfg
        if not egress.keep_inside(cfg) or cfg.get("privacy", "allow_chat_platforms", default=False) is True:
            return ""
        base = cls.api_base(conf)           # 这个平台的回答发到哪台服务器（platforms.py 里每个平台自己说）
        if not base or egress.is_inside_url(base, egress.inside_hosts(cfg)):
            return ""
        return egress.CHAT_TEXT % cls.LABEL

    # ---------------- 启停 ----------------
    def start(self):
        """启动：开着的、填好了的平台各起一个适配器；再起一条线程把助手的回答送回聊天里。"""
        from . import platforms
        with self.lock:
            if self.started or not self.enabled() or self.rt.closing:
                return
            self.started = True
            self.refused = {}
            for name, cls in platforms.ADAPTERS.items():
                conf = self.platform_conf(name)
                if not conf.get("enabled"):
                    continue
                why = self.outside(name, cls, conf)
                if why:
                    self.refused[name] = why            # 「资料不外传」：这个平台的服务器在公司外面，不启动
                    continue
                ad = cls(self, conf)
                self.adapters[name] = ad
                if ad.configured():
                    ad.start()
                else:
                    ad.state, ad.error = "error", "还没填好：" + "、".join(f["label"] for f in cls.FIELDS if f.get("required") and not conf.get(f["key"]))
            self.queue = self.rt.subscribe()
            self.pump = threading.Thread(target=self._pump, args=(self.queue,), name="gateway-pump", daemon=True)
            self.pump.start()

    def stop(self):
        with self.lock:
            ads, self.adapters = list(self.adapters.values()), {}
            q, self.queue = self.queue, None
            self.started = False
        for ad in ads:
            try:
                ad.stop()
            except Exception:
                traceback.print_exc()
        if q is not None:
            self.rt.unsubscribe(q)
            try:
                q.put_nowait(None)
            except Exception:
                pass

    def reload(self):
        """设置改了以后：全部重来一遍。"""
        self.stop()
        self.start()

    def status(self):
        from . import platforms
        out = []
        for name, cls in platforms.ADAPTERS.items():
            conf = self.platform_conf(name)
            ad = self.adapters.get(name)
            out.append({"platform": name, "label": cls.LABEL, "enabled": bool(conf.get("enabled")),
                        "configured": all(conf.get(f["key"]) for f in cls.FIELDS if f.get("required")),
                        "state": ad.state if ad is not None else ("error" if name in getattr(self, "refused", {}) else "off"),
                        "error": ad.error if ad is not None else getattr(self, "refused", {}).get(name, ""),
                        "detail": ad.detail if ad is not None else "",
                        "allowed_users": [str(x) for x in (conf.get("allowed_users") or [])]})
        return out

    # ---------------- 聊天 ↔ 对话 ----------------
    def _load_chats(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_chats(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.chats, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def session_for(self, msg, create=True):
        """这个聊天现在对应的对话；没有（或者那个对话被删了）就在默认空间里新开一个，标上是哪个平台、谁发起的。"""
        key = "%s:%s" % (msg.platform, msg.chat_id)
        with self.lock:
            cur = self.chats.get(key)
            if cur and cur.get("sid") and self.rt.store.session(cur["sid"]):
                return cur["sid"]
            if not create:
                return None
            ws = self.rt.store.default_workspace() or self.rt.ensure_default_workspace()
            label = self._label(msg.platform)
            title = re.sub(r"\s+", " ", msg.text).strip()[:20] or "来自" + label
            s = self.rt.store.add_session(ws["id"], title, meta={"channel": {"platform": msg.platform, "label": label,
                                                                           "chat": msg.chat_id, "user": msg.user_name or msg.user_id}})
            self.chats[key] = {"sid": s["id"], "user": msg.user_name or msg.user_id, "ts": time.time()}
            self.by_sid = {v["sid"]: k for k, v in self.chats.items() if v.get("sid")}
            self._save_chats()
            return s["id"]

    def _forget(self, platform, chat_id):
        key = "%s:%s" % (platform, chat_id)
        with self.lock:
            if self.chats.pop(key, None) is not None:
                self.by_sid = {v["sid"]: k for k, v in self.chats.items() if v.get("sid")}
                self._save_chats()

    def _label(self, platform):
        from . import platforms
        cls = platforms.ADAPTERS.get(platform)
        return cls.LABEL if cls else platform

    # ---------------- 发出去 ----------------
    def send(self, platform, chat_id, text):
        ad = self.adapters.get(platform)
        if ad is None or not text:
            return False
        ok = True
        for part in chunks(text, ad.MAX_LEN):
            try:
                ad.send(chat_id, part)
            except Exception as e:
                ok = False
                ad.error = "没发出去：%s" % str(e)[:200]
                print("[多端] %s 没发出去：%s" % (platform, str(e)[:200]), flush=True)
                break
        return ok

    # ---------------- 收进来 ----------------
    def authorized(self, msg):
        allow = {str(x).strip() for x in (self.platform_conf(msg.platform).get("allowed_users") or []) if str(x).strip()}
        return msg.user_id in allow or self.pairing.is_approved(msg.platform, msg.user_id)

    def on_message(self, msg):
        """适配器收到一句话。先看认不认识这个人，再看是不是指令、是不是在回答批准，最后才交给助手。"""
        try:
            self._on_message(msg)
        except Exception as e:
            traceback.print_exc()
            self.send(msg.platform, msg.chat_id, "这句话没处理成：%s" % str(e)[:200])

    def _on_message(self, msg):
        if msg.msg_id:
            key = "%s:%s" % (msg.platform, msg.msg_id)
            with self.lock:
                if key in self.seen:
                    return
                self.seen.append(key)
                del self.seen[:-DEDUPE_KEEP]
        text = msg.text.strip()
        if not self.authorized(msg):
            if msg.is_group:
                return                      # 群里不认识的人：不理（也不在群里发配对码）
            code, why = self.pairing.request(msg.platform, msg.user_id, msg.user_name, msg.chat_id)
            if code:
                self.send(msg.platform, msg.chat_id, "这个助手还不认识你。把下面的配对码告诉它的主人，在电脑上的“设置 → 多端”里输入就可以用了"
                                                     "（1 小时内有效）：\n%s" % code)
            elif why == "full":
                self.send(msg.platform, msg.chat_id, "现在等着批准的人太多了，过一会儿再试。")
            return
        if not text:
            self.send(msg.platform, msg.chat_id, "现在只收文字。把要做的事打字发给我。")
            return
        low = text.lower()
        cmd = low.split()[0] if low.startswith("/") else ""
        if cmd in ("/help", "/帮助", "/start"):
            self.send(msg.platform, msg.chat_id, HELP)
            return
        if cmd in ("/new", "/reset", "/新对话"):
            self._forget(msg.platform, msg.chat_id)
            self.send(msg.platform, msg.chat_id, "好，开了一个新对话。原来那个在电脑上还能接着看。")
            return
        sid = self.session_for(msg, create=False)
        if cmd in ("/stop", "/停止"):
            if sid:
                self.rt.control(sid, "pause")
            self.send(msg.platform, msg.chat_id, "停下了。" if sid else "现在没有在做的事。")
            return
        if cmd in ("/status", "/状态"):
            self.send(msg.platform, msg.chat_id, self._status_text(sid))
            return
        if cmd in ("/compact", "/整理"):
            self._compact(msg, sid, text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else None)
            return
        if sid and (low in YES or low in NO):
            a = self._pending_action(sid)
            if a is not None:
                self.rt.decide(a, low in YES)
                return
        sid = sid or self.session_for(msg)
        r = self.rt.submit(sid, text)
        if isinstance(r, dict) and r.get("queued"):
            self.send(msg.platform, msg.chat_id, "收到，排在后面（第 %d 条），前面的做完就接着做。" % int(r.get("position") or 1))

    def _pending_action(self, sid):
        s = self.rt.store.session(sid)
        if not s or s["status"] != "waiting_approval":
            return None
        for e in reversed(self.rt.store.events(sid, types=("approval_requested",))):
            a = self.rt.store.action(e["payload"].get("action_id"))
            if a and a.get("state") == "awaiting":
                return a["id"]
        return None

    def _status_text(self, sid):
        if not sid:
            return "还没有对话。直接说要做的事就开始。"
        try:
            st = self.rt.session_status(sid)
            s = self.rt.store.session(sid)
            words = {"running": "正在做", "waiting_approval": "等你同意", "waiting_input": "等你回答", "done": "做完了",
                     "paused": "停着", "failed": "出错了", "cancelled": "取消了", "idle": "空着"}
            used, limit = st["context"]["used"], st["context"]["limit"] or 1
            return "对话：%s\n状态：%s\n模型：%s\n上下文：用了 %d%%\n做了 %d 步" % (
                s["title"] or "（没有标题）", words.get(s["status"], s["status"]), st.get("model") or "", int(used * 100 / limit), st.get("steps") or 0)
        except Exception as e:
            return "现在看不了状态：%s" % str(e)[:100]

    def _compact(self, msg, sid, focus):
        if not sid:
            self.send(msg.platform, msg.chat_id, "还没有对话，没有可整理的。")
            return
        try:
            r = self.rt.compact(sid, focus)
        except Exception as e:
            self.send(msg.platform, msg.chat_id, str(e) or "现在整理不了。")
            return
        if r.get("ok") is False:
            self.send(msg.platform, msg.chat_id, r.get("error") or "这次没有整理成。")
        elif r.get("compacted") is False:
            self.send(msg.platform, msg.chat_id, "对话还很短，没有需要整理的。")
        else:
            self.send(msg.platform, msg.chat_id, "收到，手上这一步做完就整理。" if r.get("queued") else "正在整理上下文…")

    # ---------------- 助手那边的事送回聊天 ----------------
    def _pump(self, q):
        while True:
            try:
                ev = q.get()
            except Exception:
                return
            if ev is None or self.queue is not q:
                return
            try:
                self.on_event(ev)
            except Exception:
                traceback.print_exc()

    def on_event(self, ev):
        if not isinstance(ev, dict):
            return
        sid = ev.get("session_id")
        key = self.by_sid.get(sid)
        if not key:
            return
        platform, chat_id = key.split(":", 1)
        t, p = ev.get("type"), ev.get("payload") or {}
        say = lambda text: self.send(platform, chat_id, text)
        if t == "status":
            st = p.get("status")
            if st == "running":
                self.runs.setdefault(sid, {"t0": time.time(), "steps": 0, "told": False})
            elif st in ("done", "cancelled", "failed", "paused", "idle"):
                self.runs.pop(sid, None)
            if st == "failed":
                say("出错了%s。回复“继续”再试一次，或者换个说法。" % ("：" + p["reason"] if p.get("reason") else ""))
            elif st == "paused" and p.get("reason") and p["reason"] != "用户暂停":
                say("停下了：%s。回复“继续”接着做。" % p["reason"])
        elif t == "tool_started":
            run = self.runs.get(sid)
            if run is not None:
                run["steps"] += 1
                if not run["told"] and self.conf().get("progress", True) and time.time() - run["t0"] >= PROGRESS_AFTER:
                    run["told"] = True
                    say("还在做（做到第 %d 步），做完告诉你。" % run["steps"])
        elif t == "assistant_message":
            if not p.get("tool_calls") and (p.get("content") or "").strip():
                say(plain(p["content"]))
        elif t == "approval_requested":
            say(self._approval_text(p))
        elif t == "question":
            if p.get("kind") in ("human_check", "handoff"):
                say("这一步要你在电脑上亲自操作（比如人机验证、输密码）：%s" % (p.get("question") or ""))
            else:
                opts = [str(o) for o in (p.get("options") or [])]
                say((p.get("question") or "") + ("\n" + "\n".join("%d. %s" % (i + 1, o) for i, o in enumerate(opts)) + "\n直接回复你的选择。" if opts else ""))
        elif t == "artifact":
            if p.get("path"):
                say("做好了文件：%s（在电脑上）" % p["path"])
        elif t == "compact":
            if p.get("state") == "done" and p.get("compacted"):
                say("上下文整理好了。")
            elif p.get("state") == "failed":
                say(p.get("error") or "整理失败。")

    def _approval_text(self, p):
        from ..export import tool_label
        args = p.get("args") if isinstance(p.get("args"), dict) else {}
        target = ""
        for k in ("path", "url", "name", "command", "to", "query", "target"):
            if isinstance(args.get(k), str) and args[k].strip():
                target = args[k].strip()[:120]
                break
        why = ("（%s）" % p["hook"]["reason"]) if isinstance(p.get("hook"), dict) and p["hook"].get("reason") else ""
        return "要做这一步，需要你同意：%s%s%s\n回复“同意”或“不同意”。" % (tool_label(p.get("tool") or ""), " " + target if target else "", why)

    # ---------------- 配对（界面调） ----------------
    def approve(self, platform, code):
        who = self.pairing.approve(platform, code)
        if who.get("chat_id"):
            self.send(platform, who["chat_id"], "配对好了，现在可以直接说要做的事。发 /help 看有哪些指令。")
        return who
