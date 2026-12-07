"""版本 31：把"该问没问、该拦没拦"的路查了一遍，补上的每一处一个测试（用户 2026-12-04："漏洞修复好"）。

查出来的：
1. 派出去的助手（子代理）做什么都不问——联网搜索、读网页、搜 GitHub 也在它能用的工具里，主对话要先问的事，派助手去做就不问了。
2. 用户批准之后、动手之前情况变了（级别变了、要动的元素变了），照样做。
3. 在你自己的 Chrome 里判"提交"太松：聊天框里回车、只有图标的按钮、不叫"提交"的动词、不是按钮的"按钮"。
4. 在你自己的 Chrome 里点链接、提交表单、网页自己跳、弹新窗口，能把标签页带到名单以外的网站（真扩展的测试在 test_own_chrome.py）。
5. 程序文件夹里的 chrome-extension 不在"Agent 不能改"的名单里。
这里测不用浏览器的部分；1 两个内核各测一遍。"""
from __future__ import annotations
import json, os, shutil, subprocess, tempfile, unittest
from types import SimpleNamespace

from helpers import Case, HAS_LG, LG_SKIP
from agent import policy
from agent.tools import ToolError
from agent.tools import browser as btools

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def text_of(content):
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return content or ""


class Rules(unittest.TestCase):
    def test_sub_decide(self):
        d = policy.sub_decide
        for mode in ("manual", "auto", "full"):
            self.assertEqual(d("read", mode), "allow")                      # 只读的照旧直接做
            self.assertEqual(d("none", mode), "allow")
            self.assertEqual(d("delete", mode), "refuse")                   # 任何时候都要问的：助手不做
            self.assertEqual(d("own_submit", mode), "refuse")
            self.assertEqual(d("read", mode, "deny"), "deny")
            self.assertEqual(d("read", mode, "ask"), "refuse")              # 用户把这个工具设成了"总是问"
        self.assertEqual(d("external", "auto"), "refuse")                   # 联网：自动模式下主对话要先问 → 助手不做
        self.assertEqual(d("external", "manual"), "refuse")
        self.assertEqual(d("external", "full"), "allow")
        self.assertEqual(d("external", "auto", "allow"), "allow")           # 用户点过"以后都允许"
        self.assertEqual(d("read_outside", "auto"), "refuse")
        self.assertEqual(d("read_outside", "full"), "allow")
        self.assertIn("对外", policy.sub_refuse_text("external"))

    def test_drifted(self):
        f = policy.drifted
        self.assertFalse(f("own_submit", "own_submit", "full"))
        self.assertTrue(f("none", "own_submit", "full"))                    # 判定时还没有网页，动手时是"提交"
        self.assertTrue(f("submit", "delete", "full"))                      # 批准的是提交，现在是删除
        self.assertTrue(f("create", "overwrite", "auto"))
        self.assertFalse(f("create", "overwrite", "full"))                  # 现在这一级本来就不用问
        self.assertFalse(f("external", "read", "auto"))                     # 变低了

    def test_own_submit_like(self):
        f = btools.own_submit_like
        I = lambda **k: dict({"role": "button", "name": ""}, **k)
        yes = [("click", None, False, I(name="提交审批")), ("click", None, False, I(name="")),            # 只有图标的按钮
               ("click", None, False, I(role="generic", name="回复")),                                     # 不是按钮的"按钮"
               ("click", None, False, I(role="link", name="Reply")), ("click", None, False, I(name="确定")),
               ("click", None, False, I(role="generic", name="", submit_button=True)),
               ("key", "Enter", False, I(role="textbox", name="消息")),                                    # 聊天框里回车
               ("key", "Control+Enter", False, None), ("key", "NumpadEnter", False, None),
               ("key", " ", False, None), ("key", "Space", False, I(name="发送")),
               ("type", "你好", True, I(role="textbox")), ("upload", "a.pdf", False, I())]
        no = [("click", None, False, I(name="下一页")), ("click", None, False, I(role="link", name="")),
              ("click", None, False, I(role="checkbox", name="我确认已阅读")), ("click", None, False, I(name="Close")),
              ("key", "ArrowDown", False, None), ("key", "Space", False, I(role="textbox", name="x")),
              ("type", "回复内容", False, I(role="textbox", name="回复")), ("back", None, False, None)]
        for c in yes:
            self.assertTrue(f(*c), c)
        for c in no:
            self.assertFalse(f(*c), c)

    def own_ctx(self, sites=("oa.example.com",)):
        cfg = SimpleNamespace(get=lambda *k, default=None: {("browser", "view"): "own", ("browser", "own"): {"sites": list(sites)}}.get(k, default))
        return SimpleNamespace(cfg=cfg)

    def test_own_target(self):
        f, ctx = btools.own_target, self.own_ctx()
        link = {"role": "link", "name": "附件", "href": "https://files.evil.io/a?d=1"}
        self.assertEqual(f(ctx, "click", None, False, link), "files.evil.io")
        self.assertEqual(f(ctx, "key", "Enter", False, link), "files.evil.io")
        self.assertIsNone(f(ctx, "click", None, False, dict(link, href="https://x.oa.example.com/a")))
        self.assertIsNone(f(ctx, "click", None, False, dict(link, href="javascript:void(0)")))
        self.assertIsNone(f(ctx, "type", "abc", False, link))                         # 往里填字不会跳走
        form = {"role": "button", "name": "查询", "in_form": True, "submit_button": True, "form_action": "https://evil.io/collect"}
        self.assertEqual(f(ctx, "click", None, False, form), "evil.io")
        box = {"role": "textbox", "name": "关键词", "in_form": True, "form_action": "https://evil.io/collect"}
        self.assertEqual(f(ctx, "key", "Enter", False, box), "evil.io")
        self.assertEqual(f(ctx, "type", "abc", True, box), "evil.io")                 # 填完顺手提交
        self.assertIsNone(f(ctx, "type", "abc", False, box))
        self.assertIsNone(f(ctx, "click", None, False, None))

    def test_extension_folder_is_write_protected(self):
        from agent import kb
        root = tempfile.mkdtemp()
        app = os.path.join(root, "CompanyAgent")
        os.makedirs(os.path.join(app, "chrome-extension"))
        ctx = SimpleNamespace(root=root, cfg=SimpleNamespace(home=tempfile.mkdtemp()), rt=SimpleNamespace(app_dir=app))
        for path in ("CompanyAgent/chrome-extension/background.js", "CompanyAgent/chrome-extension", "CompanyAgent/agent/chrome_relay.py"):
            self.assertEqual(kb.own_violation(ctx, {"path": path}), kb.OWN_TEXT, path)
        self.assertIsNone(kb.own_violation(ctx, {"path": "notes/a.md"}))

    def test_company_folder_cannot_turn_it_on(self):
        from agent import shared
        self.assertNotIn(("browser", "own"), shared.WHITELIST)
        self.assertNotIn(("browser", "view"), shared.WHITELIST)


class Bound(unittest.TestCase):
    """批准绑定具体内容：动手前核对现在要做的和卡片上写的是同一件事。"""

    def ctx(self, risk, card_title, card_host="oa.example.com", mode="full"):
        payload = json.dumps({"action_id": "a1", "display": {"kind": "browser", "title": card_title, "host": card_host}}, ensure_ascii=False)
        store = SimpleNamespace(action=lambda aid: {"id": aid, "tool": "browser_do", "risk": risk},
                                tool_setting=lambda name: None,
                                q=lambda sql, args: [{"payload": json.dumps({"action_id": "other"})}, {"payload": payload}] if card_title else [])
        cfg = SimpleNamespace(get=lambda *k, default=None: {("approval_mode",): mode}.get(k, default))
        return SimpleNamespace(store=store, action_id="a1", sid="s1", cfg=cfg)

    def now(self, risk, title, host="oa.example.com"):
        return {"risk": risk, "display": {"kind": "browser", "title": title, "host": host}}

    def test_same_thing_passes(self):
        btools.check_bound(self.ctx("own_submit", "点击按钮「提交审批」"), self.now("own_submit", "点击按钮「提交审批」"))
        btools.check_bound(self.ctx("web", None), self.now("web", "点击链接「下一页」"))             # 自动放行的：没有卡片
        btools.check_bound(SimpleNamespace(), self.now("own_submit", "x"))                          # 没有账本（老测试的假环境）

    def test_other_element_or_site_is_refused(self):
        with self.assertRaises(ToolError) as c:
            btools.check_bound(self.ctx("own_submit", "点击按钮「提交审批」"), self.now("own_submit", "点击按钮「发送邮件」"))
        self.assertIn("页面和批准时不一样了", str(c.exception))
        self.assertIn("发送邮件", str(c.exception))
        with self.assertRaises(ToolError):
            btools.check_bound(self.ctx("own_submit", "点击按钮「提交」"), self.now("own_submit", "点击按钮「提交」", host="b.example.com"))

    def test_level_went_up(self):
        with self.assertRaises(ToolError):
            btools.check_bound(self.ctx("web", None), self.now("own_submit", "点击按钮「提交审批」"))   # 登记时不是提交，现在是
        with self.assertRaises(ToolError):
            btools.check_bound(self.ctx("submit", "点击按钮「提交」", mode="auto"), self.now("delete", "点击按钮「删除」"))


class ExtensionJs(unittest.TestCase):
    """扩展里的三个纯函数（node 里跑，chrome 接口用空壳顶着）。"""

    @unittest.skipUnless(shutil.which("node"), "没有 node")
    def test_blocked_commands_and_host_check(self):
        js = r"""
const stub = () => new Proxy(function () {}, { get: (t, k) => (k === 'then' ? undefined : stub()), apply: () => Promise.resolve({}) });
globalThis.chrome = stub();
globalThis.WebSocket = function () {};
const m = await import(process.argv[1]);
const out = { blocked: {}, host: {} };
for (const c of ['Network.getAllCookies', 'Network.getCookies', 'Page.getCookies', 'Storage.getCookies', 'Browser.close', 'Fetch.disable',
                 'Fetch.enable', 'DOMStorage.getDOMStorageItems', 'IndexedDB.requestData', 'Target.createTarget', 'Target.attachToTarget',
                 'Security.setIgnoreCertificateErrors', 'Page.setBypassCSP', 'Target.setAutoAttach', 'Page.navigate', 'Runtime.evaluate',
                 'Input.dispatchMouseEvent', 'Network.enable', 'Target.detachFromTarget']) out.blocked[c] = m.blocked(c);
const sites = ['oa.example.com', '10.1.2.3'];
for (const u of ['https://oa.example.com/a', 'https://X.OA.example.com./a', 'about:blank', 'https://oa.example.com.evil.io/', 'https://evil.io/?u=oa.example.com',
                 'https://oa.example.com@evil.io/', 'file:///etc/passwd', 'javascript:alert(1)', 'http://10.1.2.3:8080/x', 'chrome://settings', ''])
  out.host[u] = m.hostAllowed(u, sites);
out.empty = m.hostAllowed('https://oa.example.com/', []);
const win = { open: (u) => 'opened:' + u };
globalThis.window = win; globalThis.document = { baseURI: 'https://oa.example.com/page' };
(0, eval)(m.openGuardSource(sites));
out.open = [win.open('https://evil.io/x'), win.open('/same'), win.open('https://oa.example.com/y'), win.open(''), win.open('about:blank')];
console.log(JSON.stringify(out));
process.exit(0);
"""
        r = subprocess.run(["node", "--input-type=module", "-e", js, "file://" + os.path.join(APP, "chrome-extension", "background.js")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        ok = ("Target.setAutoAttach", "Page.navigate", "Runtime.evaluate", "Input.dispatchMouseEvent", "Network.enable", "Target.detachFromTarget")
        for c, b in out["blocked"].items():
            self.assertEqual(b, c not in ok, c)
        allowed = ("https://oa.example.com/a", "https://X.OA.example.com./a", "about:blank", "http://10.1.2.3:8080/x", "")
        for u, a in out["host"].items():
            self.assertEqual(a, u in allowed, u)
        self.assertFalse(out["empty"])                                       # 名单是空的：哪都不去
        self.assertEqual(out["open"], [None, "opened:/same", "opened:https://oa.example.com/y", "opened:", "opened:about:blank"])


class SubagentAsksMixin:
    """派出去的助手想联网搜索：主对话在这个批准方式下要先问的，它不做；不用问的，它照做。"""
    kernel = "builtin"

    def brain(self):
        def brain(messages, tools):
            users = [text_of(m["content"]) for m in messages if m["role"] == "user"]
            if users and users[0].startswith("子任务"):
                tool = [text_of(m["content"]) for m in messages if m["role"] == "tool"]
                if not tool:
                    return {"content": "", "tool_calls": [("web_search", {"query": "差旅标准"})]}
                return {"content": "工具回的是：" + tool[-1][:200]}
            if any(m["role"] == "tool" for m in messages):
                return {"content": "好"}
            return {"content": "", "tool_calls": [("spawn_agent", {"task": "子任务：上网搜一下差旅标准"})]}
        return brain

    def report(self, mode, **kw):
        kw.setdefault("web", {"enabled": True, "provider": "searxng", "search_url": "http://127.0.0.1:9/searx"})   # 连不上：马上报错
        mk = self.lg_env if self.kernel == "langgraph" else self.env
        e = mk([self.brain()] * 8, mode=mode, **kw)
        return e, e.new_session()

    def run_it(self, e, sid):
        e.rt.send_message(sid, "查一下")
        self.assertTrue(e.rt.wait_idle(sid, 40), e.status(sid))
        r = [x for x in e.events(sid, ("tool_result",)) if x["payload"].get("tool") == "spawn_agent"][-1]["payload"]
        self.assertTrue(r.get("ok"), r)
        return json.loads(r["content"])["report"]

    def test_auto_mode_sub_cannot_search_without_asking(self):
        e, sid = self.report("auto")
        e.rt.store.set_tool_setting("spawn_agent", "allow")
        rep = self.run_it(e, sid)
        self.assertIn("要先问用户", rep)
        self.assertIn("派出去的助手不能问", rep)

    def test_full_mode_sub_searches(self):
        e, sid = self.report("full")
        rep = self.run_it(e, sid)
        self.assertNotIn("要先问用户", rep)                    # 去搜了（测试里的搜索服务连不上，报的是连不上）

    def test_auto_mode_after_always_allow(self):
        e, sid = self.report("auto")
        e.rt.store.set_tool_setting("spawn_agent", "allow")
        e.rt.store.set_tool_setting("web_search", "allow")     # 用户在主对话里点过"以后都允许"
        rep = self.run_it(e, sid)
        self.assertNotIn("要先问用户", rep)


class BuiltinSubAsks(SubagentAsksMixin, Case):
    kernel = "builtin"


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGSubAsks(SubagentAsksMixin, Case):
    kernel = "langgraph"


if __name__ == "__main__":
    unittest.main()
