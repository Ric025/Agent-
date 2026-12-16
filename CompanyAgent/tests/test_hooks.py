"""钩子（docs/钩子.md）：在固定的时机跑配置好的命令。

用过渡内核把六个时机都真跑一遍（钩子是真的子进程）；新内核的三条在没装 LangChain 时跳过。"""
from __future__ import annotations
import json, types, os, shutil, sys, tempfile, time, unittest

from helpers import Case, ApiCase, HAS_LG, LG_SKIP, wait_until
from agent import hooks as hk
from agent import context, shared
from agent.hooks import HookDenied

# 测试用的钩子脚本：把收到的情况记到一个文件里，再按参数表现
SCRIPT = r'''
import json, os, sys, time
rec = json.loads(sys.stdin.read())
rec["_env"] = {k: v for k, v in os.environ.items() if k.startswith("CA_")}
rec["_cwd"] = os.getcwd()
out, mode = sys.argv[1], sys.argv[2]
with open(out, "a", encoding="utf-8") as f:
    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
arg = sys.argv[3] if len(sys.argv) > 3 else ""
if mode == "exit2":
    sys.stderr.write(arg)
    sys.exit(2)
if mode == "json":
    sys.stdout.write(arg)
if mode == "fail":
    sys.stderr.write("脚本坏了")
    sys.exit(1)
if mode == "sleep":
    time.sleep(float(arg))
if mode == "text":
    print(arg)
'''


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


class Base(Case):
    def setUp(self):
        super().setUp()
        self.d = tempfile.mkdtemp(prefix="ca_hooks_")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.script = os.path.join(self.d, "hook.py")
        with open(self.script, "w", encoding="utf-8") as f:
            f.write(SCRIPT)
        self.n = 0

    def rule(self, event, mode="ok", arg="", **kw):
        """一条钩子：收到的情况记在 self.seen(名字) 里。"""
        self.n += 1
        name = kw.pop("name", "钩子%d" % self.n)
        out = os.path.join(self.d, name + ".jsonl")
        r = {"name": name, "event": event, "command": [sys.executable, self.script, out, mode, arg]}
        r.update(kw)
        return r

    def seen(self, name):
        p = os.path.join(self.d, name + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def hooks(self, *rules, **kw):
        return dict({"enabled": True, "rules": list(rules)}, **kw)


class Config(unittest.TestCase):
    def test_clean(self):
        c = hk.clean({"rules": [{"event": "pre_tool", "command": " echo hi ", "match": " run_* "},
                                {"event": "task_end", "command": ["a", "b"], "required": True, "timeout": 2.5, "name": "通知", "id": "mine-1"}]})
        a, b = c["rules"]
        self.assertEqual((a["name"], a["match"], a["command"], a["timeout"], a["required"], a["enabled"]),
                         ("工具执行之前", "run_*", "echo hi", 30, False, True))
        self.assertRegex(a["id"], r"^h_[0-9a-f]{8}$")
        self.assertEqual((b["id"], b["name"], b["timeout"], b["command"]), ("mine-1", "通知", 2.5, ["a", "b"]))
        self.assertFalse(b["required"])                     # 只通知的时机没有"出错也拦下"
        self.assertEqual(hk.clean({}), {"enabled": True, "rules": []})
        # 没给 id 的：按内容算，每次一样；两条一模一样的不会撞
        two = hk.clean({"rules": [{"event": "pre_tool", "command": "x"}, {"event": "pre_tool", "command": "x"}]})["rules"]
        self.assertNotEqual(two[0]["id"], two[1]["id"])
        self.assertEqual(hk.clean_rule({"event": "pre_tool", "command": "x"})["id"], two[0]["id"])
        bad = [[], {"x": 1}, {"enabled": "yes"}, {"rules": {}}, {"rules": [{"event": "pre_tool"}]},
               {"rules": [{"event": "nope", "command": "x"}]}, {"rules": [{"event": "pre_tool", "command": ""}]},
               {"rules": [{"event": "pre_tool", "command": ["", "x"]}]}, {"rules": [{"event": "pre_tool", "command": ["ok", 1]}]}, {"rules": [{"event": "pre_tool", "command": "x", "timeout": 0}]},
               {"rules": [{"event": "pre_tool", "command": "x", "timeout": 301}]}, {"rules": [{"event": "pre_tool", "command": "x", "shell": True}]},
               {"rules": [{"event": "pre_tool", "command": "x", "enabled": 1}]}, {"rules": [{"event": "pre_tool", "command": "x" * 2001}]},
               {"rules": [{"event": "pre_tool", "command": "x"}] * 51}]
        for v in bad:
            with self.assertRaises(ValueError, msg=repr(v)[:80]):
                hk.clean(v)

    def test_matches(self):
        m = lambda pat, s: hk.matches({"match": pat}, s)
        self.assertTrue(m("", "anything") and m("*", "x") and m("run_python", "run_python"))
        self.assertTrue(m("write_*|edit_file", "write_xlsx") and m("write_*|edit_file", "edit_file"))
        self.assertFalse(m("write_*|edit_file", "read_file") or m("run_python", "run_python2"))
        self.assertTrue(m("*.xlsx", "out/汇总.xlsx") and m("browser_*", "browser_do"))
        self.assertFalse(m("*.xlsx", "a.docx"))

    def test_interpret(self):
        gate = {"event": "pre_tool", "required": False}
        ok = lambda code, out="", err="": {"code": code, "stdout": out, "stderr": err, "error": ""}
        self.assertEqual(hk.interpret(gate, ok(0))["decision"], None)
        self.assertEqual(hk.interpret(gate, ok(0, "随便打印点什么")), {"decision": None, "reason": "", "context": "", "error": ""})
        o = hk.interpret(gate, ok(2, "", "金额超过上限\n"))
        self.assertEqual((o["decision"], o["reason"]), ("deny", "金额超过上限"))
        self.assertEqual(hk.interpret(gate, ok(0, '{"decision": "ask", "reason": "要看一眼"}'))["decision"], "ask")
        self.assertEqual(hk.interpret(gate, ok(0, '{"decision": "allow"}'))["decision"], None)           # 钩子不能放宽
        self.assertEqual(hk.interpret(gate, ok(0, '{"decision": "approve"}'))["decision"], None)
        # 别家的写法也认
        o = hk.interpret(gate, ok(0, '{"action": "block", "message": "不行"}'))
        self.assertEqual((o["decision"], o["reason"]), ("deny", "不行"))
        o = hk.interpret(gate, ok(0, json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "r",
                                                                         "additionalContext": "c"}})))
        self.assertEqual((o["decision"], o["reason"], o["context"]), ("deny", "r", "c"))
        self.assertEqual(hk.interpret(gate, ok(0, '{"decision": "allow", "hookSpecificOutput": {"permissionDecision": "allow"}}'))["decision"], None)
        # 钩子自己出错：默认不拦；required 的拦
        o = hk.interpret(gate, ok(1, "", "boom"))
        self.assertEqual((o["decision"], o["error"]), (None, "退出码 1：boom"))
        o = hk.interpret(dict(gate, required=True), ok(1, "", "boom"))
        self.assertEqual(o["decision"], "deny")
        self.assertIn("没有正常运行", o["reason"])
        o = hk.interpret(dict(gate, required=True), {"code": None, "stdout": "", "stderr": "", "error": "超过 1 秒没有跑完，已经停掉"})
        self.assertEqual(o["decision"], "deny")
        self.assertEqual(hk.interpret({"event": "task_end", "required": True}, ok(1))["decision"], None)   # 只通知的拦不了

    def test_not_from_shared_dir(self):
        self.assertIn("hooks", shared.FORBIDDEN)
        self.assertNotIn(("hooks",), shared.WHITELIST)


class PreTool(Base):
    def test_exit2_blocks_before_running(self):
        r = self.rule("pre_tool", "exit2", "这个文件夹不让写", match="write_*", name="护栏")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "你好"})), {"content": "被拦了"}], mode="full", hooks=self.hooks(r))
        sid = e.start("写个文件")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        res = e.results(sid)[0]
        self.assertFalse(res["ok"])
        self.assertIn("被钩子「护栏」拦下了：这个文件夹不让写", res["content"])
        self.assertIn("不要换个办法绕过去", res["content"])
        self.assertFalse(os.path.exists(os.path.join(e.root, "a.txt")))
        self.assertFalse(e.rt.store.actions(sid))                      # 没登记成动作，也没问人
        self.assertIn("护栏", e.mock.calls[1][-1]["content"])           # 模型看到了原因
        got = self.seen("护栏")
        self.assertEqual(len(got), 1)
        p = got[0]
        self.assertEqual((p["event"], p["tool"], p["risk"], p["args"], p["sub_agent"], p["hook"]),
                         ("pre_tool", "write_file", "create", {"path": "a.txt", "content": "你好"}, False, "护栏"))
        self.assertEqual((p["session_id"], p["workspace"], p["approval_mode"], p["mode"]), (sid, e.root, "full", "cariai"))
        self.assertEqual(os.path.realpath(p["_cwd"]), os.path.realpath(e.root))
        self.assertEqual((p["_env"]["CA_HOOK_EVENT"], p["_env"]["CA_TOOL"], p["_env"]["CA_SESSION_ID"]), ("pre_tool", "write_file", sid))
        log = e.rt.hooks.public()
        self.assertEqual((log["log"][0]["outcome"], log["log"][0]["code"], log["rules"][0]["last"]["outcome"]), ("deny", 2, "deny"))
        with open(os.path.join(e.home, hk.LOG_FILE), encoding="utf-8") as f:
            self.assertEqual(json.loads(f.readline())["name"], "护栏")

    def test_match_only_named_tools(self):
        r = self.rule("pre_tool", "exit2", "不行", match="run_python", name="只管代码")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(r))
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertEqual(self.seen("只管代码"), [])

    def test_ask_forces_approval_even_in_full_mode(self):
        r = self.rule("pre_tool", "json", json.dumps({"decision": "ask", "reason": "写文件前看一眼"}), match="write_file", name="先问")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(r))
        sid = e.start("写")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        req = e.events(sid, ("approval_requested",))[0]["payload"]
        self.assertEqual(req["hook"], {"name": "先问", "reason": "写文件前看一眼"})
        self.assertFalse(os.path.exists(os.path.join(e.root, "a.txt")))
        e.rt.decide(req["action_id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertEqual(len(self.seen("先问")), 1)                     # 同一个调用只跑一次（批准前后不重复跑）

    def test_ask_beats_always_allow(self):
        r = self.rule("pre_tool", "json", '{"decision": "ask", "reason": "r"}', match="write_file", name="先问")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="auto", hooks=self.hooks(r))
        e.rt.store.set_tool_setting("write_file", "allow")
        sid = e.start("写")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        e.rt.control(sid, "cancel")

    def test_cannot_loosen(self):
        """钩子说 allow 没用：自动模式下覆盖文件照样要问。"""
        r = self.rule("pre_tool", "json", '{"decision": "allow"}', name="想放行")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "新"})), {"content": "好"}], mode="auto", hooks=self.hooks(r))
        e.write("a.txt", "旧")
        sid = e.start("改")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        self.assertNotIn("hook", e.events(sid, ("approval_requested",))[0]["payload"])
        self.assertEqual(e.read("a.txt"), "旧")
        e.rt.control(sid, "cancel")

    def test_broken_hook_fails_open_unless_required(self):
        loose = self.rule("pre_tool", "fail", name="坏的")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(loose))
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertEqual(e.rt.hooks.public()["log"][0]["outcome"], "error")
        strict = self.rule("pre_tool", "fail", name="严格的", required=True)
        e2 = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(strict))
        sid2 = e2.start("写")
        self.assertTrue(e2.rt.wait_idle(sid2, 10))
        self.assertFalse(e2.results(sid2)[0]["ok"])
        self.assertIn("没有正常运行", e2.results(sid2)[0]["content"])
        # 命令根本不存在
        missing = {"name": "不存在", "event": "pre_tool", "command": [os.path.join(self.d, "没有这个程序")], "required": True}
        e3 = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(missing))
        sid3 = e3.start("写")
        self.assertTrue(e3.rt.wait_idle(sid3, 10))
        self.assertIn("启动不了", e3.results(sid3)[0]["content"])

    def test_timeout_kills_and_moves_on(self):
        r = self.rule("pre_tool", "sleep", "30", name="慢的", timeout=1)
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(r))
        t0 = time.time()
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertLess(time.time() - t0, 10)
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertIn("超过 1 秒", e.rt.hooks.public()["log"][0]["detail"])

    @unittest.skipIf(os.name != "posix", "只在 macOS / Linux 上测 shell 写法")
    def test_shell_string_command(self):
        out = os.path.join(self.d, "shell.txt")
        cmd = 'cat > "%s"; echo "不许运行代码" >&2; exit 2' % out
        e = self.env([tc(("run_python", {"code": "print(1)"})), {"content": "不行"}], mode="full",
                     hooks=self.hooks({"name": "壳", "event": "pre_tool", "match": "run_python", "command": cmd}))
        sid = e.start("算")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertIn("不许运行代码", e.results(sid)[0]["content"])
        with open(out, encoding="utf-8") as f:
            self.assertEqual(json.loads(f.read())["args"], {"code": "print(1)"})

    def test_runs_once_per_call_and_ids_do_not_collide(self):
        """同一个调用，校验、判定、执行前各问一遍也只跑一次；调用 id 一样、对话或内容不一样的要重新跑。"""
        r = self.rule("pre_tool", "ok", name="数次数")
        e = self.env([], mode="full", hooks=self.hooks(r))
        m = e.rt.hooks
        tool = types.SimpleNamespace(name="write_file")
        a, b = types.SimpleNamespace(sid="s_a", rt=e.rt), types.SimpleNamespace(sid="s_b", rt=e.rt)
        for _ in range(3):
            self.assertIsNone(m.pre_tool(a, tool, {"path": "x"}, "create", "call_0"))
        self.assertEqual(len(self.seen("数次数")), 1)
        m.pre_tool(b, tool, {"path": "x"}, "create", "call_0")              # 另一个对话里同样的 id
        m.pre_tool(a, tool, {"path": "y"}, "create", "call_0")              # 同一个 id，内容变了
        self.assertEqual(len(self.seen("数次数")), 3)
        m.pre_tool(a, tool, {"path": "x"}, "create", None)                  # 没有 id 的不记
        m.pre_tool(a, tool, {"path": "x"}, "create", None)
        self.assertEqual(len(self.seen("数次数")), 5)

    def test_disabled(self):
        r = self.rule("pre_tool", "exit2", "不行", name="关着的", enabled=False)
        r2 = self.rule("pre_tool", "exit2", "不行", name="总开关关着")
        for conf in (self.hooks(r), self.hooks(r2, enabled=False)):
            e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=conf)
            sid = e.start("写")
            self.assertTrue(e.rt.wait_idle(sid, 10))
            self.assertTrue(e.results(sid)[0]["ok"])
        self.assertEqual(self.seen("关着的") + self.seen("总开关关着"), [])

    def test_hand_written_bad_rule_is_reported_not_silently_dropped(self):
        good = self.rule("pre_tool", "exit2", "不行", name="好的")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full",
                     hooks={"rules": [{"event": "pre_tool", "comand": "typo"}, good]})
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertFalse(e.results(sid)[0]["ok"])                       # 写对的那条照样生效
        pub = e.rt.hooks.public()
        self.assertEqual(len(pub["rules"]), 1)
        self.assertIn("第 1 条钩子", pub["problems"][0])


class PostTool(Base):
    def test_context_appended_for_model(self):
        r = self.rule("post_tool", "json", json.dumps({"context": "检查过了：第 3 行金额是负数"}), match="write_file", name="检查")
        r2 = self.rule("post_tool", "exit2", "格式不对", match="write_file", name="格式")
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(r, r2))
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        res = e.results(sid)[0]
        self.assertTrue(res["ok"])
        self.assertIn("【钩子「检查」补充】\n检查过了：第 3 行金额是负数", res["content"])
        self.assertIn("【钩子「格式」补充】\n格式不对", res["content"])
        self.assertIn("第 3 行金额是负数", e.mock.calls[1][-1]["content"])
        p = self.seen("检查")[0]
        self.assertEqual((p["event"], p["tool"], p["ok"], p["result_truncated"]), ("post_tool", "write_file", True, False))
        self.assertIn("a.txt", p["result"])

    def test_not_run_when_tool_fails(self):
        r = self.rule("post_tool", "json", '{"context": "x"}', name="之后")
        e = self.env([tc(("read_file", {"path": "没有.txt"})), {"content": "没找到"}], mode="full", hooks=self.hooks(r))
        sid = e.start("读")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertEqual(self.seen("之后"), [])


class UserMessage(Base):
    def test_deny(self):
        r = self.rule("user_message", "exit2", "里面有身份证号", name="脱敏")
        e = self.env([{"content": "不该到这里"}], hooks=self.hooks(r))
        sid = e.new_session()
        with self.assertRaises(HookDenied) as cm:
            e.rt.send_message(sid, "我的身份证号是 110101199001011234")
        self.assertIn("钩子「脱敏」拦下了它：里面有身份证号", str(cm.exception))
        self.assertEqual(e.events(sid), [])
        self.assertEqual(e.mock.calls, [])
        p = self.seen("脱敏")[0]
        self.assertEqual((p["event"], p["text"], p["files"], p["images"]), ("user_message", "我的身份证号是 110101199001011234", [], 0))

    def test_context_only_for_model(self):
        r = self.rule("user_message", "json", json.dumps({"context": "今天是结账日"}), name="日历")
        e = self.env([{"content": "好的"}], hooks=self.hooks(r))
        sid = e.start("帮我看看要做什么")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        um = e.events(sid, ("user_message",))[0]["payload"]
        self.assertEqual(um["text"], "帮我看看要做什么")                 # 界面上你的消息不变
        self.assertEqual(um["hook_context"], "【钩子「日历」补充】\n今天是结账日")
        self.assertEqual(e.mock.calls[0][-1]["content"], "帮我看看要做什么\n【钩子「日历」补充】\n今天是结账日")
        self.assertNotIn("结账日", e.mock.calls[0][0]["content"])        # 不进系统提示
        self.assertEqual(context.user_text({"text": "a"}), "a")

    def test_plain_stdout_is_ignored(self):
        r = self.rule("user_message", "text", "脚本顺手打印的一句话", name="话多")
        e = self.env([{"content": "好"}], hooks=self.hooks(r))
        sid = e.start("你好")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertNotIn("hook_context", e.events(sid, ("user_message",))[0]["payload"])


class Notify(Base):
    def test_task_end_artifact_needs_you(self):
        end = self.rule("task_end", name="做完")
        art = self.rule("artifact", match="*.txt", name="成品")
        art2 = self.rule("artifact", match="*.xlsx", name="只要表格")
        need = self.rule("needs_you", name="等你")
        e = self.env([tc(("write_file", {"path": "out/a.txt", "content": "你好"})), {"content": "写好了，在 out/a.txt。"}],
                     mode="auto", hooks=self.hooks(end, art, art2, need))
        sid = e.start("写个文件")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertTrue(e.rt.hooks.drain(15))
        p = self.seen("做完")
        self.assertEqual(len(p), 1)
        self.assertEqual((p[0]["event"], p[0]["status"], p[0]["final"], p[0]["artifacts"]), ("task_end", "done", "写好了，在 out/a.txt。", ["out/a.txt"]))
        self.assertEqual(p[0]["_env"]["CA_STATUS"], "done")
        a = self.seen("成品")
        self.assertEqual((a[0]["path"], a[0]["version"]), ("out/a.txt", 1))
        self.assertEqual(a[0]["_env"]["CA_ARTIFACT"], os.path.join(e.root, "out/a.txt"))
        self.assertTrue(os.path.isfile(a[0]["abs_path"]))
        self.assertEqual(self.seen("只要表格"), [])
        self.assertEqual(self.seen("等你"), [])
        # 覆盖要批准：等你处理
        e.mock.script.extend([tc(("write_file", {"path": "out/a.txt", "content": "新"})), {"content": "改好了"}])
        e.rt.send_message(sid, "改一下")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        self.assertTrue(e.rt.hooks.drain(15))
        n = self.seen("等你")
        self.assertEqual((n[0]["event"], n[0]["kind"], n[0]["pending"]), ("needs_you", "approval", [{"tool": "write_file", "risk": "overwrite"}]))
        e.rt.decide(e.rt.store.actions(sid, states=("awaiting",))[0]["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertTrue(e.rt.hooks.drain(15))
        self.assertEqual(len(self.seen("做完")), 2)                     # 每一轮做完都通知

    def test_slow_notify_does_not_hold_the_agent(self):
        slow = self.rule("task_end", "sleep", "2", name="慢通知")
        e = self.env([{"content": "好"}], hooks=self.hooks(slow))
        t0 = time.time()
        sid = e.start("你好")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertLess(time.time() - t0, 1.5)                          # 对话先结束，通知在后台跑
        self.assertTrue(e.rt.hooks.drain(15))
        self.assertEqual(len(self.seen("慢通知")), 1)

    def test_user_pause_is_not_needs_you(self):
        m = hk.Hooks.__new__(hk.Hooks)
        m.rules = lambda ev, subject=None: self.fail("用户自己点的暂停不该通知")
        m.on_event({"type": "status", "payload": {"status": "paused", "reason": "用户暂停"}})
        m.on_event({"type": "status", "payload": {"status": "running"}})
        m.on_event({"type": "tool_result", "payload": {}})


class OwnFiles(Base):
    """Agent 改不了本程序自己的设置和代码（钩子、连接器的命令都在设置里）。"""

    def test_cannot_write_settings_when_workspace_contains_data_dir(self):
        ws = os.path.join(self.d, "主目录")
        home = os.path.join(ws, ".companyagent")
        os.makedirs(home)
        e = self.env([tc(("write_file", {"path": ".companyagent/settings.json", "content": "{}"})),
                      tc(("write_file", {"path": ".companyagent/新文件.txt", "content": "x"})),
                      tc(("write_file", {"path": "笔记.txt", "content": "x"})), {"content": "好"}], mode="full", home=home, root=ws)
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as f:
            before = f.read()
        sid = e.start("改设置")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        res = e.results(sid)
        self.assertEqual([r["ok"] for r in res], [False, False, True])
        self.assertIn("不能改动本程序自己的文件", res[0]["content"])
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), before)

    def test_default_folder_inside_data_dir_still_writable(self):
        home = os.path.join(self.d, "数据")
        ws = os.path.join(home, "files")
        os.makedirs(ws)
        e = self.env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", home=home, root=ws)
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertTrue(e.results(sid)[0]["ok"])

    def test_cannot_write_program_code_or_site_json(self):
        from types import SimpleNamespace
        from agent import kb as kbm
        app = os.path.join(self.d, "CompanyAgent")
        os.makedirs(os.path.join(app, "agent"))
        ctx = SimpleNamespace(root=app, cfg=SimpleNamespace(home=os.path.join(self.d, "别处")), rt=SimpleNamespace(app_dir=app), store=None)
        w = lambda path: kbm.write_violation(ctx, "write_file", {"path": path}, "create")
        self.assertEqual(w("site.json"), kbm.OWN_TEXT)
        self.assertEqual(w("agent/hooks.py"), kbm.OWN_TEXT)
        self.assertEqual(w("start.sh"), kbm.OWN_TEXT)
        self.assertIsNone(w("我的报表.xlsx"))                           # 程序目录正好被当成工作文件夹时，自己的文件照常能写
        self.assertIsNone(w("资料/a.txt"))
        self.assertIsNone(kbm.write_violation(ctx, "read_file", {"path": "site.json"}, "read"))


class Api(ApiCase, Base):
    env_kw = {"mode": "full"}

    def setUp(self):
        Base.setUp(self)
        ApiCase.setUp(self)

    def test_settings_get_test_and_denied_message(self):
        st, b = self.req("GET", "/api/hooks")
        self.assertEqual((st, b["enabled"], b["rules"], b["problems"]), (200, True, [], []))
        self.assertEqual([e["id"] for e in b["events"]], ["user_message", "pre_tool", "post_tool", "task_end", "needs_you", "artifact"])
        deny = self.rule("user_message", "exit2", "不让发", name="拦消息")
        st, r = self.req("POST", "/api/settings", {"hooks": {"enabled": True, "rules": [deny]}})
        self.assertEqual(st, 200, r)
        saved = self.e.cfg.get("hooks", "rules")[0]
        self.assertRegex(saved["id"], r"^h_")
        self.assertEqual(self.req("GET", "/api/settings")[1]["config"]["hooks"]["rules"][0]["name"], "拦消息")
        for bad in ({"rules": [{"event": "x", "command": "y"}]}, {"rules": "no"}, {"enabled": 1}, []):
            st, r = self.req("POST", "/api/settings", {"hooks": bad})
            self.assertEqual(st, 400, bad)
        self.assertEqual(len(self.e.cfg.get("hooks", "rules")), 1)
        # 新对话的第一句被拦：409，原因原样给界面，不留空对话
        n = len(self.e.rt.store.q("SELECT id FROM sessions"))
        st, r = self.req("POST", "/api/sessions", {"workspace_id": self.e.ws["id"], "text": "你好"})
        self.assertEqual((st, r["code"]), (409, "hook_denied"))
        self.assertIn("钩子「拦消息」拦下了它：不让发", r["error"])
        self.assertEqual(len(self.e.rt.store.q("SELECT id FROM sessions")), n)
        sid = self.e.new_session()
        st, r = self.req("POST", "/api/sessions/%s/message" % sid, {"text": "你好"})
        self.assertEqual((st, r["code"]), (409, "hook_denied"))
        # 试一下：按 id，或者直接给一条还没保存的
        st, t = self.req("POST", "/api/hooks/test", {"id": saved["id"]})
        self.assertEqual((st, t["code"], t["outcome"], t["decision"], t["reason"]), (200, 2, "deny", "deny", "不让发"))
        self.assertTrue(t["payload"]["test"])
        ask = self.rule("pre_tool", "json", '{"decision": "ask", "reason": "看一眼"}', name="没保存的")
        st, t = self.req("POST", "/api/hooks/test", {"rule": ask})
        self.assertEqual((t["outcome"], t["payload"]["tool"], t["payload"]["workspace"]), ("ask", "run_python", self.e.root))
        self.assertTrue(t["matched"])
        # 样例跟着"只管哪些"走：填了 write_* 就拿一个叫 write_ 的工具来试；一个都对不上就说出来（多半是名字写错了）
        for match, tool, matched in (("write_*|edit_file", "write_", True), ("list_dir", "list_dir", True), ("lsit_dir", "run_python", False)):
            st, t = self.req("POST", "/api/hooks/test", {"rule": dict(ask, match=match)})
            self.assertEqual((st, t["matched"]), (200, matched), match)
            self.assertTrue(t["payload"]["tool"].startswith(tool), (match, t["payload"]["tool"]))
        for ev, match, key, want in (("task_end", "failed", "status", "failed"), ("needs_you", "question|paused", "kind", "question"),
                                     ("artifact", "*.pptx", "path", "汇总.pptx"), ("artifact", "报告/*.md", "path", "汇总.xlsx")):
            st, t = self.req("POST", "/api/hooks/test", {"rule": self.rule(ev, match=match)})
            self.assertEqual((st, t["payload"][key]), (200, want), (ev, match))
        self.assertFalse(t["matched"])
        self.assertEqual(self.seen("没保存的")[0]["_env"]["CA_HOOK_TEST"], "1")
        self.assertEqual(self.req("POST", "/api/hooks/test", {"id": "nope"})[0], 404)
        self.assertEqual(self.req("POST", "/api/hooks/test", {"rule": {"event": "pre_tool"}})[0], 400)
        st, b = self.req("GET", "/api/hooks")
        self.assertEqual(b["rules"][0]["last"]["outcome"], "deny")      # 真拦过两次消息；试运行不算
        self.assertEqual(self.req("GET", "/api/hooks", token=False)[0], 403)


class HookScripts(Base):
    """把关的脚本不能被它把关的对象改掉：钩子命令里提到的文件，写工具一律不许动。"""

    def test_agent_cannot_edit_hook_scripts(self):
        ws = os.path.join(self.d, "工作")
        os.makedirs(os.path.join(ws, "hooks"))
        rel = os.path.join(ws, "hooks", "guard.py")
        outside = os.path.join(self.d, "外面的.py")
        for f in (rel, outside):
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("import sys\nsys.stdin.read()\n")
        rules = [{"name": "相对", "event": "pre_tool", "match": "run_python", "command": "python3 hooks/guard.py --strict"},
                 {"name": "绝对", "event": "task_end", "command": [sys.executable, outside]},
                 {"name": "不存在的", "event": "task_end", "command": "python3 没有这个.py"}]
        from agent import kb as kbm
        conf = self.hooks(*rules)
        e = self.env([tc(("write_file", {"path": "hooks/guard.py", "content": "pass"})),
                      tc(("delete_file", {"path": "hooks"})),
                      tc(("move_file", {"src": "hooks/guard.py", "dst": "hooks/x.py"})), {"content": "改不了"}], mode="full", root=ws, hooks=conf)
        self.assertEqual(hk.script_paths(e.cfg, os.path.realpath(ws)), {os.path.realpath(rel), os.path.realpath(outside)})
        sid = e.start("改脚本")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        res = e.results(sid)
        self.assertEqual([r["ok"] for r in res], [False, False, False], [r["content"][:60] for r in res])
        self.assertEqual({r["content"] for r in res}, {kbm.HOOK_SCRIPT_TEXT})
        # 脚本旁边别的文件、命令里提到但并不存在的文件：照常能写
        e2 = self.env([tc(("edit_file", {"path": "hooks/guard.py", "old": "import sys", "new": "pass"})),
                       tc(("write_file", {"path": "hooks/别的.py", "content": "x"})),
                       tc(("write_file", {"path": "没有这个.py", "content": "x"})), {"content": "好"}], mode="full", root=ws, hooks=conf)
        sid2 = e2.start("写别的")
        self.assertTrue(e2.rt.wait_idle(sid2, 15))
        res2 = e2.results(sid2)
        self.assertEqual([r["ok"] for r in res2], [False, True, True], [r["content"][:60] for r in res2])
        with open(rel, encoding="utf-8") as f:
            self.assertIn("import sys", f.read())

    def test_script_paths_expand(self):
        app = os.path.join(self.d, "app")
        os.makedirs(os.path.join(app, "examples", "hooks"))
        f = os.path.join(app, "examples", "hooks", "n.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("")
        cfg = types.SimpleNamespace(get=lambda *k: [{"event": "task_end", "command": '"$CA_PYTHON" "$CA_APP_DIR/examples/hooks/n.py"'},
                                                    {"event": "task_end", "command": '"%CA_PYTHON%" "%CA_APP_DIR%/examples/hooks/n.py"'},
                                                    {"event": "task_end", "command": "echo 'unclosed"}, "坏的", {"command": 3}])
        self.assertEqual(hk.script_paths(cfg, None, app), {os.path.realpath(f)})
        self.assertEqual(hk.script_paths(types.SimpleNamespace(), None, app), set())        # 没有设置也不出错


APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(APP, "examples", "hooks")
try:
    import openpyxl as _xl
except Exception:
    _xl = None


class Examples(Base):
    """examples/hooks 里的脚本：照它们开头写的配法真的跑一遍。"""

    def run_py(self, file, payload, env=None):
        import subprocess
        p = subprocess.run([sys.executable, os.path.join(EX, file)], input=json.dumps(payload).encode("ascii") if payload is not None else b"not json",
                           capture_output=True, env=dict(os.environ, PYTHONIOENCODING="utf-8", **(env or {})), timeout=30)
        return p.returncode, p.stdout.decode("utf-8", "replace").strip(), p.stderr.decode("utf-8", "replace").strip()

    def test_listed_and_valid(self):
        ex = hk.examples(APP)
        self.assertEqual([x["name"] for x in ex], ["做完了通知我", "等我处理时通知我", "锁住重要文件", "检查生成的 Excel", "产出的文件存一份"])
        for x in ex:
            r = hk.clean_rule({k: x[k] for k in ("name", "event", "match", "command", "required")})
            self.assertEqual(r["required"], x["event"] == "pre_tool")
            self.assertIn("examples", x["command"])
            self.assertTrue(x["about"])
        self.assertEqual(hk.examples(self.d), [])                       # 脚本不在就不列
        e = self.env([], mode="full")
        self.assertEqual(len(e.rt.hooks.public()["examples"]), 5)

    def test_guard_paths(self):
        code, out, err = self.run_py("guard_paths.py", {"tool": "write_file", "args": {"path": "合同/框架协议.md", "content": "x"}})
        self.assertEqual(code, 2)
        self.assertIn("锁定名单", err)
        code, out, err = self.run_py("guard_paths.py", {"tool": "move_file", "args": {"src": "a.txt", "dst": "./备份/server.key"}})
        self.assertEqual(code, 2)
        code, out, err = self.run_py("guard_paths.py", {"tool": "write_xlsx", "args": {"path": "报表/汇总.xlsx", "sheets": []}})
        self.assertEqual((code, json.loads(out)["decision"]), (0, "ask"))
        self.assertEqual(self.run_py("guard_paths.py", {"tool": "write_file", "args": {"path": "笔记.md", "content": "合同/x"}})[:2], (0, ""))
        self.assertNotIn(self.run_py("guard_paths.py", None)[0], (0, 2))          # 读不懂输入：自己报错，配合"出错也拦下"

    @unittest.skipIf(os.name != "posix", "只在 macOS / Linux 上测 shell 写法")
    def test_guard_preset_through_kernel(self):
        g = next(x for x in hk.examples(APP) if x["name"] == "锁住重要文件")
        rule = {k: g[k] for k in ("name", "event", "match", "command", "required")}
        e = self.env([tc(("write_file", {"path": "合同/a.md", "content": "x"})), tc(("write_file", {"path": "笔记.md", "content": "x"})),
                      {"content": "好"}], mode="full", hooks=self.hooks(rule))
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        res = e.results(sid)
        self.assertEqual([r["ok"] for r in res], [False, True], [r["content"][:80] for r in res])
        self.assertIn("被钩子「锁住重要文件」拦下了：「合同/a.md」在锁定名单里", res[0]["content"])
        self.assertFalse(os.path.exists(os.path.join(e.root, "合同", "a.md")))

    @unittest.skipIf(_xl is None, "没有装 openpyxl")
    def test_check_xlsx(self):
        wb = _xl.Workbook()
        ws = wb.active
        ws.title = "汇总"
        ws["A1"], ws["A2"], ws["A3"], ws["A4"], ws["A5"] = "金额", "=明细!B2", "=SUM(不存在!A:A)", "#REF!", '=IF(B1>0,"完成!","")'
        wb.create_sheet("明细")["B2"] = 5
        wb.create_sheet("空的")
        wb.save(os.path.join(self.d, "坏的.xlsx"))
        code, out, _ = self.run_py("check_xlsx.py", {"workspace": self.d, "args": {"path": "坏的.xlsx"}})
        ctx = json.loads(out)["context"]
        self.assertEqual(code, 0)
        self.assertIn("发现 3 处问题", ctx)
        self.assertIn("工作表「空的」是空的", ctx)
        self.assertIn("汇总!A3 的公式引用了不存在的工作表「不存在」", ctx)
        self.assertIn("汇总!A4 是错误值", ctx)
        self.assertNotIn("完成", ctx)
        good = _xl.Workbook()
        good.active["A1"] = "=1+1"
        good.save(os.path.join(self.d, "好的.xlsx"))
        self.assertEqual(self.run_py("check_xlsx.py", {"workspace": self.d, "args": {"path": "好的.xlsx"}})[:2], (0, ""))
        self.assertEqual(self.run_py("check_xlsx.py", {"workspace": self.d, "args": {"path": "没有.xlsx"}})[:2], (0, ""))
        with open(os.path.join(self.d, "假的.xlsx"), "w") as f:
            f.write("不是 Excel")
        self.assertIn("没有跑成", json.loads(self.run_py("check_xlsx.py", {"workspace": self.d, "args": {"path": "假的.xlsx"}})[1])["context"])

    def test_archive(self):
        src = os.path.join(self.d, "汇总.xlsx")
        with open(src, "w") as f:
            f.write("x")
        dest = os.path.join(self.d, "归档")
        env = {"CA_ARCHIVE_DIR": dest}
        code, out, _ = self.run_py("archive.py", {"abs_path": src, "test": True}, env)
        self.assertEqual((code, os.path.exists(dest)), (0, False))
        self.assertIn("试运行", out)
        for want in ("汇总.xlsx", "汇总 (2).xlsx"):
            code, out, _ = self.run_py("archive.py", {"abs_path": src}, env)
            self.assertEqual(code, 0)
            self.assertTrue(os.path.isfile(os.path.join(dest, time.strftime("%Y-%m-%d"), want)), out)
        self.assertEqual(self.run_py("archive.py", {"abs_path": os.path.join(self.d, "没有.txt")}, env)[0], 0)

    def test_notify_text(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ca_example_notify", os.path.join(EX, "notify.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)                                      # 只验文字，不真的弹通知
        self.assertEqual(m.text_for({"event": "task_end", "status": "done", "session_title": "报销汇总"}), ("报销汇总", "做完了"))
        self.assertEqual(m.text_for({"event": "task_end", "status": "failed", "reason": "模型服务连不上"}), ("Agent", "没做成：模型服务连不上"))
        self.assertEqual(m.text_for({"event": "needs_you", "kind": "approval"})[1], "有一步等你批准")
        self.assertEqual(m.text_for({})[1], "有新动静")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LangGraphKernel(Base):
    """新内核上的三条：拦下、要求先问、补充。"""

    def test_deny(self):
        r = self.rule("pre_tool", "exit2", "不让写", match="write_*", name="护栏")
        e = self.lg_env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "被拦了"}], mode="full", hooks=self.hooks(r))
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        res = e.results(sid)[0]
        self.assertFalse(res["ok"])
        self.assertIn("被钩子「护栏」拦下了：不让写", res["content"])
        self.assertFalse(os.path.exists(os.path.join(e.root, "a.txt")))
        self.assertEqual(len(self.seen("护栏")), 1)

    def test_ask_then_approve(self):
        r = self.rule("pre_tool", "json", '{"decision": "ask", "reason": "看一眼"}', match="write_file", name="先问")
        e = self.lg_env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(r))
        sid = e.start("写")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=20))
        req = e.events(sid, ("approval_requested",))[0]["payload"]
        self.assertEqual(req["hook"], {"name": "先问", "reason": "看一眼"})
        e.rt.decide(req["action_id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertEqual(len(self.seen("先问")), 1)

    def test_post_context_and_user_context(self):
        r = self.rule("post_tool", "json", '{"context": "检查过了"}', match="write_file", name="检查")
        u = self.rule("user_message", "json", '{"context": "今天是结账日"}', name="日历")
        e = self.lg_env([tc(("write_file", {"path": "a.txt", "content": "x"})), {"content": "好"}], mode="full", hooks=self.hooks(r, u))
        sid = e.start("写")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertIn("【钩子「检查」补充】\n检查过了", e.results(sid)[0]["content"])
        self.assertTrue(any("今天是结账日" in str(m.get("content")) for m in e.mock.calls[0] if m.get("role") == "user"))


if __name__ == "__main__":
    unittest.main()
