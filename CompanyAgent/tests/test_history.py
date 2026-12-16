"""历史回忆（docs/记忆设计.md 4.2、4.3）：msg_fts 索引、启动回填、session_search 工具、/api/search 的底层检索。"""
from __future__ import annotations
import json, time, unittest
from helpers import Case
from agent.tools import REGISTRY, ToolError
from agent.tools import history
from agent.loop import Runner
from agent.store import Store


class History(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.rt, self.store = self.e.rt, self.e.rt.store

    def task(self, title, *turns, ws=None, kind="task", parent=None):
        s = self.store.add_session((ws or self.e.ws)["id"], title, kind=kind, parent_id=parent)
        for role, text in turns:
            if role == "u":
                self.rt.emit(s["id"], "user_message", {"text": text})
            elif role == "a":
                self.rt.emit(s["id"], "assistant_message", {"content": text, "tool_calls": []})
            elif role == "t":       # 带工具调用的回复 + 工具结果
                self.rt.emit(s["id"], "assistant_message", {"content": "", "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {}}]})
                self.rt.emit(s["id"], "tool_result", {"call_id": "c1", "tool": "read_file", "ok": True, "content": text})
        return s["id"]

    def call(self, sid, sub=False, **args):
        ctx = Runner(self.rt, sid, self.e.mock, sub=sub).ctx
        return REGISTRY["session_search"].handler(ctx, **args)

    def test_index(self):
        sid = self.task("对账", ("u", "帮我核对十月的应收账款"), ("t", "工具结果里的应收账款明细"), ("a", "十月应收账款核对完了"))
        rows = self.store.q("SELECT role, session_id, seq FROM msg_fts ORDER BY seq")
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])      # 工具结果、带调用的空回复不进
        sub = self.task("子任务", ("u", "子代理里的应收账款"), kind="sub", parent=sid)
        self.assertFalse(self.store.q("SELECT 1 FROM msg_fts WHERE session_id=?", (sub,)))   # 子任务不进

    def test_backfill(self):
        sid = self.task("旧任务", ("u", "去年的预算编制"), ("a", "预算编制做好了"))
        # 模拟升级前的账本：没有索引、没有标记
        self.store.x("DELETE FROM msg_fts")
        self.store.x("DELETE FROM meta WHERE key='msg_fts_built'")
        home = self.e.home
        self.e.restart()
        st = self.e.rt.store
        self.assertEqual(len(st.q("SELECT 1 FROM msg_fts WHERE session_id=?", (sid,))), 2)
        self.assertTrue(st.meta_get("msg_fts_built"))
        st.x("DELETE FROM msg_fts")              # 有标记就不再回填
        st2 = Store(home)
        self.assertEqual(st2.q("SELECT COUNT(*) AS n FROM msg_fts")[0]["n"], 0)
        st2.close()

    def test_search_words(self):
        old = self.task("十月对账", ("u", "帮我核对十月的应收账款"), ("a", "十月应收账款核对完了，差异 3 笔"))
        self.task("周报", ("u", "写一份周报"), ("a", "周报写好了"))
        cur = self.task("现在的任务", ("u", "上次的应收账款对账结果呢"))
        r = self.call(cur, query="应收账款")
        self.assertEqual([h["session_id"] for h in r["hits"]], [old])          # 不含当前任务
        h = r["hits"][0]
        self.assertEqual((h["title"], len(h["date"])), ("十月对账", 10))
        self.assertEqual([m["role"] for m in h["matches"]], ["用户", "助手"])
        r = self.call(cur, query="应收账款 差异")                               # 多个词都要命中
        self.assertEqual([m["role"] for m in r["hits"][0]["matches"]], ["助手"])
        r = self.call(cur, query="十月 周报")
        self.assertEqual(r, {"hits": [], "note": history.NONE_NOTE})
        r = self.call(cur, query="周报")                                        # 短词（两个字）走 instr
        self.assertEqual(r["hits"][0]["title"], "周报")
        self.assertEqual(self.call(cur, query="3")["hits"][0]["session_id"], old)   # 一个字符

    def test_snippet_and_limits(self):
        long = "开头" + "很长的内容" * 100 + "关键字在这里" + "后面的内容" * 100
        sids = []
        for i in range(7):
            sids.append(self.task("任务%d" % i, ("u", long), ("u", "关键字在这里 第二条"), ("u", "关键字在这里 第三条"),
                                  ("u", "关键字在这里 第四条")))
            time.sleep(0.03)          # Windows 的时钟一格十几毫秒：连着建的任务"更新时间"会一样，先后就分不出来了
        cur = self.task("当前", ("u", "查一下"))
        r = self.call(cur, query="关键字在这里")
        self.assertEqual(len(r["hits"]), 5)                                    # 最多 5 个任务
        self.assertEqual([h["session_id"] for h in r["hits"]], list(reversed(sids))[:5])   # 最近更新的在前
        for h in r["hits"]:
            self.assertLessEqual(len(h["matches"]), 3)
        snip = history._snippet(long, ["关键字在这里"])
        self.assertLessEqual(len(snip), 240)
        self.assertIn("关键字在这里", snip)
        table = "工单号 TK111111 记录 A\n" * 110 + "工单号 TK123456 记录 B"
        self.assertIn("TK123456", history._snippet(table, ["工单号", "TK123456"]))

    def test_workspace_isolation(self):
        other = self.store.add_workspace("别的", self.e.root)
        self.task("别处", ("u", "别的工作区里的报销单"), ws=other)
        mine = self.task("这里", ("u", "这里的报销单"))
        cur = self.task("当前", ("u", "查报销单"))
        self.assertEqual([h["session_id"] for h in self.call(cur, query="报销单")["hits"]], [mine])
        with self.assertRaises(ToolError):
            self.call(cur, session_id=self.store.sessions(other["id"])[0]["id"])

    def test_sub_agent_excludes_parent(self):
        old = self.task("旧", ("u", "去年的报销规定"))
        parent = self.task("主任务", ("u", "按报销规定检查"))
        sub = self.store.add_session(self.e.ws["id"], "子任务", kind="sub", parent_id=parent)["id"]
        r = self.call(sub, sub=True, query="报销规定")
        self.assertEqual([h["session_id"] for h in r["hits"]], [old])

    def test_session_and_around(self):
        turns = [("u" if i % 2 == 0 else "a", "第%d句 %s" % (i, "预算" if i == 6 else "其他")) for i in range(12)]
        old = self.task("预算", *turns)
        self.store.x("INSERT INTO artifacts(id,session_id,workspace_id,path,version,created) VALUES('ar1',?,?,?,1,1)",
                     (old, self.e.ws["id"], "报告/预算.docx"))
        cur = self.task("当前", ("u", "上次的预算"))
        hit = self.call(cur, query="预算")["hits"][0]["matches"][0]
        r = self.call(cur, session_id=old, around=hit["seq"])
        self.assertEqual([m["text"] for m in r["messages"]], ["第%d句 %s" % (i, "预算" if i == 6 else "其他") for i in range(3, 10)])
        o = self.call(cur, session_id=old)
        self.assertEqual((o["first_user_message"], o["last_assistant_message"], o["artifacts"]), ("第0句 其他", "第11句 其他", ["报告/预算.docx"]))
        r = self.call(cur, session_id=old, query="预算")                        # 指定任务时可以查它
        self.assertEqual(len(r["hits"]), 1)
        with self.assertRaises(ToolError):
            self.call(cur, session_id=old, around=99999)
        with self.assertRaises(ToolError):
            self.call(cur, around=3)
        with self.assertRaises(ToolError) as cm:
            self.call(cur)
        self.assertIn("用法", str(cm.exception))
        with self.assertRaises(ToolError):
            self.call(cur, session_id="s_nope")

    def test_current_ticket_asks_for_previous_versions_beyond_the_first_screen(self):
        long = "无关条目\n" * 280
        sid = self.task("工单",
                        ("u", long + "TK717717 MD10101"), ("a", long + "TK717717 MD10101 已处理"),
                        ("u", long + "TK717717 MD20202"), ("a", long + "TK717717 MD20202 已处理"),
                        ("u", "之前的工单 TK717717 对应过哪些门店？"))
        self.store.set_session(sid, status="running")
        def page(**args):
            return self.call(sid, session_id=sid, query="TK717717", **args)
        latest = page()["hits"][0]
        texts = [m["snippet"] for m in latest["matches"]]
        self.assertTrue(any("MD10101" in t for t in texts))
        self.assertTrue(any("MD20202" in t for t in texts))
        self.assertFalse(any("哪些门店" in t for t in texts))
        self.assertEqual(len(texts), history.MAX_MATCHES)
        older = page(before=latest["earlier_before"])["hits"][0]
        self.assertNotIn("earlier_before", older)
        self.assertEqual(len(older["matches"]), 1)
        self.assertIn("MD10101", older["matches"][0]["snippet"])
        self.assertLess(older["matches"][0]["seq"], latest["matches"][0]["seq"])
        around = page(around=latest["matches"][0]["seq"])["messages"]
        for loc, msg in enumerate(around[:4]):
            self.assertIn("MD10101" if loc < 2 else "MD20202", msg["text"])
            self.assertLessEqual(len(msg["text"]), history.MSG_CHARS)
        self.assertNotIn("哪些门店", str(around))

    def test_history_page_boundaries_do_not_change_global_or_other_task_search(self):
        sid = self.task("以前", *(("u", "单据 %d" % i) for i in range(8)))
        cur = self.task("本次", ("u", "单据 4"))
        first = self.call(cur, query="单据")["hits"][0]
        self.assertNotIn("earlier_before", first)
        last = self.call(cur, session_id=sid, query="单据")["hits"][0]
        self.assertEqual(first["matches"], last["matches"])
        seen = set()
        while True:
            for m in last["matches"]:
                self.assertNotIn(m["seq"], seen)
                seen.add(m["seq"])
            if "earlier_before" not in last:
                break
            last = self.call(cur, session_id=sid, query="单据", before=last["earlier_before"])["hits"][0]
        self.assertEqual(len(seen), 8)
        for args in (dict(query="单据"), dict(session_id=sid), dict(session_id=sid, query="单据", around=2)):
            with self.assertRaises(ToolError):
                self.call(cur, before=1, **args)
        for value in (0, -1, False, "1.2", 2**65):
            with self.assertRaises(ToolError):
                self.call(cur, session_id=sid, query="单据", before=value)

    def test_history_excerpt_and_overview_do_not_load_entire_message_payloads(self):
        from unittest.mock import patch
        sid = self.task("以前", ("u", "  "), ("u", "第一次发言"), ("t", "工具内容"))
        seq = self.rt.emit(sid, "assistant_message", {"content": "正文", "extra": "z" * 160000})["seq"]
        self.rt.emit(sid, "assistant_message", {"content": "\n\t　"})
        cur = self.task("本次", ("u", "查找"))
        with patch.object(self.store, "events", side_effect=AssertionError("不能解码整段对话")):
            result = self.call(cur, session_id=sid)
            self.assertEqual(result["first_user_message"], "第一次发言")
            self.assertEqual(result["last_assistant_message"], "正文")
            part = self.call(cur, session_id=sid, around=seq)
        self.assertEqual([m["text"] for m in part["messages"]], ["第一次发言", "正文"])

    def test_deleted_session(self):
        old = self.task("要删的", ("u", "季度奖金方案"))
        cur = self.task("当前", ("u", "查一下"))
        self.assertTrue(self.call(cur, query="季度奖金")["hits"])
        self.rt.delete_session(old)
        self.assertFalse(self.store.q("SELECT 1 FROM msg_fts WHERE session_id=?", (old,)))
        self.assertEqual(self.call(cur, query="季度奖金")["hits"], [])

    def test_through_kernel(self):
        old = self.task("旧", ("u", "去年的差旅标准"))
        e = self.e
        e.mock.script[:] = [{"content": "", "tool_calls": [("session_search", {"query": "差旅标准"})]}, {"content": "找到了"}]
        sid = e.start("上次的差旅标准是什么")
        self.assertTrue(e.wait_status(sid, "done"))
        r = json.loads(e.results(sid)[0]["content"])
        self.assertEqual(r["hits"][0]["session_id"], old)


if __name__ == "__main__":
    unittest.main()
