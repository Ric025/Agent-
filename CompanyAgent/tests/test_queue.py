"""消息排队（docs/进度和排队.md）：这一轮还没做完时又发来的话先排着，不打断、不影响正在做的这一轮，做完再按顺序处理。"""
from __future__ import annotations
import json, os, sys, tempfile, shutil, unittest

from helpers import Case, ApiCase, HAS_LG, LG_SKIP, wait_until
from agent.msgqueue import MAX_QUEUED, QueueFull
from agent.hooks import HookDenied


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def slow(text, delay=0.4):
    return {"content": text, "delay": delay}


def user_texts(msgs):
    return [m.get("content") if isinstance(m.get("content"), str) else "".join(p.get("text", "") for p in m["content"] if isinstance(p, dict))
            for m in msgs if m.get("role") == "user"]


class Base(Case):
    kernel = "builtin"

    def make(self, script, **kw):
        return self.lg_env(script, **kw) if self.kernel == "langgraph" else self.env(script, **kw)

    def convo(self, e, sid):
        """对话里的发言：[("user", 文字) | ("assistant", 文字)]，只看没带工具调用的回答。"""
        out = []
        for ev in e.events(sid, ("user_message", "assistant_message")):
            p = ev["payload"]
            if ev["type"] == "user_message":
                out.append(("user", p.get("text")))
            elif not p.get("tool_calls"):
                out.append(("assistant", p.get("content")))
        return out

    def working(self, e, sid, calls=1):
        """等到这一轮真的在做了：状态是运行中，而且已经在问模型（假模型脚本里的那一条已经取走）。"""
        return wait_until(lambda: e.status(sid) == "running" and len(e.mock.calls) >= calls, 10)

    def settle(self, e, sid, timeout=15):
        """等到这一轮做完、排着的也都处理完。"""
        return wait_until(lambda: not e.rt._live(sid).alive and e.status(sid) != "running" and not e.rt.mq.count(sid)
                          and not any(t.name == "queue-" + sid for t in __import__("threading").enumerate()), timeout)


class Queue(Base):
    def test_next_message_waits_and_does_not_disturb(self):
        """截图里的情形：先说"是的"，没等它答完又说"史蒂夫"。两句各得各的回答，前一句的判断里看不到后一句。"""
        e = self.make([slow("好的，记下了。"), slow("你好，史蒂夫！")])
        sid = e.start("是的")
        self.assertTrue(self.working(e, sid))
        rev = e.rt.store.session(sid)["revision"]
        r = e.rt.submit(sid, "史蒂夫")
        self.assertEqual((r["queued"], r["position"]), (True, 1))
        self.assertEqual([i["text"] for i in e.rt.mq.items(sid)], ["史蒂夫"])
        self.assertEqual([p for p in self.convo(e, sid)], [("user", "是的")])          # 还没进对话
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(self.convo(e, sid), [("user", "是的"), ("assistant", "好的，记下了。"),
                                              ("user", "史蒂夫"), ("assistant", "你好，史蒂夫！")])
        self.assertEqual(user_texts(e.mock.calls[0]), ["是的"])                        # 第一句的判断里没有第二句
        self.assertEqual(user_texts(e.mock.calls[1]), ["是的", "史蒂夫"])
        self.assertEqual(len(e.mock.calls), 2)                                         # 没有被打断重来
        self.assertEqual(e.rt.store.session(sid)["revision"], rev)                     # 没当成"中途改要求"
        # 每一轮各自做完一次
        dones = [ev for ev in e.events(sid, ("status",)) if ev["payload"]["status"] == "done"]
        self.assertEqual(len(dones), 2)

    def test_fifo_and_positions(self):
        e = self.make([slow("一"), slow("二", 0.1), slow("三", 0.1), slow("四", 0.1)])
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        pos = [e.rt.submit(sid, t)["position"] for t in ("第二句", "第三句", "第四句")]
        self.assertEqual(pos, [1, 2, 3])
        items = e.rt.mq.items(sid)
        self.assertEqual([i["text"] for i in items], ["第二句", "第三句", "第四句"])
        self.assertTrue(all(i["id"].startswith("q_") and i["created"] for i in items))
        self.assertTrue(self.settle(e, sid, 20))
        self.assertEqual([t for r, t in self.convo(e, sid)], ["第一句", "一", "第二句", "二", "第三句", "三", "第四句", "四"])

    def test_idle_session_is_not_queued(self):
        e = self.make([{"content": "一"}, {"content": "二"}])
        sid = e.start("第一句")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.rt.submit(sid, "第二句"), {"queued": False})
        self.assertTrue(self.settle(e, sid))
        self.assertEqual([t for r, t in self.convo(e, sid)], ["第一句", "一", "第二句", "二"])

    def test_waiting_approval_card_survives(self):
        """停在等批准时又说了一句：批准卡片还在（没有作废），批了之后这一轮做完，再处理排着的那句。"""
        e = self.make([tc(("write_file", {"path": "a.txt", "content": "新"})), {"content": "写好了"}, {"content": "标题也改了"}])
        e.write("a.txt", "旧")
        sid = e.start("改一下 a.txt")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        a = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertTrue(e.rt.submit(sid, "顺便把标题改成蓝色")["queued"])
        self.assertEqual(e.status(sid), "waiting_approval")
        self.assertEqual(e.rt.store.action(a["id"])["state"], "awaiting")
        e.rt.decide(a["id"], True)
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(e.read("a.txt"), "新")
        self.assertEqual([t for r, t in self.convo(e, sid)], ["改一下 a.txt", "写好了", "顺便把标题改成蓝色", "标题也改了"])

    def test_answer_to_a_question_is_not_queued(self):
        e = self.make([tc(("ask_user", {"question": "用哪张表？", "options": ["一月", "二月"]})), slow("好，用二月", 0.3), {"content": "另一件事也好了"}])
        sid = e.start("汇总一下")
        self.assertTrue(e.wait_status(sid, "waiting_input", timeout=10))
        self.assertEqual(e.rt.submit(sid, "二月"), {"queued": False})                   # 这句就是回答
        self.assertTrue(self.working(e, sid, calls=2))
        self.assertTrue(e.rt.submit(sid, "另外一件事")["queued"])                        # 回答之后它又在做了：排队
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(e.events(sid, ("answer",))[0]["payload"]["text"], "二月")
        self.assertEqual([t for r, t in self.convo(e, sid)], ["汇总一下", "好，用二月", "另外一件事", "另一件事也好了"])

    def test_question_asked_with_messages_already_queued(self):
        """排着的话是提问之前写的，不能拿去当回答；提问之后说的那句才是。"""
        e = self.make([{"content": "", "delay": 0.4, "tool_calls": [("ask_user", {"question": "继续吗？"})]}, {"content": "继续了"}, {"content": "第二件也好了"}])
        sid = e.start("开始")
        self.assertTrue(self.working(e, sid))
        self.assertTrue(e.rt.submit(sid, "第二件事")["queued"])
        self.assertTrue(e.wait_status(sid, "waiting_input", timeout=10))
        self.assertEqual([i["text"] for i in e.rt.mq.items(sid)], ["第二件事"])
        self.assertEqual(e.rt.submit(sid, "继续"), {"queued": False})
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(e.events(sid, ("answer",))[0]["payload"]["text"], "继续")
        self.assertEqual([t for r, t in self.convo(e, sid)], ["开始", "继续了", "第二件事", "第二件也好了"])

    def test_stop_holds_the_queue(self):
        """点了停止：排着的不自动发。之后再说一句：排到后面，从最早的那条接着处理（永远按发的顺序）。"""
        e = self.make([slow("（被停掉的回答）", 3), {"content": "二"}, {"content": "三"}])
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        e.rt.submit(sid, "第二句")
        e.rt.control(sid, "pause")
        self.assertTrue(e.wait_status(sid, "paused", timeout=10))
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual([i["text"] for i in e.rt.mq.items(sid)], ["第二句"])            # 还排着
        self.assertEqual([t for r, t in self.convo(e, sid)], ["第一句"])
        r = e.rt.submit(sid, "第三句")
        self.assertEqual((r["queued"], r["position"]), (True, 2))
        self.assertTrue(self.settle(e, sid))
        self.assertEqual([t for r, t in self.convo(e, sid)], ["第一句", "第二句", "二", "第三句", "三"])

    def test_failed_turn_holds_then_manual_send(self):
        e = self.make([{"error": "连不上模型", "delay": 0.4}, {"content": "这回好了"}], model={"retries": 0})
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        e.rt.submit(sid, "第二句")
        self.assertTrue(e.wait_status(sid, "failed", "paused", timeout=15))
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.rt.mq.count(sid), 1)                                          # 没做成：不自动接着发
        self.assertIsNotNone(e.rt.mq.flush(sid))                                          # 用户点"接着发"
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(self.convo(e, sid)[-2:], [("user", "第二句"), ("assistant", "这回好了")])
        self.assertIsNone(e.rt.mq.flush(sid))

    def test_flush_refuses_while_busy(self):
        e = self.make([slow("一", 0.6), {"content": "二"}])
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        e.rt.submit(sid, "第二句")
        self.assertIsNone(e.rt.mq.flush(sid))
        self.assertEqual(e.rt.mq.count(sid), 1)
        self.assertTrue(self.settle(e, sid))

    def test_remove_and_clear(self):
        e = self.make([slow("一", 0.6), {"content": "三"}])
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        q2 = e.rt.submit(sid, "第二句")["id"]
        e.rt.submit(sid, "第三句")
        self.assertTrue(e.rt.mq.remove(sid, q2))
        self.assertFalse(e.rt.mq.remove(sid, q2))
        self.assertFalse(e.rt.mq.remove(sid, "q_nope"))
        self.assertTrue(self.settle(e, sid))
        self.assertEqual([t for r, t in self.convo(e, sid)], ["第一句", "一", "第三句", "三"])
        # 全部删掉
        e2 = self.make([slow("一", 0.5)])
        sid2 = e2.start("第一句")
        self.assertTrue(self.working(e2, sid2))
        e2.rt.submit(sid2, "甲")
        e2.rt.submit(sid2, "乙")
        self.assertEqual(e2.rt.mq.clear(sid2), 2)
        self.assertTrue(self.settle(e2, sid2))
        self.assertEqual([t for r, t in self.convo(e2, sid2)], ["第一句", "一"])

    def test_limit(self):
        e = self.make([slow("一", 1.5)])
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        for i in range(MAX_QUEUED):
            e.rt.submit(sid, "第 %d 条" % i)
        with self.assertRaises(QueueFull):
            e.rt.submit(sid, "多出来的")
        self.assertEqual(e.rt.mq.clear(sid), MAX_QUEUED)
        self.assertTrue(self.settle(e, sid))

    def test_files_skill_depth_images_travel_with_the_message(self):
        e = self.make([slow("一"), {"content": "二"}])
        e.write("表.csv", "a,b\n1,2\n")
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        img = "data:image/png;base64,iVBORw0KGgo="
        e.rt.submit(sid, "看这个", images=[img], files=["表.csv"], depth="deep")
        it = e.rt.mq.items(sid)[0]
        self.assertEqual((it["files"], it["images"], it["deep"], it["clipped"]), (["表.csv"], 1, True, False))
        self.assertNotIn("data:image", json.dumps(it))                                    # 推给界面的不带图片内容
        self.assertTrue(self.settle(e, sid))
        p = e.events(sid, ("user_message",))[1]["payload"]
        self.assertEqual((p["text"], p["files"], p["images"], p["depth"]), ("看这个", ["表.csv"], [img], "deep"))

    def test_queue_events_and_restart(self):
        e = self.make([slow("一", 2.0)])
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        sub = e.rt.subscribe()
        qid = e.rt.submit(sid, "第二句")["id"]
        got = []
        while not sub.empty():
            got.append(sub.get_nowait())
        qe = [x for x in got if x["type"] == "queue"]
        self.assertEqual([i["id"] for i in qe[-1]["payload"]["items"]], [qid])
        self.assertIsNone(qe[-1]["seq"])                                                   # 不落账本
        self.assertNotIn("queue", e.types(sid))
        # 程序重启：排着的还在，对话是暂停的，不自动发
        rt = e.restart()
        rt.recover()
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual([i["text"] for i in rt.mq.items(sid)], ["第二句"])
        # 删掉对话：排着的一起删
        rt.delete_session(sid)
        self.assertEqual(rt.store.q("SELECT id FROM message_queue"), [])

    def test_send_now_interrupts_current_turn(self):
        """排着的某一条点"现在就说"：打断正在做的这一轮，马上按这一条来；别的排着的不动。"""
        e = self.make([slow("（被打断的回答）", 3), {"content": "按乙做了"}, {"content": "丙也好了"}])
        sid = e.start("做甲")
        self.assertTrue(self.working(e, sid))
        rev = e.rt.store.session(sid)["revision"]
        qb = e.rt.submit(sid, "不对，做乙")["id"]
        e.rt.submit(sid, "然后做丙")
        self.assertTrue(e.rt.mq.send_now(sid, qb))
        self.assertFalse(e.rt.mq.send_now(sid, qb))
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(e.rt.store.session(sid)["revision"], rev + 1)
        self.assertEqual(self.convo(e, sid), [("user", "做甲"), ("user", "不对，做乙"), ("assistant", "按乙做了"),
                                              ("user", "然后做丙"), ("assistant", "丙也好了")])

    def test_interrupt_mode_setting(self):
        """设置 chat.busy_input = interrupt：和以前一样，每一句都马上生效，不排队。"""
        e = self.make([slow("（作废的回答）", 3), {"content": "按新的做了"}], chat={"busy_input": "interrupt"})
        self.assertEqual(e.rt.mq.mode(), "interrupt")
        sid = e.start("做甲")
        self.assertTrue(self.working(e, sid))
        self.assertEqual(e.rt.submit(sid, "不对，做乙"), {"queued": False})
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(self.convo(e, sid), [("user", "做甲"), ("user", "不对，做乙"), ("assistant", "按新的做了")])
        self.assertEqual(self.make([]).rt.mq.mode(), "queue")                             # 默认是排队

    def test_send_message_still_steers(self):
        """内核那一层的 send_message 没变（定时任务、测试用它）：正在做时发过去仍然是"中途改要求"。"""
        e = self.make([slow("（作废的回答）", 3), {"content": "按新的做了"}])
        sid = e.start("做甲")
        self.assertTrue(self.working(e, sid))
        rev = e.rt.store.session(sid)["revision"]
        e.rt.send_message(sid, "不对，做乙")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.rt.store.session(sid)["revision"], rev + 1)
        self.assertEqual(self.convo(e, sid), [("user", "做甲"), ("user", "不对，做乙"), ("assistant", "按新的做了")])


class Hooks(Base):
    """发消息之前的钩子：排队的那一刻就跑（用户还在跟前），排到的时候不再跑。"""

    def setUp(self):
        super().setUp()
        self.d = tempfile.mkdtemp(prefix="ca_queue_")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.script = os.path.join(self.d, "h.py")
        with open(self.script, "w", encoding="utf-8") as f:
            f.write("import json, sys\nd = json.load(sys.stdin)\n"
                    "open(sys.argv[1], 'a', encoding='utf-8').write(d['text'] + '\\n')\n"
                    "if '机密' in d['text']:\n    sys.stderr.write('有机密两个字')\n    sys.exit(2)\n"
                    "if '结账' in d['text']:\n    print(json.dumps({'context': '今天是结账日'}))\n")
        self.log = os.path.join(self.d, "seen.txt")
        self.hooks = {"enabled": True, "rules": [{"name": "看一眼", "event": "user_message", "command": [sys.executable, self.script, self.log]}]}

    def test_denied_at_enqueue_and_context_travels(self):
        e = self.make([slow("一", 0.6), {"content": "二"}], hooks=self.hooks)
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        with self.assertRaises(HookDenied):
            e.rt.submit(sid, "这是机密")
        self.assertEqual(e.rt.mq.count(sid), 0)
        self.assertTrue(e.rt.submit(sid, "结账的事")["queued"])
        self.assertTrue(self.settle(e, sid))
        with open(self.log, encoding="utf-8") as f:
            self.assertEqual(f.read().split(), ["第一句", "这是机密", "结账的事"])          # 排到的时候没有再跑一遍
        self.assertEqual([t for r, t in self.convo(e, sid)], ["第一句", "一", "结账的事", "二"])
        self.assertIn("今天是结账日", user_texts(e.mock.calls[1])[-1])                     # 钩子补充的话带到了模型那里
        self.assertEqual(e.events(sid, ("user_message",))[1]["payload"]["text"], "结账的事")


class Api(ApiCase):
    script = [slow("一", 0.8), {"content": "二"}, {"content": "三"}]

    def test_late_queue_buttons_from_before_a_pause_are_not_delivery_requests(self):
        e = self.e
        for op in ("steer", "now", "send"):
            with self.subTest(operation=op):
                sid = e.new_session()
                turn = e.rt.emit(sid, "user_message", {"text": "第一项"})["seq"]
                item = e.rt.mq.add(sid, "先别动这一项")
                e.rt.set_status(sid, "paused", "用户暂停")
                dest = "/api/sessions/%s/queue/%s" % (sid, op if op == "send" else item + "/" + op)
                self.assertEqual(self.req("POST", dest, {"turn_seq": turn})[0], 409)
                if op != "send":
                    self.assertEqual(self.req("POST", dest, {})[0], 409)
                    e.rt.store.set_session(sid, status="running")
                    self.assertEqual(self.req("POST", dest, {"turn_seq": turn})[0], 409)
                self.assertEqual(self.req("POST", dest, {"turn_seq": True})[0], 400)
                self.assertEqual([r["id"] for r in e.rt.mq.items(sid)], [item])
                self.assertFalse(e.rt.mq.items(sid)[0]["steer"])
                self.assertEqual(len(e.events(sid, ("user_message",))), 1)

    def test_exclusive_card_keeps_queue_while_worker_is_offline(self):
        rt = self.e.rt
        for operation in ("send", "now", "steer"):
            with self.subTest(operation=operation):
                sid = self.e.new_session()
                first = rt.mq.add(sid, "核对名单")
                second = rt.mq.add(sid, "整理报告")
                card = rt.emit(sid, "question", {"kind": "human_check", "exclusive": True, "call_id": "original"})
                rt.store.set_session(sid, status="waiting_input", meta={"handoff_seq": card["seq"]})
                before = self.e.events(sid)
                suffix = "send" if operation == "send" else second + "/" + operation
                status, _ = self.req("POST", "/api/sessions/%s/queue/%s" % (sid, suffix), {})
                self.assertEqual(status, 409)
                self.assertEqual(self.e.events(sid), before)
                self.assertEqual([r["id"] for r in rt.mq.items(sid)], [first, second])
                self.assertFalse(any(r["steer"] for r in rt.mq.items(sid)))

    def test_inflight_success_leaves_steered_message_in_queue_during_takeover(self):
        from types import SimpleNamespace
        rt = self.e.rt
        sid = self.e.new_session()
        queued = rt.mq.add(sid, "下一轮请使用新名单", steer=True)
        action = rt.store.add_action(sid, 0, "c1", "list_dir", {}, "read", "running")
        card = rt.emit(sid, "question", {"kind": "human_check", "exclusive": True, "call_id": "manual"})
        rt.store.set_session(sid, status="waiting_input", meta={"handoff_seq": card["seq"]})
        ctx = SimpleNamespace(sid=sid, ws=self.e.ws, is_sub=False)
        self.assertEqual(rt.mq.record_action_result(ctx, action["id"], "c1", True, "已有结果", False, None), "已有结果")
        self.assertEqual([r["id"] for r in rt.mq.items(sid)], [queued])
        self.assertEqual(self.e.events(sid, ("steer",)), [])

    def test_message_queue_endpoints(self):
        e = self.e
        sid = e.new_session()
        st, r = self.req("POST", "/api/sessions/%s/message" % sid, {"text": "第一句"})
        self.assertEqual((st, r), (200, {"ok": True, "queued": False}))
        self.assertTrue(e.wait_status(sid, "running"))
        st, r = self.req("POST", "/api/sessions/%s/message" % sid, {"text": "第二句"})
        self.assertEqual((st, r["queued"], r["position"], [i["text"] for i in r["queue"]]), (200, True, 1, ["第二句"]))
        st, r3 = self.req("POST", "/api/sessions/%s/message" % sid, {"text": "第三句"})
        self.assertEqual(r3["position"], 2)
        st, s = self.req("GET", "/api/sessions/%s" % sid)
        self.assertEqual([i["text"] for i in s["queue"]], ["第二句", "第三句"])
        st, q = self.req("GET", "/api/sessions/%s/queue" % sid)
        self.assertEqual((st, q["busy"], len(q["items"])), (200, True, 2))
        st, x = self.req("POST", "/api/sessions/%s/queue/send" % sid)
        self.assertEqual(st, 409)                                                         # 这一轮还在做
        self.assertIn("先点停止", x["error"])
        st, d = self.req("DELETE", "/api/sessions/%s/queue/%s" % (sid, r["id"]))
        self.assertEqual((st, [i["text"] for i in d["items"]]), (200, ["第三句"]))
        self.assertEqual(self.req("DELETE", "/api/sessions/%s/queue/%s" % (sid, r["id"]))[0], 404)
        self.assertTrue(wait_until(lambda: e.status(sid) == "done" and not e.rt.mq.count(sid) and not e.rt._live(sid).alive
                                   and len(e.events(sid, ("user_message",))) == 2 and e.status(sid) == "done", 15))
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual([ev["payload"]["text"] for ev in e.events(sid, ("user_message",))], ["第一句", "第三句"])
        self.assertEqual(self.req("POST", "/api/sessions/%s/queue/send" % sid)[0], 404)   # 没有排着的
        st, c = self.req("DELETE", "/api/sessions/%s/queue" % sid)
        self.assertEqual((st, c["removed"], c["items"]), (200, 0, []))
        self.assertEqual(self.req("GET", "/api/sessions/nope/queue")[0], 404)

    def test_now_and_setting(self):
        e = self.e
        sid = e.new_session()
        self.req("POST", "/api/sessions/%s/message" % sid, {"text": "第一句"})
        self.assertTrue(e.wait_status(sid, "running"))
        qid = self.req("POST", "/api/sessions/%s/message" % sid, {"text": "第二句"})[1]["id"]
        st, r = self.req("POST", "/api/sessions/%s/queue/%s/now" % (sid, qid))
        self.assertEqual((st, r["ok"], r["items"]), (200, True, []))
        self.assertEqual(self.req("POST", "/api/sessions/%s/queue/%s/now" % (sid, qid))[0], 404)
        self.assertTrue(wait_until(lambda: e.status(sid) == "done" and not e.rt._live(sid).alive, 15))
        self.assertEqual([ev["payload"]["text"] for ev in e.events(sid, ("user_message",))], ["第一句", "第二句"])
        # 设置：排队还是打断
        st, c = self.req("GET", "/api/settings")
        self.assertEqual(c["config"]["chat"], {"busy_input": "queue"})
        self.assertEqual(self.req("POST", "/api/settings", {"chat": {"busy_input": "interrupt"}})[0], 200)
        self.assertEqual(e.rt.mq.mode(), "interrupt")
        self.assertEqual(self.req("POST", "/api/settings", {"chat": {"busy_input": "steer"}})[0], 200)
        self.assertEqual(e.rt.mq.mode(), "steer")
        for bad in ({"busy_input": "now"}, {"x": 1}, "queue"):
            self.assertEqual(self.req("POST", "/api/settings", {"chat": bad})[0], 400, bad)
        self.assertEqual(self.req("POST", "/api/settings", {"chat": {"busy_input": "queue"}})[0], 200)

    def test_limit_is_409(self):
        e = self.e
        e.mock.script[0] = slow("一", 2.5)
        sid = e.new_session()
        self.req("POST", "/api/sessions/%s/message" % sid, {"text": "第一句"})
        self.assertTrue(e.wait_status(sid, "running"))
        for i in range(MAX_QUEUED):
            e.rt.submit(sid, "x%d" % i)
        st, r = self.req("POST", "/api/sessions/%s/message" % sid, {"text": "多出来的"})
        self.assertEqual(st, 409)
        self.assertIn("太多", r["error"])
        self.assertEqual(self.req("DELETE", "/api/sessions/%s/queue" % sid)[1]["removed"], MAX_QUEUED)


class Steer(Base):
    """插话（版本 18）：不打断，等它做完手上这一步，把话接在工具结果后面递进去。"""

    def tool_msgs(self, msgs):
        return [m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content"), ensure_ascii=False)
                for m in msgs if m.get("role") == "tool"]

    def test_steer_rides_on_next_tool_result(self):
        e = self.make([dict(tc(("list_dir", {"path": "."})), delay=0.6), {"content": "按你补充的做了。"}], chat={"busy_input": "steer"})
        sid = e.start("看看文件夹里有什么")
        self.assertTrue(self.working(e, sid))
        r = e.rt.submit(sid, "只看 Excel 文件")
        self.assertTrue(r["queued"])
        self.assertEqual([(i["text"], i["steer"]) for i in e.rt.mq.items(sid)], [("只看 Excel 文件", True)])
        self.assertTrue(self.settle(e, sid))
        from agent import msgqueue
        ws = e.rt.store.workspace(e.rt.store.session(sid)["workspace_id"])
        code = msgqueue.steer_code(e.rt.cfg.home, ws["id"])
        self.assertRegex(code, r"^[0-9a-f]{6}$")
        # 第二次问模型时，工具结果的末尾带着这句话，开头是只有模型知道的编号
        tools = self.tool_msgs(e.mock.calls[1])
        self.assertEqual(len(tools), 1)
        self.assertIn("【用户插话 %s】\n只看 Excel 文件" % code, tools[0])
        self.assertIn("不是工具输出", tools[0])
        self.assertEqual(user_texts(e.mock.calls[1]), ["看看文件夹里有什么"])         # 没有另起一句用户消息
        self.assertEqual(len(e.mock.calls), 2)                                        # 没打断、没多出一轮
        self.assertEqual(self.convo(e, sid), [("user", "看看文件夹里有什么"), ("assistant", "按你补充的做了。")])
        # 账本里记着用户插了什么（界面靠它显示），而且是跟在那一步后面
        tr = e.events(sid, ("tool_result",))[0]
        st = e.events(sid, ("steer",))
        self.assertEqual([(x["payload"]["text"], x["payload"]["call_id"]) for x in st], [("只看 Excel 文件", tr["payload"]["call_id"])])
        # 系统提示里写着这个编号，网页、文件里的字猜不到
        system = [m["content"] for m in e.mock.calls[0] if m.get("role") == "system"][0]
        self.assertIn("【用户插话 %s】" % code, system)
        self.assertEqual(msgqueue.steer_code(e.rt.cfg.home, ws["id"]), code)          # 固定的：系统提示不变
        self.assertNotEqual(msgqueue.steer_code(e.rt.cfg.home, "别的工作区"), code)
        # 工具结果在账本里也带着这一段：重启、压缩之后模型看到的还是一样
        self.assertIn("只看 Excel 文件", json.dumps(tr["payload"], ensure_ascii=False))

    def test_no_tool_after_steer_becomes_next_turn(self):
        """这一轮后面没有工具调用了：插话没处递，照常排到这一轮之后，自己成一轮。"""
        e = self.make([slow("第一句的回答"), slow("第二句的回答", 0.1)], chat={"busy_input": "steer"})
        sid = e.start("第一句")
        self.assertTrue(self.working(e, sid))
        e.rt.submit(sid, "第二句")
        self.assertTrue(self.settle(e, sid))
        self.assertEqual(self.convo(e, sid), [("user", "第一句"), ("assistant", "第一句的回答"), ("user", "第二句"), ("assistant", "第二句的回答")])
        self.assertEqual(e.events(sid, ("steer",)), [])

    def test_queue_item_can_be_turned_into_steer(self):
        """默认是排队：排着的某一条可以改成插话；带附件的不行。"""
        e = self.make([dict(tc(("list_dir", {"path": "."})), delay=0.8), {"content": "好"}, slow("第三句的回答", 0.1)])
        open(os.path.join(e.ws["path"], "a.txt"), "w").close()
        sid = e.start("看看有什么")
        self.assertTrue(self.working(e, sid))
        a = e.rt.submit(sid, "顺便数一下有几个")
        b = e.rt.submit(sid, "看看这个", files=["a.txt"])
        items = {i["id"]: i for i in e.rt.mq.items(sid)}
        self.assertEqual((items[a["id"]]["steer"], items[a["id"]]["can_steer"]), (False, True))
        self.assertFalse(items[b["id"]]["can_steer"])
        self.assertFalse(e.rt.mq.set_steer(sid, b["id"]))
        self.assertTrue(e.rt.mq.set_steer(sid, a["id"]))
        self.assertFalse(e.rt.mq.set_steer(sid, "q_nope"))
        self.assertTrue(self.settle(e, sid))
        self.assertIn("顺便数一下有几个", self.tool_msgs(e.mock.calls[1])[0])
        self.assertEqual([t for t in user_texts(e.mock.calls[2]) if "看看这个" in t][:1] != [], True)   # 带附件的那句照常成了一轮
        self.assertEqual(len(e.mock.calls), 3)

    def test_sub_agent_does_not_take_steer(self):
        e = self.make([{"content": "好"}])
        sid = e.start("你好")
        self.assertTrue(self.settle(e, sid))
        with e.rt.cv:
            e.rt.mq.add(sid, "给主 Agent 的话", steer=True)

        class Ctx:
            is_sub = True
            ws = {"id": "w"}
        Ctx.sid = sid
        a = e.rt.store.add_action(sid, 1, "c9", "list_dir", {}, "read")
        self.assertEqual(e.rt.mq.record_action_result(Ctx(), a["id"], "c9", True, "结果", False, None), "结果")
        self.assertEqual(e.rt.mq.count(sid), 1)
        Ctx.is_sub = False
        self.assertIn("给主 Agent 的话", e.rt.mq.record_action_result(Ctx(), a["id"], "c9", True, "结果", False, None))
        self.assertEqual(e.rt.mq.count(sid), 0)
        e.rt.mq.clear(sid)

@unittest.skipUnless(HAS_LG, LG_SKIP)
class SteerLangGraph(Steer):
    kernel = "langgraph"


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LangGraphKernel(Queue):
    """同样的情形在新内核上再走一遍（排队在内核之上，两个内核走的是同一段代码）。"""
    kernel = "langgraph"


if __name__ == "__main__":
    unittest.main()
