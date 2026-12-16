"""版本 28：多端接入（agent/gateway/，照 Hermes 的 messaging gateway）。
网关本身用一个假的适配器测；Telegram、钉钉、飞书的适配器各对着一台假的服务测协议（照官方接口和官方 SDK 的源码写的假服务，没有连过真的）。"""
from __future__ import annotations
import json, os, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from helpers import ApiCase, Case, wait_until
from agent.gateway import Gateway, Inbound, chunks, plain, platforms
from agent.gateway.pairing import Pairing, PairingError, ALPHABET, CODE_LENGTH

try:
    import websockets.sync.server as ws_server
    HAS_WS = True
except Exception:
    HAS_WS = False


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


# ---------------- 配对码 ----------------
class PairingTest(Case):
    def make(self):
        e = self.env([])
        self.now = [1000000.0]
        return Pairing(e.cfg.home, clock=lambda: self.now[0])

    def test_request_approve_revoke(self):
        p = self.make()
        code, why = p.request("telegram", "42", "老王", "chat42")
        self.assertEqual((len(code), why), (CODE_LENGTH, None))
        self.assertTrue(all(c in ALPHABET for c in code))
        self.assertFalse(p.is_approved("telegram", "42"))
        ls = p.listing()
        self.assertEqual([(x["user_id"], x["user_name"]) for x in ls["pending"]], [("42", "老王")])
        self.assertNotIn("code", ls["pending"][0])                       # 码只在对方的聊天窗口里，界面不显示
        who = p.approve("telegram", " " + code.lower() + " ")              # 大小写、空格都不计较
        self.assertEqual((who["user_id"], who["chat_id"]), ("42", "chat42"))
        self.assertTrue(p.is_approved("telegram", "42"))
        self.assertFalse(p.is_approved("feishu", "42"))                    # 一个平台批准的，别的平台不算
        self.assertEqual(p.listing()["pending"], [])
        with self.assertRaises(PairingError):
            p.approve("telegram", code)                                    # 码只能用一次
        if os.name == "posix":                                             # Windows 没有这种权限位，靠用户目录本身的权限
            self.assertEqual(oct(os.stat(p.path).st_mode & 0o777), "0o600")
        self.assertTrue(p.revoke("telegram", "42"))
        self.assertFalse(p.is_approved("telegram", "42"))
        self.assertFalse(p.revoke("telegram", "42"))

    def test_limits(self):
        p = self.make()
        code, _ = p.request("telegram", "1")
        self.assertEqual(p.request("telegram", "1"), (None, "recent"))     # 10 分钟内不重复给
        self.now[0] += 601
        code2, _ = p.request("telegram", "1")
        self.assertTrue(code2 and code2 != code)
        with self.assertRaises(PairingError):
            p.approve("telegram", code)                                    # 旧的那个作废了
        p.request("telegram", "2"); p.request("telegram", "3")
        self.assertEqual(p.request("telegram", "4"), (None, "full"))       # 一个平台最多 3 个等着
        self.assertIsNotNone(p.request("feishu", "4")[0])
        self.now[0] += 3601                                                # 一小时过期
        self.assertEqual(p.listing()["pending"], [])
        with self.assertRaises(PairingError):
            p.approve("telegram", code2)

    def test_lockout(self):
        p = self.make()
        code, _ = p.request("telegram", "1")
        for i in range(4):
            with self.assertRaises(PairingError) as cm:
                p.approve("telegram", "WRONG%03d" % i)
            self.assertIn("不对", str(cm.exception))
        with self.assertRaises(PairingError) as cm:
            p.approve("telegram", "WRONG999")
        self.assertIn("锁 1 小时", str(cm.exception))
        with self.assertRaises(PairingError) as cm:
            p.approve("telegram", code)                                    # 锁着的时候对的码也不行
        self.assertIn("分钟以后再试", str(cm.exception))
        self.now[0] += 3601
        code, _ = p.request("telegram", "9")
        self.assertEqual(p.approve("telegram", code)["user_id"], "9")


# ---------------- 网关（假适配器） ----------------
class FakeAdapter(platforms.Adapter):
    NAME, LABEL, MAX_LEN = "fake", "假平台", 200
    FIELDS = [{"key": "token", "label": "token", "secret": True, "required": True}]

    def __init__(self, gw, conf):
        super().__init__(gw, conf)
        self.sent = []

    def start(self):
        self.ok("假的")

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))

    def probe(self):
        return "假的，能连"


class GatewayTest(Case):
    def make(self, script, **kw):
        kw.setdefault("gateway", {"enabled": True, "progress": True, "platforms": {"fake": {"enabled": True, "token": "t", "allowed_users": ["boss"]}}})
        kw.setdefault("memory", {"enabled": False})
        e = self.env(script, **kw)
        e.rt.ensure_default_workspace()
        platforms.ADAPTERS["fake"] = FakeAdapter
        self.addCleanup(lambda: platforms.ADAPTERS.pop("fake", None))
        gw = e.rt.gateway
        gw.start()
        return e, gw, gw.adapters["fake"]

    def say(self, gw, text, user="boss", chat="c1", group=False, mid=None):
        gw.on_message(Inbound("fake", chat, user, text, "老板" if user == "boss" else "路人", group, mid))

    def texts(self, ad, chat="c1"):
        return [t for c, t in ad.sent if c == chat]

    def test_stranger_gets_a_code_then_talks(self):
        e, gw, ad = self.make([{"content": "你好，我在。"}])
        self.say(gw, "在吗", user="u7", chat="c7")
        self.assertEqual(len(ad.sent), 1)
        self.assertIn("这个助手还不认识你", ad.sent[0][1])
        code = ad.sent[0][1].strip().split("\n")[-1]
        self.assertEqual(len(code), CODE_LENGTH)
        self.assertEqual(e.rt.store.q("SELECT id FROM sessions"), [])                 # 没批准之前什么都没交给助手
        self.say(gw, "在吗", user="u7", chat="c7")
        self.assertEqual(len(ad.sent), 1)                                             # 10 分钟内不重复发码
        self.say(gw, "在吗", user="u8", chat="g1", group=True)
        self.assertEqual(len(ad.sent), 1)                                             # 群里不认识的人：不理
        gw.approve("fake", code)
        self.assertIn("配对好了", ad.sent[-1][1])
        self.say(gw, "在吗", user="u7", chat="c7")
        self.assertTrue(wait_until(lambda: any("你好，我在。" in t for t in self.texts(ad, "c7")), 10))

    def test_message_becomes_a_normal_session(self):
        e, gw, ad = self.make([{"content": "## 结论\n**华东**增长 12%"}, {"content": "第二句的回答"}])
        self.say(gw, "华东增长多少")
        self.assertTrue(wait_until(lambda: self.texts(ad), 10))
        self.assertEqual(self.texts(ad), ["结论\n华东增长 12%"])                      # Markdown 的记号去掉了
        rows = e.rt.store.q("SELECT id, title, meta, workspace_id FROM sessions WHERE kind='task'")
        self.assertEqual(len(rows), 1)
        meta = json.loads(rows[0]["meta"])
        self.assertEqual(meta["channel"], {"platform": "fake", "label": "假平台", "chat": "c1", "user": "老板"})
        self.assertEqual(rows[0]["title"], "华东增长多少")
        self.assertEqual(rows[0]["workspace_id"], e.rt.store.default_workspace()["id"])
        sid = rows[0]["id"]
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.say(gw, "再问一句")                                                      # 同一个聊天接着用同一个对话
        self.assertTrue(wait_until(lambda: "第二句的回答" in self.texts(ad), 10))
        self.assertEqual(len(e.rt.store.q("SELECT id FROM sessions WHERE kind='task'")), 1)
        self.assertEqual(len(e.events(sid, ("user_message",))), 2)
        # /new：换一个对话，原来的还在
        self.say(gw, "/new")
        self.assertIn("开了一个新对话", self.texts(ad)[-1])
        e.mock.script[:] = [{"content": "新对话的回答"}]
        self.say(gw, "另一件事")
        self.assertTrue(wait_until(lambda: "新对话的回答" in self.texts(ad), 10))
        self.assertEqual(len(e.rt.store.q("SELECT id FROM sessions WHERE kind='task'")), 2)
        # 重启以后还记得哪个聊天对应哪个对话
        gw2 = Gateway(e.rt)
        self.assertEqual(len(gw2.by_sid), 1)

    def test_approval_in_chat(self):
        e, gw, ad = self.make([tc(("write_file", {"path": "汇报.md", "content": "内容"})), {"content": "写好了"},
                               tc(("write_file", {"path": "二.md", "content": "内容"})), {"content": "那就不写"}], mode="manual")
        self.say(gw, "写一份汇报")
        self.assertTrue(wait_until(lambda: any("需要你同意" in t for t in self.texts(ad)), 10))
        ask = [t for t in self.texts(ad) if "需要你同意" in t][0]
        self.assertIn("写入文件 汇报.md", ask)
        self.assertIn("回复“同意”或“不同意”", ask)
        self.say(gw, "同意")
        self.assertTrue(wait_until(lambda: "写好了" in self.texts(ad), 10))
        root = e.rt.store.default_workspace()["path"]
        self.assertTrue(os.path.isfile(os.path.join(root, "汇报.md")))
        self.assertTrue(any("做好了文件：汇报.md" in t for t in self.texts(ad)))
        sid = e.rt.store.q("SELECT id FROM sessions WHERE kind='task'")[0]["id"]
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.say(gw, "再写一份")
        self.assertTrue(wait_until(lambda: sum(1 for t in self.texts(ad) if "需要你同意" in t) == 2, 10))
        self.say(gw, "不同意")
        self.assertTrue(wait_until(lambda: "那就不写" in self.texts(ad), 10))
        self.assertFalse(os.path.isfile(os.path.join(root, "二.md")))
        self.assertEqual(len(e.events(sid, ("user_message",))), 2)                    # "同意""不同意"不算一句新的话

    def test_commands(self):
        e, gw, ad = self.make([{"content": "慢慢想出来的", "delay": 1.5}, {"content": "摘要"}])
        self.say(gw, "/help")
        self.assertIn("/new 开一个新对话", self.texts(ad)[-1])
        self.say(gw, "/status")
        self.assertIn("还没有对话", self.texts(ad)[-1])
        self.say(gw, "/stop")
        self.assertIn("现在没有在做的事", self.texts(ad)[-1])
        self.say(gw, "想一件事")
        sid = None
        self.assertTrue(wait_until(lambda: e.rt.store.q("SELECT id FROM sessions WHERE kind='task'"), 5))
        sid = e.rt.store.q("SELECT id FROM sessions WHERE kind='task'")[0]["id"]
        self.assertTrue(wait_until(lambda: e.rt._live(sid).alive, 5))
        self.say(gw, "顺便再做一件")                                                  # 正在做的时候来的话：排着，并且回一句
        self.assertTrue(wait_until(lambda: any("排在后面" in t for t in self.texts(ad)), 5))
        self.say(gw, "/status")
        self.assertIn("状态：正在做", self.texts(ad)[-1])
        self.say(gw, "/stop")
        self.assertEqual(self.texts(ad)[-1], "停下了。")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.say(gw, "", mid="m-empty")
        self.assertIn("只收文字", self.texts(ad)[-1])

    def test_dedupe_chunks_and_question(self):
        e, gw, ad = self.make([{"content": ("一段比较长的话。" * 20 + "\n\n") * 4},
                               tc(("ask_user", {"question": "要哪种格式？", "options": ["表格", "要点"]})), {"content": "按要点来"}])
        self.say(gw, "说长一点", mid="m1")
        self.say(gw, "说长一点", mid="m1")                                            # 平台重发的同一条：只算一次
        self.assertTrue(wait_until(lambda: len(self.texts(ad)) >= 4, 10))
        self.assertTrue(all(len(t) <= 200 for t in self.texts(ad)))                   # 超过平台上限的回答分成几条
        sid = e.rt.store.q("SELECT id FROM sessions WHERE kind='task'")[0]["id"]
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.say(gw, "整理一下", mid="m2")
        self.assertTrue(wait_until(lambda: any("要哪种格式？" in t for t in self.texts(ad)), 10))
        q = [t for t in self.texts(ad) if "要哪种格式？" in t][0]
        self.assertIn("1. 表格\n2. 要点", q)
        self.say(gw, "要点", mid="m3")
        self.assertTrue(wait_until(lambda: "按要点来" in self.texts(ad), 10))

    def test_off_by_default_and_status(self):
        e = self.env([])
        self.assertFalse(e.rt.gateway.enabled())
        e.rt.gateway.start()
        self.assertEqual(e.rt.gateway.adapters, {})
        st = {r["platform"]: r for r in e.rt.gateway.status()}
        self.assertEqual(sorted(st), ["dingtalk", "feishu", "telegram"])
        self.assertEqual((st["telegram"]["enabled"], st["telegram"]["configured"], st["telegram"]["state"]), (False, False, "off"))

    def test_helpers(self):
        self.assertEqual(plain("# 标题\n`代码` 和 **粗体**\n| a | b |"), "标题\n代码 和 粗体\n| a | b |")
        self.assertEqual(chunks("短", 10), ["短"])
        self.assertEqual(chunks("", 10), [])
        parts = chunks("甲" * 25, 10)
        self.assertEqual(["".join(parts), max(len(p) for p in parts)], ["甲" * 25, 10])


# ---------------- 接口 ----------------
class GatewayApi(ApiCase):
    def test_settings_and_pairing(self):
        st, b = self.req("GET", "/api/gateway")
        self.assertEqual((st, b["enabled"]), (200, False))
        tg = [p for p in b["platforms"] if p["platform"] == "telegram"][0]
        self.assertEqual([f["key"] for f in tg["fields"]], ["token", "base_url"])
        self.assertEqual((b["pending"], b["approved"]), ([], []))
        st, _ = self.req("POST", "/api/settings", {"gateway": {"platforms": {"telegram": {"token": "123456:ABCDEFGHIJKL", "allowed_users": [42, " 43 "]}}}})
        self.assertEqual(st, 200)
        conf = self.e.rt.cfg.get("gateway")
        self.assertEqual(conf["platforms"]["telegram"]["allowed_users"], ["42", "43"])
        self.assertEqual(conf["platforms"]["feishu"]["app_id"], "")                   # 没带的平台保持原样
        st, b = self.req("GET", "/api/settings")
        shown = b["config"]["gateway"]["platforms"]["telegram"]["token"]
        self.assertNotIn("ABCDEFGH", shown)                                           # 读设置时打码
        st, b = self.req("GET", "/api/gateway")
        tg = [p for p in b["platforms"] if p["platform"] == "telegram"][0]
        self.assertEqual(tg["fields"][0]["value"], shown)
        self.assertTrue(tg["configured"])
        st, _ = self.req("POST", "/api/settings", {"gateway": {"platforms": {"telegram": {"token": shown, "enabled": False}}}})
        self.assertEqual(self.e.rt.cfg.get("gateway")["platforms"]["telegram"]["token"], "123456:ABCDEFGHIJKL")   # 打了码的原样送回来 = 没改
        for bad in ({"platforms": {"wechat": {}}}, {"enabled": "yes"}, {"platforms": {"telegram": {"token": 5}}},
                    {"platforms": {"telegram": {"password": "x"}}}, {"platforms": {"telegram": {"allowed_users": "42"}}}, {"other": 1}):
            st, _ = self.req("POST", "/api/settings", {"gateway": bad})
            self.assertEqual((bad, st), (bad, 400))
        code, _ = self.e.rt.gateway.pairing.request("telegram", "77", "小李", "c77")
        st, b = self.req("GET", "/api/gateway")
        self.assertEqual([(p["user_id"], p["user_name"]) for p in b["pending"]], [("77", "小李")])
        self.assertNotIn(code, json.dumps(b))
        st, b = self.req("POST", "/api/gateway/pairing/approve", {"platform": "telegram", "code": "AAAAAAAA"})
        self.assertEqual(st, 400)
        st, b = self.req("POST", "/api/gateway/pairing/approve", {"platform": "telegram", "code": code})
        self.assertEqual((st, b["user_id"]), (200, "77"))
        st, b = self.req("GET", "/api/gateway")
        self.assertEqual([p["user_id"] for p in b["approved"]], ["77"])
        st, b = self.req("POST", "/api/gateway/pairing/revoke", {"platform": "telegram", "user_id": "77"})
        self.assertEqual(b, {"ok": True})
        st, b = self.req("POST", "/api/gateway/test", {"platform": "feishu"})
        self.assertEqual((b["ok"], "还没填好" in b["detail"]), (False, True))


# ---------------- 假的 HTTP 服务 ----------------
class FakeHttp:
    """一台假的 HTTP 服务：routes 是 {路径前缀: 函数(路径, 请求体) -> (状态码, 回的 JSON)}，requests 记下收到的。"""

    def __init__(self, routes):
        fake = self
        self.routes, self.requests = routes, []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                fake.requests.append((self.path, body, dict(self.headers)))
                for prefix, fn in fake.routes.items():
                    if prefix in self.path:
                        code, obj = fn(self.path, body)
                        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                        self.send_response(code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Sink:
    """假的网关：只把适配器收到的话记下来。"""

    def __init__(self):
        self.got = []

    def on_message(self, m):
        self.got.append((m.platform, m.chat_id, m.user_id, m.text, m.user_name, m.is_group, m.msg_id))


# ---------------- Telegram ----------------
class TelegramTest(unittest.TestCase):
    def test_long_poll_and_send(self):
        updates = [[{"update_id": 10, "message": {"chat": {"id": 555, "type": "private"}, "from": {"id": 42, "first_name": "Ric"}, "text": "你好"}},
                    {"update_id": 11, "message": {"chat": {"id": -9, "type": "group"}, "from": {"id": 43, "username": "bob"}, "text": "群里的话"}},
                    {"update_id": 12, "message": {"chat": {"id": 555, "type": "private"}, "from": {"id": 99, "is_bot": True}, "text": "机器人的话"}}]]
        offsets = []

        def get_updates(path, body):
            offsets.append(body.get("offset"))
            if updates:
                return 200, {"ok": True, "result": updates.pop(0)}
            time.sleep(0.2)
            return 200, {"ok": True, "result": []}
        srv = FakeHttp({"/getMe": lambda p, b: (200, {"ok": True, "result": {"username": "my_bot"}}),
                        "/getUpdates": get_updates,
                        "/sendMessage": lambda p, b: (200, {"ok": True, "result": {}})})
        self.addCleanup(srv.close)
        sink = Sink()
        ad = platforms.Telegram(sink, {"token": "T0KEN", "base_url": srv.url})
        self.assertEqual(ad.probe(), "连上了：@my_bot")
        ad.start()
        self.addCleanup(ad.stop)
        self.assertTrue(wait_until(lambda: len(sink.got) == 2, 5))
        self.assertEqual(sink.got[0], ("telegram", "555", "42", "你好", "Ric", False, "10"))
        self.assertEqual(sink.got[1][1:6], ("-9", "43", "群里的话", "bob", True))
        self.assertEqual((ad.state, ad.detail), ("connected", "@my_bot"))
        self.assertTrue(wait_until(lambda: 13 in offsets, 5))                         # 确认过的更新不再要
        ad.send("555", "回你一句")
        sent = [r for r in srv.requests if "/sendMessage" in r[0]][-1]
        self.assertTrue(sent[0].startswith("/botT0KEN/sendMessage"))
        self.assertEqual((sent[1]["chat_id"], sent[1]["text"]), ("555", "回你一句"))

    def test_bad_token(self):
        srv = FakeHttp({"/getMe": lambda p, b: (401, {"ok": False, "description": "Unauthorized"})})
        self.addCleanup(srv.close)
        ad = platforms.Telegram(Sink(), {"token": "bad", "base_url": srv.url})
        with self.assertRaises(platforms.AdapterError) as cm:
            ad.probe()
        self.assertTrue(cm.exception.fatal)
        ad.start()
        self.addCleanup(ad.stop)
        self.assertTrue(wait_until(lambda: ad.state == "error", 5))
        self.assertIn("token 不对", ad.error)


# ---------------- 钉钉 Stream ----------------
@unittest.skipUnless(HAS_WS, "没有 websockets 这个包")
class DingTalkTest(unittest.TestCase):
    def test_stream(self):
        acks, hooks, ready = [], [], threading.Event()

        def serve(ws):
            ws.send(json.dumps({"specVersion": "1.0", "type": "SYSTEM", "headers": {"topic": "ping", "messageId": "p1"},
                                "data": json.dumps({"opaque": "abc"})}))
            acks.append(json.loads(ws.recv(timeout=5)))
            ws.send(json.dumps({"specVersion": "1.0", "type": "CALLBACK",
                                "headers": {"topic": "/v1.0/im/bot/messages/get", "messageId": "m1", "contentType": "application/json"},
                                "data": json.dumps({"conversationId": "cid1", "conversationType": "1", "senderStaffId": "staff7", "senderNick": "小王",
                                                    "msgtype": "text", "text": {"content": " 帮我查一下 "}, "msgId": "msg-1",
                                                    "sessionWebhook": http.url + "/hook/abc",
                                                    "sessionWebhookExpiredTime": int((time.time() + 600) * 1000)})}))
            acks.append(json.loads(ws.recv(timeout=5)))
            ready.set()
            try:
                while True:
                    ws.recv(timeout=10)
            except Exception:
                pass
        wss = ws_server.serve(serve, "127.0.0.1", 0)
        threading.Thread(target=wss.serve_forever, daemon=True).start()
        self.addCleanup(wss.shutdown)
        port = wss.socket.getsockname()[1]

        def hook(path, body):
            hooks.append(body)
            return 200, {"errcode": 0}
        http = FakeHttp({"/open": lambda p, b: (200, {"endpoint": "ws://127.0.0.1:%d/connect" % port, "ticket": "tk 1"}), "/hook/": hook})
        self.addCleanup(http.close)
        sink = Sink()
        ad = platforms.DingTalk(sink, {"client_id": "cid", "client_secret": "sec", "open_api": http.url + "/open"})
        ad.start()
        self.addCleanup(ad.stop)
        self.assertTrue(ready.wait(8))
        opened = [r for r in http.requests if r[0] == "/open"][0][1]
        self.assertEqual((opened["clientId"], opened["clientSecret"]), ("cid", "sec"))
        self.assertEqual(opened["subscriptions"], [{"type": "CALLBACK", "topic": "/v1.0/im/bot/messages/get"}])
        # 回执的样子照官方 SDK：ping 把数据原样带回去；消息回 {"response": null}
        self.assertEqual(acks[0], {"code": 200, "headers": {"contentType": "application/json", "messageId": "p1"}, "message": "OK",
                                   "data": json.dumps({"opaque": "abc"})})
        self.assertEqual((acks[1]["code"], acks[1]["headers"]["messageId"], json.loads(acks[1]["data"])), (200, "m1", {"response": None}))
        self.assertTrue(wait_until(lambda: sink.got, 5))
        self.assertEqual(sink.got[0], ("dingtalk", "cid1", "staff7", "帮我查一下", "小王", False, "msg-1"))
        ad.send("cid1", "查到了")
        self.assertEqual(hooks, [{"msgtype": "text", "text": {"content": "查到了"}}])
        with self.assertRaises(platforms.AdapterError):
            ad.send("没来过的会话", "发不出去")
        ad.webhooks["cid1"] = (ad.webhooks["cid1"][0], time.time() - 1)
        with self.assertRaises(platforms.AdapterError) as cm:
            ad.send("cid1", "过期了")
        self.assertIn("过期", str(cm.exception))

    def test_bad_credential(self):
        http = FakeHttp({"/open": lambda p, b: (401, {"code": "authFailed", "message": "鉴权失败"})})
        self.addCleanup(http.close)
        ad = platforms.DingTalk(Sink(), {"client_id": "x", "client_secret": "y", "open_api": http.url + "/open"})
        with self.assertRaises(platforms.AdapterError) as cm:
            ad.probe()
        self.assertTrue(cm.exception.fatal)


# ---------------- 飞书长连接 ----------------
@unittest.skipUnless(HAS_WS, "没有 websockets 这个包")
class FeishuTest(unittest.TestCase):
    def test_frame_codec(self):
        f = {"SeqID": 3, "LogID": 2 ** 40, "service": 77, "method": 1, "headers": [("type", "event"), ("message_id", "中文")],
             "payload": "负载".encode("utf-8"), "payload_encoding": "json"}
        g = platforms.frame_decode(platforms.frame_encode(f))
        self.assertEqual({k: g[k] for k in f}, f)
        # 心跳帧的字节照 proto2 的规矩：四个必填字段是 0 也要写出来（1:0 2:0 3:service 4:0），后面是一个 Header
        ping = platforms.frame_encode({"service": 5, "method": 0, "headers": [("type", "ping")]})
        self.assertEqual(ping, bytes([0x08, 0, 0x10, 0, 0x18, 5, 0x20, 0, 0x2A, 12, 0x0A, 4]) + b"type" + bytes([0x12, 4]) + b"ping")

    def test_long_connection(self):
        got_frames, ready = [], threading.Event()
        event = {"schema": "2.0", "header": {"event_id": "ev1", "event_type": "im.message.receive_v1"},
                 "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
                           "message": {"message_id": "om_1", "chat_id": "oc_1", "chat_type": "p2p", "message_type": "text",
                                       "content": json.dumps({"text": "帮我看看这份材料"}, ensure_ascii=False)}}}
        group = json.loads(json.dumps(event))
        group["header"]["event_id"] = "ev2"
        group["event"]["message"].update({"chat_type": "group", "chat_id": "oc_g", "content": json.dumps({"text": "没有@机器人"})})
        raw = json.dumps(event, ensure_ascii=False).encode("utf-8")

        def serve(ws):
            got_frames.append(platforms.frame_decode(ws.recv(timeout=5)))            # 连上先来一个心跳
            # 一条事件分两片发
            for seq, part in enumerate((raw[:40], raw[40:])):
                ws.send(platforms.frame_encode({"service": 9, "method": 1, "payload": part,
                                                "headers": [("type", "event"), ("message_id", "mid1"), ("sum", "2"), ("seq", str(seq)), ("trace_id", "t")]}))
            got_frames.append(platforms.frame_decode(ws.recv(timeout=5)))            # 回执
            ws.send(platforms.frame_encode({"service": 9, "method": 1, "payload": json.dumps(group).encode("utf-8"),
                                            "headers": [("type", "event"), ("message_id", "mid2"), ("sum", "1"), ("seq", "0")]}))
            got_frames.append(platforms.frame_decode(ws.recv(timeout=5)))
            ws.send(platforms.frame_encode({"service": 9, "method": 0, "headers": [("type", "pong")], "payload": json.dumps({"PingInterval": 33}).encode()}))
            ready.set()
            try:
                while True:
                    ws.recv(timeout=10)
            except Exception:
                pass
        wss = ws_server.serve(serve, "127.0.0.1", 0)
        threading.Thread(target=wss.serve_forever, daemon=True).start()
        self.addCleanup(wss.shutdown)
        port = wss.socket.getsockname()[1]
        sent = []

        def send_msg(path, body):
            sent.append((path, body))
            return 200, {"code": 0, "data": {}}
        http = FakeHttp({"/callback/ws/endpoint": lambda p, b: (200, {"code": 0, "data": {
                             "URL": "ws://127.0.0.1:%d/ws?device_id=d1&service_id=9" % port, "ClientConfig": {"PingInterval": 120}}}),
                         "/tenant_access_token/internal": lambda p, b: (200, {"code": 0, "tenant_access_token": "t-abc", "expire": 7200}),
                         "/im/v1/messages": send_msg})
        self.addCleanup(http.close)
        sink = Sink()
        ad = platforms.Feishu(sink, {"app_id": "cli_x", "app_secret": "sec", "domain": http.url})
        self.assertIn("凭据没问题", ad.probe())
        ad.start()
        self.addCleanup(ad.stop)
        self.assertTrue(ready.wait(8))
        ep = [r for r in http.requests if r[0] == "/callback/ws/endpoint"][-1]
        self.assertEqual(ep[1], {"AppID": "cli_x", "AppSecret": "sec"})
        ping, ack1, ack2 = got_frames
        self.assertEqual((ping["method"], ping["service"], dict(ping["headers"])["type"]), (0, 9, "ping"))
        h = dict(ack1["headers"])
        self.assertEqual((ack1["method"], h["message_id"], json.loads(ack1["payload"])), (1, "mid1", {"code": 200}))
        self.assertIn("biz_rt", h)
        self.assertEqual(json.loads(ack2["payload"]), {"code": 200})
        self.assertTrue(wait_until(lambda: sink.got, 5))
        self.assertEqual(sink.got, [("feishu", "oc_1", "ou_1", "帮我看看这份材料", "", False, "ev1")])   # 群里没 @ 的那条没有交上来
        self.assertTrue(wait_until(lambda: ad.ping_every == 33, 5))                   # pong 里带的新间隔收下了
        ad.send("oc_1", "看完了")
        path, body = sent[0]
        self.assertIn("receive_id_type=chat_id", path)
        self.assertEqual((body["receive_id"], body["msg_type"], json.loads(body["content"])), ("oc_1", "text", {"text": "看完了"}))
        auth = [r for r in http.requests if "/im/v1/messages" in r[0]][0][2]
        self.assertEqual(auth.get("Authorization"), "Bearer t-abc")
        tokens = len([r for r in http.requests if "tenant_access_token" in r[0]])
        ad.send("oc_1", "再发一条")
        self.assertEqual(len([r for r in http.requests if "tenant_access_token" in r[0]]), tokens)   # token 没过期不重取

    def test_bad_credential(self):
        http = FakeHttp({"/callback/ws/endpoint": lambda p, b: (200, {"code": 514, "msg": "auth failed"}),
                         "/tenant_access_token/internal": lambda p, b: (200, {"code": 10003, "msg": "invalid param"})})
        self.addCleanup(http.close)
        ad = platforms.Feishu(Sink(), {"app_id": "x", "app_secret": "y", "domain": http.url})
        with self.assertRaises(platforms.AdapterError) as cm:
            ad.probe()
        self.assertTrue(cm.exception.fatal)


if __name__ == "__main__":
    unittest.main()
