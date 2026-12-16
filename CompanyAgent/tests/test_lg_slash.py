"""新内核：点名技能、手动整理、对话状态（docs/指令和主题.md 1.3）。没装包时跳过。"""
from __future__ import annotations
import unittest
from helpers import Case, HAS_LG, LG_SKIP, wait_until
from agent import context
from agent.context import COMPRESS_PROMPT, SUMMARY_PREFIX

NOTE = "（用户点名要用技能「slides」：先用 skill_load 读它的说明，再照着做。）"


def text_of(content):
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return content or ""


def is_compress(messages):
    return bool(messages) and messages[0].get("role") == "system" and str(messages[0].get("content") or "").startswith(COMPRESS_PROMPT)


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def capture(seen, reply):
    def fn(messages, tools):
        seen.append(messages)
        return {"content": reply}
    return fn


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGSkill(Case):
    def test_human_from_event(self):
        from agent.lg import models
        self.assertEqual(models.human_from_event({"text": "做 5 页", "skill": "slides"}).content, "做 5 页\n" + NOTE)
        self.assertEqual(models.human_from_event({"text": "", "skill": "slides"}).content, NOTE)

    def test_skill_message(self):
        seen = []
        e = self.lg_env([capture(seen, "好"), capture(seen, "好")])
        sid = e.new_session()
        e.rt.send_message(sid, "做 5 页", skill="slides")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        users = [text_of(m["content"]) for m in seen[0] if m["role"] == "user"]
        self.assertEqual(users[-1], "做 5 页\n" + NOTE)
        e.rt.send_message(sid, "", skill="slides")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        users = [text_of(m["content"]) for m in seen[1] if m["role"] == "user"]
        self.assertEqual(users[-1], NOTE)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGCompact(Case):
    def test_compact_resets_checkpoint(self):
        seen = []
        e = self.lg_env([capture(seen, "第一轮回答：" + "季度数据。" * 40), capture(seen, "第二轮回答")])
        sid = e.new_session()
        e.rt.send_message(sid, "第一件事：" + "说明。" * 40)
        self.assertTrue(e.rt.wait_idle(sid, 20))
        e.rt.send_message(sid, "第二件事")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        saver = e.rt.lg.saver()
        self.assertIsNotNone(saver.get_tuple({"configurable": {"thread_id": sid}}))
        e.mock.script[:] = [capture(seen, "摘要：第一件事做完了。"), capture(seen, "第三轮回答")]
        r = e.rt.compact(sid, "保留金额")
        self.assertEqual(r, {"ok": True, "started": True})
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertTrue(is_compress(seen[2]))
        self.assertIn("用户特别要求保留：保留金额", seen[2][0]["content"])
        done = [x["payload"] for x in e.events(sid, ("compact",))]
        self.assertEqual([(d["state"], d["compacted"]) for d in done], [("done", True)])
        self.assertGreater(done[0]["before"], done[0]["after"])
        p = e.events(sid, ("summary",))[-1]["payload"]
        # 版本 26（照 Codex）：整段都压——摘要 + 最后一次答复的原文 + 最近几句用户原话
        self.assertTrue(p["text"].startswith("摘要：第一件事做完了。"))
        self.assertIn(context.ANSWER_HEAD + "\n第二轮回答", p["text"])
        self.assertTrue(p["text"].rstrip().endswith("- 第二件事"))
        self.assertTrue(p["manual"])
        # 检查点已经作废，下次运行从账本重新装载：第一条是摘要，压掉的助手原文不在
        self.assertIsNone(saver.get_tuple({"configurable": {"thread_id": sid}}))
        e.rt.send_message(sid, "第三件事")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        users = [text_of(m["content"]) for m in seen[3] if m["role"] == "user"]
        self.assertTrue(users[0].startswith(SUMMARY_PREFIX + "摘要：第一件事"))
        joined = "\n".join(users)
        self.assertIn("第二件事", joined)
        self.assertIn("第三件事", joined)
        self.assertEqual([m["role"] for m in seen[3] if m["role"] == "assistant"], [])
        self.assertNotIn("季度数据。季度数据。", str(seen[3]))

    def test_queued_while_running(self):
        # 版本 26：运行中打 /compact——官方压缩中间件在下一次问模型之前整理（不看装没装满），只留手上这一步
        import threading, time
        seen, gate = [], threading.Event()

        def slow(messages, tools):
            seen.append(messages)
            gate.wait(5)
            return tc(("list_dir", {"path": "."}))
        e = self.lg_env([slow, capture(seen, "摘要：在看文件夹。"), capture(seen, "看完了")])
        sid = e.new_session()
        e.rt.send_message(sid, "看看文件夹里有什么")
        self.assertTrue(wait_until(lambda: len(seen) == 1, 10))
        self.assertEqual(e.rt.compact(sid, "文件名"), {"ok": True, "queued": True})
        self.assertTrue(e.rt.session_status(sid)["compact_queued"])
        gate.set()
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[1][0]["role"], "user")                       # 官方中间件把压缩提示当一条用户消息发
        self.assertTrue(text_of(seen[1][0]["content"]).startswith(COMPRESS_PROMPT))
        self.assertIn("用户特别要求保留：文件名", text_of(seen[1][0]["content"]))
        p = e.events(sid, ("summary",))[0]["payload"]
        self.assertTrue(p["manual"])
        self.assertIn(context.PIN_HEAD + "看看文件夹里有什么", p["text"])
        roles = [m["role"] for m in seen[2] if m["role"] != "system"]
        self.assertEqual(roles, ["user", "assistant", "tool"])             # 摘要 + 手上这一步
        done = [d["payload"] for d in e.events(sid, ("compact",))]
        self.assertEqual([(d["state"], d["compacted"]) for d in done], [("done", True)])
        self.assertFalse(e.rt.session_status(sid)["compact_queued"])

    def test_nothing_to_compact(self):
        e = self.lg_env([])
        sid = e.new_session()
        self.assertEqual(e.rt.compact(sid), {"ok": True, "compacted": False})

    def test_status(self):
        e = self.lg_env([{"content": "好"}])
        sid = e.start("你好")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        st = e.rt.session_status(sid)
        self.assertEqual(st["kernel"], "langgraph")
        self.assertGreater(st["context"]["used"], 100)
        self.assertEqual(st["steps"], 0)


if __name__ == "__main__":
    unittest.main()
