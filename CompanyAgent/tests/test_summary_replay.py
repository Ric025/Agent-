"""摘要重放只发送固定的合成历史，统计运行不写模型回复和地址。"""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from realmodel import summary_replay as bench


class SummaryReplays(unittest.TestCase):
    def test_unknown_content_never_reaches_a_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            material = Path(tmp, "x.json")
            material.write_text('{"events": []}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "哈希"):
                bench.load_fixture(material)

    def test_length_is_repaired_with_a_shorter_request_and_redacted_metrics(self):
        events = [{"type": "user_message", "payload": {"text": "Sensitive_user." * 230}}]
        calls = []

        def model(prompt, limit):
            calls.append((len(prompt), limit))
            return SimpleNamespace(content="Sensitive_result.", finish="length" if len(calls) == 1 else "stop",
                                   usage={"prompt_tokens": 100, "completion_tokens": 4}, tool_calls=[])

        res = bench.run_model(model, events, budget=25000, output=4096)
        self.assertEqual(res["meta"]["method"], "model")
        self.assertEqual(res["meta"]["usage"]["completion_tokens"], 8)
        self.assertEqual([v["reason"] for v in res["timings"]], ["length", "stop"])
        self.assertLess(calls[-1][0], calls[0][0])
        self.assertNotIn("Sensitive", json.dumps(res))

    def test_legacy_setting_is_one_attempt_only_and_respects_output_cap(self):
        def model(prompt, limit):
            self.assertTrue(prompt.startswith("旧指令"))
            self.assertEqual(limit, 512)
            return SimpleNamespace(content="partial", finish="length", usage={}, tool_calls=[])

        res = bench.run_model(model, [], budget=15000, output=512, legacy="旧指令")
        self.assertEqual(len(res["timings"]), 1)
        self.assertEqual(res["meta"]["method"], "local")
        self.assertNotIn("partial", json.dumps(res))

    def test_unexpected_error_and_finish_are_never_printed(self):
        def raises(*args):
            raise RuntimeError("secret error")

        def invalid(*args):
            return SimpleNamespace(content="data", finish="secret reason", usage={}, tool_calls=[])

        for call in (raises, invalid):
            for legacy in (None, "旧规则"):
                result = bench.run_model(call, [], budget=25000, output=4096, legacy=legacy)
                self.assertEqual(result["meta"]["method"], "local")
                self.assertNotIn("secret", json.dumps(result))
