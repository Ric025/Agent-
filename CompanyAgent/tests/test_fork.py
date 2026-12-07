"""从某一句话分出新对话（版本 21）：Runtime.fork、POST /api/sessions/<id>/fork。两个内核都测。"""
from __future__ import annotations
import unittest

from helpers import Case, ApiCase, HAS_LG, LG_SKIP


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


SCRIPT = [call("list_dir", {"path": "."}), {"content": "第一轮的回答"},
          {"content": "第二轮的回答"},
          {"content": "分支里的回答"}]


def texts(messages):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
        out.append((m.get("role"), str(c or "")))
    return out


class ForkMixin:
    def make(self, script):
        raise NotImplementedError

    def two_turns(self):
        e = self.make(list(SCRIPT))
        e.write("a.txt", "x")
        sid = e.start("第一句：看看文件夹")
        self.assertTrue(e.wait_status(sid, "done", timeout=20), e.status(sid))
        e.rt.submit(sid, "第二句：再说点别的")
        self.assertTrue(e.wait_status(sid, "done", timeout=20) and len(e.events(sid, ("assistant_message",))) >= 3, e.status(sid))
        return e, sid

    def test_fork_last_and_resend(self):
        """重来一遍：从最后一句分出去，新对话里有第一轮、没有第二轮；原来的对话一个字不动。在新对话里重发，模型看到的是第一轮 + 这一句。"""
        e, sid = self.two_turns()
        before = [(x["type"], x["payload"]) for x in e.events(sid)]
        new, said = e.rt.fork(sid)
        self.assertEqual(said["text"], "第二句：再说点别的")
        self.assertEqual(new["title"].endswith("（分支）"), True)
        self.assertEqual((new["workspace_id"], new["mode"], new["meta"]["forked_from"]), (e.ws["id"], "cariai", sid))
        nid = new["id"]
        self.assertEqual([x["payload"]["text"] for x in e.events(nid, ("user_message",))], ["第一句：看看文件夹"])
        self.assertEqual([x["payload"].get("content") for x in e.events(nid, ("assistant_message",))][-1], "第一轮的回答")
        self.assertEqual(len(e.events(nid, ("tool_result",))), 1)
        self.assertNotIn("status", {x["type"] for x in e.events(nid)})
        self.assertEqual([(x["type"], x["payload"]) for x in e.events(sid)], before)        # 原来的对话没动
        n = len(e.mock.calls)
        e.rt.submit(nid, said["text"])
        self.assertTrue(e.wait_status(nid, "done", timeout=20), e.status(nid))
        self.assertEqual(e.events(nid, ("assistant_message",))[-1]["payload"]["content"], "分支里的回答")
        sent = texts(e.mock.calls[n])
        said_all = " | ".join(t for _, t in sent)
        self.assertIn("第一句：看看文件夹", said_all)
        self.assertIn("第一轮的回答", said_all)
        self.assertIn("第二句：再说点别的", said_all)
        self.assertNotIn("第二轮的回答", said_all)                                         # 分出去之后的东西不带过来
        self.assertEqual(sent[-1][0], "user")

    def test_fork_at_first(self):
        e, sid = self.two_turns()
        first = e.events(sid, ("user_message",))[0]
        new, said = e.rt.fork(sid, first["seq"])
        self.assertEqual(said["text"], "第一句：看看文件夹")
        self.assertEqual(e.events(new["id"]), [])                                          # 第一句之前什么都没有
        with self.assertRaises(KeyError):
            e.rt.fork(sid, 99999999)
        with self.assertRaises(KeyError):
            e.rt.fork("s_nope")


class Builtin(ForkMixin, Case):
    def make(self, script):
        return self.env(script, mode="full")

    def test_cut_mid_tool_and_summary(self):
        """被截在半路的调用补一条作废的结果；摘要里记的编号换成新对话里的编号。"""
        e = self.env([], mode="full")
        s = e.new_session()
        sid = s["id"] if isinstance(s, dict) else s
        rt = e.rt
        rt.emit(sid, "user_message", {"text": "早先说的"})
        a1 = rt.emit(sid, "assistant_message", {"content": "早先答的", "tool_calls": []})
        rt.emit(sid, "summary", {"text": "摘要：早先聊过一轮", "upto_seq": a1["seq"]})
        rt.emit(sid, "user_message", {"text": "后来说的"})
        rt.emit(sid, "assistant_message", {"content": "", "tool_calls": [{"id": "c9", "name": "list_dir", "arguments": {"path": "."}}]})
        cut = rt.emit(sid, "user_message", {"text": "插进来的一句"})
        rt.emit(sid, "tool_result", {"call_id": "c9", "tool": "list_dir", "ok": True, "content": "晚到的结果"})
        new, said = rt.fork(sid, cut["seq"])
        evs = e.events(new["id"])
        self.assertEqual(said["text"], "插进来的一句")
        res = [x["payload"] for x in evs if x["type"] == "tool_result"]
        self.assertEqual([(r["call_id"], r["ok"], r["content"]) for r in res], [("c9", False, rt.FORK_VOID)])
        summ = [x for x in evs if x["type"] == "summary"][0]
        new_a1 = [x for x in evs if x["type"] == "assistant_message"][0]
        self.assertEqual(summ["payload"]["upto_seq"], new_a1["seq"])
        from agent import context
        msgs = context.project(evs)
        self.assertEqual(context.validate_messages(msgs), [])
        self.assertIn("摘要：早先聊过一轮", msgs[0]["content"])
        self.assertNotIn("早先说的", str(msgs[1:]))


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LG(ForkMixin, Case):
    def make(self, script):
        return self.lg_env(script, mode="full")


class Api(ApiCase):
    def test_fork_api(self):
        self.e.mock.script = [{"content": "答一"}, {"content": "答二"}] if hasattr(self.e.mock, "script") else None
        sid = self.e.start("问题一")
        self.assertTrue(self.e.wait_status(sid, "done", timeout=15), self.e.status(sid))
        st, r = self.req("POST", "/api/sessions/%s/fork" % sid, {})
        self.assertEqual(st, 200, r)
        self.assertEqual((r["text"], r["resent"]), ("问题一", False))
        nid = r["session"]["id"]
        self.assertNotEqual(nid, sid)
        st, r = self.req("POST", "/api/sessions/%s/fork" % sid, {"resend": True})
        self.assertEqual((st, r["resent"]), (200, True))
        self.assertTrue(self.e.wait_status(r["session"]["id"], "done", timeout=15))
        self.assertEqual([x["payload"]["text"] for x in self.e.events(r["session"]["id"], ("user_message",))], ["问题一"])
        st, _ = self.req("POST", "/api/sessions/%s/fork" % sid, {"seq": "abc"})
        self.assertEqual(st, 400)
        st, _ = self.req("POST", "/api/sessions/%s/fork" % sid, {"seq": 123456789})
        self.assertEqual(st, 404)
        st, _ = self.req("POST", "/api/sessions/s_nope/fork", {})
        self.assertEqual(st, 404)


if __name__ == "__main__":
    unittest.main()
