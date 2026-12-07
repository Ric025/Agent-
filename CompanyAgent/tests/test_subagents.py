"""版本 26：子代理并行（照 Hermes 的 delegate_task(tasks=[…])）。spawn_agent 的 tasks 一次派几个，同时做，各自只带回结论。
两个内核各测一遍：过渡内核用线程池，新内核用 LangGraph 的 Send 扇出 + max_concurrency。"""
from __future__ import annotations
import json, threading, time, unittest
from helpers import Case, HAS_LG, LG_SKIP, wait_until


def text_of(content):
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return content or ""


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


class Brain:
    """假模型的脑子：主任务先派子代理，拿到结果后汇总；子任务按名字各等一会儿再答。记下同时在跑的最多有几个。"""

    def __init__(self, tasks, delay=0.4, fail=None, hang=None):
        self.tasks, self.delay, self.fail, self.hang = tasks, delay, fail, hang
        self.lock = threading.Lock()
        self.now, self.peak, self.sub_calls, self.spans = 0, 0, 0, {}
        self.release = threading.Event()

    def __call__(self, messages, tools):
        users = [text_of(m["content"]) for m in messages if m["role"] == "user"]
        first = users[0] if users else ""
        if first.startswith("子任务"):
            name = first[:4]
            with self.lock:
                self.now += 1
                self.sub_calls += 1
                self.peak = max(self.peak, self.now)
                self.spans[name] = [time.time(), None]
            try:
                if self.hang == name:
                    self.release.wait(10)
                else:
                    time.sleep(self.delay)
                if self.fail == name:
                    return {"error": "连不上"}
                return {"content": name + "的结论"}
            finally:
                with self.lock:
                    self.now -= 1
                    self.spans[name][1] = time.time()
        if any(m["role"] == "tool" for m in messages):
            return {"content": "汇总好了"}
        return tc(("spawn_agent", {"tasks": list(self.tasks)}))


TASKS = ["子任务甲：读第一份", "子任务乙：读第二份", "子任务丙：读第三份"]


class ParallelMixin:
    kernel = "builtin"

    def make(self, brain, **kw):
        kw.setdefault("subagents", {"max_parallel": 3, "max_tasks": 8})
        if self.kernel == "langgraph":
            return self.lg_env([brain] * 12, **kw)
        return self.env([brain] * 12, **kw)

    def result(self, e, sid):
        r = [x for x in e.events(sid, ("tool_result",)) if x["payload"].get("tool") == "spawn_agent"][-1]["payload"]
        return r, json.loads(r["content"]) if r.get("ok") else r["content"]

    def test_three_at_once(self):
        brain = Brain(TASKS, delay=0.5)
        e = self.make(brain)
        sid = e.new_session()
        t0 = time.time()
        e.rt.send_message(sid, "把三份材料分头读一下")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        took = time.time() - t0
        self.assertEqual(e.status(sid), "done")
        r, body = self.result(e, sid)
        self.assertTrue(r["ok"])
        self.assertEqual([x["task"] for x in body["reports"]], TASKS)                 # 顺序和派的时候一样
        self.assertEqual([x["status"] for x in body["reports"]], ["done"] * 3)
        self.assertEqual([x["report"] for x in body["reports"]], ["子任务甲的结论", "子任务乙的结论", "子任务丙的结论"])
        self.assertNotIn("note", body)
        self.assertEqual(brain.peak, 3)                                               # 三个同时在跑
        # 三段"在等模型"的时间互相重叠：最晚开始的那个，开始时最早结束的还没结束。
        # （原来比的是总共用了多久，Windows 构建机上磁盘慢，账本和检查点写得久，总时间说明不了问题）
        spans = [brain.spans[t[:4]] for t in TASKS]
        self.assertLess(max(s[0] for s in spans), min(s[1] for s in spans))
        self.assertLess(took, 25)
        subs = e.rt.store.q("SELECT id, kind, status FROM sessions WHERE parent_id=?", (sid,))
        self.assertEqual(sorted((s["kind"], s["status"]) for s in subs), [("sub", "done")] * 3)
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "汇总好了")

    def test_limit_two_at_a_time(self):
        brain = Brain(TASKS, delay=0.3)
        e = self.make(brain, subagents={"max_parallel": 2, "max_tasks": 8})
        sid = e.new_session()
        e.rt.send_message(sid, "分头读")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        _, body = self.result(e, sid)
        self.assertEqual([x["status"] for x in body["reports"]], ["done"] * 3)
        self.assertEqual(brain.peak, 2)                                               # 同时最多两个，第三个排着

    def test_one_fails_others_return(self):
        brain = Brain(TASKS, delay=0.2, fail="子任务乙")
        e = self.make(brain, budgets={"max_failures": 1})
        sid = e.new_session()
        e.rt.send_message(sid, "分头读")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        self.assertEqual(e.status(sid), "done")
        _, body = self.result(e, sid)
        self.assertEqual([x["status"] for x in body["reports"]], ["done", "failed", "done"])
        self.assertIn("没有得出结论", body["reports"][1]["report"])
        self.assertIn("3 个里有 1 个没有得出结论", body["note"])

    def test_too_many_is_an_error(self):
        brain = Brain(["子任务%d：读" % i for i in range(5)])
        e = self.make(brain, subagents={"max_parallel": 2, "max_tasks": 4})
        sid = e.new_session()
        e.rt.send_message(sid, "分头读")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        r, text = self.result(e, sid)
        self.assertFalse(r["ok"])
        self.assertIn("一次最多派 4 个子代理，这次写了 5 个", text)
        self.assertEqual(brain.sub_calls, 0)                                          # 一个也没派，不悄悄截掉
        self.assertEqual(e.rt.store.q("SELECT id FROM sessions WHERE parent_id=?", (sid,)), [])

    def test_cancel_stops_all(self):
        brain = Brain(TASKS, delay=0.2, hang="子任务丙")
        e = self.make(brain)
        sid = e.new_session()
        e.rt.send_message(sid, "分头读")
        self.assertTrue(wait_until(lambda: brain.sub_calls == 3, 10))
        e.rt.control(sid, "cancel")
        brain.release.set()
        self.assertTrue(e.rt.wait_idle(sid, 30))
        self.assertEqual(e.status(sid), "cancelled")
        subs = e.rt.store.q("SELECT status FROM sessions WHERE parent_id=?", (sid,))
        self.assertEqual(len(subs), 3)
        self.assertNotIn("running", [s["status"] for s in subs])

    def test_progress_pushed(self):
        brain = Brain(TASKS, delay=0.2)
        e = self.make(brain)
        q = e.rt.subscribe()
        sid = e.new_session()
        e.rt.send_message(sid, "分头读")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        seen = []
        while not q.empty():
            ev = q.get_nowait()
            if isinstance(ev, dict) and ev.get("type") == "tool_progress" and ev.get("session_id") == sid:
                seen.append(ev["payload"]["text"])
        e.rt.unsubscribe(q)
        self.assertTrue(seen)
        self.assertTrue(all(t.startswith("3 个助手：") for t in seen), seen)
        self.assertEqual(seen[-1], "3 个助手：3 个做完")
        self.assertEqual(e.events(sid, ("tool_progress",)), [])                       # 只推送，不落账

    def test_single_task_still_works(self):
        def brain(messages, tools):
            users = [text_of(m["content"]) for m in messages if m["role"] == "user"]
            if users and users[0].startswith("子任务"):
                return {"content": "一个的结论"}
            if any(m["role"] == "tool" for m in messages):
                return {"content": "好"}
            return tc(("spawn_agent", {"task": "子任务甲：读第一份"}))
        e = self.make(brain)
        sid = e.new_session()
        e.rt.send_message(sid, "读一下")
        self.assertTrue(e.rt.wait_idle(sid, 30))
        _, body = self.result(e, sid)
        self.assertEqual(body, {"report": "一个的结论"})


class BuiltinParallel(ParallelMixin, Case):
    kernel = "builtin"


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGParallel(ParallelMixin, Case):
    kernel = "langgraph"


if __name__ == "__main__":
    unittest.main()
