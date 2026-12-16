"""重放材料、跨批断点、推理测时都与被测内核独立。"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from realmodel import batch_reading as batch, resume_batch


class PageBenchmark(unittest.TestCase):
    def test_matrix_rejects_duplicate_pages_merged_in_the_same_batch(self):
        from realmodel.scan_matrix import delivered_pages
        steps = [{"path": "附件/甲.tif#1-3", "sent_pages": [1, 2, 3], "delivered": True, "ok": True},
                 {"path": "附件/甲.tif#4-5", "sent_pages": [4, 5], "delivered": True, "ok": True}]
        self.assertTrue(delivered_pages(steps, 5))
        for changes in ({"sent_pages": [3, 4, 5]}, {"sent_pages": [5, 4]}, {"sent_pages": [5]},
                        {"delivered": False}, {"ok": False}, {"path": "其他.pdf"}):
            self.assertFalse(delivered_pages([steps[0], dict(steps[1], **changes)], 5), changes)

    def test_check_each_page_value_against_its_own_original_position(self):
        inputs = {"上传/封面.tif": ["0021", "4310", "0021"], "abc.pdf": ["2001"]}
        notes = [{"path": "上传/封面.tif", "pages": [1, 2], "values": [["0021"], ["4310"]]}]
        result = resume_batch.page_proof(notes, inputs)
        self.assertEqual((result["recorded"], result["correct"], result["pending"]), (2, 2, [3]))
        # 错页、重复、漏记均不计入已核验，并且不将原值写入统计信息。
        notes += [{"path": "上传/封面.tif", "pages": [2, 3], "values": [["4310"], ["4310"]]}]
        result = resume_batch.page_proof(notes, inputs)
        self.assertEqual(result["mismatched"], [2, 3])
        self.assertNotIn("4310", json.dumps(result))

    def test_replay_rejects_unknown_archives_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "untrusted.zip"
            data.write_bytes(b"not our synthetic corpus")
            with self.assertRaises(ValueError):
                batch.replay_035(data, root, {"上传/a": []}, seed=26121556,
                                 long=True, broken=True, tiff_pages=128)
            self.assertEqual(list(root.iterdir()), [data])

    def test_checkpoint_requires_distinct_pages_of_this_tiff(self):
        steps = [{"ok": True, "path": "材料.tif#1-3", "view_pages": [1, 2, 3]},
                 {"ok": True, "path": "材料.tif#2-4", "view_pages": [2, 3, 4]},
                 {"ok": False, "path": "材料.tif", "view_pages": [5]},
                 {"ok": True, "path": "他人.pdf", "view_pages": [5]}]
        self.assertEqual(resume_batch.tiff_count(steps), 4)
        check = resume_batch._check_mode
        check(True, False, False, 0, 128, True, True, cut_after_pages=95)
        for reads, pages in ((3, 95), (0, -1), (0, 128), (0, True)):
            with self.assertRaises(ValueError):
                check(True, False, False, reads, 128, True, True, cut_after_pages=pages)

    def test_cost_tracks_split_sse_without_request_or_reply_text(self):
        import httpx
        from realmodel import timing

        class Fragments(httpx.SyncByteStream):
            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"sensi'
                yield b'tive"},"finish_reason":"length"}]}\r\n\r\n'
                yield b'data: {"choices":[],"usage":{"prompt_tokens":122,"completion_tokens":25}}\n\n'
                yield b'data: [DONE]\n\n'

        body = {"stream": True, "messages": [{"role": "user", "content": "confidential"}]}
        rows = []
        stream = httpx.Response(200, stream=Fragments())
        timing.measure(stream, json.dumps(body).encode(), "opaque-session", True, True,
                       time.perf_counter_ns(), rows.append)
        self.assertIn("sensitive", "".join(stream.iter_text()))
        stream.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["reason"], rows[0]["prompt_tokens"], rows[0]["content"]), ("length", 122, 9))
        for value in ("sensitive", "confidential", "opaque-session"):
            self.assertNotIn(value, str(rows))

    def test_overlapped_time_is_not_counted_twice(self):
        from realmodel import timing
        rows = [{"start": a * 10**9, "end": b * 10**9} for a, b in ((1, 7), (3, 4), (5, 9), (13, 20))]
        self.assertEqual(timing.active_seconds(rows), 15)

    def test_open_or_truncated_stream_does_not_count_as_page_delivery(self):
        wire = batch.Wire(profile=True)
        data = json.dumps({"messages": [
            {"role": "tool", "content": "result", "tool_call_id": "a"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "picture"}}]}
        ], "stream": True}).encode()
        wire.observe(data, "s")
        self.assertFalse(wire.delivered("s", "a", "result"))
        self.assertFalse(wire.images)
        for reason in (None, "length"):
            wire.finish(data, "s", {"reason": reason, "status": 200})
            self.assertFalse(wire.delivered("s", "a", "result"))
        wire.finish(data, "s", {"reason": "stop", "status": 200})
        self.assertTrue(wire.delivered("s", "a", "result"))
        self.assertIn(("s", batch._digest("picture")), wire.images)
        self.assertEqual(wire.requests, [1])
