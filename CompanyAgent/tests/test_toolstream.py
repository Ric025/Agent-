"""原始调用片段的顺序、边界及同一模型对象上的多路会话隔离。"""
from types import SimpleNamespace as NS
import unittest

from helpers import Case, HAS_LG, LG_SKIP
from agent.toolstream import ToolDeltas, Invalid, arguments


class PreviewLifetime(Case):
    def test_late_delta_from_failed_attempt_cannot_join_retried_reply(self):
        from agent.llm import ChatResult, LLMError

        env = self.env([])
        callbacks = []

        def chat(messages, *, on_delta, **kw):
            callbacks.append(on_delta)
            if len(callbacks) == 1:
                on_delta("被丢弃的草稿")
                raise LLMError("达到长度上限", "output_limit")
            callbacks[0]("来自上一次尝试")
            on_delta("本次结果")
            return ChatResult("本次结果")

        env.mock.chat = chat
        stream = env.rt.subscribe()
        try:
            sid = env.start("简要说明")
            self.assertTrue(env.rt.wait_idle(sid, 8))
            self.assertEqual(len(callbacks), 2)
            callbacks[-1]("回复落盘后的迟到片段")
            events = []
            while not stream.empty():
                events.append(stream.get_nowait())
        finally:
            env.rt.unsubscribe(stream)
        retry, = env.events(sid, ("model_retry",))
        items = [ev["payload"] for ev in events if ev["type"] == "assistant_delta"]
        self.assertEqual([d["text"] for d in items], ["被丢弃的草稿", "本次结果"])
        self.assertLess(items[0]["base"], retry["seq"])
        self.assertGreaterEqual(items[1]["base"], retry["seq"])
        self.assertEqual([ev["payload"]["content"] for ev in env.events(sid, ("assistant_message",))], ["本次结果"])


class Fragments(unittest.TestCase):
    def test_large_interleaved_call_single_character_chunks(self):
        data = ToolDeltas()
        data.add(0, "first", "write_", '{"path":"draft.txt","content":"')
        data.add(1, "other", "list_dir", '{"path":"')
        data.add(0, "first", "file", "")
        for i in range(120000):
            data.add(0, None, None, "数")
            if i == 500:
                data.add(1, "", "", '文件夹"}')
        data.add(0, "", "", '"}')
        first, second = data.complete()
        self.assertEqual(first["name"], "write_file")
        self.assertEqual(first["arguments"]["content"], "数" * 120000)
        self.assertEqual(second["arguments"], {"path": "文件夹"})

    def test_reject_ambiguous_stream_indices_and_bad_types(self):
        for index in (False, True, 1.2, -1, 1, "0", None, 2**64):
            with self.subTest(index=index), self.assertRaises(Invalid):
                stream = ToolDeltas()
                stream.add(index, "a", "read_file", "{}")
                stream.complete()
        stream = ToolDeltas()
        stream.add(0, "a", "read_file", "{")
        with self.assertRaises(Invalid):
            stream.add(0, "b", "write_file", "}")
        with self.assertRaises(Invalid):
            stream.add(0, "a", "", {"path": "x"})

    def test_non_finite_duplicate_and_trailing_content(self):
        for raw in ('{"a":{"value":1,"value":2}}', '{"x":NaN}', '{"x":1e500}', '{"x":Infinity}',
                    '{"args":{}}说明', '{"x":1}{"y":2}', '告诉你 {"x":1}', '[{"x":1}]', 'null', '3'):
            with self.subTest(raw=raw), self.assertRaises(Invalid):
                arguments(raw)
        self.assertEqual(arguments(' {"rows":[[true, 2, null]]} '), {"rows": [[True, 2, None]]})

    def test_duplicate_call_ids_and_invalid_unicode_rejected_before_storage(self):
        data = ToolDeltas()
        data.add(0, "same", "read_file", '{"path":"a.txt"}')
        data.add(1, "same", "read_file", '{"path":"b.txt"}')
        with self.assertRaises(Invalid):
            data.complete()
        self.assertEqual(arguments(r'{"emoji":"\ud83d\udcc2"}'), {"emoji": "📂"})
        for raw in (r'{"x":["\ud800"]}', r'{"\udfff":1}'):
            with self.subTest(raw=raw), self.assertRaises(Invalid):
                arguments(raw)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_sdk_dropping_a_malformed_chunk_does_not_convert_it_to_plain_text(self):
        from agent.lg.models import ToolStreamGuard
        guard = ToolStreamGuard()
        chunk = NS(message=NS(tool_call_chunks=[{"index": -1, "name": "unknown"}]))
        guard.on_llm_new_token("", run_id="lost", chunk=chunk)
        msg = NS(response_metadata={}, tool_calls=[], invalid_tool_calls=[])
        guard.on_llm_end(NS(generations=[[NS(message=msg)]]), run_id="lost")
        self.assertTrue(msg.response_metadata.get("invalid_tool_stream"))
        self.assertFalse(guard.runs)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_lg_guard_per_call_cleanup_and_strict_types(self):
        from agent.lg.models import ToolStreamGuard
        guard = ToolStreamGuard()
        def send(run, raw):
            chunk = NS(message=NS(tool_call_chunks=[
                {"index": 0, "id": "abc", "name": "test", "args": raw}]))
            guard.on_llm_new_token("", run_id=run, chunk=chunk)

        def receive(run, parsed):
            msg = NS(response_metadata={}, invalid_tool_calls=[],
                     tool_calls=[{"id": "abc", "name": "test", "args": parsed}])
            guard.on_llm_end(NS(generations=[[NS(message=msg)]]), run_id=run)
            return bool(msg.response_metadata.get("invalid_tool_stream"))

        send("ok", '{"a":true}')
        send("bad", '{"a":true}')
        send("cut", '{"a":')
        guard.on_llm_error(TimeoutError(), run_id="cut")
        self.assertTrue(receive("bad", {"a": 1}))
        self.assertFalse(receive("ok", {"a": True}))
        self.assertEqual(guard.runs, {})
