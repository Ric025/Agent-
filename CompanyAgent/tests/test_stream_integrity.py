"""真实 HTTP 流结束前掉线或达到输出上限时，即使 JSON 合法，也不提交该轮工具。"""
import json
import threading
import unittest
from pathlib import Path

from fake_openai import FakeOpenAI
from helpers import HAS_LG, LG_SKIP, wait_until
from test_capability import RealEnv


class StreamIntegrity(unittest.TestCase):
    kernel = "builtin"

    def setUp(self):
        service = self.service = FakeOpenAI("本机测试", model="DeepSeek-V4.1-Flash-1017", max_len=1048576)
        self.addCleanup(service.close)
        self.e = RealEnv([service.endpoint()], kernel=self.kernel, model={"timeout": 8, "retries": 0})
        self.addCleanup(self.e.close)
        self.sid = self.e.session()
        self.rt, self.store = self.e.rt, self.e.rt.store

    def answer(self, fn):
        original = self.service.answer
        self.service.answer = lambda req: (200, fn(req)) if req.get("stream") else original(req)

    def replies(self):
        return [r["payload"]["content"] for r in self.store.events(self.sid, types=("assistant_message",))
                if not r["payload"].get("tool_calls")]

    def test_eof_before_finish_keeps_the_task_and_queue(self):
        ready, release = threading.Event(), threading.Event()
        def cut(req):
            ready.set()
            release.wait(10)
            return {"content": "已全部完成。半截回复", "_finish": None, "_done": False}
        self.answer(cut)
        self.rt.submit(self.sid, "概括项目进度")
        try:
            self.assertTrue(ready.wait(12))
            for msg in ("后续甲", "后续乙"):
                self.assertTrue(self.rt.submit(self.sid, msg)["queued"])
        finally:
            release.set()
        self.assertTrue(self.rt.wait_idle(self.sid, 20))
        self.assertEqual(self.store.session(self.sid)["status"], "paused")
        self.assertEqual(self.rt.mq.count(self.sid), 2)
        self.assertFalse(self.replies())
        fresh = iter(["进度摘要", "收到甲", "收到乙"])
        self.answer(lambda req: {"content": next(fresh)})
        self.rt.control(self.sid, "resume")
        # 下一条只在上个任务线程退出后交付，不能把两轮之间的瞬时空闲当成队列已处理。
        self.assertTrue(wait_until(lambda: self.rt.mq.count(self.sid) == 0 and len(self.replies()) == 3, 20))
        self.assertTrue(self.rt.wait_idle(self.sid, 20))
        self.assertEqual(self.store.session(self.sid)["status"], "done")
        self.assertEqual(self.rt.mq.count(self.sid), 0)
        self.assertEqual(self.replies(), ["进度摘要", "收到甲", "收到乙"])

    def _retry_after_tool(self, partial, *, seconds=8, fail_forever=False, queue=False):
        """HTTP 200 也可能只有 [DONE] 或半截数据。重连只能重发尚未提交的那一次推理。"""
        self.e.cfg.data["budgets"]["reconnect_seconds"] = seconds
        Path(self.e.root, "编号.txt").write_text("单号 317861", encoding="utf-8")
        recovered, emit = [], self.rt.emit

        def observe(sid, etype, payload, *args, **kwargs):
            if sid == self.sid and etype == "assistant_delta" and "317861" in payload["text"]:
                recovered.append(payload["base"])
            return emit(sid, etype, payload, *args, **kwargs)

        self.rt.emit = observe
        self.addCleanup(setattr, self.rt, "emit", emit)
        started, release = threading.Event(), threading.Event()
        calls = []

        def reply(req):
            last = req["messages"][-1]
            if last.get("content") in ("后续甲", "后续乙"):
                return {"content": "收到" + last["content"][-1]}
            if last["role"] != "tool":
                return {"_finish": "tool_calls", "tool_calls": [{"id": "open", "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": "编号.txt"})}}]}
            calls.append((last["tool_call_id"], last["content"]))
            if len(calls) == 1 or fail_forever:
                started.set()
                if queue:
                    release.wait(10)
                return partial
            return {"content": "已核实 317861"}

        self.answer(reply)
        self.rt.submit(self.sid, "核对编号.txt 的单号")
        try:
            self.assertTrue(started.wait(12))
            if queue:
                for msg in ("后续甲", "后续乙"):
                    self.assertTrue(self.rt.submit(self.sid, msg)["queued"])
        finally:
            release.set()
        self.assertTrue(self.rt.wait_idle(self.sid, 16))
        self.assertFalse(Path(self.e.root, "半截.txt").exists())
        self.assertEqual(len(self.store.actions(self.sid)), 1)
        self.assertEqual(len(calls), 2 if seconds else 1)
        self.assertEqual(calls[0], calls[-1])
        self.assertIn("317861", calls[0][1])
        retries = [r for r in self.store.events(self.sid, types=("model_retry",))
                   if r["payload"].get("reason") == "reconnect"]
        self.assertEqual(len(retries), 1 if seconds else 0)
        if fail_forever:
            self.assertEqual(self.store.session(self.sid)["status"], "paused")
            self.assertEqual(self.rt.mq.count(self.sid), 2 if queue else 0)
            self.assertFalse(self.replies())
        else:
            if queue:
                self.assertTrue(wait_until(lambda: self.rt.mq.count(self.sid) == 0 and len(self.replies()) == 3, 12))
                self.assertTrue(self.rt.wait_idle(self.sid, 12))
            self.assertEqual(self.store.session(self.sid)["status"], "done")
            self.assertEqual(self.replies(), ["已核实 317861"] + (["收到甲", "收到乙"] if queue else []))
            self.assertTrue(recovered, "成功重连的回答也要按流展示")
            self.assertGreaterEqual(recovered[0], retries[0]["seq"], "重试后的新片段不能被当作旧草稿丢掉")

    def test_partial_tool_after_progress_reconnects_without_committing_a_write(self):
        self._retry_after_tool({"content": "不应提交", "_finish": None, "_done": False, "tool_calls": [
            {"id": "drop", "type": "function", "function": {"name": "write_file",
             "arguments": json.dumps({"path": "半截.txt", "content": "未完成"})}}]}, queue=True)

    def test_empty_stream_after_progress_reconnects(self):
        self._retry_after_tool({"_finish": None, "_done": True})

    def test_usage_only_stream_after_progress_reconnects(self):
        self._retry_after_tool({"_finish": None, "_done": True, "_usage_only": True})

    def test_persistent_missing_finish_pauses_at_budget_with_queue_intact(self):
        self._retry_after_tool({"content": "未核实的草稿", "_finish": None}, seconds=2, fail_forever=True, queue=True)

    def test_missing_finish_respects_disabled_reconnect(self):
        self._retry_after_tool({"content": "未核实的草稿", "_finish": None}, seconds=0, fail_forever=True)

    def test_truncated_even_valid_json_write_never_runs(self):
        self.answer(lambda req: {"content": "这就保存", "_finish": "length", "tool_calls": [
            {"id": "cut1", "type": "function", "function": {"name": "write_file",
             "arguments": json.dumps({"path": "truncated.txt", "content": "半截"})}}]})
        self.e.say(self.sid, "请记录会议信息")
        self.assertEqual(self.store.session(self.sid)["status"], "paused")
        self.assertFalse(self.store.actions(self.sid))
        self.assertFalse((Path(self.e.root) / "truncated.txt").exists())
        # 版本 39：写不下先提示"精简"重试一次，还写不下再提示"拆开"重试一次，第三次才停
        self.assertLessEqual(len(self.service.chats()), 3)
        self.assertEqual([(r["payload"]["reason"], r["payload"].get("again", False))
                          for r in self.store.events(self.sid, types=("model_retry",))],
                         [("output_limit", False), ("output_limit", True)])
        self.assertIn("把它拆开", str(self.service.chats()[-1]["messages"][0]))

    def test_second_truncation_gets_splitting_advice_and_the_work_goes_on(self):
        """版本 39：长文档"精简"不了。第二次截断告诉它怎么拆，新内核重试时还把这一次的输出上限放大。"""
        seen = []

        def reply(req):
            seen.append(req.get("max_tokens") or req.get("max_completion_tokens"))
            if "把它拆开" in str(req["messages"]):
                return {"content": "分成上、下两份写完了。"}
            return {"content": "写到一半", "_finish": "length"}
        self.answer(reply)
        self.e.say(self.sid, "写一份很长的报告")
        self.assertEqual(self.store.session(self.sid)["status"], "done")
        self.assertEqual(self.replies(), ["分成上、下两份写完了。"])
        self.assertNotIn("写到一半", str(self.store.events(self.sid)))
        want = [8192, 16384, 32768] if self.kernel == "langgraph" else [8192, 8192, 8192]
        self.assertEqual(seen, want)

    def test_a_service_that_refuses_the_larger_output_limit_falls_back(self):
        if self.kernel != "langgraph":
            self.skipTest("只有新内核在重试时放大输出上限")
        seen = []
        original = self.service.answer

        def answer(req):
            if not req.get("stream"):
                return original(req)
            limit = req.get("max_tokens") or req.get("max_completion_tokens")
            seen.append(limit)
            if limit > 8192:
                return 400, {"error": {"message": "Invalid max_tokens value, the valid range of max_tokens is [1, 8192]",
                                       "type": "invalid_request_error"}}
            if "上一条输出达到长度上限" in str(req["messages"]):
                return 200, {"content": "精简以后写完了。"}
            return 200, {"content": "写到一半", "_finish": "length"}
        self.service.answer = answer
        self.e.say(self.sid, "写一份很长的报告")
        self.assertEqual(self.store.session(self.sid)["status"], "done")
        self.assertEqual(self.replies(), ["精简以后写完了。"])
        self.assertEqual(seen, [8192, 16384, 8192])
        reasons = [r["payload"]["reason"] for r in self.store.events(self.sid, types=("model_retry",))]
        self.assertEqual(reasons, ["output_limit", "output_boost_refused"])
        # 这台模型的上下文大小没有因为这次拒绝被改小
        self.assertEqual(self.rt.caps.context_plan(self.service.endpoint())["full"], 1048576)

    def test_model_aborted_is_not_a_complete_answer(self):
        self.answer(lambda req: {"content": "已核对", "_finish": "aborted"})
        self.e.say(self.sid, "说说进度")
        self.assertEqual(self.store.session(self.sid)["status"], "paused")
        self.assertFalse(self.replies())

    def _malformed_write(self, raw):
        msg = {"content": "模型计划写入", "_finish": "tool_calls", "tool_calls": [
            {"id": "bad-call", "type": "function", "function": {"name": "write_file", "arguments": raw}}]}
        replies = iter([msg, {"content": "参数有误，未执行。"}])
        self.answer(lambda req: next(replies, {"content": "已退出。"}))
        self.e.say(self.sid, "把最后版保存到草稿.txt")
        self.assertFalse((Path(self.e.root) / "草稿.txt").exists(), "不得把模型输出的一部分自动补成完整写操作")
        self.assertFalse(self.store.events(self.sid, types=("artifact", "tool_started")))
        # 文件仍未交付，不能用模型后续的文字回复结束整个任务。
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.store.session(self.sid)["status"], "paused")
        retries = self.store.events(self.sid, types=("model_retry",))
        self.assertEqual([ev["payload"]["reason"] for ev in retries],
                         ["tool_arguments", "completion", "completion_blocked"])
        self.assertNotIn("模型计划写入", str(self.store.events(self.sid)))

    def test_unclosed_object_with_finish_does_not_write(self):
        self._malformed_write('{"path":"草稿.txt","content":"缺少最后的引号')

    def test_wrapped_object_with_finish_does_not_write(self):
        self._malformed_write('[{"path":"草稿.txt","content":"非对象参数"}]')

    def test_duplicate_keys_do_not_write(self):
        self._malformed_write('{"path":"旧文件.txt","content":"歧义","path":"草稿.txt"}')

    def test_repeated_call_id_in_one_model_reply_never_starts_either_write(self):
        calls = [{"id": "same-call", "type": "function", "function": {"name": "write_file",
                  "arguments": json.dumps({"path": name, "content": "标识冲突"})}}
                 for name in ("甲.txt", "乙.txt")]
        self.answer(lambda req: {"_finish": "tool_calls", "tool_calls": calls})
        self.e.say(self.sid, "记录两项内容")
        self.assertFalse(self.store.events(self.sid, types=("artifact", "tool_started")))
        for name in ("甲.txt", "乙.txt"):
            self.assertFalse((Path(self.e.root) / name).exists())
        self.assertEqual(self.store.session(self.sid)["status"], "paused")

    def test_allow_next_batch_once_only_after_entire_first_batch_discarded(self):
        def write(index, path, text):
            return {"id": "item-%d" % index, "type": "function", "function": {"name": "write_file",
                    "arguments": json.dumps({"path": path, "content": text}, ensure_ascii=False)}}
        bad = write(1, "误写.txt", "错误")
        bad["function"]["arguments"] = bad["function"]["arguments"][:-1]
        seq = iter([{"_finish": "tool_calls", "tool_calls": [write(0, "成品.txt", "第一版"), bad]},
                    {"_finish": "tool_calls", "tool_calls": [write(0, "成品.txt", "第二版")]},
                    {"content": "保存完毕。"}])
        self.answer(lambda req: next(seq, {"content": "已退出。"}))
        self.e.say(self.sid, "保存核对后的成品。")
        self.assertFalse((Path(self.e.root) / "误写.txt").exists())
        self.assertEqual((Path(self.e.root) / "成品.txt").read_text(encoding="utf-8"), "第二版")
        self.assertEqual(len(self.store.events(self.sid, types=("tool_started",))), 1)
        self.assertEqual(len(self.store.events(self.sid, types=("artifact",))), 1)
        self.assertNotIn("第一版", str(self.store.events(self.sid)))
        self.assertEqual(self.replies(), ["保存完毕。"])

    def test_interleaved_function_deltas_both_run_once(self):
        contents = ["分段甲😀", "分段乙，含有引号\""]
        fragments = [[{"id": "c%d" % i, "index": i, "type": "function",
                       "function": {"name": "write_file", "arguments": ""}} for i in range(2)]]
        raws = [json.dumps({"path": "%d.txt" % i, "content": text}, ensure_ascii=False) for i, text in enumerate(contents)]
        for n in range(max(map(len, raws))):
            fragments.append([{"index": i, "function": {"arguments": raws[i][n]}}
                              for i in (1, 0) if n < len(raws[i])])
        seq = iter([{"_finish": "tool_calls", "_fragments": fragments}, {"content": "两份已核对。"}])
        self.answer(lambda req: next(seq, {"content": "退出"}))
        self.e.say(self.sid, "保存两份核对结论。")
        self.assertEqual(len(self.store.events(self.sid, types=("tool_started",))), 2, self.replies())
        self.assertEqual(self.replies(), ["两份已核对。"])
        self.assertEqual([Path(self.e.root, "%d.txt" % i).read_text(encoding="utf-8") for i in range(2)], contents)

    def test_done_without_finish_marker_never_dispatches(self):
        partial = {"_finish": None, "_done": True, "tool_calls": [{"id": "unsafe", "type": "function",
                   "function": {"name": "write_file", "arguments": '{"path":"只收到结束符.txt","content":"未知"}'}}]}
        self.answer(lambda req: partial)
        self.e.say(self.sid, "保存核对记录。")
        self.assertFalse(self.store.events(self.sid, types=("tool_started", "artifact")))
        self.assertFalse(self.store.actions(self.sid))
        self.assertEqual(self.store.session(self.sid)["status"], "paused")

    def test_length_gets_one_shorter_retry_without_persisting_the_partial(self):
        def reply(req):
            if "上一条输出达到长度上限" in str(req["messages"]):
                return {"content": "简短且完整的答复。"}
            return {"content": "截断内容不能进入记录", "_finish": "length"}
        self.answer(reply)
        self.e.say(self.sid, "请概括主要内容")
        self.assertEqual(len(self.service.chats()), 2)
        self.assertEqual(self.replies(), ["简短且完整的答复。"])
        self.assertNotIn("截断内容不能进入记录", str(self.store.events(self.sid)))
        self.assertNotIn("截断内容不能进入记录", str(self.service.chats()[-1]))
        self.assertEqual([r["payload"]["reason"] for r in self.store.events(self.sid, types=("model_retry",))],
                         ["output_limit"])

    def test_finish_reason_without_done_sentinel_is_sufficient(self):
        self.answer(lambda req: {"content": "收到", "_finish": "stop", "_done": False})
        self.e.say(self.sid, "回答收到")
        self.assertEqual(self.replies(), ["收到"])
        self.assertEqual(self.store.session(self.sid)["status"], "done")

    def test_single_file_rejected_draft_never_streams_and_next_turn_can_stream(self):
        name = "核对清单.txt"
        Path(self.e.root, name).write_text("CODE 01 317861\nCODE 02 716096\n", encoding="utf-8")
        partial = name + " 317861\n仅有一个，已全部抄录完毕。"
        complete = name + " 317861，716096\n已全部读完。"
        values = iter((partial, complete))
        deltas, emit = [], self.rt.emit
        def observe(sid, etype, payload, *args, **kwargs):
            if sid == self.sid and etype == "assistant_delta":
                deltas.append(payload["text"])
            return emit(sid, etype, payload, *args, **kwargs)
        self.rt.emit = observe
        self.addCleanup(setattr, self.rt, "emit", emit)
        def reply(req):
            if not any(m["role"] == "tool" for m in req["messages"]):
                return {"_finish": "tool_calls", "tool_calls": [{"id": "open", "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": name})}}]}
            return {"content": next(values, complete)}
        self.answer(reply)
        self.rt.submit(self.sid, "完整读取附件全文，按出现顺序抄录每一个编号（CODE）的原值。"
                       "请用一行写出文件名和全部编号。最后说明是否全部读完。", files=[name])
        self.assertTrue(self.rt.wait_idle(self.sid, 18))
        self.assertEqual(self.replies(), [complete])
        self.assertTrue(self.store.events(self.sid, types=("model_retry",)))
        self.assertNotIn("仅有一个", "".join(deltas))
        self.answer(lambda req: {"content": "正在正常回复"})
        self.e.say(self.sid, "下一轮聊聊天")
        self.assertIn("正在正常回复", "".join(deltas))


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGStreamIntegrity(StreamIntegrity):
    kernel = "langgraph"
