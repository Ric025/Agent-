"""用你自己的 Chrome（版本 30，agent/chrome_relay.py、CompanyAgent/chrome-extension/）。

用户 2026-12-03 选了"就这么改"：像 Claude in Chrome、Codex 的 Chrome 扩展那样，让助手在自己已登录的 Chrome 里操作，
另加两条限制：只能去名单里的网站；每次提交都先问。

真的扩展测：另起一个进程，用 Playwright 自带的 Chromium 装上扩展、在扩展的弹出页贴配对码（就像用户那样），
程序这边照常跑工具。没有自带 Chromium 的电脑（例如只装了正式版 Chrome 的 Mac：正式版不认 --load-extension）跳过这一部分。"""
from __future__ import annotations
import importlib.util, json, os, re, stat, subprocess, sys, tempfile, threading, time, unittest

from helpers import Case, HAS_LG, LG_SKIP, wait_until
from agent import chrome_relay, policy
from agent import browser as bmod

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT = os.path.join(APP, "chrome-extension")
HAS_PW = importlib.util.find_spec("playwright") is not None
HAS_WS = importlib.util.find_spec("websockets") is not None
CAN_EXT = HAS_PW and HAS_WS and bmod.bundled_chromium()
EXT_SKIP = "没有 Playwright 自带的 Chromium 或 websockets（正式版 Chrome 不认 --load-extension）"


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


def ref(messages, label):
    c = messages[-1]["content"] if isinstance(messages[-1]["content"], str) else ""
    m = re.search(r'\w+ "%s" \[ref=([\w]+)\]' % re.escape(label), c)
    return m.group(1) if m else "e999"


def do(fn):
    return lambda m, t: call("browser_do", fn(m))


class Pairing(unittest.TestCase):
    def test_code_and_key(self):
        home = tempfile.mkdtemp()
        k = chrome_relay.load_key(home)
        self.assertEqual(len(k), 32)
        self.assertEqual(chrome_relay.load_key(home), k)                     # 存着，下次还是它
        st = os.stat(os.path.join(home, chrome_relay.KEY_FILE))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)                # 只有本人能读
        code = chrome_relay.pairing_code(18799, k)
        self.assertTrue(code.startswith("CA1.18799."))
        self.assertEqual(chrome_relay.parse_code(code), (18799, k))
        for bad in ("", "CA2.1.x", "CA1.abc.x", "CA1.1.AAAA"):
            with self.assertRaises(ValueError):
                chrome_relay.parse_code(bad)
        self.assertNotEqual(chrome_relay.load_key(home, renew=True), k)
        self.assertNotEqual(chrome_relay.proof(k, "extension", "n"), chrome_relay.proof(k, "relay", "n"))

    def test_sites_and_policy(self):
        sites = ["oa.example.com"]
        self.assertTrue(chrome_relay.host_ok("https://oa.example.com/a", sites))
        self.assertTrue(chrome_relay.host_ok("https://x.oa.example.com/a", sites))
        self.assertTrue(chrome_relay.host_ok("about:blank", sites))
        for u in ("https://example.com/", "file:///etc/passwd", "javascript:alert(1)", "https://oa.example.com.evil.io/"):
            self.assertFalse(chrome_relay.host_ok(u, sites), u)
        for mode in ("manual", "auto", policy.Mode("full", ["own_submit"])):
            self.assertEqual(policy.decide("own_submit", mode), "ask")
            self.assertEqual(policy.decide("own_submit", mode, "allow"), "ask")    # 设成"总是允许"也照样问
        # 全放行（版本 39）不弹卡：用户的话里让提交、发送了才做；没让的不提交（填好、停在提交之前），工具设置不顶用
        self.assertEqual(policy.decide("own_submit", "full"), "refuse")
        self.assertEqual(policy.decide("own_submit", "full", "allow"), "refuse")
        self.assertEqual(policy.decide("own_submit", "full", None, wanted=True), "allow")
        self.assertEqual(policy.decide("own_submit", "full", "deny"), "deny")
        self.assertEqual(policy.decide("submit", "full"), "allow")                  # 程序自己的浏览器照旧

    def test_settings_validation(self):
        from agent.server import _browser_patch, HTTPError
        self.assertEqual(_browser_patch({"view": "own"}), {"view": "own"})
        self.assertEqual(_browser_patch({"own": {"sites": ["OA.example.com", "oa.example.com"]}}), {"own": {"sites": ["oa.example.com"]}})
        for bad in ({"own": {"sites": ["127.0.0.1"]}}, {"own": {"sites": ["localhost"]}}, {"own": {"port": 80}},
                    {"own": {"what": 1}}, {"view": "chrome"}):
            with self.assertRaises(HTTPError, msg=bad):
                _browser_patch(bad)

    def test_extension_files(self):
        with open(os.path.join(EXT, "manifest.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual(m["manifest_version"], 3)
        self.assertEqual(sorted(m["permissions"]), ["alarms", "debugger", "storage", "tabGroups", "tabs"])
        self.assertNotIn("host_permissions", m)                              # 不要网站权限：只连本机的中转
        for p in ("cookies", "history", "bookmarks", "downloads", "nativeMessaging"):
            self.assertNotIn(p, m["permissions"])
        with open(os.path.join(EXT, "background.js"), encoding="utf-8") as f:
            bg = f.read()
        self.assertIn("ws://127.0.0.1:", bg)
        self.assertNotIn("http://", bg.replace("ws://127.0.0.1:", ""))       # 不连别处
        for blocked in ("getAllCookies", "Storage", "Browser"):
            self.assertIn(blocked, bg)


@unittest.skipUnless(HAS_WS, "没有 websockets")
class RelayGuards(unittest.TestCase):
    """中转的门：只认扩展、只认配对码对得上的扩展；Playwright 那一头只认带口令、不带 Origin 的连接。"""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.relay = chrome_relay.Relay(self.home, 0, sites=lambda: ["127.0.0.1"]).start()
        self.addCleanup(self.relay.stop)

    def ws(self, path, origin=None):
        from websockets.sync.client import connect
        kw = {"origin": origin} if origin else {}
        return connect("ws://127.0.0.1:%d%s" % (self.relay.port, path), open_timeout=5, **kw)

    def handshake(self, key, origin="chrome-extension://abc"):
        c = self.ws("/extension", origin)
        ch = json.loads(c.recv(timeout=5))
        self.assertEqual(ch["type"], "challenge")
        mine = "f" * 32
        c.send(json.dumps({"type": "hello", "protocol": chrome_relay.PROTOCOL, "nonce": mine,
                           "proof": chrome_relay.proof(key, "extension", ch["nonce"]), "userAgent": "UA", "browserVersion": "Chrome/150.0",
                           "extensionVersion": "1.0.0", "tabs": []}))
        return c, json.loads(c.recv(timeout=5)), mine

    def test_rejections(self):
        from websockets.exceptions import InvalidStatus
        with self.assertRaises(InvalidStatus):
            self.ws("/extension")                                            # 不是扩展发起的
        with self.assertRaises(InvalidStatus):
            self.ws("/extension", "https://evil.example.com")
        with self.assertRaises(InvalidStatus):
            self.ws("/cdp/wrong")
        with self.assertRaises(InvalidStatus):
            self.ws("/cdp/" + self.relay.token, "https://evil.example.com")    # 网页发起的
        c, reply, _ = self.handshake(os.urandom(32))
        self.assertEqual(reply["type"], "refused")
        self.assertFalse(self.relay.connected())
        self.assertIn("配对码不对", self.relay.status()["refused"])
        c.close()

    def test_mutual_proof_and_replace(self):
        c, reply, mine = self.handshake(self.relay.key)
        self.assertEqual(reply["type"], "welcome")
        self.assertEqual(reply["proof"], chrome_relay.proof(self.relay.key, "relay", mine))   # 中转也证明了自己
        self.assertTrue(wait_until(self.relay.connected, 3))
        st = self.relay.status()
        self.assertEqual((st["browser"], st["extension"]), ("Chrome/150.0", "1.0.0"))
        c2, reply2, _ = self.handshake(self.relay.key)                      # 后连的顶掉先连的
        self.assertEqual(reply2["type"], "welcome")
        self.assertTrue(wait_until(lambda: self.relay.ext is not None and self.relay.status()["since"], 3))
        with self.assertRaises(Exception):
            for _ in range(5):
                c.recv(timeout=2)
        c2.close()
        self.assertTrue(wait_until(lambda: not self.relay.connected(), 3))
        with self.assertRaises(chrome_relay.RelayError):
            self.relay.call({"type": "attach", "tabId": 1})


class Hub:
    """版本 31 的测试网站。在名单里的是 127.0.0.1；同一个服务用 localhost 访问就是"名单以外的网站"。
    /away 记下谁来过（hits）；/did 记下哪个按钮被按了。"""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit, parse_qs
        hub = self
        self.hits, self.did = [], []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def page(self, body, code=200, headers=None):
                data = ("<!doctype html><html><head><meta charset='utf-8'><title>%s</title></head><body>%s</body></html>"
                        % (body[0], body[1])).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                u = urlsplit(self.path)
                q = parse_qs(u.query)
                away = "http://localhost:%d/away" % hub.port
                if u.path == "/hub":
                    return self.page(("中转页", """
<h1>中转页</h1>
<a href="%(away)s?x=link">外部链接</a>
<button onclick="location.href='%(away)s?x=js'">去别处</button>
<button onclick="location.href='/away?x=ok'">去本站</button>
<button onclick="window.open('%(away)s?x=pop')">弹出</button>
<a id="hid" target="_blank" href="%(away)s?x=pop2" style="display:none">藏着的</a>
<button onclick="document.getElementById('hid').click()">换个弹法</button>
<form action="%(away)s" method="get"><input name="q" aria-label="关键词"><button type="submit">查一下</button></form>
<div role="textbox" contenteditable="true" aria-label="消息" style="border:1px solid #999;min-height:24px"></div>
<button aria-label="" onclick="fetch('/did?x=icon')"><svg width="12" height="12"></svg></button>""" % {"away": away}))
                if u.path == "/redir":
                    return self.page(("跳转", ""), 302, {"Location": away + "?x=redir"})
                if u.path == "/away":
                    hub.hits.append((q.get("x") or [""])[0])
                    return self.page(("到了", "<p>到了别处</p>"))
                if u.path == "/did":
                    hub.did.append((q.get("x") or [""])[0])
                    return self.page(("ok", "ok"))
                if u.path in ("/a", "/b"):          # 两页结构一样：同一个编号，在 /a 是"提交审批"，在 /b 是"发送邮件"
                    other, label = ("/b", "提交审批") if u.path == "/a" else ("/a", "发送邮件")
                    return self.page(("页面 " + u.path[1:].upper(), """<a href="%s">去另一页</a>
<button onclick="fetch('/did?x=%s').then(() => { document.title = '按过了'; })">%s</button>""" % (other, u.path[1:], label)))
                self.send_response(404)
                self.end_headers()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class UserChrome:
    """另一个进程里的"你的 Chrome"：装着扩展，贴好了配对码。"""

    def __init__(self, code):
        self.p = subprocess.Popen([sys.executable, os.path.join(APP, "tests", "own_chrome_user.py"), EXT, code],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.lines = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            self.lines.append(line.rstrip())

    def cmd(self, text, expect, timeout=15):
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()
        return wait_until(lambda: any(l.startswith(expect) for l in self.lines), timeout)

    def close(self):
        try:
            self.p.stdin.write("quit\n")
            self.p.stdin.flush()
            self.p.wait(10)
        except Exception:
            self.p.kill()


@unittest.skipUnless(CAN_EXT, EXT_SKIP)
class RealExtension(Case):
    """真的扩展、真的 Chromium、程序里真的工具。"""

    @classmethod
    def setUpClass(cls):
        from websites import Site
        cls.site = Site()
        cls.hub = Hub()

    @classmethod
    def tearDownClass(cls):
        cls.site.close()
        cls.hub.close()

    def setUp(self):
        super().setUp()
        del self.hub.hits[:], self.hub.did[:]

    def own_env(self, script, mode="full", lg=False):
        mk = self.lg_env if lg else self.env
        e = mk(script, mode=mode, browser={"view": "own", "own": {"port": 0, "sites": ["127.0.0.1"]}, "allow_local": True,
                                           "max_actions": 40})
        self.assertEqual(chrome_relay.sync(e.rt), "")
        st = chrome_relay.status(e.rt)
        self.assertTrue(st["running"] and st["mode"])
        user = UserChrome(st["code"])
        self.addCleanup(user.close)
        self.assertTrue(wait_until(lambda: e.rt.own_relay.connected(), 40), user.lines)
        self.assertTrue(wait_until(lambda: any("已连上" in l for l in user.lines), 20), user.lines)    # 扩展弹出页上也显示连上了
        return e, user

    def submit_round(self, lg=False):
        url = self.site.url("/form")
        script = [
            call("browser_open", {"url": url}),
            do(lambda m: {"action": "type", "ref": ref(m, "事由"), "text": "去上海出差"}),
            do(lambda m: {"action": "click", "ref": ref(m, "提交审批")}),
            {"content": "已经提交了。"},
        ]
        e, user = self.own_env(script, lg=lg)
        e.rt.store.set_tool_setting("browser_do", "allow")                    # 设成"总是允许"也照样问
        sid = e.start("在 OA 上填报销")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=90), (e.status(sid), e.results(sid)))
        pend = e.rt.store.actions(sid, states=("awaiting",))
        self.assertEqual([(a["tool"], a["risk"]) for a in pend], [("browser_do", "own_submit")])    # 全放行也先问
        res = e.results(sid)
        self.assertTrue(res[0]["ok"], res[0]["content"][:300])
        self.assertIn("费用报销", res[0]["content"])
        self.assertTrue(res[1]["ok"], res[1]["content"][:300])
        self.assertNotIn("提交成功", json.dumps(res, ensure_ascii=False))
        e.rt.decide(pend[0]["id"], True, always=True)
        self.assertTrue(e.wait_status(sid, "done", timeout=60), e.status(sid))
        last = e.results(sid)[-1]
        self.assertTrue(last["ok"], last["content"][:300])
        self.assertIn("提交成功", last["content"])
        self.assertIn("reason：去上海出差", last["content"])
        self.assertEqual(e.rt.store.tool_setting("browser_do"), "allow")      # "以后都允许"没有放宽它（own_submit 不认）
        self.assertGreaterEqual(e.rt.own_relay.status()["tabs"], 1)            # 标签页开在"你的 Chrome"里
        self.assertEqual(e.rt.browser.view_state(sid)["view"], "own")
        return e, user

    def test_fill_and_submit_builtin(self):
        self.submit_round()

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_fill_and_submit_langgraph(self):
        self.submit_round(lg=True)

    def test_only_listed_sites(self):
        script = [call("browser_open", {"url": "https://example.com/"}), {"content": "那个网站不在名单里。"}]
        e, user = self.own_env(script)
        sid = e.start("打开 example.com")
        self.assertTrue(e.wait_status(sid, "done", timeout=60), e.status(sid))
        r = e.results(sid)[0]
        self.assertFalse(r["ok"])
        self.assertIn("不在“你自己的 Chrome”允许的名单里", r["content"])
        self.assertEqual(e.rt.own_relay.status()["tabs"], 0)                  # 连标签页都没开

    def test_tab_dragged_out_of_group(self):
        """你把标签页拖出「助手」组：扩展马上断开它，助手再也看不到它的内容。"""
        url = self.site.url("/form")
        gate = threading.Event()

        def look_after_ungroup(m, t):
            gate.wait(30)
            return call("browser_look", {})
        script = [call("browser_open", {"url": url}), look_after_ungroup, {"content": "好"}]
        e, user = self.own_env(script)
        sid = e.start("看看 OA")
        self.assertTrue(wait_until(lambda: len(e.results(sid)) >= 1, 60))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertTrue(user.cmd("ungroup", "UNGROUPED 1"), user.lines)
        self.assertTrue(wait_until(lambda: e.rt.own_relay.status()["tabs"] == 0, 15))
        gate.set()
        self.assertTrue(e.wait_status(sid, "done", timeout=60), e.status(sid))
        r = e.results(sid)[1]
        self.assertNotIn("费用报销", r["content"] if r["ok"] else "")
        self.assertNotIn("事由", r["content"])

    # ---------------- 版本 31：把漏洞补全 ----------------

    def test_links_and_forms_leading_off_the_list_are_not_clicked(self):
        """点之前先看这一步去哪：链接、表单提交到名单以外的，不点。"""
        seen = {}

        def click(label):
            def step(m, t):
                if "ref=" in str(m[-1]["content"]):
                    seen["view"] = m[-1:]                  # 上一步是被拒绝的时候，从记下的那份页面里找编号
                return call("browser_do", {"action": "click", "ref": ref(seen["view"], label)})
            return step
        script = [call("browser_open", {"url": self.hub.url("/hub")}), click("外部链接"), click("查一下"),
                  {"content": "那两个都去名单以外，没有点。"}]
        e, user = self.own_env(script)
        sid = e.start("看看中转页")
        self.assertTrue(e.wait_status(sid, "done", timeout=60), (e.status(sid), e.results(sid)))
        res = e.results(sid)
        self.assertTrue(res[0]["ok"], res[0]["content"][:200])
        for r in res[1:3]:
            self.assertFalse(r["ok"])
            self.assertIn("会去 localhost", r["content"])
            self.assertIn("没有点", r["content"])
        time.sleep(0.5)
        self.assertEqual(self.hub.hits, [])

    def test_extension_blocks_page_navigation_off_the_list(self):
        """网页自己跳（脚本、重定向）去名单以外：扩展在请求发出去之前拦下，那边的服务器一个请求也收不到。"""
        hub = self.hub
        script = [call("browser_open", {"url": hub.url("/hub")}),
                  do(lambda m: {"action": "click", "ref": ref(m, "去别处")}),          # 脚本跳到 localhost
                  call("browser_open", {"url": hub.url("/redir")}),                    # 名单里的网址，重定向到 localhost
                  call("browser_open", {"url": hub.url("/hub")}),
                  do(lambda m: {"action": "click", "ref": ref(m, "去本站")}),          # 对照：跳到名单里的，照常
                  {"content": "好"}]
        e, user = self.own_env(script)
        sid = e.start("试试跳转")
        self.assertTrue(e.wait_status(sid, "done", timeout=90), (e.status(sid), e.results(sid)))
        res = e.results(sid)
        self.assertFalse(res[1]["ok"], res[1]["content"][:200])                        # 标签页停在被拦的那一页：不看、不操作
        self.assertIn("名单", res[1]["content"])
        self.assertFalse(res[2]["ok"], res[2]["content"][:200])
        self.assertTrue(res[4]["ok"], res[4]["content"][:200])
        self.assertIn("到了别处", res[4]["content"])
        time.sleep(0.5)
        self.assertEqual(hub.hits, ["ok"])                                             # 只有对照那一次到了服务器
        self.assertEqual(e.rt.own_relay.status()["blocked"], "localhost")              # 设置页看得到最近拦下的是哪个网站

    def test_popups_to_off_list_sites(self):
        """网页用脚本弹新窗口去名单以外：window.open 在弹之前就拦下（那边一个请求也收不到）；
        别的弹法拦不住第一下，但弹出来的标签页马上被关掉。"""
        script = [call("browser_open", {"url": self.hub.url("/hub")}),
                  do(lambda m: {"action": "click", "ref": ref(m, "弹出")}),
                  {"content": "好"},
                  do(lambda m: {"action": "click", "ref": ref([x for x in m if "ref=" in str(x["content"])][-1:], "换个弹法")}),
                  {"content": "好"}]
        e, user = self.own_env(script)
        sid = e.start("点弹出")
        self.assertTrue(e.wait_status(sid, "done", timeout=60), (e.status(sid), e.results(sid)))
        time.sleep(1)
        self.assertEqual(self.hub.hits, [])                                            # window.open：没弹出来，也没有请求
        e.rt.send_message(sid, "换个弹法")
        self.assertTrue(e.rt.wait_idle(sid, 60))
        self.assertTrue(wait_until(lambda: e.rt.own_relay.status()["blocked"] == "localhost", 10), e.results(sid))
        self.assertTrue(wait_until(lambda: user.cmd("tabs", "TABS") and "localhost" not in [l for l in user.lines if l.startswith("TABS")][-1], 10),
                        user.lines)                                                    # 弹出来的那个标签页已经关了
        self.assertIn("/hub", [l for l in user.lines if l.startswith("TABS")][-1])

    def test_enter_and_icon_buttons_ask_first(self):
        """聊天框里回车就是发送；只有图标的按钮看不出是做什么的：在你的 Chrome 里都先问。"""
        script = [call("browser_open", {"url": self.hub.url("/hub")}),
                  do(lambda m: {"action": "type", "ref": ref(m, "消息"), "text": "你好"}),
                  do(lambda m: {"action": "key", "ref": ref(m, "消息"), "text": "Enter"}),
                  {"content": "没发。"}]
        e, user = self.own_env(script)
        sid = e.start("发个消息")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=60), (e.status(sid), e.results(sid)))
        pend = e.rt.store.actions(sid, states=("awaiting",))
        self.assertEqual([(a["tool"], a["risk"], a["args"].get("text")) for a in pend], [("browser_do", "own_submit", "Enter")])
        e.rt.decide(pend[0]["id"], False)
        self.assertTrue(e.wait_status(sid, "done", timeout=30), e.status(sid))
        from agent.tools import browser as btools
        info = {"role": "button", "name": "", "tag": "button"}
        self.assertTrue(btools.own_submit_like("click", None, False, info))
        self.assertEqual(self.hub.did, [])

    def batch_round(self, lg):
        """同一条回复里"先打开表单、再点一个编号"：判定时还没有这个网页。动手前必须重新判——不能不问就提交。"""
        form, seen = self.site.url("/form"), {}

        def remember(m, t):
            seen["ref"] = ref(m, "提交审批")
            return {"content": "看到了"}
        script = [call("browser_open", {"url": form}), remember,
                  call("browser_open", {"url": self.hub.url("/hub")}), {"content": "好"},
                  lambda m, t: {"content": "", "tool_calls": [("browser_open", {"url": form}),
                                                               ("browser_do", {"action": "click", "ref": seen["ref"]})]},
                  {"content": "没有提交。"}]
        e, user = self.own_env(script, lg=lg)
        sid = e.start("看一下报销表")
        self.assertTrue(e.wait_status(sid, "done", timeout=60), e.status(sid))
        self.assertNotEqual(seen["ref"], "e999")
        e.rt.send_message(sid, "先去中转页")
        self.assertTrue(e.rt.wait_idle(sid, 60))
        e.rt.send_message(sid, "回去直接提交")
        self.assertTrue(wait_until(lambda: e.status(sid) in ("waiting_approval", "done") and len(e.results(sid)) >= 3, 60),
                        (e.status(sid), e.results(sid)))
        time.sleep(1)
        self.assertNotIn("提交成功", json.dumps(e.results(sid), ensure_ascii=False))
        if e.status(sid) == "waiting_approval":                                        # 停下来问
            pend = e.rt.store.actions(sid, states=("awaiting",))
            self.assertEqual([a["risk"] for a in pend], ["own_submit"])
        else:                                                                          # 没有做，把原因告诉模型（旧的编号作废，或者"执行前情况有变"）
            last = e.results(sid)[-1]
            self.assertEqual(last["tool"], "browser_do")
            self.assertFalse(last["ok"], last["content"][:200])

    def test_batch_open_then_click_builtin(self):
        self.batch_round(False)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_batch_open_then_click_langgraph(self):
        self.batch_round(True)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_approval_is_bound_to_what_the_card_showed(self):
        """新内核一条回复里两步："去另一页"（换了页面）+ 点同一个编号。批准的卡片上是「提交审批」，换页以后那个编号是「发送邮件」：不做。"""
        hub = self.hub
        script = [call("browser_open", {"url": hub.url("/a")}),
                  lambda m, t: {"content": "", "tool_calls": [("browser_do", {"action": "click", "ref": ref(m, "去另一页")}),
                                                               ("browser_do", {"action": "click", "ref": ref(m, "提交审批")})]},
                  {"content": "页面变了，没有按。"}]
        e, user = self.own_env(script, lg=True)
        sid = e.start("提交审批")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=60), (e.status(sid), e.results(sid)))
        pend = e.rt.store.actions(sid, states=("awaiting",))
        self.assertEqual([a["risk"] for a in pend], ["own_submit"])
        card = [x["payload"] for x in e.events(sid, ("approval_requested",))][-1]
        self.assertEqual(card["display"]["title"], "点击按钮「提交审批」")
        e.rt.decide(pend[0]["id"], True)
        self.assertTrue(e.wait_status(sid, "done", timeout=60), e.status(sid))
        last = e.results(sid)[-1]
        self.assertFalse(last["ok"], last["content"][:200])                            # 换页以后旧的编号作废（第一道）；check_bound 是第二道，单独测
        time.sleep(0.5)
        self.assertEqual(hub.did, [])                                                  # 两个按钮都没被按


if __name__ == "__main__":
    unittest.main()
