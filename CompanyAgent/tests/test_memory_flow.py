"""长对话分段回顾、员工改动的优先级，以及大历史索引里检索的边界。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from helpers import Case, HAS_LG, LG_SKIP
from agent import memory as mem, review
from agent.llm import MockLLM
from agent.tools.history import search


class RecentMemory(Case):
    def start(self, script, lg=False):
        self.model = MockLLM(script)
        self.e = (self.lg_env if lg else self.env)([], review=self.model, memory={"nudge_turns": 100})
        self.rt, self.ws = self.e.rt, self.e.ws["id"]
        self.store, self.r = self.rt.store, self.rt.reviewer
        self.sid = self.e.new_session()

    def add(self, text):
        return self.rt.emit(self.sid, "user_message", {"text": text})

    def history(self):
        self.add("以后周报抬头写北区")
        for n in range(15):
            self.add("第%02d组 " % n + "过渡文字" * 260)
            self.rt.emit(self.sid, "tool_result", {"tool": "read_file", "content": "文件原文不进偏好"})
        self.add("新要求，文件名加月份")

    def check_chunks(self, lg):
        self.start([{"content": "无"}] * 16, lg)
        self.history()
        self.assertTrue(self.r.request(self.sid, "compress"))
        self.assertTrue(self.r.wait_idle(15))
        self.assertGreater(len(self.model.calls), 1)
        text = "\n".join(m["content"] for call in self.model.calls for m in call if m["role"] == "user")
        self.assertLess(text.index("周报抬头"), text.index("文件名加月份"))
        for i in range(15):
            self.assertEqual(text.count("第%02d组" % i), 1)
        self.assertNotIn("文件原文不进偏好", text)
        self.assertEqual(self.r.unreviewed(self.sid), 0)

    def test_builtin_chunks(self):
        self.check_chunks(False)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_lg_chunks(self):
        self.check_chunks(True)

    def test_failure_does_not_advance_past_unreviewed_tail(self):
        self.start([{"content": "无"}, {"error": "暂时离线"}] + [{"content": "无"}] * 16)
        self.history()
        self.r.request(self.sid, "compress")
        self.assertTrue(self.r.wait_idle(10))
        left = self.r.unreviewed(self.sid)
        self.assertTrue(0 < left < 17)
        first = self.store.session(self.sid)["meta"]["reviewed_seq"]
        self.assertTrue(self.r.request(self.sid, "idle"))
        self.assertTrue(self.r.wait_idle(10))
        self.assertEqual(self.r.unreviewed(self.sid), 0)
        self.assertGreater(self.store.session(self.sid)["meta"]["reviewed_seq"], first)
        self.assertNotIn("周报抬头", str(self.model.calls[1:]))

    def test_user_changed_profile_and_deleted_memory_are_final(self):
        self.start([])
        self.add("周报喜欢分页")
        old = mem.add(self.store, self.e.cfg, self.ws, "user", "稽核明细按天分组", "chat")["entry"]
        until = self.store.events(self.sid)[-1]["ts"]
        apply = self.r.applier(self.sid, self.ws, until)
        profile = mem.add(self.store, self.e.cfg, self.ws, "profile", "用户负责物流管理", "user")["entry"]
        mem.delete(self.store, self.e.cfg, old["id"])
        self.assertEqual(apply("replace", "profile", "负责新媒体", "物流管理"), review.NEWER_TEXT)
        self.assertEqual(apply("add", "user", "稽核明细按天分组。"), review.NEWER_TEXT)
        self.assertEqual(mem.get(self.store, profile["id"])["text"], "用户负责物流管理")
        self.assertFalse(mem.entries(self.store, self.ws, "user"))

    def test_manual_change_cannot_be_overwritten_between_review_calls(self):
        self.start([])
        self.add("周报分类")
        apply = self.r.applier(self.sid, self.ws, self.store.events(self.sid)[-1]["ts"])
        apply("add", "user", "报告要简洁")
        entry = mem.entries(self.store, self.ws, "user")[0]
        mem.edit(self.store, self.e.cfg, entry["id"], "报告用法语")
        self.assertEqual(apply("remove", "user", old_text="报告"), review.NEWER_TEXT)
        self.assertEqual(mem.get(self.store, entry["id"])["text"], "报告用法语")

    def test_disabling_or_deleting_during_review_prevents_writes(self):
        self.start([])
        apply = self.r.applier(self.sid, self.ws)
        self.e.cfg.update({"memory": {"auto": False}})
        apply("add", "user", "关闭后不该新记")
        self.e.cfg.update({"memory": {"auto": True}})
        self.store.delete_sessions([self.sid])
        apply("add", "workspace", "对话删掉后不该记")
        for target in ("user", "workspace"):
            self.assertEqual(mem.entries(self.store, self.ws, target), [])

    def test_smaller_prompt_budget_keeps_latest_user_change_without_deleting(self):
        self.start([])
        mem.add(self.store, self.e.cfg, self.ws, "user", "做日报按北区销售额倒序列出来查看", "review")
        mem.add(self.store, self.e.cfg, self.ws, "user", "称呼我小陈", "user")
        self.e.cfg.update({"memory": {"user_budget": 6}})
        snap = mem.snapshot(self.store, self.e.cfg, self.ws)
        self.assertIn("称呼我小陈", snap)
        self.assertNotIn("北区销售额", snap)
        self.assertEqual(len(mem.entries(self.store, self.ws, "user")), 2)

    def test_profile_matches_do_not_repeat_or_crowd_out_other_facts(self):
        self.start([])
        cfg = self.e.cfg
        cfg.update({"memory": {"profile": True}})
        for target, text in (("user", "称呼我小陈"), ("workspace", "报表按元计"),
                             (mem.PROFILE, "周二开会"), (mem.PROFILE, "称呼我小陈"), (mem.PROFILE, "报表按元计")):
            mem.add(self.store, cfg, self.ws, target, text, "review" if target == mem.PROFILE else "user")
        cfg.update({"memory": {"profile_budget": 5}})
        saved = mem.entries(self.store, self.ws, mem.PROFILE)
        snap = mem.snapshot(self.store, cfg, self.ws)
        for text in ("称呼我小陈", "报表按元计", "周二开会"):
            self.assertEqual(snap.count(text), 1, snap)
        self.assertIn(mem.PROFILE_HEAD, snap)
        self.assertEqual(mem.entries(self.store, self.ws, mem.PROFILE), saved)

    def test_profile_only_deduplicates_exact_selected_text(self):
        self.start([])
        cfg = self.e.cfg
        cfg.update({"memory": {"profile": True}})
        for target, text in (("workspace", "编号 AB"), ("user", "编号 BC"),
                             (mem.PROFILE, "编号 bc"), (mem.PROFILE, "编号 AB")):
            mem.add(self.store, cfg, self.ws, target, text, "review")
        snap = mem.snapshot(self.store, cfg, self.ws)
        self.assertEqual(snap.count("编号 AB"), 1)
        self.assertIn("编号 bc", snap)
        self.assertIn("编号 BC", snap)
        snap = mem.snapshot(self.store, cfg, None)
        self.assertIn("编号 AB", snap.partition(mem.PROFILE_HEAD)[2])


class LargeHistory(Case):
    def test_mode_and_recent_sessions_before_limit(self):
        e = self.env([])
        store, ws = e.rt.store, e.ws["id"]
        noise = store.add_session(ws, "其他模式", mode="hspace")["id"]
        first = store.add_session(ws, "上周", mode="cariai")["id"]
        last = store.add_session(ws, "本周", mode="cariai")["id"]
        with store.tx():
            for i in range(4012):
                sid = noise if i < 2002 else first if i < 2007 else last
                store._index(i, sid, ws, "user_message", {"text": "北区 采购汇总 第%d份" % i}, i)
        store.x("UPDATE sessions SET updated=10 WHERE id=?", (first,))
        store.x("UPDATE sessions SET updated=20 WHERE id=?", (last,))
        for query in ("采购汇总", "北区", "北区 采购汇总"):
            with patch.object(store, "q", wraps=store.q) as calls:
                rows = search(store, ws, query, mode="cariai")
            self.assertEqual([r["session_id"] for r in rows], [last, first])
            self.assertEqual([m["seq"] for m in rows[0]["matches"]], [4009, 4010, 4011])
            self.assertLessEqual(calls.call_count, 2)
