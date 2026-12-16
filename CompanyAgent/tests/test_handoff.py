"""摘要必须有完成标志。截断、空回包和错误响应不能占用真实的交接位置。"""
import threading
import unittest

from agent import handoff
from agent.llm import ChatResult, LLMError, Cancelled


class Handoff(unittest.TestCase):
    def test_receipt_of_a_batch_is_not_a_handoff_even_when_finished(self):
        for reply in ("收到第6批", "已接收。", "OK", "好的，我知道了。"):
            with self.subTest(reply=reply):
                value, info = self.collect([ChatResult(reply, finish="stop")])
                self.assertEqual((value, info["method"], info["reason"]), ("", "local", "ack"))
        detail = "收到第6批，缺三份凭证，待补齐。"
        self.assertEqual(self.collect([ChatResult(detail, finish="stop")])[0], detail)

    def collect(self, replies, budget=20000, output=4096, **kwargs):
        self.calls = []

        def ask(reduced, limit):
            self.calls.append((reduced, limit))
            item = replies[len(self.calls) - 1]
            if isinstance(item, Exception):
                raise item
            return item

        return handoff.generate(ask, budget=budget, output=output, **kwargs)

    def test_busy_single_summary_endpoint_does_not_block_a_task_or_retry_early(self):
        busy = LLMError("SECRET", "unreachable")
        busy.status_code, busy.retry_after = 429, 90
        text, info = self.collect([busy], cancel=threading.Event(), retries=2)
        self.assertFalse(text)
        self.assertEqual(info["attempts"], 1)
        self.assertEqual(info["reason"], "busy")
        self.assertNotIn("SECRET", str(info))

    def test_truncation_retries_with_less_input_and_room_for_completion(self):
        clipped = ChatResult("没有结尾", finish="length", usage={"prompt_tokens": 9000, "completion_tokens": 1500})
        ok = ChatResult("下一步是核对记录", usage={"prompt_tokens": 4500, "completion_tokens": 220})
        text, info = self.collect([clipped, ok])
        self.assertEqual(text, ok.content)
        self.assertEqual(self.calls, [(False, 1500), (True, 3000)])
        self.assertEqual(info["method"], "model")
        self.assertEqual(info["reason"], "length")
        self.assertEqual(info["attempts"], 2)
        self.assertEqual(info["usage"], {"prompt_tokens": 13500, "completion_tokens": 1720})
        self.assertNotIn("没有结尾", str(info))

    def test_server_budgets_respect_model_and_context_limits(self):
        for budget, output, expected in ((160000, 8192, 3072), (50000, 1024, 1024), (3000, 2300, 1500)):
            self.collect([LLMError("一段原文", "output_limit"), ChatResult("最终")], budget, output)
            self.assertEqual(self.calls[0], (False, expected))
            self.assertLessEqual(self.calls[1][1], min(output, max(1500, budget // 3)))

    def test_second_failure_and_protocol_errors_use_safe_metadata(self):
        for reply, cause in ((ChatResult("不完整", finish=None), "missing_finish"),
                             (ChatResult("不可信", tool_calls=[{"name": "write_file"}]), "tool_calls"),
                             (ChatResult("  "), "empty"),
                             (ChatResult("不能保留", finish="filtered_private_details"), "finish"),
                             (RuntimeError("不要泄露响应体"), "error")):
            text, info = self.collect([reply])
            self.assertEqual((text, info["method"], info["reason"]), ("", "local", cause))
            self.assertEqual(len(self.calls), 1)
            self.assertNotIn("响应体", str(info))
            self.assertNotIn("private_details", str(info))
        text, info = self.collect([ChatResult("不完整", finish="max_tokens")] * 2)
        self.assertEqual((text, info["method"], info["attempts"]), ("", "local", 2))

    def test_retry_of_input_overflow_does_not_increase_output(self):
        text, info = self.collect([LLMError("超出", "context"), ChatResult("成功")])
        self.assertEqual(text, "成功")
        self.assertEqual(info["reason"], "context")
        self.assertEqual(self.calls, [(False, 1500), (True, 1500)])

    def test_stop_wins_over_retry_and_fallback(self):
        ev = threading.Event()

        def ask(reduced, limit):
            self.assertFalse(reduced)
            ev.set()
            return ChatResult("不能用", finish="length")

        with self.assertRaises(Cancelled):
            handoff.generate(ask, budget=9000, output=4096, cancel=ev)

    def test_retry_shrinks_real_input_even_when_much_smaller_than_the_server_window(self):
        from agent import context
        events = [{"type": "user_message", "payload": {"text": "收集报销单，暂不发送"}},
                  {"type": "assistant_message", "payload": {"content": "正在核对" * 1200}},
                  {"type": "user_message", "payload": {"text": "改成只交给我复核。"}},
                  {"type": "assistant_message", "payload": {"content": "文件甲" * 1900 + "尾部仍未核实"}}]
        original = context._transcript(None, events, 180000)
        retry = context._transcript(None, events, 180000, reduced=True)
        self.assertLess(len(retry), len(original) * .6)
        for text in ("暂不发送", "改成只交给我复核", "尾部仍未核实", "省略"):
            self.assertIn(text, retry)

    def test_local_fallback_does_not_confuse_a_failed_tool_with_completed_work(self):
        from agent import context
        seq = [{"seq": 1, "type": "user_message", "payload": {"text": "核对发票，不发送。"}},
               {"seq": 2, "type": "assistant_message", "payload": {"tool_calls": [{"name": "read_file"}]}},
               {"seq": 3, "type": "tool_result", "payload": {"tool": "read_file", "ok": False,
                                                              "content": "PRIVATE_ERROR_BODY"}},
               {"seq": 4, "type": "tool_result", "payload": {"tool": "excel_read", "ok": True,
                                                              "content": "PRIVATE_DATA"}}]
        summary = context.mechanical_summary(None, seq, seq)
        self.assertIn("read_file（失败", summary)
        self.assertIn("excel_read（成功", summary)
        self.assertIn("不发送", summary)
        self.assertNotIn("PRIVATE", summary)
