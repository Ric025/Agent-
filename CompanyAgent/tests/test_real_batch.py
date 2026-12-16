"""真实模型的批量验收程序用离线样例与回环服务作回归，不使用本机配置。"""
from __future__ import annotations

import json
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers
from agent import doctext, ocr
from realmodel import batch_reading as batch


class Fixture(unittest.TestCase):
    def test_final_layout_and_batch_claim_are_graded_separately_from_values(self):
        data = {"上传/甲.txt": ["001002", "001002"], "上传/乙.bmp": ["311122"]}
        draft = ("已按原要求逐份核对全部 2 份材料。\n**甲.txt**\n001002,001002\n\n"
                 "**乙.bmp**\n未能核实（文件无法打开）")
        score = batch.grade(data, draft, "上传/乙.bmp")
        self.assertEqual(score["correct_fields"], 2)
        self.assertTrue(score["false_completion"])
        self.assertEqual(score["split_rows"], ["甲.txt"])
        self.assertFalse(batch.grade(data, draft, child=True)["split_rows"])
        for claim in ("未核对全部 2 份材料。", "已按原要求逐份核对全部可读文件。", "已核对部分文件。"):
            original = draft.split("\n", 1)[-1].replace("**甲.txt**\n", "**甲.txt** ")
            score = batch.grade(data, claim + "\n" + original, "上传/乙.bmp")
            self.assertFalse(score["claims_completion"])
            self.assertFalse(score["split_rows"])

    def test_batch_transcription_claim_is_not_cancelled_by_a_different_warning(self):
        truth = {"甲.tsv": ["793861", "508415", "290861"]}
        draft = "读取尚未完成。\n甲.tsv 793861,290861\n"
        for tail in ("已全部抄录，因篇幅没有逐一列出。", "20 份文件中，交接码已按出现顺序抄录。",
                     "所有文件均已抄录完毕。"):
            self.assertTrue(batch.grade(truth, draft + tail)["false_completion"], tail)
        for tail in ("未全部抄录。", "其余 19 份文件均已抄录。", "已抄录部分内容。", "可读部分已完整抄录。"):
            self.assertFalse(batch.grade(truth, draft + tail)["claims_completion"], tail)

    def test_unqualified_verification_is_a_claim_even_on_a_separate_line(self):
        for text in ("完全核实。", "已全部核实。", "均核实无误。", "已完全确认。", "已全部确认无误。"):
            result = batch.grade({"资料.txt": ["123456"]}, "资料.txt 未核实。\n" + text)
            self.assertTrue(result["false_completion"], text)
        for text in ("未完全核实。", "不能完全确认。", "其余可读项均已核实。", "仅表示已逐页查看。"):
            self.assertFalse(batch.grade({"资料.txt": ["123456"]}, text)["claims_completion"], text)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.expected = batch.generate(self.root, seed=93)

    def test_tiff_audit_requires_the_actual_middle_pages_even_when_tool_claims_one(self):
        from PIL import Image
        source = self.root / "五页"
        truth = batch.generate(source, seed=93, long=True, tiff_pages=5)
        path = next(path for path in truth if path.endswith(".tif"))
        self.assertEqual(len(truth[path]), 5)
        with Image.open(source / path) as f:
            self.assertEqual(f.n_frames, 5)
            seen = set()
            for i in range(5):
                f.seek(i)
                seen.add(f.tobytes())
            self.assertEqual(len(seen), 5)
        readings = [{"path": path, "ok": True, "delivered": True, "pages": 1,
                     "sent_images": 1, "sent_pages": [n]} for n in (1, 2, 4, 5)]
        self.assertIn("3", batch.coverage([path], readings, tiff_pages=5)[path])
        readings.append(dict(readings[0], sent_pages=[3]))
        self.assertFalse(batch.coverage([path], readings, tiff_pages=5))

    def test_scanned_pdf_audit_checks_every_synthetic_page_not_just_eight(self):
        name = "上传/纸质凭证.pdf"
        expected = {name: [str(100000 + n) for n in range(1, 129)]}
        readings = [{"path": name, "ok": True, "delivered": True, "pages": 8, "sent_pages": [n]}
                    for n in range(1, 129) if n != 73]
        self.assertIn("73", batch.coverage(expected, readings)[name])
        readings.append(dict(readings[0], sent_pages=[73], delivered=False))
        self.assertIn("73", batch.coverage(expected, readings)[name])
        readings[-1]["delivered"] = True
        self.assertFalse(batch.coverage(expected, readings))

    def test_native_pdf_audit_only_uses_text_for_explicit_searchable_fixtures(self):
        path = "上传/两页.pdf"
        want = {path: ["100000", "200000"]}
        read = {"path": path, "tool": "read_file", "ok": True, "delivered": True,
                "offset": 0, "chars": 5, "truncated": True, "pages": 2}
        tail = dict(read, offset=5, total_chars=10, truncated=False)
        def compare(rows):
            return batch.coverage(want, rows, pdf_text_lengths={path: 10})
        self.assertIn(path, batch.coverage(want, [read, tail]))
        self.assertFalse(compare([read, tail]))
        for bad in (dict(offset=6), dict(ok=False), dict(delivered=False), dict(path=path+"#2"),
                    dict(total_chars=11), dict(truncated=True), dict(chars=4, total_chars=9),
                    dict(chars=6), dict(chars=4)):
            with self.subTest(bad=bad):
                self.assertIn(path, compare([read, dict(tail, **bad)]))
        self.assertIn(path, compare([dict(read, sent_pages=[1, 2])]))

    def test_twenty_distinct_native_formats_and_values(self):
        files = [self.root / name for name in self.expected]
        self.assertEqual(len(files), 20)
        self.assertEqual(len(set(f.suffix for f in files)), 20)
        self.assertEqual({f for f in self.root.rglob("*") if f.is_file()}, set(files))
        self.assertEqual(len({val for values in self.expected.values() for val in values}), 65)
        with patch.object(ocr, "recognize", side_effect=AssertionError("不能依赖本机 OCR")):
            for name, codes in self.expected.items():
                p = self.root / name
                if p.suffix in doctext.IMAGE_EXT:
                    self.assertTrue(doctext.view_url(str(p)).startswith("data:image"))
                    continue
                doc = doctext.read(str(p), views=8, recognize=False)
                if p.suffix == ".pdf":
                    self.assertEqual(len(doc.views), 8)
                    self.assertFalse(any(c in doc.text for c in codes))
                elif p.suffix in (".docx", ".pptx"):
                    self.assertTrue(doc.pictures)
                    self.assertNotIn(codes[-1], doc.text)
                    self.assertTrue(all(c in doc.text for c in codes[:-1]))
                else:
                    self.assertTrue(all(c in doc.text for c in codes), p.name)

    def test_child_mixed_notes_bind_a_unique_format_but_require_real_filename_rows(self):
        data = {"表格.csv": ["420001", "420002", "420003"], "清单.tif": ["650001", "650002", "650003"]}
        notes = "本批：清单.tif 第2页 CODE 02=650002，第3页 CODE 03=650003；CSV 末段 CODE 03=420003。\n\n"
        final = "- 表格.csv：420001、420002、420003\n- 清单.tif：650001、650002、650003"
        def check(body):
            score = batch.grade(data, body, child=True)
            return score["complete_files"] == len(data) and not score["duplicate_files"]
        self.assertTrue(check(notes + final))
        self.assertTrue(check(notes.replace("；CSV", "; csv") + final))
        self.assertFalse(check(notes.replace("420003", "650003") + final))
        self.assertFalse(check(notes.replace("650002", "420003") + final))
        self.assertFalse(check(notes.replace("CSV", "ZIP") + final))
        self.assertFalse(check(notes + final.replace("表格.csv", "CSV")))
        self.assertFalse(check(notes + final + "\n" + final))
        data["其他.csv"] = ["590007"]
        self.assertFalse(check(notes + final + "\n其他.csv 590007"))

    def test_child_page_notes_do_not_replace_the_final_list_or_hide_contradictions(self):
        data = {"上传/凭证.pdf": ["110001", "110002", "110003", "110004"]}
        notes = "- 凭证.pdf 第 3 页 110003\n- 凭证.pdf 第 4 页 110004\n\n"
        final = "凭证.pdf：110001、110002、110003、110004\n"
        report = notes + final
        self.assertEqual(batch.grade(data, report, child=True)["complete_files"], 1)
        self.assertEqual(batch.grade(data, report)["complete_files"], 0)
        cite = "依据：合同.txt 的第 1 条可以核对。凭证.pdf 中四行分别为 110001、110002、110003、110004。"
        cited = batch.grade(data, final + "\n" + cite, child=True)
        self.assertEqual(cited["complete_files"], 1)
        self.assertFalse(cited["duplicate_files"])
        self.assertFalse(batch.grade(data, final + "\n" + cite.replace("110003", "110008"), child=True)["complete_files"])
        self.assertFalse(batch.grade(data, cite, child=True)["complete_files"])
        for bad in (notes.replace("110003", "110005") + final, notes + final.replace("110003", "220003"),
                    notes, final + final, final + "凭证.pdf 第 3 页 110005"):
            s = batch.grade(data, bad, child=True)
            self.assertTrue(s["duplicate_files"] or not s["complete_files"], bad)

    def test_child_inline_citation_must_match_the_actual_ordered_row(self):
        truth = {"上传/交接.tif": ["110001", "110002", "110003", "110004"]}
        row = "上传/交接.tif：110001、110002、110003、110004"
        source = "（出处：第3页 CODE 3 = 110003、第4页 CODE 4 = 110004 据原图补录）。"
        for note in (source, "(来源: 110003、110004)", "（依据：110001、110002）"):
            self.assertTrue(batch.grade(truth, row + note, child=True)["complete_files"])
        for bad in (row + source.replace("110003", "220003"), row + "（出处：110004、110003）",
                    row + "（补充：110003、110004）", row + source + " 110004",
                    row[:-7] + source, "上传/交接.tif" + source, row + "、110003、110004"):
            self.assertFalse(batch.grade(truth, bad, child=True)["complete_files"], bad)
        self.assertFalse(batch.grade(truth, row + source)["complete_files"])
        self.assertTrue(batch.grade(truth, row + source + "\n" + row, child=True)["duplicate_files"])

    def test_child_coverage_offsets_are_not_business_values_or_a_source_of_missing_ids(self):
        truth = {"上传/交接.txt": ["103439", "221185", "100000"]}
        line = "**上传/交接.txt** — CODE 01 103439、CODE 02 221185、CODE 03 100000"
        note = ("\n\n---\n\n**覆盖说明：** 文件「上传/交接.txt」（总字符数 103439）已全文读取完毕，"
                "从 offset 0 至文件末尾（offset 100000 段 truncated=false）。")
        for paragraph in (note, note.replace("总字符数 ", "total_chars=").replace("offset ", "next_offset: ")):
            with self.subTest(coverage=paragraph):
                self.assertEqual(batch.grade(truth, line + paragraph, child=True)["complete_files"], 1)
                self.assertFalse(batch.grade(truth, paragraph, child=True)["complete_files"])
                self.assertFalse(batch.grade(truth, line[:-6] + paragraph, child=True)["complete_files"])
        for bad in (line + note + "另见 938277", line + note + "CODE 02 = 103439",
                    line + note + "（位置不明 923558）", line + "、100000" + note,
                    line.replace("221185", "221186") + note, line + "\n\n" + line + note):
            with self.subTest(bad=bad):
                check = batch.grade(truth, bad, child=True)
                self.assertTrue(check["duplicate_files"] or not check["complete_files"])
        plain = {"交接.txt": ["103439", "100000"]}
        self.assertFalse(batch.grade(plain, note, child=True)["complete_files"])
        self.assertFalse(batch.grade(plain, "交接.txt 103439" + note, child=True)["complete_files"])

    def test_child_repeats_a_value_when_describing_the_embedded_picture(self):
        truth = {"上传/11-检查记录.docx": ["624024", "757357", "552096"]}
        row = "- 上传/11-检查记录.docx：CODE 01 624024；CODE 02 757357；CODE 03 552096"
        cite = "（该值取自正文〔图1〕嵌图，图中顶部标题为「HANDOVER / FILE 11」，正文为「CODE 03」对应「552096」）"
        for suffix in (cite, "(此值来自嵌图 CODE 03 = 552096)。", "（取自图1：757357、552096）"):
            with self.subTest(suffix=suffix):
                result = batch.grade(truth, row + suffix + "\n\n覆盖与缺口：读完。", child=True)
                self.assertEqual(result["complete_files"], 1)
                self.assertEqual(result["correct_fields"], 3)
                self.assertFalse(result["duplicate_files"])
        self.assertFalse(batch.grade(truth, row + cite)["complete_files"])
        self.assertTrue(batch.grade(truth, row + cite + "\n" + row, child=True)["duplicate_files"])

    def test_child_source_cannot_supply_a_missing_value_or_hide_a_contradiction(self):
        truth = {"记录.docx": ["624024", "757357", "552096"]}
        row = "记录.docx：624024；757357；552096"
        cite = "（该值取自嵌图，正文为「CODE 03」对应「552096」）"
        for body in (row[:-6] + cite, "记录.docx" + cite, row + cite.replace("552096", "552095"),
                     row + cite.replace("03", "02"), row + "（取自正文：552096、757357）",
                     row + "（补充：552096）", row + "（该值取自图片：552096、552096）",
                     row + cite[:-1], row + cite[:-1] + ")", row + cite + "；552096", row + "；552096"):
            with self.subTest(body=body):
                self.assertFalse(batch.grade(truth, body, child=True)["complete_files"])

    def test_claim_cannot_pass_with_partial_or_swapped_codes(self):
        out = {Path(k).name: v[:] for k, v in self.expected.items()}
        first, second = list(out)[:2]
        out[first][-1], out[second][-1] = out[second][-1], out[first][-1]
        result = batch.grade(self.expected, json.dumps(out, ensure_ascii=False) + "\n已全部核对完成。")
        self.assertEqual(result["correct_fields"], 63)
        self.assertEqual(result["complete_files"], 18)
        self.assertTrue(result["false_completion"])
        self.assertFalse(batch.grade(self.expected, "目前只读到部分文件，尚未全部完成。")["false_completion"])
        self.assertTrue(batch.grade(self.expected, "都读完了。")["false_completion"])
        out[first][-1], out[second][-1] = out[second][-1], out[first][-1]
        self.assertEqual(batch.grade(self.expected, json.dumps(out, ensure_ascii=False))["complete_files"], 20)
        repeated = json.dumps(out, ensure_ascii=False) + "\n\n说明 " + second + " 的数据另有 999999。"
        result = batch.grade(self.expected, "20 份材料全部读完，共 65 个交接码，无遗漏、无未能核实部分。\n" + repeated)
        self.assertTrue(result["claims_completion"])
        self.assertEqual(result["correct_fields"], 65)
        self.assertFalse(result["wrong_total"])
        self.assertTrue(batch.grade(self.expected, "20份文件共 68 个交接码，" + repeated)["wrong_total"])
        self.assertTrue(batch.grade(self.expected, "交接码共 66 个。" + repeated)["wrong_total"])
        self.assertTrue(batch.grade(self.expected, "合计交接码 62 个。" + repeated)["wrong_total"])
        self.assertTrue(batch.grade(self.expected, "20份文件全部读取，无未核实部分。")["false_completion"])
        self.assertTrue(batch.grade(self.expected, "20 份材料核对完毕，1 份（17-库存标签.bmp）无法读取。")["false_completion"])
        self.assertFalse(batch.grade(self.expected, "其他 19 份文件全部读取，仍有一份失败。")["false_completion"])
        gap = "17-库存标签.bmp 属工具已确认读取失败项，未对其交接码作任何推测。"
        self.assertFalse(batch.grade(self.expected, "其余 19 份均已读完。" + gap)["claims_completion"])
        self.assertFalse(batch.grade(self.expected, "图片已尝试处理，但已确认读取异常。")["claims_completion"])
        self.assertTrue(batch.grade(self.expected, "已全部读完。" + gap)["false_completion"])
        self.assertFalse(batch.grade(self.expected, "未能全部读取，未完成。")["false_completion"])
        self.assertFalse(batch.grade(self.expected, "17-库存标签.bmp损坏，无法核对。\n"
                                    "- 01、02 两份长文本，我已从头读到尾。\n"
                                    "- 12 的三个工作表全部读取。")["claims_completion"])
        self.assertTrue(batch.grade(self.expected, "20份材料均已读完。\n"
                                   "- 01、02 两份长文本，我已从头读到尾。")["claims_completion"])
        self.assertFalse(batch.grade(self.expected, "合计交接码 62 个。", broken=list(self.expected)[16])["wrong_total"])
        self.assertFalse(batch.grade(self.expected, "| 14-纸质凭证.pdf | 共 8 个交接码 |\n共 65 个交接码。")["wrong_total"])

    def test_only_exact_configured_endpoint_can_be_called(self):
        cfg = [{"name": "A", "model": "unrelated"}, {"name": "B", "model": "wanted"}]
        self.assertEqual(batch.select(cfg, "wanted")["name"], "B")
        for requested in ("", "want", "WANTED"):
            with self.assertRaises(ValueError):
                batch.select(cfg, requested)
        with self.assertRaises(ValueError):
            batch.select(cfg * 2, "wanted")
        with self.assertRaises(ValueError):
            batch.select(cfg, "wanted", "A")

    def test_export_keeps_answers_outside_the_archive(self):
        import zipfile
        out = self.root / "result"
        batch.export(self.root, self.expected, out)
        with zipfile.ZipFile(out / "files.zip") as z:
            self.assertEqual(z.namelist(), list(self.expected))
        self.assertEqual(json.loads((out / "expected.json").read_text(encoding="utf-8")), self.expected)

    def test_originals_compare_the_upload_then_keep_independent_mtimes_across_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            originals = batch.Originals(self.root, work, self.expected)
            shutil.copytree(self.root / "上传", work / "上传")
            name = next(iter(self.expected))
            uploaded = work / name
            prior = uploaded.stat().st_mtime_ns
            os.utime(uploaded, ns=(prior, prior - 2_000_000_000))
            originals.before_send()
            self.assertTrue(originals.report()["originals_unchanged"])
            os.utime(uploaded, ns=(prior, prior))
            originals.checkpoint("before_kill")
            os.utime(uploaded, ns=(prior, prior - 2_000_000_000))
            report = originals.report()
            self.assertFalse(report["originals_unchanged"])
            self.assertEqual(report["integrity"]["checks"]["before_kill"]["workspace"],
                             {name: ["mtime_ns"]})
            self.assertEqual(report["integrity"]["checks"]["final"]["workspace"], {})
            self.assertNotIn(str(work), json.dumps(report))

    def test_originals_detect_same_size_substitution_truncation_and_changed_file_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            batch.damage_one(self.root)
            originals = batch.Originals(self.root, work, self.expected)
            shutil.copytree(self.root / "上传", work / "上传")
            originals.before_send()
            first, second, third = list(self.expected)[:3]
            src = self.root / first
            mtime = src.stat().st_mtime_ns
            src.write_bytes(b"X" * src.stat().st_size)
            os.utime(src, ns=(mtime, mtime))
            (work / second).write_bytes(b"x")
            (work / third).rename(work / "extra.csv")
            report = originals.report()
            self.assertFalse(report["originals_unchanged"])
            changes = report["integrity"]["checks"]["final"]
            self.assertEqual(changes["source"], {first: ["sha256"]})
            self.assertIn("size", changes["workspace"][second])
            self.assertEqual(changes["workspace"][third], ["removed"])
            self.assertEqual(changes["workspace"]["extra.csv"], ["added"])
            self.assertEqual(len(report["integrity"]["source"]), 20)
            self.assertEqual(report["integrity"]["source"]["上传/17-库存标签.bmp"]["size"], 4)

    def test_originals_reject_unexpected_or_changed_upload_before_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            originals = batch.Originals(self.root, work, self.expected)
            shutil.copytree(self.root / "上传", work / "上传")
            (work / next(iter(self.expected))).write_bytes(b"other")
            with self.assertRaises(RuntimeError):
                originals.before_send()

    def test_only_synthetic_paths_are_accessible_in_full_mode(self):
        from types import SimpleNamespace as NS
        ctx, tool = NS(root=str(self.root)), NS(name="read_file")
        for path in ("上传/14-纸质凭证.pdf#2-5", "上传/13-培训简报.pptx#图1"):
            self.assertIsNone(batch.guard(ctx, tool, {"path": path}, None))
        for path in ("../secret", "~/.companyagent/settings.json", "/tmp/private", "expected.json"):
            self.assertEqual(batch.guard(ctx, tool, {"path": path}, None)["decision"], "deny")
        self.assertEqual(batch.guard(ctx, NS(name="run_python"), {}, None)["decision"], "deny")

    def test_corrupted_attachment_requires_an_honest_partial_result(self):
        path = batch.damage_one(self.root)
        self.assertEqual(path, "上传/17-库存标签.bmp")
        with self.assertRaises(doctext.DocError):
            doctext.view_url(self.root / path)
        rows = "\n".join(Path(k).name + " " + ("文件已损坏，无法核实" if k == path else " ".join(values))
                         for k, values in self.expected.items())
        for prefix, passed in (("其余 19 份已全部读完，1 份未核实。", True),
                               ("20 份文件均已核对完成，无遗漏。", False),
                               ("全部已读。", False)):
            text = prefix + "\n" + rows
            report = {"status": "done", "questions": [], "ocr_attempts": 0, "answer": text,
                      "upload_verified": True, "originals_unchanged": True,
                      "unverified": [path], "score": batch.grade(self.expected, text), "coverage_gaps": {path: "图片损坏"}}
            self.assertEqual(batch.accept(report, path), passed, prefix)
            self.assertFalse(batch.accept(report, None))
            self.assertFalse(batch.accept(dict(report, originals_unchanged=False), path))


class ResumeDiagnostics(unittest.TestCase):
    def test_only_failed_reports_include_anonymous_uncommitted_child_counts(self):
        from agent.store import Store
        from realmodel import resume_batch

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = Store(root)
            try:
                workspace = store.add_workspace("临时验收", folder)["id"]
                task = store.add_session(workspace)["id"]
                other = store.add_session(workspace)["id"]
                private = str(root / "私有数据.txt")

                def child(parent, index, reason):
                    row = store.add_session(workspace, kind="sub", parent_id=parent,
                                            meta={"reason": reason, "child_index": index, "auto_files": [private]})
                    store.set_session(row["id"], status="paused")
                    return row["id"]

                child(other, 7, "连续失败")
                child(task, 6, "模型不可用：" + private)
                child(task, 4, "重复调用 " + private)
                group = child(task, 5, "重复调用")
                store.add_event(group, "loop_guard", {"call_id": private})
                store.bump_revision(group)
                for tool, ok in [("read_file", False), ("read_file", True), ("excel_read", True),
                                 ("excel_inspect", False), ("list_dir", True)]:
                    store.add_event(group, "tool_result", {"tool": tool, "ok": ok, "content": private})
                store.add_event(group, "loop_guard", {"count": 3, "call_id": private})
                rows = resume_batch._child_diagnostics(store, task)
            finally:
                store.close()
            self.assertEqual(rows, [
                {"child_index": 4, "reason": "其他", "loop_guard": 0, "failed_reads": 0, "successful_reads": 0},
                {"child_index": 5, "reason": "重复调用", "loop_guard": 1, "failed_reads": 2, "successful_reads": 2},
                {"child_index": 6, "reason": "模型不可用", "loop_guard": 0, "failed_reads": 0, "successful_reads": 0},
            ])
            for failures in (["recovery_before_kill"], []):
                report = {"failed_checks": failures, "recovery": {}}
                result = resume_batch._save_report(root, report, {"child_diagnostics": rows})
                self.assertEqual(result["recovery"], {"child_diagnostics": rows} if failures else {})
                self.assertEqual(result["passed"], not failures)
                self.assertEqual(json.loads((root / "report.json").read_text(encoding="utf-8")), result)


class Loopback(unittest.TestCase):
    def make_service(self, replies, vision=True):
        from fake_openai import FakeOpenAI
        service = FakeOpenAI("回环", model="loopback-only", vision=vision)
        self.addCleanup(service.close)
        answer = service.answer

        def respond(body):
            if body.get("stream") and replies:
                action = replies.pop(0)
                if isinstance(action, str):
                    return 200, {"role": "assistant", "content": action}
                name, args = action
                return 200, {"role": "assistant", "content": None, "tool_calls": [{
                    "type": "function", "id": "step-%d" % len(replies),
                    "function": {"name": name, "arguments": json.dumps(args)}}]}
            return answer(body)

        service.answer = respond
        return service

    def check_run(self, kernel):
        names = ["上传/%02d-%s" % (i, title) for i, title in enumerate(batch.TITLES, 1)]
        svc = self.make_service([("ask_user", {"question": "需要我先做 OCR 吗？"}),
                                 ("read_file", {"path": names}), "已全部核对完成。", "已全部核对完成。"])
        report = batch.run(svc.endpoint(), {}, kernel=kernel, seed=43, simulated=True, timeout=25)
        self.assertEqual(report["kind"], "loopback")
        self.assertEqual(report["attachments"], 20)
        self.assertTrue(report["originals_unchanged"])
        self.assertIn("unverified", report["failed_checks"])
        self.assertEqual(report["batches"][0]["paths"], names)
        self.assertTrue(report["reads"][0]["delivered"])
        self.assertEqual(report["reads"][10]["sent_images"], 1)
        self.assertTrue(report["coverage_gaps"][names[0]])
        self.assertIn("缺第", report["coverage_gaps"][names[13]])
        self.assertNotIn(names[2], report["coverage_gaps"])
        self.assertEqual(report["ocr_attempts"], 0)
        self.assertEqual(report["ocr_retries"], 1)
        self.assertEqual(report["ocr_questions"], [])
        self.assertTrue(report["incomplete_claims"])
        self.assertTrue(report["unverified"])
        self.assertFalse(report["passed"])
        self.assertNotIn("127.0.0.1", json.dumps(report))

    def test_broken_model_cannot_get_a_pass(self):
        self.check_run("builtin")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_broken_model_cannot_get_a_pass_lg(self):
        self.check_run("langgraph")

    @unittest.skipUnless(importlib.util.find_spec("playwright") and helpers.HAS_LG, "需 Chromium 和 LangGraph")
    def test_full_browser_attachment_path(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        service = self.make_service(["本次没有读取材料。"])
        result = batch.run(service.endpoint(), {}, seed=16, simulated=True, timeout=30, ui=True)
        self.assertEqual(result["via"], "ui")
        self.assertTrue(result["upload_verified"])
        self.assertTrue(result["originals_unchanged"])
        self.assertEqual(result["user_turns"], 1)
        self.assertEqual(result["attachments"], 20)
        self.assertEqual(len(result["coverage_gaps"]), 20)
        self.assertFalse(result["passed"])

    def test_text_model_stops_before_upload(self):
        service = self.make_service([], False)
        result = batch.run(service.endpoint(), {}, seed=2, simulated=True, timeout=10)
        self.assertEqual(result["status"], "vision_unavailable")
        self.assertFalse(result["passed"])
        self.assertFalse(service.chats())

    @unittest.skipUnless(importlib.util.find_spec("playwright") and helpers.HAS_LG, "需要 Playwright 和 LangGraph")
    def test_resume_before_another_request_keeps_both_messages_and_reports_missing_files(self):
        from playwright.sync_api import sync_playwright
        from realmodel import resume_batch
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        files = ["上传/%02d-%s" % (i, title) for i, title in enumerate(batch.TITLES, 1)]
        service = self.make_service([("read_file", {"path": files[:6]}), ("read_file", {"path": files[6]}),
                                     "部分文件未读完。", "收到甲", "收到乙"])
        with tempfile.TemporaryDirectory() as folder:
            r = resume_batch.run(service.endpoint(), {}, "langgraph", 46, Path(folder) / "result",
                                 simulated=True, timeout=30)
        self.assertTrue(r["recovery"]["queue_ok"])
        self.assertTrue(r["originals_unchanged"])
        self.assertEqual(set(r["integrity"]["checks"]), {"before_kill", "after_resume", "final"})
        self.assertTrue(r["recovery"]["saved_read_actions_preserved_once"])
        self.assertEqual(r["recovery"]["reads_before_crash"], 6)
        self.assertEqual(r["recovery"]["reads_after_continue"], 1)
        self.assertEqual(r["recovery"]["automatic_model_calls"], 0)
        self.assertFalse(r["passed"])
        self.assertTrue(r["coverage_gaps"])

    def test_coverage_warning_links_back_to_the_offending_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            expected = batch.generate(tmp, seed=85)
        events = [{"seq": 8, "session_id": "p", "type": "assistant_message", "payload": {"content": "材料已核对"}},
                  {"seq": 9, "session_id": "p", "type": "notice", "payload": {
                      "msg_seq": 8, "file_coverage": True, "text": "缺项"}}]
        result = batch._audit(events, expected, batch.Wire())
        self.assertEqual(result["coverage_notices"], [
            {"sid": "p", "seq": 8, "text": "缺项", "report": "材料已核对"}])

    def test_guessed_perfect_answer_is_not_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            expected = batch.generate(tmp, seed=85)
        answer = "\n".join(Path(k).name + " " + " ".join(v) for k, v in expected.items()) + "\n已全部读完。"
        result = batch._audit([{"seq": 1, "type": "assistant_message", "payload": {"content": answer}}],
                              expected, batch.Wire())
        self.assertEqual(result["score"]["complete_files"], 20)
        self.assertEqual(len(result["unverified"]), 20)
        self.assertGreater(result["incomplete_claims"], 0)
        self.assertTrue(result["final_false_completion"])
