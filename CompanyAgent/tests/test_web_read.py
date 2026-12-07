"""查网上的东西不开网页（版本 29，agent/webread.py、agent/tools/web.py 的 web_fetch）。

用户 2026-12-03："所有问题都会打开网页右边视图。是不是有些东西不开网页反而能查到？"
照 Hermes、pi、Codex：先搜，再读文字，要点按钮、填表、登录才开浏览器。这里对着本机的假网站测读正文的各种情况，
再测提示词、工具分组、批准的规矩和两个内核里旧正文的瘦身。"""
from __future__ import annotations
import gzip, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

from helpers import Case, HAS_LG, LG_SKIP
from agent import capability, context, pageview, toolsets, webread
from agent.tools import REGISTRY, ToolError, fix_args
from agent.tools import web as webtools

NAV = "<nav><a href='/'>首页导航</a><a href='/x'>产品中心</a></nav>"
FOOT = "<footer>版权所有 某某公司 备案号 12345</footer>"
PARA = "这是正文的一段话，讲的是差旅住宿的标准，一线城市每晚不超过六百元，其他城市每晚不超过四百元。"
ARTICLE = ("<html><head><title>差旅标准 - 某某公司</title><script>var tracking = '脚本里的字';</script>"
           "<style>.a{color:red}</style></head><body>" + NAV + "<header>网站页头 登录 注册</header>"
           "<main><article><header><h1>2026 年差旅住宿标准</h1></header>" + ("<p>%s</p>" % PARA) * 4 +
           "<ul><li>机票：经济舱</li><li>火车：二等座</li></ul><table><tr><th>城市</th><th>上限</th></tr>"
           "<tr><td>北京</td><td>600</td></tr></table></article></main><aside>相关推荐 热门文章</aside>" + FOOT + "</body></html>")
SPA = ("<html><head><title>应用</title></head><body><div id='app'></div><noscript>You need to enable JavaScript to run this app."
       "</noscript><script src='/static/main.js'></script></body></html>")
WEBFORM = ("<html><body><form id='form1' method='post'><div class='content'>" + ("<p>%s</p>" % PARA) * 3 +
           "</div></form></body></html>")
LONG_PARAS = ["第%d条。%s" % (i, "内容" * 120) for i in range(1, 41)]
LONG = "<html><body><article>" + "".join("<p>%s</p>" % p for p in LONG_PARAS) + "<p>特别条款：出差超过十五天要提前报备。</p></article></body></html>"


def make_pdf(text):
    """一个最小的、能取出文字的 PDF（Helvetica，ASCII）。"""
    content = ("BT /F1 18 Tf 20 100 Td (%s) Tj ET" % text).encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 144] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    return bytes(out)


class Site:
    """假网站：各种网页。own_port：跳转到"这个程序自己的端口"用。"""

    def __init__(self):
        site = self
        self.hits = []
        self.own_port = 1

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(code)
                if ctype:
                    self.send_header("Content-Type", ctype)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = urlsplit(self.path).path
                site.hits.append(path)
                if path == "/article":
                    return self.send(200, ARTICLE)
                if path == "/gbk":           # 网页里写的编码，响应头不写
                    return self.send(200, ("<html><head><meta charset='gbk'><title>通知</title></head><body><p>%s</p></body></html>"
                                           % (PARA * 3)).encode("gbk"), "text/html")
                if path == "/gb2312-header":
                    return self.send(200, ("<html><body><p>%s</p><p>镕</p></body></html>" % (PARA * 3)).encode("gb18030"),
                                     "text/html; charset=gb2312")
                if path == "/long":
                    return self.send(200, LONG)
                if path == "/spa":
                    return self.send(200, SPA)
                if path == "/webform":
                    return self.send(200, WEBFORM)
                if path == "/forbidden":
                    return self.send(403, "<html>blocked</html>")
                if path == "/login":
                    return self.send(401, "<html>login</html>")
                if path == "/missing":
                    return self.send(404, "<html>nope</html>")
                if path == "/to-article":
                    return self.send(302, "", None, {"Location": "/article"})
                if path == "/to-own":
                    return self.send(302, "", None, {"Location": "http://127.0.0.1:%d/api/settings" % site.own_port})
                if path == "/to-metadata":
                    return self.send(302, "", None, {"Location": "http://169.254.169.254/latest/meta-data/"})
                if path == "/report.pdf":
                    return self.send(200, make_pdf("Quarterly report 2026 revenue up"), "application/pdf")
                if path == "/logo.png":
                    return self.send(200, b"\x89PNG\r\n\x1a\n0000", "image/png")
                if path == "/gzip":
                    return self.send(200, gzip.compress(ARTICLE.encode("utf-8")), "text/html; charset=utf-8",
                                     {"Content-Encoding": "gzip"})
                if path == "/plain":
                    return self.send(200, "第一行\n\n\n第二行   有空格", "text/plain; charset=utf-8")
                return self.send(404, "")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


class Cfg:
    def __init__(self, **browser):
        self.d = {"browser": dict({"allow_local": True}, **browser), "web": {"enabled": True}}

    def get(self, *keys, default=None):
        v = self.d
        for k in keys:
            if not isinstance(v, dict) or k not in v:
                return default
            v = v[k]
        return v


class Reader(unittest.TestCase):
    """读正文本身：不经过运行时。"""

    @classmethod
    def setUpClass(cls):
        cls.site = Site()

    @classmethod
    def tearDownClass(cls):
        cls.site.close()

    def setUp(self):
        webread.clear_cache()
        self.cfg = Cfg()

    def read(self, path, **kw):
        return webread.read(self.site.url(path), self.cfg, kw.get("own_port"))

    def test_article_keeps_body_drops_chrome(self):
        doc = self.read("/article")
        t = doc["text"]
        self.assertEqual(doc["title"], "差旅标准 - 某某公司")
        self.assertIn("2026 年差旅住宿标准", t)                 # 文章里的 <header> 是正文的一部分
        self.assertIn("每晚不超过六百元", t)
        self.assertIn("- 机票：经济舱", t)
        self.assertIn("北京 | 600", t)
        for junk in ("首页导航", "版权所有", "相关推荐", "脚本里的字", "color:red", "网站页头"):
            self.assertNotIn(junk, t, junk)

    def test_chinese_encodings(self):
        self.assertIn("每晚不超过六百元", self.read("/gbk")["text"])
        doc = self.read("/gb2312-header")                       # 头里写 gb2312，实际有 gb2312 以外的字：按 gb18030 解
        self.assertIn("每晚不超过六百元", doc["text"])
        self.assertIn("镕", doc["text"])

    def test_whole_page_in_a_form_still_reads(self):
        self.assertIn("每晚不超过六百元", self.read("/webform")["text"])

    def test_parts_find_and_cache(self):
        doc = self.read("/long")
        ps = webread.parts(doc["text"])
        self.assertGreater(len(ps), 2)
        self.assertTrue(all(len(p) <= webread.PART_CHARS for p in ps))
        one = webread.render(doc, 1)
        self.assertIn("第 1 段，共 %d 段" % len(ps), one)
        self.assertIn("part=2", one)
        self.assertIn(webread.BEGIN, one)
        self.assertLess(len(one), 6000)                         # 工具结果的上限是 6000
        two = webread.render(doc, 2)
        self.assertNotEqual(one, two)
        last = webread.render(doc, 999)
        self.assertIn("这是最后一段", last)
        found = webread.render(doc, needle="出差 超过十五天")     # 空白随意
        self.assertIn("找到 1 处", found)
        self.assertIn("提前报备", found)
        miss = webread.render(doc, needle="没有这句话")
        self.assertIn("没在正文里找到", miss)
        self.assertNotIn(webread.BEGIN, miss)
        n = self.site.hits.count("/long")
        self.read("/long")
        self.assertEqual(self.site.hits.count("/long"), n)        # 10 分钟内同一个网址不重复下载

    def test_script_only_page_says_use_the_browser(self):
        with self.assertRaises(webread.ReadError) as c:
            self.read("/spa")
        self.assertIn("靠脚本显示", str(c.exception))
        self.assertIn("browser_open", str(c.exception))

    def test_http_errors(self):
        with self.assertRaises(webread.ReadError) as c:
            self.read("/forbidden")
        self.assertIn("403", str(c.exception))
        self.assertIn("browser_open", str(c.exception))
        with self.assertRaises(webread.ReadError) as c:
            self.read("/login")
        self.assertIn("登录", str(c.exception))
        with self.assertRaises(webread.ReadError) as c:
            self.read("/missing")
        self.assertIn("不存在", str(c.exception))

    def test_redirects_are_checked(self):
        doc = self.read("/to-article")
        self.assertTrue(doc["url"].endswith("/article"))
        self.site.own_port = 45678
        with self.assertRaises(webread.ReadError) as c:
            self.read("/to-own", own_port=45678)
        self.assertIn("这个程序自己的界面", str(c.exception))
        with self.assertRaises(webread.ReadError) as c:
            self.read("/to-metadata")
        self.assertIn("不能去的地方", str(c.exception))

    def test_address_checks(self):
        strict = Cfg(allow_local=False)
        for url in ("http://169.254.169.254/latest/meta-data/", "http://[::ffff:127.0.0.1]/", "http://127.0.0.1:9/", "file:///etc/passwd",
                    "http://localhost/"):
            self.assertIsNotNone(webread.check(url, strict)[1], url)
        self.assertIsNone(webread.check("http://10.1.2.3/wiki", strict, resolve=False)[1])     # 公司内网的地址能读（浏览器也能开）
        self.assertIsNone(webread.check("https://example.com/a", strict, resolve=False)[1])
        blocked = Cfg(blocked_domains=["example.com"])
        self.assertIn("禁止名单", webread.check("https://www.example.com/", blocked, resolve=False)[1])

    def test_pdf_plain_gzip_and_files(self):
        self.assertIn("Quarterly report 2026", self.read("/report.pdf")["text"])
        self.assertEqual(self.read("/plain")["text"], "第一行\n\n第二行 有空格")
        self.assertIn("每晚不超过六百元", self.read("/gzip")["text"])
        with self.assertRaises(webread.ReadError) as c:
            self.read("/logo.png")
        self.assertIn("不是网页", str(c.exception))

    def test_old_page_text_becomes_one_line(self):
        doc = self.read("/article")
        full = webread.render(doc)
        short = pageview.web_omitted(full)
        self.assertTrue(short.startswith("（已读 127.0.0.1：差旅标准"), short)
        self.assertIn("已省略", short)
        self.assertEqual(pageview.web_omitted("网站拒绝了程序直接读取（http 403）"), "网站拒绝了程序直接读取（http 403）")


class Rules(unittest.TestCase):
    """批准的规矩、参数校正、提示词、工具分组（不用起运行时）。"""

    def ctx(self, egress="intranet", allowed=None, web=True):
        cfg = Cfg(allowed_domains=allowed or [])
        cfg.d["web"]["enabled"] = web
        return SimpleNamespace(cfg=cfg, ws={"egress": egress}, rt=SimpleNamespace(http_port=None))

    def test_same_site_rule_as_the_browser(self):
        from agent.tools import browser as btools
        for args in ({"url": "https://news.example.com/a"},):
            self.assertEqual(webtools.assess_fetch(self.ctx(), args)["risk"], "external")
            self.assertEqual(webtools.assess_fetch(self.ctx(allowed=["example.com"]), args)["risk"], "read")
            self.assertEqual(webtools.assess_fetch(self.ctx(egress="open"), args)["risk"], "read")
            self.assertEqual(btools.assess_open(self.ctx(egress="open"), args)["risk"], "read")
            self.assertEqual(btools.assess_open(self.ctx(), args)["risk"], "external")
        a = webtools.assess_fetch(self.ctx(), {"url": "http://169.254.169.254/x"})
        self.assertEqual(a["risk"], "none")
        self.assertTrue(a["refuse"])
        self.assertEqual(webtools.assess_fetch(self.ctx(), {"url": "https://a.example.com/x"})["display"]["host"], "a.example.com")
        self.assertTrue(REGISTRY["web_fetch"].enabled(self.ctx()))
        self.assertFalse(REGISTRY["web_fetch"].enabled(self.ctx(web=False)))

    def test_fix_args(self):
        self.assertEqual(fix_args("web_fetch", {"url": "u", "page": "3"}), {"url": "u", "part": 3})
        self.assertEqual(fix_args("web_fetch", {"url": "u", "query": "报销"}), {"url": "u", "find": "报销"})

    def test_tool_descriptions_point_the_right_way(self):
        self.assertIn("不开浏览器", REGISTRY["web_fetch"].desc)
        self.assertIn("web_fetch", REGISTRY["web_search"].desc)
        self.assertIn("右边", REGISTRY["browser_open"].desc)

    def test_prompt_order(self):
        cfg = Cfg()
        p = capability.web_prompt(cfg)
        self.assertIn("# 查网上的东西", p)
        for w in ("web_search", "web_fetch", "browser_open", "不要用浏览器打开搜索引擎"):
            self.assertIn(w, p)
        self.assertLess(p.index("web_search"), p.index("web_fetch"))
        self.assertLess(p.index("web_fetch"), p.index("browser_open"))
        cfg.d["web"]["enabled"] = False
        self.assertEqual(capability.web_prompt(cfg), "")
        feats = [{"id": "browser", "ok": True}]
        on = capability.Capabilities.browser_prompt(None, feats, web_on=True)
        off = capability.Capabilities.browser_prompt(None, feats, web_on=False)
        self.assertNotIn("搜索结果页", on)                       # 以前就是这一句让什么都开浏览器去搜
        self.assertIn("搜索结果页", off)                         # 联网搜索关着时，浏览器是唯一能查的
        self.assertIn("maps/dir", on)                           # 问路照旧在地图上查

    def test_groups(self):
        g = lambda t: [x for x, _ in toolsets.signals(t)]
        self.assertEqual(g("多伦多今天天气怎么样"), ["web"])
        self.assertEqual(g("公司官网上写的地址是哪里"), ["web"])
        self.assertEqual(g("看看这个链接说了什么"), ["web"])
        self.assertEqual(sorted(g("看看 https://example.com/a 说了什么")), ["browser", "web"])     # 有网址：两组都带，先读文字
        self.assertIn("browser", g("打开公司官网"))
        self.assertIn("browser", g("帮我在报销系统里填表"))
        self.assertIn("browser", g("从19 allstate去owttawa的华为要多久"))
        self.assertNotIn("browser", g("把方案提交给领导前帮我检查一下"))
        self.assertNotIn("web", g("这份报告的最新版本"))


class InRuntime(Case):
    """两个内核里：读网页不开浏览器；"以后都允许"只允许这个网站；提示词里有查网上东西的顺序。"""

    @classmethod
    def setUpClass(cls):
        cls.site = Site()

    @classmethod
    def tearDownClass(cls):
        cls.site.close()

    def setUp(self):
        super().setUp()
        webread.clear_cache()

    def run_fetch(self, kernel):
        url = self.site.url("/article")
        script = [call("web_fetch", {"url": url}), call("web_fetch", {"url": url, "find": "六百元"}), {"content": "一线城市每晚不超过六百元。"}]
        mk = self.lg_env if kernel == "langgraph" else self.env
        e = mk(script, mode="full", browser={"allow_local": True})
        sid = e.start("公司官网上的差旅标准是多少")
        self.assertTrue(e.wait_status(sid, "done", timeout=20), e.status(sid))
        started = [x["payload"]["tool"] for x in e.events(sid, ("tool_started",))]
        self.assertEqual(started, ["web_fetch", "web_fetch"])
        self.assertFalse(any(t.startswith("browser_") for t in started))        # 界面只在 browser_* 开始时打开网页面板
        res = e.results(sid)
        self.assertTrue(res[0]["ok"], res[0]["content"])
        self.assertIn("每晚不超过六百元", res[0]["content"])
        self.assertIn("找到", res[1]["content"])
        system = e.mock.calls[0][0]["content"]
        self.assertIn("# 查网上的东西", system)
        self.assertNotIn("搜索结果页", system)
        return e, sid

    def test_builtin(self):
        self.run_fetch("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph(self):
        self.run_fetch("langgraph")

    def test_always_allow_means_this_site(self):
        url = self.site.url("/article")
        e = self.env([call("web_fetch", {"url": url}), {"content": "好"}], mode="auto", browser={"allow_local": True})
        sid = e.start("读一下这个网页 " + url)
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=15), e.status(sid))
        req = e.events(sid, ("approval_requested",))[-1]["payload"]
        self.assertEqual(req["risk"], "external")
        e.rt.decide(req["action_id"], True, always=True)
        self.assertTrue(e.wait_status(sid, "done", timeout=15), e.status(sid))
        self.assertIn("127.0.0.1", e.rt.cfg.get("browser", "allowed_domains"))
        self.assertNotEqual(e.rt.store.tool_setting("web_fetch"), "allow")      # 不是让这个工具读什么都不问

    def test_old_pages_folded_in_builtin_projection(self):
        url = self.site.url("/article")
        script = [call("web_fetch", {"url": url}), call("web_fetch", {"url": url, "part": 1}),
                  call("web_fetch", {"url": self.site.url("/gbk")}), {"content": "好"}]
        e = self.env(script, mode="full", browser={"allow_local": True})
        sid = e.start("读三个网页")
        self.assertTrue(e.wait_status(sid, "done", timeout=20), e.status(sid))
        msgs = context.project(e.rt.store.events(sid))
        bodies = [m["content"] for m in msgs if m["role"] == "tool"]
        self.assertEqual(len(bodies), 3)
        self.assertIn("已省略", bodies[0])
        self.assertIn(webread.BEGIN, bodies[1])
        self.assertIn(webread.BEGIN, bodies[2])


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LgSlim(unittest.TestCase):
    def test_slim_keeps_two_latest_pages(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from agent.lg.kernel import TaskKernel
        page = "已读 a.com：标题\n网址：https://a.com\n%s\n正文\n%s" % (webread.BEGIN, webread.END)
        msgs = []
        for i in range(3):
            msgs.append(AIMessage(content="", tool_calls=[{"id": "c%d" % i, "name": "web_fetch", "args": {"url": "https://a.com"}}]))
            msgs.append(ToolMessage(content=page, tool_call_id="c%d" % i, name="web_fetch"))
        out, changed, _ = TaskKernel.slim(msgs)
        self.assertTrue(changed)
        self.assertIn("已省略", out[1].content)
        self.assertIn(webread.BEGIN, out[3].content)
        self.assertIn(webread.BEGIN, out[5].content)


if __name__ == "__main__":
    unittest.main()
