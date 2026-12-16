"""长文连续读的摘要边界。完整的工具对、原文及版本是改变保留量的前提。"""
import copy
import json
import unittest
from agent import context
from test_context import am, tr, um


class SequentialRead(unittest.TestCase):
    def sequence(self):
        seq = [um(1, "请通读这份材料，保持原有顺序。")]
        for i in range(8):
            call = am(2*i+2, f"read{i}")
            path = "文档.pdf"
            offset = i*4800
            call["payload"]["tool_calls"][0]["arguments"] = {"path": path, "offset": offset, "max_chars": 4800}
            chunk = "A"*4790 + ("end-%06d" % i)
            ret = tr(2*i+3, f"read{i}", json.dumps(dict(path=path, offset=offset, total_chars=50000, truncated=True,
                                                        text=chunk, next_offset=offset+4800), ensure_ascii=False))
            ret["payload"]["source_version"] = "a"*64
            seq.extend([call, ret])
        return seq

    def test_old_chunks_are_whole_and_recent_pairs_intact(self):
        seq = self.sequence()
        for prev, evs in ((None, seq), ("此前摘要，保留要求和缺口。", seq[1:])):
            result = context.contiguous_read_summary(prev, evs, 21000, 31500)
            self.assertIsNotNone(result)
            cut, transcript = result
            self.assertEqual(evs[cut]["type"], "assistant_message")
            self.assertGreaterEqual(len(evs)-cut, 4)
            self.assertIn(prev or seq[0]["payload"]["text"], transcript)
            self.assertNotIn("……（已截断）", transcript)
            self.assertNotIn("中间省略", transcript)
            self.assertGreaterEqual(cut//2, 4)
            for i in range(8):
                self.assertEqual(transcript.count("end-%06d" % i), int(i < cut//2))
            self.assertFalse(context.validate_messages(context.project_events(evs[cut:], "交接")))
            self.assertLessEqual(len(transcript), 31500)

    def test_streaming_pdf_requires_matching_pages_and_nonempty_contiguous_receipts(self):
        seq = self.sequence()
        for i in range(2, len(seq), 2):
            p = seq[i]["payload"]
            item = json.loads(p["content"])
            item.pop("total_chars")
            p["content"] = json.dumps(dict(item, pages=128), ensure_ascii=False)
        cut, transcript = context.contiguous_read_summary(None, seq, 21000, 31500)
        self.assertGreaterEqual(cut, 9)
        self.assertIn("end-000003", transcript)
        self.assertFalse(context._consecutive_reads(context.project_events(seq[1:5])))
        for key, value in [("pages", 125), ("pages", 0), ("path", "a.txt"), ("next_offset", 30),
                           ("offset", 1), ("total_chars", 40000)]:
            altered = copy.deepcopy(seq)
            p = altered[8]["payload"]
            p["content"] = json.dumps({**json.loads(p["content"]), key:value})
            self.assertIsNone(context.contiguous_read_summary(None, altered, 21000, 31500))

    def test_refuses_mixed_discontinuous_partial_or_unsafe_content(self):
        seq = self.sequence()
        for typ, count in ((None, 5), ("prior", 8)):
            self.assertIsNone(context.contiguous_read_summary(typ, seq[:1+count*2], 21000, 31500))
        for ix, key, replacement in [(8, "ok", False), (8, "source_version", "b"*64), (8, "source_version", None),
                                      (8, "call_id", "old"), (8, "truncated", True), (8, "image", "data"),
                                      (7, "content", "单独一份报告。" * 200), (7, "tool_calls", [])]:
            with self.subTest(key=key):
                events = copy.deepcopy(seq)
                events[ix]["payload"][key] = replacement
                self.assertIsNone(context.contiguous_read_summary(None, events, 21000, 31500))
        for key, value in [("text", ""), ("total_chars", 70000), ("offset", 1), ("next_offset", 5),
                           ("path", "另一份.pdf"), ("visual_pending", "a"), ("view_pages", [4]), ("omitted_chars", 12)]:
            with self.subTest(key=key):
                events = copy.deepcopy(seq)
                p = events[6]["payload"]
                p["content"] = json.dumps({**json.loads(p["content"]), key:value})
                self.assertIsNone(context.contiguous_read_summary(None, events, 21000, 31500))
        for budget, chars in [(6000, 31000), (21000, 2500)]:
            self.assertIsNone(context.contiguous_read_summary(None, seq, budget, chars))
        for at, value in [(4, um(5, "新要求")), (1, am(2, "extra"))]:
            extra = list(seq)
            extra.insert(at, value)
            self.assertIsNone(context.contiguous_read_summary(None, extra, 21000, 31500))
