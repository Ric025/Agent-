"""新内核的压缩、子代理、计划清单、连接器：从 test_context.py、test_mcp.py 移植。"""
from __future__ import annotations
import os, sys, unittest
from helpers import Case, HERE, wait_until, HAS_LG, LG_SKIP
from agent import context
from agent.context import COMPRESS_PROMPT


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def is_summary_call(messages):
    return messages and messages[0].get("role") == "user" and str(messages[0].get("content") or "").startswith(COMPRESS_PROMPT)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGCompression(Case):
    def _big_reads(self, summary_reply, n=6):
        """一轮里读 n 份大文件（每份结果约 2000 token），对话部分只留约 9000 token：读到第五份左右必须压缩。"""
        state = {"n": 0, "inputs": []}

        def fn(messages, tools):
            if is_summary_call(messages):
                state["inputs"].append(messages[0]["content"])
                return summary_reply
            if state["n"] < n:
                state["n"] += 1
                return tc(("read_file", {"path": "a%d.txt" % state["n"]}))
            return {"content": "读完了"}
        e = self.lg_env([fn] * 60)
        for i in range(1, n + 1):
            e.write("a%d.txt" % i, ("第%d份 季度数据。" % i) * 330)
        sid = e.new_session()
        from agent.lg.kernel import TaskKernel
        fixed = TaskKernel(e.rt.lg, sid).fixed_tokens()
        e.rt.cfg.update({"model": {"context_window": fixed + 9000 + 1024 + 512, "max_output": 512}})
        queue = e.rt.subscribe()
        e.rt.send_message(sid, "把 a1 到 a6 各读一遍，告诉我哪份金额最大（暗号：蓝鲸）")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        state["progress"] = []
        while not queue.empty():
            ev = queue.get_nowait()
            if ev and ev["type"] == "compact" and ev["payload"].get("automatic"):
                state["progress"].append(ev["payload"]["state"])
        e.rt.unsubscribe(queue)
        self.assertEqual(e.status(sid), "done")
        return e, sid, state

    def test_big_results_do_not_lose_the_question(self):
        """2026-12-01：一轮里工具结果很大（网页、长文件）时，官方中间件只把最后 4000 token 给摘要模型、还要从用户发言开始，
        裁完是空的——摘要模型没被调用，摘要成了 "Previous conversation was too long to summarize."，用户的问题也没了。
        现在：摘要模型拿到整段过程（每条结果截到 1200 字），里面有用户的问题；摘要后面附上用户的原话。"""
        e, sid, state = self._big_reads({"content": "摘要：已读了前几份，都是季度数据。"})
        sums = e.events(sid, ("summary",))
        self.assertTrue(sums)
        self.assertEqual(len(state["inputs"]), len(sums))                       # 每次压缩都真的问了摘要模型
        for text in state["inputs"]:
            self.assertIn("用户：把 a1 到 a6 各读一遍，告诉我哪份金额最大（暗号：蓝鲸）", text)
            self.assertIn("助手调用工具 read_file：", text)
            self.assertIn("工具结果（read_file，成功）：", text)
            self.assertIn("……（已截断）", text)                                 # 大结果只留开头
            self.assertLess(context.estimate_text(text), 6000)
        for ev in sums:
            self.assertNotIn("too long to summarize", ev["payload"]["text"])
            self.assertIn("摘要：已读了前几份", ev["payload"]["text"])
            self.assertIn(context.PIN_HEAD + "把 a1 到 a6 各读一遍，告诉我哪份金额最大（暗号：蓝鲸）", ev["payload"]["text"])
        last = [c for c in e.mock.calls if not is_summary_call(c)][-1]
        self.assertTrue(any("暗号：蓝鲸" in str(m.get("content")) for m in last))   # 压缩之后的请求里还有用户的问题

    def test_summary_model_down_falls_back_to_a_list(self):
        """摘要模型出错：不让任务停在这儿，用"用户说过的话、用过的工具"的清单兜底（和旧内核一样）。"""
        e, sid, state = self._big_reads({"error": "连不上", "kind": "unreachable"})
        sums = e.events(sid, ("summary",))
        self.assertTrue(sums)
        self.assertIn("用户说过的话：", sums[-1]["payload"]["text"])
        self.assertIn("暗号：蓝鲸", sums[-1]["payload"]["text"])
        self.assertIn("用过的工具：read_file", sums[-1]["payload"]["text"])

    def test_expanded_summary_does_not_inflate_the_next_request(self):
        e, sid, state = self._big_reads({"content": "复述旧内容" * 3600})
        sums = e.events(sid, ("summary",))
        self.assertTrue(sums)
        self.assertEqual(len(state["inputs"]), len(sums))
        for event in sums:
            record = event["payload"]
            self.assertNotIn("复述旧内容", record["text"])
            self.assertIn("暗号：蓝鲸", record["text"])
            self.assertEqual((record["method"], record["reason"]), ("local", "no_gain"))
            self.assertGreater(record["covered_messages"], 1)
            self.assertGreater(record["estimated_before"], record["estimated_after"])

    def test_truncated_summary_is_discarded_and_automatic_progress_always_finishes(self):
        from unittest.mock import patch
        from agent.lg import models
        convert = models.result_to_ai

        def truncate(result):
            ai = convert(result)
            if result.content == "整理到一半的错误摘要":
                ai.response_metadata["finish_reason"] = "length"
            return ai

        with patch.object(models, "result_to_ai", truncate):
            env, sid, state = self._big_reads({"content": "整理到一半的错误摘要"})
        summaries = env.events(sid, ("summary",))
        self.assertTrue(summaries)
        for event in summaries:
            self.assertNotIn("整理到一半的错误摘要", event["payload"]["text"])
            self.assertIn("暗号：蓝鲸", event["payload"]["text"])
            self.assertEqual(event["payload"]["method"], "local")
            self.assertEqual(event["payload"]["reason"], "length")
            self.assertEqual(event["payload"]["attempts"], 2)
        self.assertEqual(state["progress"], ["started", "done"] * len(summaries))
        self.assertEqual(len(state["inputs"]), 2 * len(summaries))
        self.assertFalse(env.events(sid, ("compact",)))

    def test_old_page_views_are_counted_as_sent(self):
        """更早的网页结果发给模型时只有一行，数 token 时也按一行数。原来按检查点里的全文数：
        看过四五次网页就以为满了，刚做几步就开始压缩（2026-12-01 用户截图里的"较早的过程已整理成摘要"）。"""
        from agent.tools import REGISTRY
        from agent import pageview
        body = lambda i: "看了页面。\n" + pageview.wrap(["页面：第%d次" % i, "网址：u"], ["- button \"按钮%d\" [ref=e%d]" % (j, j) for j in range(260)])   # noqa: E731
        script = [tc(("browser_look", {}))] * 8 + [{"content": "好"}]
        window = 16384  # 操作网页要求的最小窗口
        e = self.lg_env(script, mode="full", tools={"loop_guard": 0, "lazy": "off"},
                        model={"context_window": window, "max_output": 512})
        orig = REGISTRY["browser_look"].handler
        n = {"i": 0}

        def fake(ctx, **kw):
            n["i"] += 1
            return body(n["i"])
        REGISTRY["browser_look"].handler = fake
        try:
            sid = e.new_session()
            from agent.lg.kernel import TaskKernel
            from agent import capability
            if not capability.get(e.rt).ok("browser"):
                self.skipTest("这台电脑上操作网页不可用")
            fixed = TaskKernel(e.rt.lg, sid).fixed_tokens()
            one = context.estimate_text(body(1))
            # 系统提示包含用户主目录。旧断言假定能放下两份完整页面，实际只发送最新一份。
            budget = window - 512 - 1024 - fixed
            self.assertLess(one + 7 * context.estimate_text(pageview.omitted(body(1))), budget)
            self.assertGreater(one * 8, budget * 1.5)  # 八份全文远远装不下，按全文数一定会压缩
            e.rt.send_message(sid, "看八次")
            self.assertTrue(e.rt.wait_idle(sid, 30))
        finally:
            REGISTRY["browser_look"].handler = orig
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(n["i"], 8)
        self.assertFalse(e.events(sid, ("summary",)))                 # 八次都看完了，没有压缩
        self.assertEqual(len(e.mock.calls), 9)
        for i, request in enumerate(e.mock.calls[1:], 1):
            with self.subTest(page=i):
                history = [m for m in request if m["role"] != "system"]
                self.assertLess(context.estimate(history), budget)
                self.assertTrue(any(m["role"] == "user" and "看八次" in str(m["content"]) for m in history))
                results = [m["content"] for m in history if m["role"] == "tool"]
                self.assertEqual(len(results), i)
                self.assertEqual(results[:-1], [pageview.omitted(body(j)) for j in range(1, i)])
                self.assertEqual(results[-1], body(i))

    def test_compress_when_over_budget(self):
        state = {"n": 0, "summaries": 0}

        def fn(messages, tools):
            if is_summary_call(messages):
                state["summaries"] += 1
                return {"content": "摘要：用户要逐个读 notes.txt；已经读了几次，内容是重复的「季度数据」。"}
            if state["n"] < 8:
                state["n"] += 1
                return tc(("read_file", {"path": "notes.txt"}))
            return {"content": "读完了"}
        e = self.lg_env([fn] * 60, tools={"loop_guard": 0})     # 脚本故意重复同一个调用：不拦
        e.write("notes.txt", "季度数据。" * 120)        # 每次结果约 450 token
        sid = e.new_session()
        from agent.lg.kernel import TaskKernel
        fixed = TaskKernel(e.rt.lg, sid).fixed_tokens()
        # 对话部分只留约 1600 token
        e.rt.cfg.update({"model": {"context_window": fixed + 1600 + 1024 + 512, "max_output": 512}})
        e.rt.send_message(sid, "把 notes.txt 读 8 遍")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        sums = e.events(sid, ("summary",))
        self.assertTrue(sums)
        self.assertGreaterEqual(state["summaries"], 1)
        self.assertIn("摘要：用户要逐个读", sums[-1]["payload"]["text"])
        main_calls = [c for c in e.mock.calls if not is_summary_call(c)]
        after = main_calls[-1]
        self.assertIn("摘要：用户要逐个读", after[1]["content"])        # 之后的请求从摘要开始
        self.assertLess(len(after), 2 * 8 + 2)
        for c in main_calls:
            self.assertLess(context.estimate(c), fixed + 1600 + 900 + 600)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGSubAgent(Case):
    def test_subagent_readonly_and_reports(self):
        seen = {}

        def main1(messages, tools):
            seen["main"] = [t["function"]["name"] for t in tools]
            return tc(("spawn_agent", {"task": "数一下根目录有几个文件"}))

        def sub1(messages, tools):
            seen["sub"] = [t["function"]["name"] for t in tools]
            seen["sub_system"] = messages[0]["content"]
            return tc(("list_dir", {"path": "."}), ("write_file", {"path": "x.txt", "content": "x"}))

        e = self.lg_env([main1, sub1, {"content": "结论：根目录有 2 个文件（a.txt、b.txt）。"}, {"content": "子代理说有 2 个文件。"}])
        e.write("a.txt", "1")
        e.write("b.txt", "2")
        sid = e.start("调查一下")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "done")
        from agent.tools import REGISTRY
        for n in seen["sub"]:
            self.assertTrue(REGISTRY[n].sub_ok, n)
        for n in ("write_file", "delete_file", "spawn_agent", "ask_user", "run_python", "write_todos"):
            self.assertNotIn(n, seen["sub"])
        self.assertIn("write_file", seen["main"])
        self.assertIn("write_todos", seen["main"])
        self.assertIn("只读调查子代理", seen["sub_system"])
        res = e.results(sid)
        self.assertEqual(len(res), 1)
        self.assertIn("结论：根目录有 2 个文件", res[0]["content"])
        subs = e.rt.store.sessions(kind="sub")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["parent_id"], sid)
        self.assertEqual(subs[0]["status"], "done")
        sub_res = e.results(subs[0]["id"])
        self.assertIn("没有这个工具：write_file", sub_res[1]["content"])
        self.assertFalse(os.path.exists(os.path.join(e.root, "x.txt")))
        self.assertFalse(e.rt.store.sessions(kind="task")[1:])

    def test_subagent_step_limit(self):
        e = self.lg_env([tc(("spawn_agent", {"task": "一直查"}))] + [tc(("list_dir", {"path": "."}))] * 3 + [{"content": "好"}],
                        budgets={"sub_agent_steps": 3})
        sid = e.start("查")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertIn("子代理没有得出结论（步数用尽）", e.results(sid)[0]["content"])


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGTodo(Case):
    def test_write_todos_becomes_todo_event(self):
        todos = [{"content": "看表", "status": "completed"}, {"content": "对账", "status": "in_progress"},
                 {"content": "写报告", "status": "pending"}]
        e = self.lg_env([tc(("write_todos", {"todos": todos})), {"content": "好"}])
        sid = e.start("对账并写报告")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        # 能看见计划不代表任务已完成。一项在做、一项待做，不能用“好”直接收尾。
        self.assertEqual(e.status(sid), "paused")
        self.assertIn("写报告", str(e.events(sid, ("notice",))))
        ev = e.events(sid, ("todo",))
        self.assertTrue(ev)
        want = [{"text": "看表", "status": "done"}, {"text": "对账", "status": "doing"}, {"text": "写报告", "status": "pending"}]
        self.assertEqual(ev[-1]["payload"]["items"], want)
        self.assertEqual(e.rt.store.session(sid)["meta"]["todo"], want)
        # 账本和界面沿用旧名字 todo_write（界面据此把计划步骤藏起来）
        self.assertEqual(e.events(sid, ("assistant_message",))[0]["payload"]["tool_calls"][0]["name"], "todo_write")
        self.assertEqual(e.results(sid)[0]["tool"], "todo_write")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGConnectors(Case):
    def test_mcp_tool_in_task(self):
        try:
            import langchain_mcp_adapters  # noqa: F401
        except Exception:
            self.skipTest("没有安装 langchain-mcp-adapters")
        fake = [sys.executable, os.path.join(HERE, "fake_mcp_server.py")]
        seen = {}

        def first(messages, tools):
            seen["tools"] = [t["function"]["name"] for t in tools]
            return tc(("mcp_demo_echo", {"text": "查工单 123"}))
        # 关掉按需加载：这里测的是连接器的工具全部交给模型（按需加载见 tests/test_toolsets.py）
        e = self.lg_env([first, {"content": "工单查到了"}],
                        mcp_servers={"demo": {"command": fake}, "broken": {"command": ["/no/such"]}}, tools={"lazy": "off"})
        sid = e.start("查一下工单")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=20))    # 连接器属于对外，自动模式要问
        self.assertIn("mcp_demo_echo", seen["tools"])
        a = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertEqual((a["tool"], a["risk"]), ("mcp_demo_echo", "external"))
        e.rt.decide(a["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["content"] for r in e.results(sid)], ["回声：查工单 123"])
        notices = [x["payload"]["text"] for x in e.events(sid, ("notice",))]
        self.assertTrue(any("broken" in n and "启动失败" in n for n in notices), notices)


if __name__ == "__main__":
    unittest.main()
