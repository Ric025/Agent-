"""上下文大小自动识别并用上（版本 22，docs/实施说明.md 第 36 节）。

对着假的 OpenAI 兼容服务（tests/fake_openai.py）：探测到的大小自动生效、几种服务的报法、
服务端说"装不下"时记下上限并压缩重试（两个内核）。"""
from __future__ import annotations
import unittest

from helpers import wait_until, HAS_LG, LG_SKIP
from fake_openai import FakeOpenAI
from test_capability import RealEnv
from agent import capability, context

OPENAI_ERR = ("This model's maximum context length is 32768 tokens. However, you requested 40000 tokens "
              "(35904 in the messages, 4096 in the completion).")
LLAMA_ERR = ('{"error":{"code":400,"message":"the request exceeds the available context size, try increasing it",'
             '"type":"exceed_context_size_error","n_prompt_tokens":9000,"n_ctx":8192}}')


class Parse(unittest.TestCase):
    def test_overflow_errors(self):
        self.assertEqual(capability.parse_overflow(400, OPENAI_ERR), {"limit": 32768})
        self.assertEqual(capability.parse_overflow(400, LLAMA_ERR), {"limit": 8192})
        self.assertEqual(capability.parse_overflow(400, "the request exceeds the available context size (4,096 tokens)"),
                         {"limit": 4096})
        self.assertEqual(capability.parse_overflow(413, "Prompt is too long"), {"limit": None})
        # 不是"装不下"的 400、别的状态码：不认
        self.assertIsNone(capability.parse_overflow(400, "tool choice is not supported"))
        self.assertIsNone(capability.parse_overflow(500, OPENAI_ERR))
        self.assertIsNone(capability.parse_overflow(401, "invalid api key"))

    def test_models_listing(self):
        f = capability.context_from_models
        self.assertEqual(f({"data": [{"id": "m", "max_model_len": 65536}]}, "m"), (65536, "vllm"))
        self.assertEqual(f({"data": [{"id": "m", "context_length": 200000}]}, "m"), (200000, "models"))
        self.assertEqual(f({"data": [{"id": "m", "top_provider": {"context_length": 128000}}]}, "m"), (128000, "models"))
        # 名字对不上：所有条目报同一个数才用（一台 vLLM 上的几个别名）；报得不一样就不猜
        self.assertEqual(f({"data": [{"id": "a", "max_model_len": 32768}, {"id": "b", "max_model_len": 32768}]}, "x"),
                         (32768, "vllm"))
        self.assertIsNone(f({"data": [{"id": "a", "context_length": 8192}, {"id": "b", "context_length": 200000}]}, "x"))
        # 训练时的上限不是实际生效的大小（Ollama、llama.cpp 常常开得比它小）：不认
        self.assertIsNone(f({"data": [{"id": "m", "meta": {"n_ctx_train": 131072}}]}, "m"))
        self.assertIsNone(f({"data": [{"id": "m", "max_model_len": 100}]}, "m"))       # 小得不像话的数不当真
        self.assertIsNone(f({}, "m"))

    def test_max_output_follows_window(self):
        class Cfg:
            def get(self, *a, default=None):
                return default
        self.assertEqual(context.max_output(Cfg(), 32768), 4096)
        self.assertEqual(context.max_output(Cfg(), 8192), 2048)
        self.assertEqual(context.max_output(Cfg(), 2048), 512)
        self.assertEqual(context.max_output(Cfg(), 8192, asked=800), 800)


class Base(unittest.TestCase):
    def setUp(self):
        self.servers, self.envs = [], []

    def tearDown(self):
        for e in self.envs:
            e.close()
        for s in self.servers:
            s.close()

    def fake(self, *a, **kw):
        s = FakeOpenAI(*a, **kw)
        self.servers.append(s)
        return s

    def renv(self, eps, **kw):
        e = RealEnv(eps, **kw)
        self.envs.append(e)
        return e

    def model(self, e):
        return capability.get(e.rt).report()["models"][0]


class Window(Base):
    def test_batch_floor_matches_all_tools_and_ignores_invalid_measurements(self):
        import json
        from copy import deepcopy
        e = self.renv([self.fake("A", max_len=32768).endpoint()])
        sid, ep = e.session(), e.rt.caps.front()
        batch = []
        calls = []
        for i,tool in enumerate(("read_file", "excel_inspect", "excel_read")):
            ident = f"read-{i}"
            args = {"path":f"件{i}.xlsx"}
            row = {**args, ("text","sheets","records")[i]:("内容" if not i else [])}
            calls.append({"id":ident, "name":tool, "arguments":args})
            batch.append({"role":"tool","tool_call_id":ident,"content":json.dumps(row,ensure_ascii=False)})
        first = {"role":"assistant", "content":"", "tool_calls":[
            {"id":c["id"],"function":{"name":c["name"],"arguments":json.dumps(c["arguments"])}}for c in calls]}
        event = {"route":e.rt.route_info(ep),"content":"","usage":{"prompt_tokens":29936},"tool_calls":calls}
        e.rt.emit(sid, "assistant_message", event)
        good = [first,*batch]
        def cost(ms,target=ep):
            return context.reported_floor(e.rt.store,sid,target,ms)
        self.assertEqual(cost(good),29936+context.estimate(good,ep))
        self.assertEqual(cost(good,dict(ep,model="其他")),0)
        self.assertEqual(cost(good,dict(ep,name="另一服务")),0)
        for sample in (good[:-1], [first,*reversed(batch)], [first,batch[0],batch[0],batch[2]],
                       [first,*batch[:-1],dict(batch[-1],ok=False)],
                       [first,*batch[:-1],dict(batch[-1],content="未读")],
                       [{"role":"user","content":[{"type":"text","text":"图片"}]},*good]):
            self.assertEqual(cost(sample),0)
        for name in ("write_file","excel_read"):
            attempted=deepcopy(good)
            attempted[0]["tool_calls"][0]["function"]["name"]=name
            self.assertEqual(cost(attempted),0)
        e.rt.emit(sid,"summary",{"text":"已处理","upto_seq":1})
        self.assertEqual(cost(good),0)
        check = lambda usage: context.output_cut_at_window(e.cfg,ep,e.rt.caps.context_plan(ep),usage)
        self.assertTrue(check({"input_tokens":32333, "output_tokens":435}))
        self.assertFalse(check({"prompt_tokens":9000, "completion_tokens":4096}))
        for invalid in (None, [], {}, {"input_tokens":"32333","output_tokens":435},
                        {"input_tokens":32768,"output_tokens":0},{"input_tokens":1,"output_tokens":32767},
                        {"input_tokens":32000,"output_tokens":True}):
            self.assertFalse(check(invalid))


    def test_input_floor_follows_only_adjacent_plain_text_reads_of_the_same_file(self):
        import json
        e = self.renv([self.fake("A", max_len=32768).endpoint()])
        sid, store, ep = e.session(), e.rt.store, e.rt.caps.front()
        def pair(pos, name="原件.txt", **flags):
            uid = "call-%d" % pos
            data = {"path": name, "offset": pos, "text": "正文" * 1000,
                    "total_chars": 30000, "next_offset": pos + 2000, **flags}
            return [{"role": "assistant", "content": None, "tool_calls": [
                {"id": uid, "function": {"name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": uid, "content": json.dumps(data, ensure_ascii=False)}]
        previous, latest = pair(0), pair(2000)
        event = {"route": e.rt.route_info(ep), "content": "", "usage": {"prompt_tokens": 26323},
                 "tool_calls": [{"id": "call-2000", "name": "read_file", "arguments": {"path": "原件.txt", "offset": 2000}}]}
        e.rt.emit(sid, "assistant_message", event)
        good = previous + latest
        def measured(messages):
            return context.reported_floor(store, sid, ep, messages)
        self.assertEqual(measured(good), 26323 + context.estimate(latest))
        for messages in (latest, latest + previous, pair(0, "其他.txt") + latest, pair(1) + latest,
                         pair(0, view_pages=[1]) + latest, previous + pair(2000, visual_pending=True),
                         previous + pair(2000, omitted_chars=3), previous + [latest[0], dict(latest[1], content="失败")],
                         previous + [latest[0], dict(latest[1], tool_call_id="other")],
                         previous + [dict(latest[0], tool_calls=latest[0]["tool_calls"] * 2), latest[1]]):
            self.assertEqual(measured(messages), 0)
        self.assertEqual(context.reported_floor(store, sid, dict(ep, model="其他"), good), 0)
        e.rt.emit(sid, "summary", {"text": "已整理", "upto_seq": 1})
        self.assertEqual(measured(good), 0)

    def test_progressive_pdf_input_floor_requires_matching_receipts_before_the_end(self):
        """多数读段直到末页都不知道总字数，仍要在发请求前核对服务实际输入。"""
        import json
        e = self.renv([self.fake("A", max_len=32768).endpoint()])
        store, ep = e.rt.store, e.rt.caps.front()
        def trial(*, version="original", local=True, page_count=128, mismatch=False, gap=False,
                  shortened=False, end=False, summary=False, different_model=False, empty=False):
            sid = e.session()
            messages = []
            for i in (0,1):
                cid = "read%d" % i
                pos = i * 5000 + int(gap and i)
                args = {"path":"上传/交接.pdf","offset":pos}
                tool = {"id":cid, "name":"read_file", "arguments":args}
                route = e.rt.route_info(ep)
                if i and different_model:
                    route["model"] = "另一模型"
                usage = {} if empty else {"prompt_tokens": [24808,27177][i]}
                e.rt.emit(sid, "assistant_message", {"route":route,"usage":usage,"content":"","tool_calls":[tool]})
                data = dict(args, pages=page_count if i else 128, text=("R1 97"*1000), truncated=True, next_offset=pos+5000)
                if i and end:
                    if end == "tail":
                        # 解析器进入末页时已知总字数，实际交付还有 9 个字符。
                        data["total_chars"] = pos + 5009
                    else:
                        data.pop("next_offset")
                        data.update(total_chars=pos+5000, truncated=False)
                payload = {"call_id":cid, "tool":"read_file", "ok":True, "source_local":local,
                           "source_version":version if i else "original","truncated":shortened,
                           "content":json.dumps(data,ensure_ascii=False)}
                e.rt.emit(sid,"tool_result",payload)
                client_id = "old" if i==0 and mismatch else cid
                messages.extend([{"role":"assistant","content":None,"tool_calls":[{"id":client_id,
                    "function":{"name":"read_file","arguments":json.dumps(args)}}]},
                    {"role":"tool","tool_call_id":client_id,"content":payload["content"]}])
                if not i and summary:
                    e.rt.emit(sid,"summary",{"text":"前文已整理","upto_seq":1})
            return context.reported_floor(store, sid, ep, messages)

        self.assertGreater(trial(),27648)
        self.assertGreater(trial(end=True),27648)
        self.assertGreater(trial(end="tail"),27648)
        for args in ({"version":"different"},{"local":False},{"page_count":100},{"mismatch":True},
                     {"gap":True},{"shortened":True},{"summary":True},{"different_model":True},{"empty":True}):
            with self.subTest(args=args):
                self.assertEqual(trial(**args),0)


    def test_reported_input_applies_only_to_same_visible_text_history(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint()])
        sid = e.session()
        store, ep = e.rt.store, e.rt.caps.front()
        content = "已接收"
        answer = {"role": "assistant", "content": content}
        nxt = {"role": "user", "content": "下一批"}
        def measured(msgs, endpoint=ep):
            return context.reported_floor(store, sid, endpoint, msgs)
        payload = {"content": content, "route": e.rt.route_info(ep), "usage": {"prompt_tokens": 20666}}
        self.assertFalse(measured([answer, nxt]))
        e.rt.emit(sid, "assistant_message", payload)
        self.assertEqual(measured([answer, nxt]), 20666 + context.estimate([answer, nxt]))
        self.assertEqual(measured([answer]), 20666 + context.estimate([answer]))
        for last in (dict(answer, content="历史草稿"), dict(answer, tool_calls=[{"id":"a"}]),
                     dict(answer, role="tool"), dict(answer, content=[])):
            self.assertEqual(measured([last, nxt]), 0)
        self.assertEqual(measured([answer, dict(nxt, content=[])]), 0)
        for other in (None, dict(ep, name="其他节点"), dict(ep, model="新模型")):
            self.assertEqual(measured([answer, nxt], other), 0)
        e.rt.emit(sid, "summary", {"text": "已整理", "upto_seq": 1})
        self.assertEqual(measured([answer, nxt]), 0)
        for bad in (True, 0, -1, 40000, "20666", None):
            e.rt.emit(sid, "assistant_message", dict(payload, usage={"prompt_tokens": bad}))
            self.assertEqual(measured([answer, nxt]), 0)

    def test_input_budget_reserves_the_actual_default_endpoints_output(self):
        a, b = self.fake("A", max_len=1048576), self.fake("B", max_len=65536)
        e = self.renv([a.endpoint(), b.endpoint(max_output=768)])
        e.cfg.update({"model": {"context_use_max": 65536, "max_output": 0}})
        cap = capability.get(e.rt)
        self.assertEqual(cap.window(), 65536)
        self.assertEqual(cap.output_of(cap.front()), 8192)
        self.assertEqual(context.input_budget(e.cfg, rt=e.rt), 65536 - 8192 - 1024)
        self.assertEqual(e.rt.context_usage(e.session())["limit"], 65536 - 8192 - 1024)
        cap.mark_alive(a.endpoint(), False)
        self.assertEqual(context.input_budget(e.cfg, rt=e.rt), 65536 - 768 - 1024)

    def test_detected_is_used(self):
        a = self.fake("A", max_len=65536)
        e = self.renv([a.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_from"]), (65536, "detected", "vllm"))
        self.assertEqual(context.input_budget(e.cfg, None, e.rt), 65536 - 4096 - 1024)
        self.assertEqual(e.rt.context_usage(e.session())["limit"], 65536 - 4096 - 1024)
        # 64K 以上：工具不再按需加载
        from agent import toolsets
        self.assertFalse(toolsets.lazy_on(e.rt))

    def test_own_setting_wins_but_not_above_server(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint(context_window=8192)])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"]), (8192, "config"))          # 手写得小：听用户的
        b = self.fake("B", max_len=32768)
        e2 = self.renv([b.endpoint(context_window=262144)])
        m2 = self.model(e2)
        self.assertEqual((m2["context"], m2["context_source"], m2["context_configured"]), (32768, "clamped", 262144))

    def test_auto_off(self):
        a = self.fake("A", max_len=65536)
        e = self.renv([a.endpoint()], model={"timeout": 10, "context_auto": False})
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_detected"]), (32768, "default", 65536))

    def test_nothing_reported(self):
        a = self.fake("A", max_len=None)
        e = self.renv([a.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_detected"]), (32768, "default", None))

    def test_other_field_names(self):
        a = self.fake("A", max_len={"context_length": 16384})
        e = self.renv([a.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_from"]), (16384, "models"))
        self.assertEqual(context.input_budget(e.cfg, None, e.rt), 16384 - 4096 - 1024)

    def test_small_window_shrinks_output(self):
        a = self.fake("A", max_len=8192)
        e = self.renv([a.endpoint()])
        self.assertEqual(context.input_budget(e.cfg, None, e.rt), 8192 - 2048 - 1024)
        sid = e.session()
        e.say(sid, "你好")
        self.assertEqual(a.chats()[-1]["max_tokens"], 2048)       # 发出去的请求也跟着收

    def test_native_endpoints(self):
        for native, want in (
                ({"/props": {"default_generation_settings": {"n_ctx": 16384}}}, (16384, "llama.cpp")),
                ({"/api/ps": {"models": [{"name": "m", "model": "m", "context_length": 8192}]}}, (8192, "ollama")),
                ({"/api/v0/models": {"data": [{"id": "m", "loaded_context_length": 12000, "max_context_length": 131072}]}},
                 (12000, "lmstudio")),
                ({"/api/ps": {"models": [{"name": "other", "context_length": 8192}]}}, None),        # 装载着的不是这个模型
                ({"/api/v0/models": {"data": [{"id": "m", "max_context_length": 131072}]}}, None)):  # 没装载：只有训练上限，不认
            s = self.fake("A", max_len=None, native=native)
            self.assertEqual(capability.native_context(s.endpoint()), want, native)
        s = self.fake("A", max_len=None, native={"/props": {"default_generation_settings": {"n_ctx": 16384}}})
        e = self.renv([s.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_from"]), (16384, "detected", "llama.cpp"))

    def test_follows_server_restart(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint()])
        caps = capability.get(e.rt)
        self.assertEqual(self.model(e)["context"], 32768)
        a.max_len = 131072                       # 管理员把服务的上限调大了
        caps._probe_one(caps.endpoints()[0], force=False)      # 平时看在不在线的那一下
        self.assertEqual(self.model(e)["context"], 131072)

    def test_learn_from_errors(self):
        a = self.fake("A", max_len=None)
        e = self.renv([a.endpoint()])
        caps = capability.get(e.rt)
        ep = caps.endpoints()[0]
        # 报的上限比现在用的小：记上限
        self.assertEqual(caps.learn_overflow(ep, 16000), 16000)
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_from"]), (16000, "error", "error"))
        # 报的上限不比现在小（或者没报）：是我们估少了，留余量，一次 15%，最多 45%
        self.assertEqual(caps.learn_overflow(ep, 16000), int(16000 * 0.85))
        self.assertEqual(caps.learn_overflow(ep, None), int(16000 * 0.70))
        caps.learn_overflow(ep, None)
        self.assertEqual(caps.learn_overflow(ep, None), int(16000 * 0.55))
        self.assertEqual(self.model(e)["context_margin"], 0.45)
        # 平时看一眼不会把报错里学到的冲掉；重新探测时服务端仍然什么都不报，学到的也留着
        caps._probe_one(ep, force=False)
        caps._probe_one(ep, force=True)
        self.assertEqual(self.model(e)["context"], int(16000 * 0.55))

    def test_reprobe_resets_margin_when_limit_changes(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint()])
        caps = capability.get(e.rt)
        ep = caps.endpoints()[0]
        caps.learn_overflow(ep, 32768)
        self.assertEqual(self.model(e)["context"], int(32768 * 0.85))
        caps._probe_one(ep, force=True)          # 上限没变：余量接着用
        self.assertEqual(self.model(e)["context"], int(32768 * 0.85))
        a.max_len = 65536
        caps._probe_one(ep, force=True)          # 上限变了：重新来
        self.assertEqual((self.model(e)["context"], self.model(e)["context_margin"]), (65536, 0.0))

    def test_auto_off_does_not_learn(self):
        a = self.fake("A", max_len=None)
        e = self.renv([a.endpoint()], model={"timeout": 10, "context_auto": False})
        caps = capability.get(e.rt)
        self.assertIsNone(caps.learn_overflow(caps.endpoints()[0], 8000))
        self.assertEqual(self.model(e)["context"], 32768)


class OverflowMixin:
    def test_consecutive_file_read_uses_real_input_before_reaching_the_reserve(self):
        self._consecutive_read("原件.txt")

    def test_progressive_pdf_summarizes_at_reported_cost_without_known_total(self):
        self._consecutive_read("原件.pdf")

    def _consecutive_read(self, name):
        import json
        from pathlib import Path
        from unittest.mock import patch
        a = self.fake("A", max_len=32768, tools=True)
        e = self.renv([a.endpoint()], kernel=self.kernel, skills={"auto_learn": "off"},
                      budgets={"tool_result_chars": 6000})
        sid, original = e.session(), a.answer
        doc = Path(e.root, name)
        if doc.suffix == ".pdf":
            from test_kb import make_pdf
            from agent import doctext
            make_pdf(str(doc), [["KJXZ"*13]*6 for _ in range(128)])
            text = doctext.read_pdf(str(doc), recognize=False).text
        else:
            text = "K7NQ" * 10400
            doc.write_text(text, encoding="utf-8")
        offsets, summaries, measured = [], [], []
        add_event = e.rt.store.add_event
        def record(owner, etype, payload, *args, **kwargs):
            if (owner == sid and etype == "assistant_message" and payload.get("tool_calls")
                    and payload["tool_calls"][0]["id"] == "read-30000"):
                measured.append(True)
                payload = dict(payload, usage={"prompt_tokens": 26323, "completion_tokens": 48})
            return add_event(owner, etype, payload, *args, **kwargs)

        def answer(body):
            ms = body["messages"]
            if "上下文交接" in str(ms[0]["content"]):
                summaries.append(len(offsets))
                return 200, {"role": "assistant", "content": "保留原件，按最后的 next_offset 续读到结尾。"}
            if not body.get("stream"):
                return original(body)
            results = [m for m in ms if m["role"] == "tool"]
            position = json.JSONDecoder().raw_decode(results[-1]["content"])[0].get("next_offset") if results else 0
            if position is None or len(offsets) > 10:
                return 200, {"role": "assistant", "content": "已见末尾。"}
            offsets.append(position)
            args = json.dumps({"path": name, "offset": position})
            return 200, {"role": "assistant", "content": "", "_finish": "tool_calls", "tool_calls": [
                {"id": "read-%d" % position, "type": "function", "function": {"name": "read_file", "arguments": args}}]}

        a.answer = answer
        with patch.object(e.rt.store, "add_event", side_effect=record):
            events = e.say(sid, f"请从头到尾读{name}，告诉我是否看到文件尾部。")
        self.assertEqual(measured, [True])
        if doc.suffix == ".pdf":
            parts = [json.loads(x["payload"]["content"]) for x in events if x["type"] == "tool_result"]
            self.assertIsNone(parts[6].get("total_chars"))
            self.assertEqual("".join(x["text"] for x in parts), text)
        self.assertEqual(offsets, list(range(0, len(text), 5000)))
        self.assertEqual(summaries, [7])
        self.assertEqual(sum(x["type"] == "summary" for x in events), 1)
        self.assertEqual(a.overflows, 0)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")

    kernel = "builtin"

    def test_reported_cost_plus_new_batch_triggers_before_rejection(self):
        a = self.fake("A", max_len=32768, limit_tokens=32768, limit_chars=38000)
        e = self.renv([a.endpoint()], kernel=self.kernel, skills={"auto_learn": "off"})
        sid = e.session()
        first = "首批材料，保留原值 438012。\n" + "R39P7A" * 5000
        second = "第二批材料\n" + "DE7F6" * 2000
        e.say(sid, first)
        # 模拟服务报告。原文与下一批的字符估值相加仍低于输入预算。
        e.rt.store.x("UPDATE events SET payload=json_set(payload,'$.usage.prompt_tokens',25700) "
                     "WHERE session_id=? AND type='assistant_message'", (sid,))
        usage = e.rt.context_usage(sid)
        self.assertGreaterEqual(usage["used"], 25700)
        self.assertLess(usage["used"], usage["limit"])
        events = e.say(sid, second)
        self.assertEqual(a.overflows, 0)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(len([v for v in events if v["type"] == "summary"]), 1)
        prompt = str(a.chats()[-1]["messages"])
        self.assertIn("438012", prompt)
        self.assertNotIn(first[100:], prompt)
        self.assertIn(second[100:], prompt)
        self.assertLess(e.rt.context_usage(sid)["used"], usage["used"])

    def test_repeated_compaction_keeps_requested_literals_if_model_omits_them(self):
        a = self.fake("A", max_len=32768, limit_tokens=32768, limit_chars=20000)
        original = a.answer
        def answer(body):
            if context.COMPRESS_PROMPT in str(body["messages"][0]["content"]):
                return 200, {"role": "assistant", "content": "本轮已记录，后续会汇总。"}
            return original(body)
        a.answer = answer
        e = self.renv([a.endpoint()], kernel=self.kernel, skills={"auto_learn": "off"})
        sid = e.session()
        # 无关会话、工具回显、尚未压缩的原话都不能拼进这条摘要。
        e.rt.emit(e.session(), "user_message", {"text": "请记住其他项目 TR-93011。"})
        one = "报销明细 X7-318F，交付时请保留原值。"
        two = "第二轮，请记住流水号 002754。"
        end = "请保留尾批 691901。"
        for line in (one, two, end):
            events = e.say(sid, line + "\n" + "F5nA" * 3000)
            self.assertEqual(e.rt.store.session(sid)["status"], "done")
        notes = [x["payload"]["text"] for x in events if x["type"] == "summary"]
        self.assertEqual(len(notes), 2)
        self.assertIn(one, notes[0])
        self.assertNotIn(two, notes[0])
        self.assertIn(one, notes[1])
        self.assertIn(two, notes[1])
        self.assertLess(notes[1].index(one), notes[1].index(two))
        self.assertNotIn("TR-93011", str(notes))
        self.assertNotIn(end, str(notes))
        self.assertNotIn("F5nA", str(notes))
        for value in (one, two, end):
            self.assertEqual(str(a.chats()[-1]["messages"]).count(value), 1)

    def test_overflow_below_local_estimate_summarizes_once_and_persists(self):
        # 编号密集时，即使已留过余量，服务仍可能比本地估算先判满。
        a = self.fake("A", max_len=32768, limit_tokens=32768, limit_chars=20000)
        original = a.answer
        first, second = "第一批，归档键 190382。" + "ID8Q" * 3000, "第二批，保留原键。" + "A17V" * 3000
        def answer(body):
            if "上下文交接" in str(body["messages"][0]["content"]) and "190382" in str(body["messages"]):
                return 200, {"role": "assistant", "content": "第一批归档键 190382。"}
            return original(body)
        a.answer = answer
        e = self.renv([a.endpoint()], kernel=self.kernel, skills={"auto_learn": "off"})
        sid = e.session()
        e.say(sid, first)
        events = e.say(sid, second)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(a.overflows, 1)
        notes = [x["payload"] for x in events if x["type"] == "summary"]
        self.assertEqual(len(notes), 1)
        self.assertFalse(notes[0].get("manual"))
        self.assertIn("190382", notes[0]["text"])
        submitted = [x["payload"]["text"] for x in events if x["type"] == "user_message"]
        self.assertEqual(submitted, [first, second])
        # 重建进程内的运行时，验证账本与图检查点都不会把被拒绝的旧历史带回来。
        from agent.runtime import Runtime
        from helpers import APP
        e.rt.shutdown()
        e.rt = Runtime(e.cfg, None, app_dir=APP)
        e.rt.caps.probe_all()
        e.say(sid, "还记得第一批吗？")
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(a.overflows, 1, "下轮又发送了被拒绝的原始历史")
        for request in a.chats()[-2:]:
            # 内置内核会把相邻的交接摘要与新问题并到同一条 user 消息。
            content = "\n".join(m["content"] for m in request["messages"] if m["role"] != "system")
            self.assertEqual(content.count(second), 1)
            self.assertEqual(content.count(first), 0)
            self.assertIn("190382", content)

    def test_http_200_length_at_window_compacts_before_retry(self):
        self.check_batch_window("window")

    def test_output_length_alone_does_not_trigger_compaction(self):
        self.check_batch_window("output")

    def test_parallel_read_uses_last_server_input_before_another_request(self):
        self.check_batch_window("batch")

    def check_batch_window(self, kind):
        # 复现服务返回 HTTP 200、总量刚好达到 32K 的截断。即使 JSON 恰好完整，也不能执行。
        import json
        from pathlib import Path
        a = self.fake("A", max_len=32768, tools=True)
        e = self.renv([a.endpoint()], kernel=self.kernel, skills={"auto_learn":"off"})
        sid, original = e.session(), a.answer
        root = Path(e.root)
        docs = [f"批次{i}.txt" for i in range(4)]
        for i, name in enumerate(docs):
            (root/name).write_text("IDZ"+str(i)+"X7P"*600,encoding="utf-8")
        attempts, summaries = [], []
        def call(tool, n, **args):
            return {"type":"function","id":"task-"+str(n),
                    "function":{"name":tool,"arguments":json.dumps(args, ensure_ascii=False)}}
        def answer(body):
            ms = body["messages"]
            if "上下文交接" in str(ms[0]["content"]):
                summaries.append(len(str(ms)))
                return 200, {"role":"assistant","content":"继续核对最后两件。"}
            if not body.get("stream"):
                return original(body)
            attempts.append(ms)
            n = len(attempts)
            if n<=3:
                ids = [n-1] if n<3 else [2,3]
                reply = {"role":"assistant","content":"","_finish":"tool_calls","tool_calls":[
                    call("read_file",i,path=docs[i])for i in ids]}
                if n==3 and kind=="batch":
                    reply["_usage"]={"prompt_tokens":29936,"completion_tokens":798,"total_tokens":30734}
                return 200, reply
            if n==4 and kind!="batch":
                cost = (32333,435) if kind=="window" else (12000,4096)
                return 200, {"role":"assistant","content":"不应保留的半条答复","_finish":"length",
                             "_usage":{"prompt_tokens":cost[0],"completion_tokens":cost[1],"total_tokens":sum(cost)},
                             "tool_calls":[call("write_file",5,path="不应创建.txt",content="截断动作")]}
            return 200, {"role":"assistant","content":"已核对。"}
        a.answer = answer
        events = e.say(sid,"请核对批次0到批次3这四份文本。")
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(len(attempts), 4 if kind=="batch" else 5)
        self.assertEqual(sum(x["type"]=="tool_result"for x in events),4)
        self.assertFalse((root/"不应创建.txt").exists())
        self.assertFalse(any("不应保留" in str(x) for x in events if x["type"]=="assistant_message"))
        for ms in attempts:
            self.assertFalse(context.validate_messages(ms))
        self.assertEqual(sum(x["type"]=="summary"for x in events), int(kind!="output"))
        latest = [m.get("tool_call_id") for m in attempts[-1] if m["role"]=="tool"]
        self.assertEqual(latest[-2:], ["task-2","task-3"])
        if kind=="window":
            self.assertLess(len(str(attempts[4])),len(str(attempts[3])))
        if kind=="batch":
            self.assertNotIn("IDZ0X7P",str(attempts[3]))


    def test_overflow_mid_file_retries_last_result_without_repeating_tool(self):
        import json
        from pathlib import Path
        a = self.fake("A", max_len=32768, tools=True)
        e = self.renv([a.endpoint()], kernel=self.kernel, skills={"auto_learn": "off"},
                      budgets={"tool_result_chars": 6000})
        sid, original = e.session(), a.answer
        text = "A1Q9" * 4300
        Path(e.root, "原件.txt").write_text(text, encoding="utf-8")
        calls, attempts = [], []

        def answer(body):
            ms = body["messages"]
            if "上下文交接" in str(ms[0]["content"]):
                return 200, {"role": "assistant", "content": "继续读原件。"}
            if not body.get("stream"):
                return original(body)
            results = [m for m in ms if m["role"] == "tool"]
            attempts.append(ms)
            if len(results) >= 3 and len(attempts) == 4:
                return 400, OPENAI_ERR
            offset = 0
            if results:
                offset = json.JSONDecoder().raw_decode(results[-1]["content"])[0].get("next_offset")
                if not offset:
                    return 200, {"role": "assistant", "content": "已看到文件尾部。"}
            calls.append(offset)
            args = json.dumps({"path": "原件.txt", "offset": offset})
            return 200, {"role": "assistant", "content": "", "_finish": "tool_calls", "tool_calls": [
                {"id": "read-%d" % offset, "type": "function", "function": {"name": "read_file", "arguments": args}}]}

        a.answer = answer
        events = e.say(sid, "请从头到尾读原件.txt，告诉我是否看到文件尾部。")
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        self.assertEqual(calls, [0, 5000, 10000, 15000])
        self.assertEqual(sum(x["type"] == "tool_result" for x in events), 4)
        self.assertEqual(sum(x["type"] == "summary" for x in events), 1)
        self.assertEqual(len(attempts), 6)
        for ms in attempts:
            self.assertFalse(context.validate_messages(ms))
        before, after = attempts[3:5]
        self.assertEqual(after[-1]["role"], "tool")
        self.assertEqual(before[-1], after[-1])
        self.assertLess(len(str(after)), len(str(before)))
        self.assertEqual(Path(e.root, "原件.txt").read_text(encoding="utf-8"), text)

    def run_overflow(self, style="openai"):
        # 服务端什么都不报，所以先按默认的 32768 算；其实它只装得下 8000（这里用"对话超过 5000 个字"来模拟）
        a = self.fake("A", max_len=None, limit_tokens=8000, limit_chars=5000, limit_style=style)
        e = self.renv([a.endpoint()], kernel=self.kernel)
        sid = e.session()
        e.say(sid, "第一件事：" + "甲" * 3000)
        self.assertEqual(a.overflows, 0)
        evs = e.say(sid, "第二件事：" + "乙" * 3000)
        return a, e, sid, evs

    def test_learns_and_retries(self):
        a, e, sid, evs = self.run_overflow()
        self.assertGreaterEqual(a.overflows, 1)
        m = capability.get(e.rt).report()["models"][0]
        self.assertEqual((m["context"], m["context_source"]), (8000, "error"))
        self.assertEqual(e.rt.store.session(sid)["status"], "done", [x["payload"] for x in evs if x["type"] == "error"])
        notes = [x["payload"]["text"] for x in evs if x["type"] == "notice"]
        self.assertTrue(any("装不下" in t and "8,000" in t for t in notes), notes)
        answers = [x for x in evs if x["type"] == "assistant_message"]
        self.assertEqual(len(answers), 2)                      # 第二句也答上了，没停下来等人
        # 重试时发出去的那一份里，对话文字没超过它装得下的
        last = a.chats()[-1]
        said = "".join(m["content"] for m in last["messages"] if m["role"] != "system" and isinstance(m["content"], str))
        self.assertLessEqual(len(said), 5000)
        self.assertIn("第二件事", said)                         # 用户刚说的这句还在

    def test_llamacpp_wording(self):
        a, e, sid, evs = self.run_overflow("llamacpp")
        self.assertEqual(capability.get(e.rt).report()["models"][0]["context"], 8000)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")


class OverflowBuiltin(OverflowMixin, Base):
    kernel = "builtin"


@unittest.skipUnless(HAS_LG, LG_SKIP)
class OverflowLangGraph(OverflowMixin, Base):
    kernel = "langgraph"

    def test_normal_cut_does_not_summarize_only_previous_summary(self):
        from unittest.mock import patch, Mock
        from langchain_core.messages import HumanMessage
        from agent.lg.middleware import LedgerSummarization, SummarizationMiddleware
        layer = object.__new__(LedgerSummarization)
        layer._k = Mock(sub=True)
        layer._overflow, layer._want = False, None
        prev = HumanMessage("旧摘要", additional_kwargs={"lc_source": "summarization"})
        latest = HumanMessage("最新用户发言")
        with patch.object(SummarizationMiddleware, "_determine_cutoff_index", return_value=1):
            self.assertEqual(layer._determine_cutoff_index([prev, latest]), 0)
            self.assertEqual(layer._determine_cutoff_index([HumanMessage("旧摘要"), latest]), 1)
        with patch.object(SummarizationMiddleware, "_determine_cutoff_index", return_value=2):
            self.assertEqual(layer._determine_cutoff_index([prev, latest, HumanMessage("继续")]), 2)
        layer._overflow = True
        self.assertEqual(layer._determine_cutoff_index([prev, latest]), 1)


if __name__ == "__main__":
    unittest.main()
