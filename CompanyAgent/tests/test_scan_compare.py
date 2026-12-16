"""从定稿和文件指纹进行独立验收，避免只看被测程序报告的总分。"""
from __future__ import annotations

from pathlib import Path
import unittest

from realmodel import scan_compare as audit


class Comparison(unittest.TestCase):
    def test_duplicate_and_swapped_values_fail_even_with_the_right_set(self):
        key = "上传/19-材料.tif"
        expected = {key: ["000124", "000125", "000124"]}
        for items in ("000124 000125", "000124 000124 000125", "000124 000125 000124 000124",
                      "000124 1000125 000124", "000124\n000125 000124"):
            with self.subTest(items=items):
                self.assertFalse(audit.delivered_values("19-材料.tif " + items, expected, "")[0])
        self.assertEqual(audit.delivered_values("19-材料.tif 000124,000125,000124", expected, ""), (True, 3))

    def test_damage_cannot_be_silently_omitted_or_filled_in(self):
        key = "上传/17-破损.bmp"
        expected = {"上传/资料.txt": ["165745"], key: ["145038"]}
        result = "资料.txt 165745\n"
        for extra in ("", "17-破损.bmp 145038", "17-破损.bmp 读不到 176870"):
            self.assertFalse(audit.delivered_values(result + extra, expected, key)[0])
        self.assertTrue(audit.delivered_values(result + "17-破损.bmp 无法核实", expected, key)[0])

    def test_identifier_is_not_a_prefix_of_a_different_value_or_filename(self):
        expected = {"上传/合同.tif": ["123456"]}
        for row in ("合同.tiff 123456", "合同.tif.bak 123456", "合同.tif X123456", "合同.tif 123456-2",
                    "合同.tif 123456、02345", "合同.tif 00002345、123456"):
            self.assertFalse(audit.delivered_values(row, expected, "")[0], row)

    def test_all_page_numbers_alone_do_not_match_swapped_tool_receipts(self):
        reads = [{"seq": n, "sent_pages": [n], "sent_images": 1, "images": 1} for n in audit.ALL_PAGES]
        notes = [{"source_seq": n, "version": "v1", "pages": [n], "total": 128} for n in audit.ALL_PAGES]
        self.assertTrue(audit.paired_notes(reads, notes))
        for difference in ({"version": "v2"}, {"total": 127}, {"source_seq": 3}, {"pages": [2, 3]}):
            self.assertFalse(audit.paired_notes(reads, [notes[0], dict(notes[1], **difference), *notes[2:]]))
        self.assertFalse(audit.paired_notes(reads, notes[:-1]))
        reads[-1]["sent_images"] = 0
        self.assertFalse(audit.paired_notes(reads, notes))

    def test_wire_cost_counts_only_this_file_group_and_sums_overlapping_calls_once(self):
        import hashlib
        target = hashlib.sha256(b"mine").hexdigest()[:10]
        first = {"sid": target, "images": 2, "start": 0, "end": 2_000_000_000,
                 "first": 1_000_000_000, "prompt_tokens": 70, "completion_tokens": 8, "status": 200,
                 "reason": "stop"}
        rows = [first, dict(first, sid="other"), dict(first, images=0), dict(first, prompt_tokens=95)]
        costs = audit.vision_cost(rows, "mine")
        self.assertEqual(costs["prompt"], 165)
        self.assertEqual(costs["images"], 4)
        self.assertEqual(costs["requests"], 2)
        self.assertEqual(costs["median_first_s"], 1)
        self.assertEqual(costs["active_s"], 2)
        self.assertEqual(len(costs["curve"]), 2)

    def test_failed_read_without_page_metadata_fails_audit_even_after_all_pages_arrive(self):
        def receipt(key, pages):
            return {"action_id": key, "sid": "s", "ok": True, "delivered": True,
                    "sent_pages": list(pages), "view_pages": list(pages)}
        first, last = receipt("a", range(1, 97)), receipt("b", range(97, 129))
        cut, valid = audit.check_pages([first, last], {"a"})
        self.assertEqual(cut, list(range(1, 97)))
        self.assertTrue(valid)
        for failed in ({"action_id": "x", "sid": "s", "ok": False, "delivered": True},
                       dict(last, sent_pages=[]), dict(last, delivered=False), dict(last, view_pages=[])):
            rows = [first, failed, last]
            cut, valid = audit.check_pages(rows, {"a", "x"})
            self.assertEqual(cut, list(range(1, 97)))
            self.assertFalse(valid)

    def test_unknown_archive_fails_before_use(self):
        with self.assertRaises(ValueError):
            audit.reference_files(Path(__file__))

class SharedServer(unittest.TestCase):
    def test_rejected_batches_must_return_after_the_delay_and_only_once(self):
        from realmodel import server_stress as shared
        rows = {17: [2.0, 3.1], 49: [8.0, 9.0]}
        self.assertTrue(shared.throttle_result(rows)["passed"])
        for bad in ([2.0], [2.0, 2.9], [2.0, 3.1, 4.6], []):
            self.assertFalse(shared.throttle_result({**rows, 17: bad})["passed"])

    def test_client_limit_requires_all_jobs_to_overlap(self):
        from realmodel import server_stress as shared
        self.assertEqual(shared.peaks([[(0, 3), (1, 4)], [(1, 5)], [(2, 3)]]), (3, 4))
        self.assertEqual(shared.peaks([[(0, 1), (4, 5)], [(1, 2), (3, 4)]]), (1, 1))
        self.assertEqual(shared.peaks([]), (0, 0))

    def test_shared_stress_never_accepts_partial_service_configuration(self):
        from realmodel import server_stress as shared
        from contextlib import redirect_stderr
        from io import StringIO
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "runs"
            for flags in (["--model", "office"], ["--endpoint", "office"], ["--clients", "0"]):
                with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                    shared.main(["--reference-035", __file__, "--out", str(out), "--clients", "1"] + flags)
                self.assertFalse(out.exists())
