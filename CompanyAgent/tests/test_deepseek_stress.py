"""1017 离线压测的判分规则；完整 1M 请求由独立 CLI 发送至本机回环。"""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from realmodel import deepseek_stress as stress


class DeepseekStress(unittest.TestCase):
    def test_wire_measurement_counts_images_once_without_retaining_contents(self):
        binary = b"not-a-log-" * 2400
        uri = "data:image/png;base64," + base64.b64encode(binary).decode()
        body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "中文测算"}, {"type": "image_url", "image_url": {"url": uri}}]}],
                "max_completion_tokens": 8192}
        row = stress.measure(body, drift=3)
        self.assertEqual(row["image_hashes"], [hashlib.sha256(binary).hexdigest()])
        self.assertEqual(row["estimated_input"], 807)   # 消息 4、四个汉字 3、图片 800
        self.assertEqual(row["peer_total"], 9024)       # ceil(807 × 1.03) + 8192
        self.assertNotIn(uri, json.dumps(row))
        self.assertNotIn("中文测算", json.dumps(row, ensure_ascii=False))

    def test_valid_tool_pairs_and_schema_contribute_to_request_measurement(self):
        call = {"id": "a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
        body = {"messages": [{"role": "user", "content": "读附件"},
                             {"role": "assistant", "content": None, "tool_calls": [call]},
                             {"role": "tool", "content": "读到了", "tool_call_id": "a"}],
                "tools": [{"type": "function", "function": {"name": "read_file"}}], "max_tokens": 1024}
        row = stress.measure(body)
        self.assertGreater(row["estimated_input"], 30)
        self.assertEqual(row["peer_total"], row["estimated_input"] + 1024)
        body["messages"][-1]["tool_call_id"] = "lost"
        with self.assertRaises(stress.Failure):
            stress.measure(body)

    def test_boundary_must_include_real_near_limit_then_smaller_accepted_request(self):
        rows = [dict(estimated_input=990000, peer_total=1027892, status=200),
                dict(estimated_input=1020000, peer_total=1058792, status=400),
                dict(estimated_input=820000, peer_total=852792, status=200)]
        self.assertEqual(stress.boundary_stats(rows)["retry_peer_total"], 852792)
        for bad in (rows[:1], rows[:2], rows[1:],
                    [rows[0], rows[1], dict(rows[1], status=200)],
                    [dict(rows[0], estimated_input=7800, peer_total=16226), *rows[1:]]):
            with self.subTest(bad=bad), self.assertRaises(stress.Failure):
                stress.boundary_stats(bad)

    def test_read_audit_rejects_missing_duplicate_corrupt_and_reordered_chunks(self):
        rows = [{"action_id": "a", "ok": True, "content": '{"path":"a.txt","offset":0,"text":"abc"}'},
                {"action_id": "b", "ok": True, "content": '{"path":"a.txt","offset":3,"text":"def"}'}]
        self.assertEqual(stress.audit_chunks(rows, "a.txt", "abcdef")["chars"], 6)
        for bad in (rows[:1], rows[::-1], [*rows, rows[-1]], [rows[0], dict(rows[1], action_id="a")],
                    [rows[0], dict(rows[1], ok=False)],
                    [rows[0], dict(rows[1], content=rows[1]["content"].replace("def", "xxx"))]):
            with self.subTest(bad=bad), self.assertRaises(stress.Failure):
                stress.audit_chunks(bad, "a.txt", "abcdef")

    def test_cli_has_no_remote_endpoint_or_zero_rounds_and_preserves_existing_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / "report.json"
            result.write_text("已有结果")
            for args in (["--rounds", "0"], ["--endpoint", "other"], []):
                target = Path(tmp) / "new.json" if args else result
                cmd = [sys.executable, stress.__file__, "--out", str(target), *args]
                proc = subprocess.run(cmd, capture_output=True, timeout=10)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(result.read_text(), "已有结果")
                self.assertFalse((Path(tmp) / "new.json").exists())

    def test_cli_serializes_every_round_as_one_parseable_json_document(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(stress, "loopback", return_value=nullcontext()), \
                patch.object(stress, "long_run", return_value={"read_actions": 144}), \
                patch.object(stress, "boundary_run", return_value={"refusals": 1}), \
                patch.object(stress, "parallel_run", return_value={"files": 20}), patch("builtins.print"):
            self.assertEqual(stress.main(["--out", tmp, "--rounds", "2"]), 0)
            report = json.loads((Path(tmp) / "report.json").read_text())
            self.assertTrue(report["passed"])
            self.assertEqual([r["round"] for r in report["rounds"]], [1, 2])
            self.assertEqual(report["rounds"][1]["long_read"]["read_actions"], 144)
            self.assertEqual(report["rounds"][1]["boundary"]["refusals"], 1)
            self.assertEqual(report["rounds"][1]["parallel"]["files"], 20)

    def test_parallel_reader_uses_only_tool_data_and_follows_each_next_offset(self):
        first = {"path": "b.txt", "text": "交接码=467283。交", "offset": 0, "truncated": True}
        first["next_offset"] = len(first["text"])
        second = {"path": "a.txt", "text": "交接码=918723", "offset": 0, "truncated": False}
        last = {"path": "b.txt", "text": "接码=304629", "offset": first["next_offset"], "truncated": False}
        calls = stress.parallel_reply([first, second])[1]["tool_calls"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),
                         {"path": "b.txt", "offset": first["next_offset"]})
        report = stress.parallel_reply([first, second, last])[1]["content"]
        self.assertEqual(report, "b.txt 467283 304629\na.txt 918723")
        for bad in ([first, first], [first, dict(last, offset=999)], [dict(first, next_offset=None)],
                    [dict(second, text="这里没写交接码")]):
            with self.subTest(bad=bad), self.assertRaises(stress.Failure):
                stress.parallel_reply(bad)

    def test_parallel_parent_only_merges_complete_distinct_child_reports(self):
        a = {"files": ["a.txt"], "status": "done", "report": "a.txt 187645"}
        b = {"files": ["b.txt"], "status": "done", "report": "b.txt 948713"}
        answer = stress.parallel_reply([{"reports": [b, a]}])[1]["content"]
        self.assertEqual(answer, "a.txt 187645\nb.txt 948713")
        for bad in ([b, b], [b, dict(a, status="paused")], [b, dict(a, files=["b.txt"])],
                    [a, dict(b, report="")], [a, dict(b, report="b.txt 948713\nc.txt 187645")]):
            with self.subTest(bad=bad), self.assertRaises(stress.Failure):
                stress.parallel_reply([{"reports": bad}])

    def test_parallel_groups_must_be_distinct_and_reuse_slots(self):
        stats = {"children": [{"sid": name} for name in "abc"], "child_request_peak": 2,
                 "request_intervals": [{"sid": name, "start_ns": start, "end_ns": start + 2}
                                       for name, start in zip("ababbacc", (0, 1, 3, 4, 7, 8, 9, 11))]}
        # b 在时间 9 完成，c 才能复用其位置。
        timeline = stress.group_intervals(stats, limit=2)
        self.assertEqual(timeline[2], dict(start_ns=9, end_ns=13, requests=2))
        stats["request_intervals"][-2]["start_ns"] = 8
        with self.assertRaises(stress.Failure):
            stress.group_intervals(stats, limit=2)
        stats["request_intervals"].pop()
        stats["request_intervals"].pop()
        with self.assertRaises(stress.Failure):
            stress.group_intervals(stats, limit=2)

    def test_partial_stream_lasts_until_second_restart_and_length_fault_is_one_shot(self):
        peer = stress.LongRead("")
        peer.recovered = True
        peer.seen = set(range(129))
        msg = [{"role": "user", "content": stress.READ_PROMPT}]
        for _ in range(2):
            code, payload = peer.answer(msg, {})
            self.assertEqual(code, 200)
            self.assertIsNone(payload["_finish"])
            self.assertFalse(payload["_done"])
        peer.stream_recovered = True
        self.assertIn("tool_calls", peer.answer(msg, {})[1])
        peer.seen = set(range(136))
        self.assertEqual(peer.answer(msg, {})[1]["_finish"], "length")
        self.assertIn("tool_calls", peer.answer(msg, {})[1])
        self.assertEqual(peer.cursor, 0)

    def test_wire_retry_does_not_advance_read_cursor_twice(self):
        part = "甲" * stress.SIZES[0]
        peer = stress.LongRead(part)
        msg = {"role": "tool", "tool_call_id": "one", "content": json.dumps(
            {"path": stress.LONG, "offset": 0, "text": part})}
        for _ in range(2):
            self.assertEqual(peer.answer([msg], {})[0], 200)
            self.assertEqual(peer.cursor, len(part))
        with self.assertRaises(stress.Failure):
            peer.answer([dict(msg, tool_call_id="two")], {})
