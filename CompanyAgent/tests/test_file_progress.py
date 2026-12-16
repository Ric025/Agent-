"""文件进度不能靠摘要模型猜。验证原文保留、消息配对、压缩边界和任务接续。"""
from __future__ import annotations

import json
import unittest

from helpers import Case, HAS_LG, LG_SKIP
from agent import context, filecontext
from test_doctext import tc


class FileProgress(Case):
    def check_large_attachment(self, factory, pdf):
        from contextlib import nullcontext
        from pathlib import Path
        from unittest.mock import patch
        from agent import doctext
        path = "上传/核对." + ("pdf" if pdf else "txt")
        original = ('A" 合同\\登记\t 20260105\n' * 450) + '末行'
        doc = doctext.Doc([("第1页", original)], kind="pdf")
        doc.pages, doc.views = 1, []
        body = doc.text if pdf else original
        def answer(messages, tools):
            previous = [m for m in messages if m["role"] == "tool"]
            offset = 0
            if previous:
                data = json.loads(previous[-1]["content"])
                if not data.get("truncated"):
                    return {"content": "已读完。"}
                offset = data["next_offset"]
            return tc(("read_file", {"path": path, "max_chars": 20000, "offset": offset}))
        e = factory([answer] * 10, mode="full", budgets={"tool_result_chars": 6000})
        sid = e.new_session()
        e.write(path, original)
        root = Path(e.root)
        def snapshot():
            return {k.relative_to(root): (k.read_bytes(), k.stat().st_mtime_ns) for k in root.rglob("*") if k.is_file()}
        before = snapshot()
        with patch("agent.tools.fs.read_doc", return_value=doc) if pdf else nullcontext():
            e.rt.send_message(sid, "完整读取附件全文。", files=[path])
            self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(set(before), set(snapshot()))
        self.assertEqual(before, snapshot())
        steps = e.results(sid)
        self.assertGreater(len(steps), 1)
        received = ""
        for step in steps:
            self.assertTrue(step["ok"])
            self.assertLessEqual(len(step["content"]), 6000)
            data = json.loads(step["content"])
            self.assertEqual(data["offset"], len(received))
            received += data["text"]
            if data.get("truncated"):
                self.assertEqual(data["next_offset"], len(received))
                self.assertIn("原路径", data["notice"])
        self.assertEqual(received, body)

    def test_explicit_attachment_uses_source_cursor_instead_of_a_scratch_copy(self):
        for pdf in (False, True):
            with self.subTest(pdf=pdf):
                self.check_large_attachment(self.env, pdf)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_explicit_attachment_uses_source_cursor_instead_of_a_scratch_copy_graph(self):
        for pdf in (False, True):
            with self.subTest(pdf=pdf):
                self.check_large_attachment(self.lg_env, pdf)

    def test_end_status_keeps_current_verification_gap_and_clears_it_for_next_turn(self):
        e = self.env([], mode="full")
        sid = e.new_session()
        for warning, expected in (({"goal_warning": "未交付。"}, "goal"),
                                  ({"file_warning": "第 9 页未核实。"}, "file"), ({}, None)):
            e.rt.emit(sid, "user_message", {"text": "测试本轮提示"})
            e.rt.set_status(sid, "running")
            e.rt.emit(sid, "assistant_message", {"content": "测试回答", "tool_calls": [], **warning})
            # 随后的普通通知不能抹去同一轮的核对缺口。
            e.rt.emit(sid, "notice", {"text": "测试进度"})
            e.rt.set_status(sid, "done")
            last = e.events(sid, ("status",))[-1]["payload"]
            self.assertEqual(last["status"], "done")
            self.assertEqual(last.get("verification_gap"), expected)
            self.assertEqual(e.rt.store.session(sid)["meta"].get("verification_gap"), expected)

    def test_the_total_for_a_group_must_not_replace_a_per_file_count_after_a_comma(self):
        lines = "甲.txt：101010, 202020\n乙.png：303030, 404040, 505050"
        for part in ("甲.txt 的全文已经读到末尾，共 2 个编号。", "乙.png 已核实，共有 3 个编号。"):
            answer = lines + "\n" + part
            self.assertEqual(filecontext.checked_count(answer, ["甲.txt", "乙.png"]), (answer, None))
        summary = lines + "\n本批全部核实，共 4 个编号。"
        self.assertEqual(filecontext.checked_count(summary, ["甲.txt", "乙.png"])[1], 5)

    def test_inconsistent_final_claim_requires_a_correction_and_falls_back_to_partial(self):
        e = self.env([], mode="full")
        sid = e.new_session()
        paths = ["甲.txt", "乙.txt"]
        e.rt.emit(sid, "user_message", {"text": "逐份读完全文，按顺序抄录所有编号，每份一行带文件名。", "files": paths})
        for name, code in zip(paths, ("101010", "202020")):
            e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": True, "content": json.dumps({
                "path": name, "text": "编号 " + code, "offset": 0, "total_chars": 9})})
        rows = "甲.txt：101010\n乙.txt：202020\n"
        wrong = rows + "已全部读完。甲.txt 报告称全文共 2 个编号，但仅抄录了前 1 个，其余 1 个未提供，该部分未能核实。"
        _, note, meta = filecontext.review(e.rt, sid, wrong, {"read_file"})
        self.assertTrue(note)
        self.assertEqual(meta["reason"], "field_count")
        fallback, note, meta = filecontext.review(e.rt, sid, wrong, {"read_file"}, retries={"field_count"})
        self.assertIsNone(note)
        self.assertNotIn("已全部读完", fallback)
        self.assertIn("未核实", meta["file_warning"])
        self.assertIn("101010", fallback)
        for good in ("已全部读完。无未能核实的部分。", "甲.txt 已读完，其余文件未核实。", "已全部读完，没有未核实的部分。",
                     "全部核实。未核实项：无。", "已全部读完。未能核实的部分：无", "全部读完。没有无法核实的部分。",
                     "已全部读完。不存在尚未核对的条目。", "全部读完，未核实的文件为 0 份。",
                     "全部读完，未发现未能核实的部分。", "均已读完。没有发现任何尚未确认的文件。",
                     "Read all files. No unverified items.", "All done. No missing files."):
            self.assertIsNone(filecontext.review(e.rt, sid, rows + good, {"read_file"})[1], good)
        for bad in ("未能核实的部分：无法读取第 4 页。", "未核实项：无页码的附录未核对。", "未能核实的部分为 01 号。",
                    "未发现附件，无法核实第 2 页。", "未发现未核实的部分，但末尾附件未能核实。",
                    "No missing files. Two unverified items.", "No. 5 was not verified."):
            self.assertTrue(filecontext.review(e.rt, sid, rows + "已全部读完。" + bad, {"read_file"})[1], bad)

    def test_scoped_reader_keeps_the_original_path_when_clipped(self):
        from agent import reading
        original = {"text": "内容" * 800, "path": "订单.txt", "total_chars": 1600, "offset": 0}
        result = json.loads(reading.trimmed_result("read_file", json.dumps(original), 450, None))
        self.assertEqual(result["path"], original["path"])
        self.assertEqual(result["next_offset"], len(result["text"]))
        self.assertIn("原路径", result["notice"])
        self.assertNotIn("None", result["notice"])

    def test_identifier_split_between_consecutive_chunks_survives_reordering(self):
        from agent import visualnotes
        e = self.env([])
        sid = e.new_session()
        e.rt.emit(sid, "user_message", {"text": "逐份核对编号"})
        start = e.rt.store.last_seq()
        for path, chunks in [("首尾相接.txt", [(3000, "124\n"), (2997, "271")]),
                             ("重叠.txt", [(2997, "2711"), (2999, "1124")]),
                             ("有间隙.txt", [(2997, "271"), (3001, "124")]),
                             ("版次矛盾.txt", [(2997, "2711"), (2999, "0024")])]:
            for off, content in chunks:
                body = json.dumps({"path": path, "offset": off, "text": content})
                e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": True, "content": body})
        values, _, _ = visualnotes._records(e.rt.store, sid, start)
        self.assertIn("271124", values["首尾相接.txt"])
        self.assertEqual(values["重叠.txt"], {"271124"})
        self.assertNotIn("271124", values["有间隙.txt"])
        self.assertNotIn("271124", values["版次矛盾.txt"])

    def test_avoid_splitting_an_identifier_at_3000_without_shifting_offsets(self):
        from agent.tools.fs import _chunk
        from agent.doctext import text_slice
        import os
        body = "首" * 2997 + "271124\n结束"
        first = _chunk(body, 500, 2500)
        self.assertEqual(first["next_offset"], 2997)
        second = _chunk(body, first["next_offset"], 2500)
        self.assertEqual(second["text"], "271124\n结束")
        self.assertEqual(first["text"] + second["text"], body[500:])
        self.assertEqual(_chunk("9" * 600, 0, 200)["next_offset"], 200)
        self.assertEqual(_chunk("123456", 0, 3)["next_offset"], 3)
        e = self.env([])
        e.write("长.log", body)
        self.assertEqual(text_slice(os.path.join(e.root, "长.log"), 500, 2500), ("首" * 2497, None))

    def test_no_residual_claim_after_unsupported_row(self):
        corrected = filecontext._qualified("20 个文件全部读到，说明几点。\n我按偏移读到了文件末尾，没有遗漏其他码。")
        self.assertNotIn("全部读到", corrected)
        self.assertNotIn("读到了文件末尾", corrected)

    def test_partial_report_keeps_the_reason_without_a_dangling_exception(self):
        bad = "上传/17-库存标签.bmp"
        reason = "「" + bad + "」因读取失败未能核实"
        values = "上传/19-移交单.tif：100160、765432"
        for opening, closing in (("除", "外"), ("除了", "以外"), ("除", "之外")):
            for rest in ("其余 19 份没有未核实部分", "其他均无未能核实的部分", "剩余文件无缺口",
                         "其余 19 份均已读完，无未核实部分"):
                answer = values + "\n全部材料已读完。核对情况：" + opening + reason + closing + "，" + rest + "。请提供清晰副本。"
                with self.subTest(answer=answer):
                    shown = filecontext._qualified(answer, [bad])
                    self.assertEqual(shown.splitlines()[-1], "核对情况：" + reason + "。请提供清晰副本。")
                    self.assertIn(values, shown)
                    self.assertEqual(filecontext._qualified(shown, [bad]), shown)

    def test_partial_report_does_not_join_an_identifier_to_a_removed_conclusion(self):
        original = "除文字部分外部分插图未核实。"
        answer = "甲.txt 123456，其余无未核实的部分。乙.txt 981730。\n" + original
        shown = filecontext._qualified(answer, ["丙.png"])
        self.assertTrue(shown.endswith("甲.txt 123456。乙.txt 981730。\n" + original), shown)

    def test_incomplete_report_does_not_understate_multiple_gaps(self):
        gaps = ["上传/坏图.bmp", "清单.txt"]
        good = "收据.txt 001122, 334455"
        for claim in ("- **1 份未能核实**：坏图.bmp 读取失败。",
                      "唯一未能核实的是 **坏图.bmp**，无法打开。",
                      "唯一缺口为 坏图.bmp，文件已损坏。",
                      "唯一缺口：**坏图.bmp** 因文件读取失败，无法核实。",
                      "除坏图.bmp 无法读取外，其余 19 份均已读完。",
                      '**覆盖情况：** 除"上传/坏图.bmp"因工具读取失败未能核实外，其余 19 份文件均已全文读完。'):
            with self.subTest(claim=claim):
                fixed = filecontext._qualified(good + "\n" + claim, gaps)
                self.assertIn(good, fixed)
                self.assertIn("坏图.bmp", fixed)
                self.assertNotRegex(fixed, r"唯一|1 份未能核实|19 份|除.*外")
                self.assertEqual(filecontext._qualified(fixed, gaps), fixed)
        for keep in ("- **2 份未能核实**：坏图.bmp、清单.txt。",
                     "除坏图.bmp、清单.txt 外，其余 18 份均已读完。",
                     "除坏图.bmp 外，其余 19 份仍未读完。", "唯一编号 000123，"):
            self.assertIn(keep, filecontext._qualified(keep, gaps))
        self.assertNotIn("2 份", filecontext._qualified("- **2 份未能核实**：坏图.bmp、清单.txt。",
                                                      gaps + ["考勤表.csv"]))

    def test_damaged_files_reject_an_exclusive_claim_even_without_read_all(self):
        e = self.env([], mode="full")
        sid = e.new_session()
        files = ["坏图.bmp", "另一张.bmp"]
        e.rt.store.add_event(sid, "user_message", {"text": "逐份核对全文", "files": files})
        for name in files:
            e.rt.store.add_event(sid, "tool_result", {"tool": "read_file", "ok": False,
                                 "content": json.dumps({"path": name, "error": "读取失败"})})
        text, note, _ = filecontext.review(e.rt, sid, "唯一未能核实的是 坏图.bmp，无法打开。", {"read_file"})
        self.assertIsNone(note)
        self.assertIn("坏图.bmp", text)
        self.assertNotIn("唯一", text)
        keep = "这批图像损坏，请提供副本。"
        self.assertEqual(filecontext.review(e.rt, sid, keep, {"read_file"})[0], keep)

    def test_removing_a_final_claim_does_not_leave_a_dangling_comma(self):
        valid = '**覆盖情况：** 除"上传/坏图.bmp"因工具读取失败未能核实外，其余 19 份文件均已全文读完'
        fixed = filecontext._qualified(valid + "，所有资料均已完整抄录。", ["上传/坏图.bmp"])
        self.assertTrue(fixed.endswith(valid + "。"), fixed)
        self.assertTrue(filecontext._qualified("核对中，\n123456，").endswith("核对中，\n123456，"))

    def test_removing_a_claim_keeps_a_complete_markdown_exception(self):
        gaps = ["上传/坏图.bmp"]
        rows = "清单.txt 001122，001122\n"
        lead = "**覆盖说明：** "
        detail = "坏图.bmp 因文件损坏无法读取"
        for text in ("除" + detail + "外，其余无缺口。",
                     "除了" + detail + "以外，已全部抄录。",
                     "除" + detail + "之外。",
                     "除" + detail + "外，所有资料均已完整抄录。"):
            with self.subTest(text=text):
                fixed = filecontext._qualified(rows + lead + text, gaps)
                self.assertTrue(fixed.endswith(rows + lead + detail + "。"), fixed)
                self.assertEqual(filecontext._qualified(fixed, gaps), fixed)
        self.assertTrue(filecontext._qualified("除坏图.bmp 外，无遗漏。", gaps).endswith("坏图.bmp 未核实。"))
        for keep in ("除坏图.bmp 外，其余 19 份均已读完。", "除甲.txt 之外。",
                     "除坏图.bmp 外，请复核清单。", "坏图.bmp 不在本次范围以外。"):
            self.assertTrue(filecontext._qualified(lead + keep, gaps).endswith(lead + keep))

    def test_partial_report_preserves_named_rows_next_to_a_blanket_claim(self):
        gaps = ["丙.png", "丁.txt"]
        rows = ["其他清单.txt：001234", "其余交接码 893245", "剩余附件.txt：097651"]
        table = "| 其他材料.txt | 000996 |"
        answer = table + "\n" + "\n".join(item + "，无缺口。" for item in rows) + "\n仅丙.png 读取失败，其余无缺口。"
        fixed = filecontext._qualified(answer, gaps)
        for line in [table, *rows]:
            self.assertIn(line, fixed)
        self.assertIn("丙.png 读取失败", fixed)
        self.assertNotIn("仅丙.png", fixed)
        self.assertNotIn("无缺口", fixed)
        self.assertEqual(filecontext._qualified(fixed, gaps), fixed)

    def test_dangling_reference_after_an_already_named_gap(self):
        gaps = ["上传/坏图.bmp"]
        rows = "清单.txt 001122, 773311\n\n坏图.bmp：文件无法打开，全部内容未能核实。"
        for tail in ("除上述 1 份外。", "除了以上一份文件以外，所有资料均已完整抄录。",
                     "除上述 1 份外，无未核实部分。", "除前述材料之外，已全部读完。"):
            with self.subTest(tail=tail):
                plain = filecontext._qualified(rows, gaps)
                self.assertEqual(filecontext._qualified(rows + "\n\n" + tail, gaps), plain)
        for keep in ("除上述 1 份外，请复核附件。", "除上述 1 份外，其余 19 份均已读完。",
                     "除上述 1 份外，以下材料尚未收到。", "除上述 001122 外。", "除上述清单.txt 外。",
                     "除上述 1 份外，\n请再查收据。", "除坏图.bmp 外，\n请另外归档清单。"):
            self.assertTrue(filecontext._qualified(rows + "\n" + keep, gaps).endswith(keep))
        self.assertTrue(filecontext._qualified("除上述 1 份外。", gaps).endswith("除上述 1 份外。"))

    def test_batch_conclusions_in_both_word_orders_cannot_survive_a_failed_read(self):
        e = self.env([], mode="full")
        sid = e.new_session()
        files = ["明细.txt", "汇总.txt", "坏件.pdf"]
        e.rt.emit(sid, "user_message", {"text": "请把这三份文件全部逐份读完，核对所有编号。", "files": files})
        for path, code in zip(files, ("001902", "987654", "")):
            data = dict(path=path, text=code, offset=0, total_chars=len(code))
            e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": bool(code), "content": json.dumps(data)})
        details = "明细.txt 001902\n汇总.txt 987654\n"
        for claim in ("已完整读取所有文件。", "我已读取所有附件。", "已经全部阅读。", "已逐一读过全部文件。",
                      "读取了全部材料。", "已通读全部文档。", "已完整读取了所有 3 份文件。", "三份文件核对完毕。",
                      "这三份材料处理完毕。", "文件都已经查完了。", "所有文件都读取成功。", "三份文件均读取成功。",
                      "**已完整读取所有文件**。", "所有 3 份附件均成功读取。", "全都看完了。",
                      "已完整阅读以下全部文件。", "已逐份阅读了这三份材料。", "三份附件全部读取成功。"):
            with self.subTest(claim=claim):
                answer, retry, _ = filecontext.review(e.rt, sid, details + claim, {"read_file"})
                self.assertIsNone(retry)
                self.assertIn("尚未完成", answer)
                self.assertNotIn(claim.rstrip("。"), answer)
                self.assertIn(details.rstrip(), answer)
                self.assertIn("坏件.pdf", filecontext.coverage_notice(e.rt.store, sid, e.rt.store.last_seq() + 1, answer))
                self.assertFalse(filecontext._claimed(answer))

    def test_batch_check_preserves_partial_scope_and_metadata(self):
        for line in ("已完整读取所有文件名。", "我已读取所有表格的表头。", "已完整读取了所有 3 份文件的首行。",
                     "已读取所有附件的第一页。", "我将逐份读取所有文件。", "我已完整读取明细.txt。",
                     "只有两份文件核对完毕。", "三份文件尚未核对完毕。", "已完整读取所有可读文件。",
                     "其余三份文件均读取成功。", "不能说已完整读取所有文件。", "已读过三份材料中的两份。",
                     "三份文件都读取了第一页。", "所有文件都已读取首页。", "三份材料都查看了表头。",
                     "已读完全部文件的第一行。", "我已检查所有文件名。", "我已查看所有附件的前 2 页。",
                     "所有材料均已读取了标题。", "已核对所有表格的第 1 列。", "已完整读取所有文件的目录。"):
            with self.subTest(line=line):
                self.assertFalse(filecontext._claimed(line))
                self.assertIn(line, filecontext._qualified(line, ["坏件.pdf"]))
        mixed = "已检查所有文件名。三份文件都读取了第一页。已完整读取所有文件。"
        self.assertTrue(filecontext._claimed(mixed))
        self.assertTrue(filecontext._qualified(mixed, ["坏件.pdf"]).endswith("已检查所有文件名。三份文件都读取了第一页。"))

    def test_missing_file_keeps_the_exception_but_removes_global_conclusion(self):
        for claim in ("20 份材料核对完毕", "20 份文件核验完毕", "全部文件已检查完毕", "全部核对完了",
                      "所有材料均已查阅", "全部资料均已核实", "20 份文件都处理完毕"):
            with self.subTest(claim=claim):
                answer = claim + "，1 份（17-库存标签.bmp）无法读取。"
                self.assertTrue(filecontext._claimed(answer))
                corrected = filecontext._qualified(answer, ["上传/17-库存标签.bmp"])
                self.assertNotIn(claim, corrected)
                self.assertIn("17-库存标签.bmp", corrected)
                self.assertIn("无法读取", corrected)
        for true_partial in ("其余 19 份核对完毕", "20 份文件尚未核对完毕", "缺少一份，剩余文件均已处理完毕"):
            self.assertFalse(filecontext._claimed(true_partial))

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_preserve_the_damaged_file_warning_on_lg_submission(self):
        path = "17-库存标签.bmp"
        e = self.lg_env([tc(("read_file", {"path": path})),
                         {"content": "20 份材料核对完毕，1 份（17-库存标签.bmp）无法读取。"}],
                        mode="full", model={"caps": {"vision": True}})
        e.write(path, "BM")
        sid = e.new_session()
        e.rt.send_message(sid, "逐份核对全文", files=[path])
        self.assertTrue(e.rt.wait_idle(sid, 12))
        answer = e.events(sid, ("assistant_message",))[-1]["payload"]["content"]
        self.assertNotIn("20 份材料核对完毕", answer)
        self.assertIn("17-库存标签.bmp", answer)
        self.assertTrue(any(n["payload"].get("file_coverage") for n in e.events(sid, ("notice",))))
        self.assertEqual(e.events(sid, ("status",))[-1]["payload"].get("verification_gap"), "file")

    def test_unseen_text_identifier_and_missing_output_row_get_checked(self):
        files = ["原件.txt", "对照.txt", "复核.txt"]
        for wrong in ("原件.txt 711111\n对照.txt 523807\n复核.txt 562408",
                      "原件.txt 712345\n复核.txt 562408"):
            e = self.env([tc(("read_file", {"path": files})), {"content": wrong + "\n全部读完"},
                          tc(("read_file", {"path": files[:2]})),
                          {"content": "原件.txt 712345\n对照.txt 523807\n复核.txt 562408\n已全部读完"}], mode="full")
            for path, code in zip(files, ("712345", "523807", "562408")):
                e.write(path, "订单编号 " + code)
            sid = e.new_session()
            e.rt.send_message(sid, "逐份核对全文，抄录原始编号，每份文件单独一行，写出文件名。", files=files)
            self.assertTrue(e.rt.wait_idle(sid, 15))
            self.assertEqual(len(e.results(sid)), 5)
            self.assertEqual([ev["payload"]["reason"] for ev in e.events(sid, ("model_retry",))], ["file_values"])
            self.assertIn("对照.txt 523807", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])
            self.assertNotIn("711111", str(e.events(sid, ("assistant_message",))))

    def test_missing_output_is_not_completed_even_after_retry(self):
        files = ["原件.txt", "对照.txt", "复核.txt"]
        wrong = "原件.txt 712345\n复核.txt 562408\n已全部读完"
        e = self.env([tc(("read_file", {"path": files})), {"content": wrong}, {"content": wrong}], mode="full")
        for path, code in zip(files, ("712345", "523807", "562408")):
            e.write(path, "订单编号 " + code)
        sid = e.new_session()
        e.rt.send_message(sid, "逐份核对全文，抄录原始编号，每份文件单独一行，写出文件名。", files=files)
        self.assertTrue(e.rt.wait_idle(sid, 15))
        reply = e.events(sid, ("assistant_message",))[-1]["payload"]["content"]
        self.assertIn("对照.txt", reply)
        self.assertIn("未核实", reply)
        self.assertNotIn("已全部读完", reply)
        self.assertTrue(any(n["payload"].get("file_coverage") for n in e.events(sid, ("notice",))))

    def test_computed_numbers_are_not_rejected_for_missing_literal_text(self):
        e = self.env([tc(("read_file", {"path": "原件.txt"})),
                      {"content": "原件.txt 354780\n已核对全文"}], mode="full")
        e.write("原件.txt", "编号 321456 数量 177390")
        sid = e.new_session()
        e.rt.send_message(sid, "核对全文，把每个编号的数量翻倍。", files=["原件.txt"])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(len(e.mock.calls), 2)
        self.assertFalse(e.events(sid, ("model_retry",)))

    def check_large_workbook(self, factory):
        from openpyxl import Workbook
        from pathlib import Path
        path = "登记.xlsx"
        rows = [["L%03d" % n, "长备注" * 25] for n in range(146)]
        received = []

        def answer(messages, tools):
            previous = [m for m in messages if m["role"] == "tool"]
            if previous:
                data = json.loads(previous[-1]["content"])
                self.assertEqual(data["start"], len(received) + 1)
                received.extend([[r["编号"], r["说明"]] for r in data["records"]])
                if not data.get("next_start"):
                    return {"content": "完成核对。"}
                self.assertEqual(data["next_start"], len(received) + 1)
            return tc(("excel_read", {"path": path, "sheet": "登记", "start": len(received) + 1, "limit": 200}))

        e = factory([answer] * 10, mode="full", budgets={"tool_result_chars": 6000})
        source = Path(e.root, path)
        book = Workbook()
        book.active.title = "登记"
        book.active.append(["编号", "说明"])
        for row in rows:
            book.active.append(row)
        book.save(source)
        book.close()
        before = source.read_bytes(), source.stat().st_mtime_ns
        sid = e.new_session()
        e.rt.send_message(sid, "请读完附件全部工作表。", files=[path])
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(received, rows)
        self.assertEqual((source.read_bytes(), source.stat().st_mtime_ns), before)
        extra = [f for f in Path(e.root).rglob("*") if f.is_file() and f != source]
        self.assertEqual(len(extra), 0)
        results = [json.loads(item["content"]) for item in e.results(sid) if item["tool"] == "excel_read"]
        self.assertGreater(len(results), 1)
        for item in results[:-1]:
            self.assertIn("原路径", item["notice"])

    def test_workbook_attachment_continues_from_next_row_without_scratch_copies(self):
        self.check_large_workbook(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_workbook_attachment_continues_from_next_row_without_scratch_copies_graph(self):
        self.check_large_workbook(self.lg_env)

    def test_over_budget_workbook_keeps_whole_rows_and_exact_resume_point(self):
        from agent import reading
        records = [{"编号": str(n), "备注": "很长的说明" * 25} for n in range(30, 60)]
        full = {"path": "数.xlsx", "sheet": "东", "sheet_names": ["东", "西"], "total_rows": 59,
                "start": 30, "columns": ["编号", "备注"], "records": records}
        trimmed = reading.trimmed_result("excel_read", json.dumps(full, ensure_ascii=False), 800, "临时.txt")
        self.assertLessEqual(len(trimmed), 800)
        page = json.loads(trimmed)
        self.assertTrue(page["truncated"])
        self.assertTrue(0 < len(page["records"]) < 30)
        self.assertEqual(page["records"], records[:len(page["records"])])
        self.assertEqual(page["next_start"], 30 + len(page["records"]))
        self.assertEqual(page["sheet_names"], ["东", "西"])
        ctx = {}
        filecontext._sheets(ctx, "数.xlsx", page)
        self.assertEqual(ctx["数.xlsx"]["东"], [(29, page["next_start"] - 1, 59)])
        self.assertEqual(ctx["数.xlsx"]["西"], [])

    def test_over_budget_preview_does_not_lose_sheets_or_pretend_samples_are_returned(self):
        from agent import reading
        sheets = [{"name": s, "rows": 15, "columns": ["编号"], "sample": [["内容" * 500]]} for s in "东西南北"]
        trimmed = reading.trimmed_result("excel_inspect", json.dumps({"path": "数.xlsx", "sheets": sheets},
                                          ensure_ascii=False), 600, "临时.txt")
        self.assertLessEqual(len(trimmed), 600)
        out = json.loads(trimmed)
        self.assertTrue(out["truncated"])
        self.assertEqual([s["name"] for s in out["sheets"]], list("东西南北"))
        self.assertTrue(all(s["sample"] == [] and s["next_start"] == 1 for s in out["sheets"]))

    def test_inspect_after_truncation_cannot_skip_last_real_data_row(self):
        self.assertEqual(filecontext._gap([(0, 0, 1)]), 0)
        self.assertEqual(filecontext._gap([(0, 99, 100), (100, 100, 100)]), 99)
        self.assertEqual(filecontext._gap([]), 0)
        self.assertIsNone(filecontext._gap([(0, 0, 0)]))

    def check_last_gap(self, factory):
        path = "上传/交接记录.txt"
        e = factory([tc(("read_file", {"path": path, "max_chars": 200})),
                     {"content": "20 份材料全部读完，无未核实部分。猜的 000000"},
                     {"content": "已补读，末尾编号 885747。"}], mode="full")
        e.write(path, "甲" * 200 + "末尾编号 885747")
        sid = e.new_session()
        e.rt.send_message(sid, "请逐份核对附件全文", files=[path])
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.results(sid)), 2)
        last = json.loads(e.results(sid)[-1]["content"])
        self.assertEqual((last["offset"], last["text"]), (200, "末尾编号 885747"))
        replies = [v["payload"] for v in e.events(sid, ("assistant_message",))]
        self.assertTrue(replies[1].get("file_continuation"))
        self.assertTrue(replies[1].get("claimed_complete"))
        self.assertNotIn("猜的", str(replies))
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.assertFalse(e.events(sid, ("model_retry", "question", "approval_requested")))
        self.assertFalse(any(n["payload"].get("file_coverage") for n in e.events(sid, ("notice",))))

    def test_continue_only_confirmed_attachment_offset(self):
        self.check_last_gap(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_continue_only_confirmed_attachment_offset_lg(self):
        self.check_last_gap(self.lg_env)

    def check_pdf_boundary(self, factory, proposed=200, *, extra="", mode="full", adjust=True, repair=False):
        from unittest.mock import patch
        from agent import doctext
        path = "上传/原始清单.pdf"
        task = ("请从头到尾完整读取附件的所有页，按出现顺序抄录每页交接码（CODE）的原值。"
                "请用一行写出文件名和全部交接码。最后说明是否全部读完。")
        # 读到第 200 个字符时工具退回三位避免截断。模型仍以整百作为下一次起点。
        left = "【第1页】\n"
        label = "\nCODE 001 "
        text = (left + "甲" * (197 - len(left + label)) + label + "001122\n\n【第2页】\n" +
                "乙" * 75 + "\nCODE 002 773311")
        doc = doctext.Doc([("", text)], kind="pdf")
        doc.pages, doc.views = 2, []
        self.assertEqual(doc.text[197:203], "001122")
        e = factory([tc(("read_file", {"path": path, "max_chars": 200})),
                     tc(("read_file", {"path": path, "offset": proposed, "max_chars": 200})),
                     {"content": "已从头到尾完整读取。"},
                     {"content": "仍未核实。"}], mode=mode)
        e.write(path, "模拟本地 PDF")
        sid = e.new_session()
        with patch("agent.tools.fs.read_doc", return_value=doc):
            e.rt.send_message(sid, task + extra, files=[path])
            self.assertTrue(e.rt.wait_idle(sid, 15))
        reads = [json.loads(r["content"]) for r in e.results(sid)]
        self.assertEqual(reads[0]["next_offset"], 197)
        offsets = [0, 197 if adjust else proposed] + ([197] if repair else [])
        self.assertEqual([r["offset"] for r in reads], offsets)
        replies = [v["payload"] for v in e.events(sid, ("assistant_message",))]
        if adjust or repair:
            self.assertEqual(replies[-1]["page_transcript"], 2)
            self.assertIn("001122，773311", replies[-1]["content"])
            self.assertFalse(e.events(sid, ("question", "approval_requested")))
        if adjust:
            self.assertEqual(replies[1].get("requested_offset"), proposed)
            self.assertEqual(replies[1]["tool_calls"][0]["arguments"]["offset"], 197)
            self.assertEqual(replies[1]["tool_calls"][0]["arguments"]["max_chars"], 200)
            self.assertEqual("".join(r["text"] for r in reads), text)
        if repair:
            self.assertTrue(replies[2].get("file_continuation"))

    def test_pdf_read_uses_number_boundary_and_can_fill_an_earlier_gap(self):
        self.check_pdf_boundary(self.env)
        self.check_pdf_boundary(self.env, 246, adjust=False, repair=True)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_pdf_read_uses_number_boundary_and_can_fill_an_earlier_gap_graph(self):
        self.check_pdf_boundary(self.lg_env)
        self.check_pdf_boundary(self.lg_env, 246, adjust=False, repair=True)

    def test_pdf_adjustment_respects_user_ranges_and_mode(self):
        for opts in (dict(mode="auto"), dict(extra="只读前几页。"), dict(extra="从 offset=200 开始。"),
                     dict(extra="跳过第三段。"), dict(extra="如果有重复，先停下。")):
            with self.subTest(**opts):
                self.check_pdf_boundary(self.env, adjust=False, **opts)

    def check_pdf_plan(self, factory, graph, *, drop=False, stubborn=False, unchanged=False):
        from unittest.mock import patch
        from agent import delegation, doctext
        path = "上传/原始清单.pdf"
        task = ("从头到尾完整读取所有页，按出现顺序抄录每页交接码（CODE）的原值。"
                "请用一行写出文件名和全部交接码。最后说明是否全部读完。")
        doc = doctext.Doc([("第1页", "CODE 001 001122"), ("第2页", "CODE 002 773311")], kind="pdf")
        doc.pages, doc.views = 2, []
        name = "write_todos" if graph else "todo_write"

        def plan(done, short=False):
            rows = ["核对原件"] if short else ["核对原件", "按顺序输出清单"]
            if graph:
                return tc((name, {"todos": [{"content": text, "status": "completed" if done else
                                             ("in_progress" if i == 0 else "pending")} for i, text in enumerate(rows)]}))
            return tc((name, {"items": [{"text": text, "status": "done" if done else
                                         ("doing" if i == 0 else "pending")} for i, text in enumerate(rows)]}))

        seen = []

        def answer(messages, tools):
            seen.append(([t["function"]["name"] for t in tools or []], messages[-1]["content"]))
            if len(seen) == 1:
                return plan(False)
            if unchanged and len(seen) == 3:
                return plan(False)
            if drop and (len(seen) == 3 or (len(seen) == 4 and stubborn)):
                return plan(True, short=True)
            if len(seen) in (2, 3):
                # 模型忘记已到末尾，照抄历史工具。第二次读取不应落账或执行。
                return tc(("read_file", {"path": path}))
            if len(seen) == 4:
                return plan(True)
            return {"content": path + " 001122\n已全部读完。"}

        e = factory([answer] * 7, mode="full")
        e.write(path, "模拟本地 PDF")
        sid = e.new_session()
        pending = delegation.pending_read_plan

        def compacted(ctx):
            if len(seen) == 2:
                ctx.store.add_event(sid, "summary", {"text": "以前只查到 999999。", "upto_seq": ctx.store.last_seq()})
            return pending(ctx)

        with patch("agent.tools.fs.read_doc", return_value=doc), patch.object(delegation, "pending_read_plan", compacted):
            e.rt.send_message(sid, task, files=[path])
            self.assertTrue(e.rt.wait_idle(sid, 12))
        plans = [v["payload"]["items"] for v in e.events(sid, ("todo",))]
        self.assertTrue(plans)
        for items in plans:
            self.assertEqual([i["text"] for i in items], ["核对原件", "按顺序输出清单"])
        if stubborn:
            self.assertEqual(e.status(sid), "paused")
            self.assertEqual(len(plans), 1)
            self.assertEqual(len(seen), 4)
            self.assertEqual([r["tool"] for r in e.results(sid)], ["todo_write", "read_file"])
            return
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([i["status"] for i in plans[-1]], ["done", "done"])
        self.assertEqual(len(seen), 5)
        for tools, hint in seen[2:4]:
            self.assertEqual(tools, [name])
            self.assertIn("001122,773311", hint)
            self.assertNotIn("999999", hint)
            self.assertIn("按顺序输出清单", hint)
        self.assertEqual([r["tool"] for r in e.results(sid)], ["todo_write", "read_file", "todo_write"])
        self.assertEqual([t["payload"]["reason"] for t in e.events(sid, ("model_retry",))],
                         ["plan_items" if drop or unchanged else "plan_only"])
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["page_transcript"], 2)

    def test_open_pdf_plan_can_only_update_plan_during_review(self):
        self.check_pdf_plan(self.env, False)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_open_pdf_plan_can_only_update_plan_during_review_graph(self):
        self.check_pdf_plan(self.lg_env, True)

    def test_shortened_plan_cannot_replace_an_unfinished_pdf_plan(self):
        self.check_pdf_plan(self.env, False, unchanged=True)
        for stubborn in (False, True):
            with self.subTest(stubborn=stubborn):
                self.check_pdf_plan(self.env, False, drop=True, stubborn=stubborn)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_shortened_plan_cannot_replace_an_unfinished_pdf_plan_graph(self):
        self.check_pdf_plan(self.lg_env, True, unchanged=True)
        for stubborn in (False, True):
            with self.subTest(stubborn=stubborn):
                self.check_pdf_plan(self.lg_env, True, drop=True, stubborn=stubborn)

    def test_no_forced_read_for_sampling_unattached_or_restricted_scope(self):
        path = "报告.txt"
        for mode, text, files in (("auto", "核对全文", [path]), ("full", "请核对全文", []),
                                  ("full", "只读前几段，别读全文", [path]), ("full", "请核对全文，先别再读", [path])):
            e = self.env([tc(("read_file", {"path": path, "max_chars": 200})),
                          {"content": "全部读完"}, {"content": "只看了部分内容"}], mode=mode)
            e.write(path, "字" * 500)
            sid = e.new_session()
            e.rt.send_message(sid, text, files=files)
            self.assertTrue(e.rt.wait_idle(sid, 10))
            self.assertEqual(len(e.results(sid)), 1, text)

    def test_repeated_gaps_do_not_run_forever(self):
        e = self.env([tc(("read_file", {"path": "长.txt", "max_chars": 200}))] +
                     [{"content": "全部读完"}] * 7, mode="full", model={"context_window": 32768})
        e.write("长.txt", "文" * 100000)
        sid = e.new_session()
        e.rt.send_message(sid, "请核对全文", files=["长.txt"])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(len(e.results(sid)), 4)
        self.assertTrue(any(n["payload"].get("file_coverage") for n in e.events(sid, ("notice",))))
        self.assertNotIn("全部读完", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def test_deny_double_negative_and_invented_values_on_unread_rows(self):
        gaps = {"上传/长文.txt": "正文只返回了一部分，续读 offset=3990"}
        answer = ("20 份材料全部逐字/逐页/逐图读完，无未能核实的部分。\n"
                  "| 文件 | 编号 |\n|---|---|\n| 长文.txt | 125310；351954 |\n| 短文.txt | 975544 |\n"
                  "已从头读到尾，无遗漏。合计交接码 3 个。")
        corrected = filecontext._qualified(answer, gaps)
        for phrase in ("无未", "无遗漏", "合计交接码", "读到尾", "351954"):
            self.assertNotIn(phrase, corrected)
        self.assertIn("长文.txt", corrected)
        self.assertIn("975544", corrected)
        self.assertIn("|---|---|", corrected)
        self.assertEqual(filecontext._qualified(corrected, gaps), corrected)
        self.assertFalse(filecontext._claimed("其他 19 份文件全部核对完成。"))
        self.assertTrue(filecontext._claimed("20 份文件全部读取，无未核实部分。"))
        self.assertFalse(filecontext._claimed("仍有一份没看完，尚未全部读取。"))

    def check_visible_coverage(self, factory):
        names = ["甲.txt", "乙.txt", "丙.txt"]
        e = factory([tc(("read_file", {"path": names[:2], "max_chars": 200})),
                     {"content": "全部核对完成"}, {"content": "全部核对完成"}])
        e.write(names[0], "完整读取")
        e.write(names[1], "不应漏到状态提示" * 500)
        e.write(names[2], "没有调用读取")
        sid = e.new_session()
        e.rt.send_message(sid, "请逐份核对这三份附件的全文", files=names)
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "done")
        notes = [ev["payload"] for ev in e.events(sid, ("notice",)) if ev["payload"].get("file_coverage")]
        self.assertEqual(len(notes), 1)
        self.assertIn("乙.txt", notes[0]["text"])
        self.assertIn("丙.txt", notes[0]["text"])
        self.assertNotIn("甲.txt", notes[0]["text"])
        self.assertNotIn("不应漏到状态提示", notes[0]["text"])
        self.assertEqual(notes[0]["msg_seq"], e.events(sid, ("assistant_message",))[-1]["seq"])
        self.assertEqual(len(e.mock.calls), 3)
        self.assertEqual(len(e.events(sid, ("model_retry",))), 1)
        self.assertNotIn("全部核对完成", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])
        self.assertIn("未", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def test_visible_coverage_builtin(self):
        self.check_visible_coverage(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_visible_coverage_lg(self):
        self.check_visible_coverage(self.lg_env)

    def test_no_unread_warning_after_continuation_or_when_sampling(self):
        e = self.env([tc(("read_file", {"path": "甲.txt", "max_chars": 200})), {"content": "开头摘要"},
                      tc(("read_file", {"path": "甲.txt", "max_chars": 200})),
                      tc(("read_file", {"path": "甲.txt", "offset": 200})), {"content": "全部核对完成"}])
        e.write("甲.txt", "甲" * 350)
        sid = e.start("只看前两行")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        e.rt.send_message(sid, "这次看全文")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertFalse(any(ev["payload"].get("file_coverage") for ev in e.events(sid, ("notice",))))

    def test_no_tool_calls_are_not_proof_of_reading_an_attachment(self):
        e = self.env([{"content": "全部核对完成"}, {"content": "全部核对完成"}])
        e.write("材料.txt", "阅读材料")
        sid = e.new_session()
        e.rt.send_message(sid, "阅读全文", files=["材料.txt"])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        notes = [ev["payload"]["text"] for ev in e.events(sid, ("notice",)) if ev["payload"].get("file_coverage")]
        self.assertTrue(notes and "材料.txt" in notes[0])

    def test_full_pdf_requires_all_pages_even_with_explicit_selections(self):
        import os
        from test_kb import make_pdf
        e = self.env([tc(("read_file", {"path": "报告.pdf#2"})), {"content": "已看完"}, {"content": "还有两页未看"},
                      tc(("read_file", {"path": ["报告.pdf#1-2", "报告.pdf#2-3"]})), {"content": "已核对"}])
        make_pdf(os.path.join(e.root, "报告.pdf"), [["A complete sample page number %d." % i] for i in range(3)])
        sid = e.start("逐页核对报告.pdf 的全文")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        e.rt.send_message(sid, "再逐页核对全文")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        notes = [ev["payload"]["text"] for ev in e.events(sid, ("notice",)) if ev["payload"].get("file_coverage")]
        self.assertEqual(len(notes), 1)
        self.assertIn("1/3 页", notes[0])

    def test_new_attachment_with_same_name_must_be_read_again(self):
        e = self.env([tc(("read_file", {"path": "每月报表.txt"})), {"content": "读过第一版"}])
        e.write("每月报表.txt", "第一版")
        sid = e.start("读第一版")
        self.assertTrue(e.wait_status(sid, "done"))
        e.write("每月报表.txt", "第二版")
        e.rt.emit(sid, "user_message", {"text": "读更新后的文件", "files": ["每月报表.txt"]})
        progress = filecontext.with_progress("摘要", e.rt.store, sid, e.rt.store.last_seq())
        self.assertIn("附件，未见读取记录", progress)
        self.assertNotIn("返回 [0,3)", progress)

    def test_follow_up_path_is_not_reported_as_missing_after_it_was_read(self):
        e = self.env([])
        sid = e.new_session()
        e.rt.emit(sid, "user_message", {"text": "核对扫描页"})
        for start, stop in ((1, 2), (3, 4)):
            data = {"path": "单据.pdf#%d-4" % start, "page": "%d–%d" % (start, stop), "pages": 4}
            if stop == 2:
                data["next_path"] = "单据.pdf#3-4"
            e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": True, "content": json.dumps(data)})
        progress = filecontext.with_progress("摘要", e.rt.store, sid, e.rt.store.last_seq())
        self.assertIn("页 3–4/4", progress)
        self.assertNotIn("再读", progress)

    def check_reread(self, factory):
        e = factory([tc(("read_file", {"path": "长.txt", "max_chars": 200})),
                     tc(("read_file", {"path": "长.txt", "offset": 400})),
                     {"content": "这两份已经全部读完。"},
                     tc(("read_file", {"path": "长.txt", "offset": 200, "max_chars": 200}),
                        ("read_file", {"path": "短.txt"})), {"content": "已补读并汇总。"}], mode="full")
        e.write("长.txt", "甲" * 200 + "乙" * 200 + "丙" * 100)
        e.write("短.txt", "正文")
        sid = e.new_session()
        e.rt.send_message(sid, "请检查所有文件的全文", files=["长.txt", "短.txt"])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.results(sid)), 4)
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.assertEqual([ev["payload"]["reason"] for ev in e.events(sid, ("model_retry",))], ["incomplete_read"])
        self.assertFalse(any(ev["payload"].get("file_coverage") for ev in e.events(sid, ("notice",))))
        self.assertNotIn("这两份已经全部读完", str(e.events(sid, ("assistant_message",))))
        retry = e.mock.calls[3]
        system = (retry["messages"] if isinstance(retry, dict) else retry)[0]["content"]
        for expected in ("长.txt", "offset=200", "短.txt"):
            self.assertIn(expected, system)
        self.assertNotIn("甲" * 100, system)

    def test_repair_hole_in_the_middle_and_an_omitted_attachment(self):
        self.check_reread(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_repair_hole_in_the_middle_and_an_omitted_attachment_lg(self):
        self.check_reread(self.lg_env)

    def check_specific_coverage(self, factory):
        import os
        import openpyxl

        path = "费用.xlsx"
        e = factory([tc(("excel_inspect", {"path": path})),
                     tc(("excel_read", {"path": path, "sheet": "本期"})),
                     {"content": "全部核对完成。\n本期 8 项，共 36 元。"}])
        book = openpyxl.Workbook()
        book.active.title = "本期"
        book.create_sheet("历史")
        for sheet in book.worksheets:
            sheet.append(["费用"])
            for i in range(1, 9):
                sheet.append([i])
        book.save(os.path.join(e.root, path))
        book.close()
        sid = e.new_session()
        e.rt.send_message(sid, "核对本期费用。", files=[path])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        answer = e.events(sid, ("assistant_message",))[-1]["payload"]["content"]
        self.assertIn("本期 8 项，共 36 元。", answer)
        self.assertNotIn("全部核对完成", answer)
        self.assertNotIn("读取尚未完成", answer)
        self.assertIn("费用.xlsx", answer)
        self.assertIn("历史", answer)
        self.assertIn("从数据行 4 起", answer)
        self.assertEqual(answer.count("本期"), 1)
        self.assertEqual(len(e.results(sid)), 2)
        self.assertFalse(e.events(sid, ("model_retry",)))

    def test_quoted_filename_cannot_decide_if_all_material_was_read(self):
        self.assertTrue(filecontext._claimed("已完成核对，另存为「未确认.xlsx」。"))
        self.assertTrue(filecontext._claimed("已完成核对并生成“未交付.xlsx”。"))
        self.assertFalse(filecontext._claimed("请看“已完成核对.xlsx”。"))
        self.assertFalse(filecontext._claimed("尚未完成核对并生成“汇总.xlsx”。"))
        self.assertFalse(filecontext._claimed("未能确认“全部完成.docx”里的数据。"))

    def test_sheet_gap_respects_reply_and_path_constraints(self):
        from agent.completion import _omitted_outputs
        draft, body = "已完成核对并生成“汇总.xlsx”。", "部分工作表仍有未读行。"
        for text in ("只给计划，另存为“汇总.xlsx”。", "另存为“汇总.xlsx”。不要提文件名。",
                     "另存为“汇总.xlsx”。只回复“好的”。", "另存为“乙.xlsx”。"):
            self.assertFalse(_omitted_outputs(text, draft, body), text)
        for name in ("/tmp/汇总.xlsx", "含\x60引号.xlsx"):
            self.assertFalse(_omitted_outputs("另存为“"+name+"”。", "已完成核对并生成“"+name+"”。", body))
        self.assertFalse(_omitted_outputs("另存为“汇总.xlsx”。", draft, body + "另存为汇总.xlsx。"))

    def test_sheet_gap_preserves_only_verified_output_of_this_turn(self):
        self.check_sheet_gap_receipt(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_sheet_gap_preserves_only_verified_output_of_this_turn_lg(self):
        self.check_sheet_gap_receipt(self.lg_env)

    def check_sheet_gap_receipt(self, make):
        import openpyxl
        from pathlib import Path
        name, out = "费用.xlsx", "补贴复核.xlsx"
        for case in ("verified", "separate", "stale", "missing", "other"):
            with self.subTest(case=case):
                e = make([], mode="full")
                root = Path(e.root)
                book = openpyxl.Workbook()
                book.active.title = "上批存档"
                book.create_sheet("本批")
                for sheet in book.worksheets:
                    for row in [["金额"], [10], [11], [12], [13]]:
                        sheet.append(row)
                book.save(root/name)
                if case == "missing":
                    book.save(root/out)
                book.close()
                original = (root/name).read_bytes()
                actions = [tc(("excel_inspect", {"path": name})),
                           tc(("excel_read", {"path": name, "sheet": "本批"}))]
                if case != "missing":
                    actions.append(tc(("write_xlsx", {"path": out, "sheets": [
                        {"name": "核准", "rows": [["合计"], [46]]}]})))

                def final(_messages, _tools):
                    if case == "stale":
                        (root/out).write_bytes(b"changed after write")
                    draft = "已完成核对并生成“补贴复核.xlsx”。"
                    if case == "other":
                        draft = "已完成核对并生成“未交付.xlsx”。"
                    if case == "separate":
                        draft = "全部核对完成。已生成“补贴复核.xlsx”。"
                    return {"content": draft + "\n本批合计 46 元。"}

                e.mock.script.extend(actions + [final, {"content": "无法核实交付，保留原件。"}])
                sid = e.new_session()
                e.rt.send_message(sid, "核对本期费用，另存为“补贴复核.xlsx”。", files=[name])
                self.assertTrue(e.rt.wait_idle(sid, 12))
                answer = e.events(sid, ("assistant_message",))[-1]["payload"]["content"]
                self.assertNotEqual(e.status(sid), "failed", case)
                self.assertNotIn("已完成核对", answer)
                self.assertNotIn("全部核对完成", answer)
                self.assertNotIn("未交付.xlsx", answer)
                self.assertEqual((root/name).read_bytes(), original)
                self.assertEqual(len(e.results(sid)), len(actions))
                if case in ("verified", "separate"):
                    self.assertEqual(e.status(sid), "done")
                    self.assertIn("上批存档", answer)
                    self.assertIn("本批合计 46 元", answer)
                    self.assertEqual(answer.count(out), 1, answer)
                    self.assertFalse(e.events(sid, ("model_retry",)))
                else:
                    self.assertNotIn("本轮已保存", answer)
                    if case == "stale":
                        self.assertEqual((root/out).read_bytes(), b"changed after write")

    def test_new_output_preview_is_not_described_as_an_input_gap(self):
        import openpyxl
        import os

        source, out = "费用.xlsx", "另存表.xlsx"
        e = self.env([tc(("excel_inspect", {"path": source})),
                      tc(("excel_read", {"path": source, "sheet": "本期"})),
                      tc(("write_xlsx", {"path": out, "sheets": [
                          {"name": "确认表", "rows": [["金额"], [10], [11], [12], [13]]}]})),
                      tc(("excel_inspect", {"path": out})),
                      {"content": "全部核对完成。\n本期合计 46 元。已生成另存表.xlsx。"}], mode="full")
        book = openpyxl.Workbook()
        book.active.title = "本期"
        book.create_sheet("历史")
        for sheet in book.worksheets:
            for row in [["金额"], [10], [11], [12], [13]]:
                sheet.append(row)
        book.save(os.path.join(e.root, source))
        book.close()
        sid = e.new_session()
        e.rt.send_message(sid, "核对本期费用，另存为另存表.xlsx。", files=[source])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        answer = e.events(sid, ("assistant_message",))[-1]["payload"]["content"]
        self.assertNotIn("全部核对完成", answer)
        self.assertIn("本期合计 46 元", answer)
        self.assertRegex(answer, r"材料.*费用\.xlsx.*历史.*数据行 4")
        self.assertRegex(answer, r"本轮输出.*另存表\.xlsx.*确认表.*数据行 4")
        self.assertEqual(len(e.results(sid)), 4)
        self.assertFalse(e.events(sid, ("model_retry",)))

    def test_partial_workbook_names_the_unread_sheet(self):
        self.check_specific_coverage(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_partial_workbook_names_the_unread_sheet_lg(self):
        self.check_specific_coverage(self.lg_env)

    def test_sheet_samples_and_missing_sheets_are_not_full_reads(self):
        import openpyxl
        import os
        e = self.env([tc(("excel_inspect", {"path": "数.xlsx"})),
                      tc(("excel_read", {"path": "数.xlsx", "sheet": "东"})),
                      {"content": "全都核对完成。"}, {"content": "只看了东。"}])
        book = openpyxl.Workbook()
        book.active.title = "东"
        book.create_sheet("西")
        for sheet in book.worksheets:
            sheet.append(["数据"])
            for i in range(8):
                sheet.append([i])
        book.save(os.path.join(e.root, "数.xlsx"))
        book.close()
        sid = e.new_session()
        e.rt.send_message(sid, "请逐行核对所有工作表", files=["数.xlsx", "漏.xlsx"])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        notices = [ev["payload"]["text"] for ev in e.events(sid, ("notice",)) if ev["payload"].get("file_coverage")]
        self.assertEqual(len(notices), 1)
        for key in ("漏.xlsx", "数.xlsx", "西"):
            self.assertIn(key, notices[0])
        self.assertNotIn("东", notices[0])

    def test_never_repeats_denied_or_sampled_reads(self):
        for request, blocked in (("只看前两行", False), ("请逐份读完", True)):
            e = self.env([{"content": "全部核对完成"}], mode="full")
            if blocked:
                e.rt.store.set_tool_setting("read_file", "deny")
            sid = e.new_session()
            e.rt.send_message(sid, request, files=["附件.txt"])
            self.assertTrue(e.rt.wait_idle(sid, 10))
            self.assertFalse(e.events(sid, ("model_retry",)))
            self.assertEqual(len(e.mock.calls), 1)

    def _expense_output(self, factory, request, mode="full", repair=True, repeat=False, output="复核表.xlsx", via_code=False):
        from pathlib import Path
        from test_kb import make_pdf
        def read(which):
            return tc(("read_file", {"path": "审批.pdf#" + which}))
        def write(cell):
            args = {"path": output, "sheets": [{"name": "核对", "rows": [[cell]]}]}
            if via_code:
                code = "return await tools.write_xlsx(%s);" % json.dumps(args, ensure_ascii=False)
                return tc(("run_code", {"code": code}))
            return tc(("write_xlsx", args))
        steps = [read("1"), read("3"), write("只见两页")]
        if repair:
            steps += [read("2"), write("三页齐全")]
        if repeat:
            steps.append(write("仍有缺页"))
        e = factory(steps + [{"content": "已生成" + output}], mode=mode)
        source = Path(e.root, "审批.pdf")
        make_pdf(str(source), [["A complete approval page number %d." % i] for i in range(1, 4)])
        before = source.read_bytes(), source.stat().st_mtime_ns
        sid = e.new_session()
        e.rt.send_message(sid, request, files=["审批.pdf"])
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(before, (source.read_bytes(), source.stat().st_mtime_ns))
        return e, sid, Path(e.root, output)

    def _before_expense_output(self, factory, mode, text="将扫描单逐项核对，另存为“复核表.xlsx”。"):
        from openpyxl import load_workbook
        e, sid, output = self._expense_output(factory, text, mode)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file"] * 3 + ["write_xlsx"])
        self.assertTrue(all(r["ok"] for r in e.results(sid)))
        retries = [v["payload"] for v in e.events(sid, ("model_retry",)) if v["payload"]["reason"] == "missing_pages"]
        self.assertEqual(len(retries), 1)
        book = load_workbook(output)
        try:
            self.assertEqual(book.active["A1"].value, "三页齐全")
        finally:
            book.close()

    def _program_expense(self, factory):
        from openpyxl import load_workbook
        e, sid, output = self._expense_output(factory, "请逐页核对，生成复核表.xlsx。", via_code=True)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file"] * 3 + ["write_xlsx", "run_code"])
        self.assertEqual(sum(v["payload"]["reason"] == "missing_pages"
                             for v in e.events(sid, ("model_retry",))), 1)
        book = load_workbook(output)
        try:
            self.assertEqual(book.active["A1"].value, "三页齐全")
        finally:
            book.close()

    def test_unopened_pdf_prevents_all_files_report(self):
        from pathlib import Path
        from test_kb import make_pdf
        write = tc(("write_docx", {"path": "总表.docx", "markdown": "A complete report."}))
        steps = [tc(("read_file", {"path": "甲.pdf"})), write, write, {"content": "已生成总表.docx。"}]
        e = self.env(steps, mode="full")
        for name in ("甲.pdf", "乙.pdf"):
            make_pdf(str(Path(e.root, name)), [["First and only page from the attachment."]])
        sid = e.new_session()
        e.rt.send_message(sid, "逐份读完全部附件，汇总后生成总表.docx。", files=["甲.pdf", "乙.pdf"])
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertFalse(Path(e.root, "总表.docx").exists())
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file"])

    def _two_attachments(self, request, steps, mode="auto"):
        from pathlib import Path
        e = self.env(steps + [{"content": "已生成总表.docx。"}], mode=mode)
        e.write("甲.txt", "First reference")
        e.write("乙.txt", "Second reference")
        sid = e.new_session()
        e.rt.send_message(sid, request, files=["甲.txt", "乙.txt"])
        self.assertTrue(e.rt.wait_idle(sid, 15))
        return e, sid, Path(e.root, "总表.docx")

    def test_unopened_attachment_repair_before_docx(self):
        from docx import Document
        def write(text):
            return tc(("write_docx", {"path": "总表.docx", "markdown": text}))
        steps = [tc(("read_file", {"path": "甲.txt"})), write("未核实第二份"),
                 tc(("read_file", {"path": "乙.txt"})), write("已核对两份")]
        e, sid, output = self._two_attachments("逐份读完所有附件，生成总表.docx。", steps)
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file", "read_file", "write_docx"])
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(Document(output).paragraphs[0].text, "已核对两份")
        issues = [p["payload"] for p in e.events(sid, ("model_retry",))]
        self.assertEqual([x["reason"] for x in issues], ["missing_inputs"])

    def test_verified_reads_inside_program_can_supply_a_report(self):
        from docx import Document
        code = ('const a=await tools.read_file({path:"甲.txt"});'
                'const b=await tools.read_file({path:"乙.txt"});'
                'return await tools.write_docx({path:"总表.docx",markdown:a.text+" / "+b.text});')
        e, sid, output = self._two_attachments("逐份读完所有附件，生成总表.docx。", [tc(("run_code", {"code": code}))])
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file", "read_file", "write_docx", "run_code"])
        self.assertEqual(Document(output).paragraphs[0].text, "First reference / Second reference")
        self.assertFalse(e.events(sid, ("model_retry",)))

    def test_partial_scope_and_template_can_be_written(self):
        for task in ("无需逐份读取所有附件，先生成总表.docx。", "逐份读完所有附件前，先生成模板总表.docx。",
                     "逐份读完可读材料，跳过损坏文件，生成总表.docx。", "请逐份读完所有附件。先写一份空白模板，生成总表.docx。"):
            with self.subTest(task=task):
                call = tc(("write_docx", {"path": "总表.docx", "markdown": "已按指定范围生成"}))
                e, sid, output = self._two_attachments(task, [call])
                self.assertTrue(output.exists())
                reasons = [p["payload"]["reason"] for p in e.events(sid, ("model_retry",))]
                self.assertNotIn("missing_inputs", reasons)
                self.assertNotIn("missing_pages", reasons)
                if "无需" in task or "跳过" in task:
                    self.assertNotIn("incomplete_read", reasons)

    def test_denied_attachment_cannot_be_treated_as_optional(self):
        from helpers import wait_until
        from pathlib import Path
        read = tc(("read_file", {"path": "乙.txt"}))
        write = tc(("write_docx", {"path": "合并.docx", "markdown": "申报材料"}))
        e = self.env([read, write, {"content": "已生成合并.docx"}], mode="manual")
        e.write("乙.txt", "Second reference")
        sid = e.new_session()
        e.rt.send_message(sid, "逐份核对全部附件，生成合并.docx。", files=["乙.txt"])
        self.assertTrue(wait_until(lambda: e.events(sid, ("approval_requested",))))
        e.rt.decide(e.events(sid, ("approval_requested",))[0]["payload"]["action_id"], False)
        self.assertTrue(wait_until(lambda: e.status(sid) in ("done", "paused")
                                   or len(e.events(sid, ("approval_requested",))) > 1))
        self.assertEqual(len(e.events(sid, ("approval_requested",))), 1)
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(Path(e.root, "合并.docx").exists())

    def test_no_full_text_export_after_only_first_chunk(self):
        from pathlib import Path
        read = tc(("read_file", {"path": "长.txt", "max_chars": 500}))
        write = tc(("write_docx", {"path": "总表.docx", "markdown": "未读完"}))
        e = self.env([read, write, write, {"content": "已生成总表.docx。"}], mode="full")
        e.write("长.txt", "前半部分" * 2000 + "末尾补充")
        sid = e.new_session()
        e.rt.send_message(sid, "通读全部附件的全文，生成总表.docx。", files=["长.txt"])
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertFalse(Path(e.root, "总表.docx").exists())
        self.assertEqual(e.status(sid), "paused")
        self.assertTrue(any("offset=" in p["payload"]["text"] for p in e.events(sid, ("notice",))))

    def test_sheet_preview_cannot_cover_all_rows_for_delivery(self):
        from openpyxl import Workbook
        from pathlib import Path
        read = tc(("excel_read", {"path": "名单.xlsx", "sheet": "名单", "limit": 2}))
        write = tc(("write_docx", {"path": "总表.docx", "markdown": "只有两行"}))
        e = self.env([read, write, write, {"content": "已生成总表.docx。"}], mode="full")
        src = Workbook()
        src.active.title = "名单"
        src.active.append(["编号"])
        for i in range(5):
            src.active.append([i + 11])
        src.save(Path(e.root, "名单.xlsx"))
        src.close()
        sid = e.new_session()
        e.rt.send_message(sid, "逐行核对所有附件里的工作表，无需逐份问我。生成总表.docx。", files=["名单.xlsx"])
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertFalse(Path(e.root, "总表.docx").exists())
        self.assertEqual(e.status(sid), "paused")
        self.assertTrue(any("数据行 3" in p["payload"]["text"] for p in e.events(sid, ("notice",))))

    def _program_workbook(self, request, read_all):
        from openpyxl import Workbook
        from pathlib import Path
        read = 'const a=await tools.excel_read({path:"档案.xlsx",sheet:"A"});'
        if read_all:
            read += 'const b=await tools.excel_read({path:"档案.xlsx",sheet:"B"});'
        contents = 'stringify(a.records)' + ('+" / "+stringify(b.records)' if read_all else '')
        code = read + 'return await tools.write_docx({path:"总表.docx",markdown:' + contents + '});'
        e = self.env([tc(("run_code", {"code": code})), {"content": "已生成总表.docx。"}], mode="full")
        book = Workbook()
        book.active.title = "A"
        for i, sh in enumerate((book.active, book.create_sheet("B"))):
            sh.append(["编号"])
            sh.append(["M%d" % i])
        book.save(Path(e.root, "档案.xlsx"))
        book.close()
        sid = e.new_session()
        e.rt.send_message(sid, request, files=["档案.xlsx"])
        self.assertTrue(e.rt.wait_idle(sid, 15))
        return e, sid, Path(e.root, "总表.docx")

    def test_program_cannot_call_one_sheet_the_whole_book(self):
        task = "核对所有工作表，生成总表.docx。"
        e, sid, output = self._program_workbook(task, False)
        self.assertFalse(output.exists())
        self.assertFalse(any(x["tool"] == "write_docx" for x in e.results(sid)))
        self.assertIn("B", e.results(sid)[-1]["content"])

    def test_program_all_sheets_or_named_subset_can_be_delivered(self):
        from docx import Document
        for request, full in (("逐份核对全部附件的每个工作表，生成总表.docx。", True),
                              ("逐份核对全部附件中的工作表 A，生成总表.docx。", False),
                              ("逐行核对全部附件中的工作表 A，生成总表.docx。", False)):
            e, sid, output = self._program_workbook(request, full)
            self.assertTrue(output.exists())
            content = Document(output).paragraphs[0].text
            self.assertIn("M0", content)
            self.assertEqual("M1" in content, full)
            self.assertFalse(any(p["payload"]["reason"] == "incomplete_read"
                                 for p in e.events(sid, ("model_retry",))))

    def test_named_sheet_does_not_authorize_reading_neighbors(self):
        e = self.env([], mode="full")
        for task, visible in (("逐行检查工作表 A。", False), ("逐行检查工作表「A」。", False),
                              ("逐行检查工作表 A 和 B。", True), ("逐行检查所有工作表。", True)):
            with self.subTest(task=task):
                sid = e.new_session()
                e.rt.emit(sid, "user_message", {"text": task, "files": ["登记.xlsx"]})
                full = dict(path="登记.xlsx", sheet="A", sheet_names=["A", "B"], start=1, total_rows=1,
                            records=[{"工号": "003"}])
                e.rt.emit(sid, "tool_result", {"tool": "excel_read", "content": json.dumps(full), "ok": True})
                result, note, meta = filecontext.review(e.rt, sid, "已列出 A 表内容。", {"read_file"})
                self.assertEqual(bool(note), visible)
                if visible:
                    self.assertIn("B", note)
                else:
                    answer, note, meta = filecontext.review(e.rt, sid, "已完整读取所有工作表。", {"read_file"})
                    self.assertFalse(note)
                    self.assertIn("未读", answer)
                    self.assertIn("B", answer)

    def test_program_output_waits_for_missing_pages(self):
        self._program_expense(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_program_output_waits_for_missing_pages_graph(self):
        self._program_expense(self.lg_env)

    def test_skip_middle_page_before_spreadsheet(self):
        self._before_expense_output(self.env, "auto")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_skip_middle_page_before_spreadsheet_graph(self):
        self._before_expense_output(self.lg_env, "full")

    def test_named_format_without_filename_also_requires_all_pages(self):
        self._before_expense_output(self.env, "full", "逐页核对扫描单，生成 Excel 报告。")

    def test_program_cannot_publish_partial_spreadsheet(self):
        e, sid, output = self._expense_output(self.env, "请逐页核对，生成复核表.xlsx。",
                                               via_code=True, repair=False, repeat=True)
        self.assertFalse(output.exists())
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file"] * 2)
        self.assertFalse(e.events(sid, ("approval_requested",)))

    def test_no_partial_spreadsheet_if_ignored(self):
        self._resume_missing(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_resume_program_output_after_missing_page_with_queue(self):
        self._resume_missing(self.lg_env, via_code=True)

    def _resume_missing(self, factory, via_code=False):
        e, sid, output = self._expense_output(factory, "请逐页核对，生成复核表.xlsx", repair=False,
                                               repeat=True, via_code=via_code)
        self.assertFalse(output.exists())
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(len(e.mock.calls), 4)
        self.assertTrue(any("第 2 页" in v["payload"]["text"] for v in e.events(sid, ("notice",))))
        from helpers import MockLLM, wait_until
        with e.rt.cv:
            ids = [e.rt.mq.add(sid, t) for t in ("消息甲", "消息乙")]
        args = {"path": "复核表.xlsx", "sheets": [{"name": "一", "rows": [[3]]}]}
        call = (("run_code", {"code": "return await tools.write_xlsx(%s);" % json.dumps(args)})
                if via_code else ("write_xlsx", args))
        model = MockLLM([tc(("read_file", {"path": "审批.pdf#2"})), tc(call),
                         {"content": "已生成复核表.xlsx"}, {"content": "收到甲"}, {"content": "收到乙"}])
        e.restart(mock=model)
        self.assertEqual([p["id"] for p in e.rt.mq.items(sid)], ids)
        self.assertFalse(model.calls)
        e.rt.control(sid, "resume")
        def finished():
            with e.rt.cv:
                return e.status(sid) == "done" and not e.rt.mq.count(sid) and e.rt.wait_idle(sid, 0)
        self.assertTrue(wait_until(finished, 15))
        expected = ["read_file"] * 3 + ["write_xlsx"] + (["run_code"] if via_code else [])
        self.assertEqual([r["tool"] for r in e.results(sid)], expected)
        self.assertEqual([v["payload"]["text"] for v in e.events(sid, ("user_message",))][-2:], ["消息甲", "消息乙"])
        self.assertTrue(output.is_file())

    def _manual_coverage(self, allow, via_code=False):
        from pathlib import Path
        from test_kb import make_pdf
        from helpers import wait_until
        args = {"path": "复核.docx", "markdown": "合成"}
        code = "const w = await tools.write_docx(%s); return w.path;" % json.dumps(args)
        book = tc(("run_code", {"code": code}) if via_code else ("write_docx", args))
        def read(i):
            return tc(("read_file", {"path": "审批.pdf#%d" % i}))
        e = self.env([read(1), book, read(2), book, {"content": "已生成复核.docx"}], mode="manual")
        make_pdf(str(Path(e.root, "审批.pdf")), [["Synthetic approval document page %d." % i] for i in range(2)])
        sid = e.new_session()
        e.rt.send_message(sid, "请逐页核对，生成复核.docx。", files=["审批.pdf"])
        for pos, expected in enumerate(("审批.pdf#1", "审批.pdf#2", "复核.docx") if allow else ("审批.pdf#1", "审批.pdf#2")):
            self.assertTrue(wait_until(lambda: len(e.events(sid, ("approval_requested",))) > pos
                                       or e.status(sid) in ("done", "paused")))
            requests = e.events(sid, ("approval_requested",))
            self.assertEqual(len(requests), pos + 1)
            req = requests[-1]["payload"]
            self.assertEqual(req["args"]["path"], expected)
            e.rt.decide(req["action_id"], allow or pos == 0)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(Path(e.root, "复核.docx").exists(), allow)
        self.assertEqual(e.status(sid), "done" if allow else "paused")
        self.assertEqual(len(e.events(sid, ("approval_requested",))), 3 if allow else 2)

    def test_missing_pages_does_not_skip_manual_approvals(self):
        self._manual_coverage(True)

    def test_denied_page_is_not_retried_or_written(self):
        self._manual_coverage(False)

    def test_program_requires_manual_page_and_output_approval(self):
        self._manual_coverage(True, via_code=True)

    def test_program_cannot_repeat_denied_page_or_write_word(self):
        self._manual_coverage(False, via_code=True)

    def test_duplicate_scans_do_not_reset_write_guard(self):
        from pathlib import Path
        from test_kb import make_pdf
        read = tc(("read_file", {"path": "审批.pdf#1"}))
        write = tc(("write_docx", {"path": "复核.docx", "markdown": "合成"}))
        e = self.env([read, write, read, write, {"content": "已生成复核.docx"}], mode="full")
        make_pdf(str(Path(e.root, "审批.pdf")), [["Synthetic approval document page %d." % i] for i in range(3)])
        sid = e.new_session()
        e.rt.send_message(sid, "请逐页核对，生成复核.docx。", files=["审批.pdf"])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertFalse(Path(e.root, "复核.docx").exists())
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(len(e.mock.calls), 4)
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file", "read_file"])

    def test_other_output_is_not_the_named_final_file(self):
        e, sid, output = self._expense_output(self.env, "逐页核对附件，另存为复核表.xlsx", repair=False, output="中间表.xlsx")
        self.assertTrue(output.is_file())
        self.assertFalse(any(v["payload"]["reason"] == "missing_pages" for v in e.events(sid, ("model_retry",))))

    def test_partial_work_or_named_intermediate_is_allowed(self):
        for spec in ("只读第 1 和 3 页逐页核对，另存为复核表.xlsx",
                     "抽样逐项核对扫描单，另存为复核表.xlsx",
                     "逐页核对第 1 和 3 页，另存为复核表.xlsx",
                     "逐页核对，先生成复核表.xlsx 空白模板"):
            with self.subTest(spec=spec):
                e, sid, output = self._expense_output(self.env, spec, repair=False)
                self.assertTrue(output.is_file())
                self.assertFalse(any(v["payload"]["reason"] == "missing_pages" for v in e.events(sid, ("model_retry",))))

    def test_real_scan_mixed_page_paths_are_merged_by_actual_pages(self):
        e = self.env([])
        sid = e.new_session()
        e.rt.emit(sid, "user_message", {"text": "请逐页核对全文", "files": ["扫描.pdf"]})
        for lo in (1, 3, 5, 7):
            data = {"path": "扫描.pdf", "offset": 0, "text": "扫描页", "pages": 8, "view_pages": [lo, lo + 1]}
            if lo == 1:
                data["truncated"] = True
            else:
                data.update(page="%d–%d" % (lo, lo + 1), total_chars=3)
                data["path"] += "#%d-%d" % (lo, 8 if lo == 3 else lo + 1)
                if lo == 3:
                    data["next_path"] = "扫描.pdf#5-8"
            e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": True, "content": json.dumps(data),
                                            "images": ["data:image/png;base64,YQ==", "data:image/png;base64,Yg=="]})
            notice = filecontext.coverage_notice(e.rt.store, sid, e.rt.store.last_seq() + 1, "全部读完")
            self.assertEqual(bool(notice), lo != 7)

    def test_real_scan_entirely_read_by_page_ranges(self):
        e = self.env([])
        sid = e.new_session()
        e.rt.emit(sid, "user_message", {"text": "请逐页核对全文", "files": ["扫描.pdf"]})
        for lo in (1, 3, 5, 7):
            data = {"path": "扫描.pdf#%d-%d" % (lo, lo + 1), "offset": 0, "text": "扫描页", "total_chars": 3,
                    "pages": 8, "page": "%d–%d" % (lo, lo + 1), "view_pages": [lo, lo + 1]}
            e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": True, "content": json.dumps(data)})
        self.assertIsNotNone(filecontext.coverage_notice(e.rt.store, sid, e.rt.store.last_seq() + 1, "全部读完"))
        for lo in (1, 3, 5, 7):
            data = {"path": "扫描.pdf#%d-%d" % (lo, lo + 1), "offset": 0, "text": "扫描页", "total_chars": 3,
                    "pages": 8, "page": "%d–%d" % (lo, lo + 1), "view_pages": [lo, lo + 1]}
            e.rt.emit(sid, "tool_result", {"tool": "read_file", "ok": True, "content": json.dumps(data),
                                            "images": ["data:image/png;base64,YQ==", "data:image/png;base64,Yg=="]})
        self.assertIsNone(filecontext.coverage_notice(e.rt.store, sid, e.rt.store.last_seq() + 1, "全部读完"))

    def test_observed_wrong_total_is_counted_from_the_detail_without_an_answer_key(self):
        files = ["发货.txt", "进货.txt"]
        rows = "| 发货.txt | 778877、992299 |\n| 进货.txt | 102299 |"
        e = self.env([tc(("read_file", {"path": files})), {"content": "全部已读，共 4 个运单号。\n" + rows}], mode="full")
        e.write(files[0], "778877 992299")
        e.write(files[1], "102299")
        sid = e.new_session()
        e.rt.send_message(sid, "逐份读取，抄录所有运单号", files=files)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(len(e.events(sid, ("model_retry",))), 0)
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["file_count"], 3)
        self.assertEqual(len(e.mock.calls), 2)
        self.assertIn("共 3 个", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])
        self.assertNotIn("共 4 个", str(e.events(sid, ("assistant_message",))))
        self.assertIsNone(filecontext.checked_count("共 12 个编号，只展示一份。\n" + rows, files + ["别的.txt"])[1])
        self.assertIsNone(filecontext.checked_count("共 12 个编号。\n" + rows.replace("102299", "1,234.56"), files)[1])
        self.assertIsNone(filecontext.checked_count("共 4 个编号。\n" + rows.replace("102299", "Q-198080"), files)[1])
        self.assertEqual(filecontext.checked_count("运单号共 4 个。\n" + rows, files), ("运单号共 3 个。\n" + rows, 3))
        annotated = rows.replace("992299", "992299（共 2 个码）")
        self.assertIsNone(filecontext.checked_count(annotated, files)[1])
        self.assertEqual(filecontext.checked_count("共 4 个交接码。\n" + annotated, files), ("共 3 个交接码。\n" + annotated, 3))
        self.assertEqual(filecontext.checked_count("合计交接码 4 个。\n" + annotated, files), ("合计交接码 3 个。\n" + annotated, 3))

    def test_total_on_numbered_tables_and_plain_lists_preserves_other_quantities(self):
        files = ["上传/甲.txt", "上传/乙.pdf"]
        for rows in ("| # | 文件 | 编号 |\n|---|---|---|\n| 1 | 甲.txt | CODE 01 135790 |\n"
                     "| 2 | 乙.pdf | 第1页 123456；第2页 478156（共 2 个码） |",
                     "- 甲.txt：135790\n- 乙.pdf：123456、478156"):
            answer = ("材料全部读完，交接码共 8 个。\n" + rows +
                      "\n乙.pdf 有 2 个码。8 个码全部为 6 位数字，另有 8 件产品。")
            text, count = filecontext.checked_count(answer, files)
            self.assertEqual(count, 3)
            self.assertIn("交接码共 3 个", text)
            self.assertIn("3 个码全部", text)
            self.assertIn("另有 8 件产品", text)
            self.assertIn(rows, text)
            self.assertEqual(filecontext.checked_count(text, files), (text, None))
            self.assertEqual(filecontext.checked_count(answer + "\n" + rows, files), (answer + "\n" + rows, None))
            local = "乙.pdf 共 2 个码。\n" + rows
            self.assertEqual(filecontext.checked_count(local, files), (local, None))
        names = ["甲.txt", "乙.txt"]
        money = "共 10 个编号。\n| 甲.txt | 1200.01 |\n| 乙.txt | 2000.35 |"
        self.assertEqual(filecontext.checked_count(money, names), (money, None))
        numbered = "| # | 文件 | 原始编号 |\n|---|---|---|\n| 1 | 甲.txt | 128789 |\n| 2 | 乙.txt | 498257 |"
        self.assertNotIn("498257", filecontext._qualified(numbered, ["上传/乙.txt"]))

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_lg_corrects_clear_totals_in_numbered_table_without_second_inference(self):
        files = ["上传/甲.txt", "上传/乙.txt"]
        rows = "| # | 文件 | 编号 |\n|---|---|---|\n| 1 | 甲.txt | 128789 |\n| 2 | 乙.txt | 498257 |"
        e = self.lg_env([tc(("read_file", {"path": files})),
                         {"content": "核对完毕，合计编号 3 个。\n" + rows + "\n3 个编号均为 6 位数字。"}], mode="full")
        e.write(files[0], "编号 128789")
        e.write(files[1], "编号 498257")
        sid = e.new_session()
        e.rt.send_message(sid, "逐份抄录所有文件的编号", files=files)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 2)
        reply = e.events(sid, ("assistant_message",))[-1]["payload"]
        self.assertEqual(reply.get("file_count"), 2)
        self.assertEqual(reply["content"], "核对完毕，合计编号 2 个。\n" + rows + "\n2 个编号均为 6 位数字。")

    def test_do_not_edit_explicitly_scoped_numbers(self):
        files = ["甲.txt", "乙.txt"]
        rows = "\n| 甲.txt | 121220 |\n| 乙.txt | 120304 |"
        for statement in ("原文写着共 8 个编号", "其中共 1 个编号", "每页共 1 个编号", "去重共 1 个编号",
                          "预计共 5 个编号", "甲.txt 共 1 个编号"):
            answer = statement + rows
            self.assertEqual(filecontext.checked_count(answer, files), (answer, None))

    def check_last_image_batch_before_switch(self, factory):
        from test_doctext import image_parts, png
        from pathlib import Path
        files = ["截图%d.png" % n for n in (1, 2, 3)]
        next_step = ("read_file", {"path": files[2]})
        e = factory([tc(("read_file", {"path": files[:2]})), tc(next_step),
                     tc(next_step, content="截图1 编号 112233，截图2 编号 445566"),
                     {"content": "截图1.png 112233\n截图2.png 445566\n截图3.png 778899\n全部读完。"}],
                    mode="full", model={"caps": {"vision": True}})
        for i, path in enumerate(files):
            (Path(e.root) / path).write_bytes(png(color=(i * 40, 50, 20)))
        sid = e.new_session()
        e.rt.send_message(sid, "逐份读取图片，抄录编号", files=files)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual([ev["payload"]["reason"] for ev in e.events(sid, ("model_retry",))], ["image_notes"])
        self.assertEqual(len(e.results(sid)), 3)
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.assertFalse(e.events(sid, ("question", "answer")))
        calls = [m["messages"] if isinstance(m, dict) else m for m in e.mock.calls]
        self.assertEqual(image_parts(calls[2]), image_parts(calls[1]))
        self.assertIn("原值", calls[2][0]["content"])
        self.assertIn("445566", str(calls[-1]))

    def test_keep_numbers_when_the_model_moves_on_silently(self):
        self.check_last_image_batch_before_switch(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_keep_numbers_when_the_model_moves_on_silently_lg(self):
        self.check_last_image_batch_before_switch(self.lg_env)

    def test_model_flags_a_digit_before_switching_images(self):
        from pathlib import Path
        from test_doctext import image_parts, png
        for factory in ([self.env, self.lg_env] if HAS_LG else [self.env]):
            with self.subTest(kernel=factory.__name__):
                files = ["回执.png", "标签.png"]
                step = ("read_file", {"path": files[1]})
                e = factory([tc(("read_file", {"path": files[0]})),
                             tc(step, content="回执.png CODE 01=106780，CODE 02=95257? 需确认。"),
                             tc(step, content="回执.png CODE 01=106780，CODE 02=059257"),
                             {"content": "回执.png 106780、059257\n标签.png 4371\n全部读完。"}],
                            mode="full", model={"caps": {"vision": True}})
                for i, path in enumerate(files):
                    (Path(e.root) / path).write_bytes(png(color=(30, 45, 70 * i)))
                sid = e.new_session()
                e.rt.send_message(sid, "逐份核对全文，按顺序抄录编号 CODE，文件名每份一行。", files=files)
                self.assertTrue(e.rt.wait_idle(sid, 10))
                tries = [ev["payload"] for ev in e.events(sid, ("model_retry",))]
                self.assertEqual([t["reason"] for t in tries], ["image_notes"])
                self.assertTrue(tries[0]["uncertain"])
                calls = [m["messages"] if isinstance(m, dict) else m for m in e.mock.calls]
                self.assertTrue(image_parts(calls[1]))
                self.assertEqual(image_parts(calls[1]), image_parts(calls[2]))
                self.assertIn("位数", calls[2][0]["content"])
                self.assertNotIn("95257?", str(calls[2]))
                self.assertEqual(len(e.results(sid)), 2)
                self.assertFalse(e.events(sid, ("question", "answer")))
                self.assertIn("059257", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def test_contrary_or_unseen_image_values_trigger_a_reread(self):
        from test_doctext import png
        from pathlib import Path
        files = ["图片%d.png" % n for n in (1, 2, 3)]
        e = self.env([tc(("read_file", {"path": files[0]})),
                      tc(("read_file", {"path": files[1]}), content="图1 编号 135790"),
                      tc(("read_file", {"path": files[2]}), content="图2 编号 112233"),
                      {"content": "图片1.png 482390\n图片2.png 112233\n图片3.png 778899\n全部读完"},
                      tc(("read_file", {"path": files[0]}), content="图3 编号 778899，返回去确认图1"),
                      {"content": "图片1.png 135790\n图片2.png 112233\n图片3.png 778899\n全部读完"}],
                     mode="full", model={"caps": {"vision": True}})
        for i, path in enumerate(files):
            (Path(e.root) / path).write_bytes(png(color=(i * 50, 40, 20)))
        sid = e.new_session()
        e.rt.send_message(sid, "逐份核对，抄录所有图片的编号", files=files)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(len(e.results(sid)), 4)
        self.assertEqual([ev["payload"]["reason"] for ev in e.events(sid, ("model_retry",))], ["image_values"])
        self.assertNotIn("482390", str(e.events(sid, ("assistant_message",))))

    def check_full(self, factory):
        names = ["已读.txt", "长文件.txt", "找不到.txt", "还没读.txt"]
        def start_read(msgs, tools):
            with e.rt.cv:
                e.rt.mq.add(sid, "把物流费用单列", steer=True)
                e.rt.emit(sid, "todo", {"items": [{"text": "复核差额", "status": "doing"}]})
            return tc(("read_file", {"path": names[:3], "max_chars": 300}))

        e = factory([start_read, {"content": "先读一部分"}, {"content": "简短摘要"}, {"content": "继续处理"}])
        e.write(names[0], "应收明细")
        e.write(names[1], "内部文件原文" * 600)
        sid = e.new_session()
        e.rt.send_message(sid, "核对四份文件，不要修改原件", files=names)
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertEqual(e.rt.mq.count(sid), 0)
        self.assertEqual(e.events(sid, ("steer",))[0]["payload"]["text"], "把物流费用单列")
        e.rt.compact(sid)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        summary = e.events(sid, ("summary",))[-1]["payload"]["text"]
        for part in names + ["offset=300", "失败", "未见读取", "把物流费用单列", "复核差额", "不要修改原件"]:
            self.assertIn(part, summary)
        self.assertNotIn("内部文件原文", summary)
        self.assertIn("内部文件原文", e.results(sid)[1]["content"])
        e.rt.send_message(sid, "继续")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        latest = e.mock.calls[-1]
        msgs = latest["messages"] if isinstance(latest, dict) else latest
        self.assertIn("offset=300", str(msgs))
        self.assertFalse(context.validate_messages(msgs))

    def test_builtin_manual(self):
        self.check_full(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_manual(self):
        self.check_full(self.lg_env)

    def check_older_reads(self, factory):
        names = ["单据%d.txt" % i for i in range(5)]
        e = factory([tc(("read_file", {"path": name})) for name in names] +
                    [{"content": "本轮结束"}, {"content": "已核对"}], model={"context_window": 131072})
        for i, name in enumerate(names):
            e.write(name, ("合同编号%02d" % i) * 850)
        sid = e.start("检查五份文件")
        self.assertTrue(e.wait_status(sid, "done"))
        e.rt.send_message(sid, "现在按上次的结果起草一封邮件")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        original = e.results(sid)
        last = e.mock.calls[-1]
        msgs = last["messages"] if isinstance(last, dict) else last
        self.assertFalse(context.validate_messages(msgs))
        tools = [m["content"] for m in msgs if m["role"] == "tool"]
        self.assertEqual(len(tools), 5)
        self.assertIn(names[0], tools[0])
        self.assertIn("read_file", tools[0])
        self.assertLess(len(tools[0]), 900)
        self.assertGreater(len(original[0]["content"]), 5000)
        self.assertEqual(tools[-1], original[-1]["content"])
        self.assertEqual(tools[-2], original[-2]["content"])

    def test_builtin_shortens_old_large_results_in_projection_only(self):
        self.check_older_reads(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_lg_shortens_old_large_results_in_projection_only(self):
        self.check_older_reads(self.lg_env)

    def test_summary_fallback_cannot_grow_forever(self):
        events = [{"seq": 1, "type": "user_message", "payload": {"text": "最后一轮要求"}}]
        prev = "旧内容" * 10000
        for i in range(40):
            prev = context.mechanical_summary(prev, events, events)
        self.assertLess(len(prev), 5000)
        self.assertIn("最后一轮要求", prev)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_emergency_shrink_keeps_real_request_before_tool_images(self):
        from langchain.agents.middleware import ModelRequest
        from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
        from agent.lg.kernel import TaskKernel
        from agent.lg.models import to_openai
        e = self.lg_env([])
        sid = e.new_session()
        k = TaskKernel(e.rt.lg, sid)
        body = json.dumps({"path": "甲.pdf", "offset": 300, "next_offset": 5300, "truncated": True,
                           "text": "合同" * 2500}, ensure_ascii=False) + "\n用户插话：单列税额"
        images = ["data:image/png;base64,YQ==", "data:image/png;base64,Yg=="]
        e.rt.emit(sid, "tool_result", {"call_id": "c", "tool": "read_file", "ok": True,
                                      "content": body, "image": images[0], "images": images})
        real = "比较两页，保留原件，不能提交"
        source = [HumanMessage(content=real, id="ledger-user-2"),
                  AIMessage(content="", tool_calls=[{"id": "c", "name": "read_file", "args": {"path": "甲.pdf"}}]),
                  ToolMessage(content=body, tool_call_id="c", name="read_file")]
        req = k.prune_pages(ModelRequest(model=None, messages=source))
        self.assertEqual(k.count_images(req), 2)
        for budget, keep in ((2500, 2), (1500, 1)):
            with self.subTest(budget=budget):
                small = k.squeeze(req, budget)
                self.assertEqual(small.messages[0].content, real)
                self.assertEqual(k.count_images(small), keep)
                self.assertLessEqual(k.count_tokens(small.messages), budget)
                self.assertFalse(context.validate_messages(to_openai(small.messages)))
                self.assertIn("单列税额", small.messages[2].content)
                self.assertIn("甲.pdf", small.messages[2].content)
                self.assertIn("300", small.messages[2].content)
        self.assertEqual(req.messages[2].content, body)
        self.assertEqual(k.count_images(req), 2)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_lg_auto_summary_only_covers_summarized_part(self):
        from agent.lg.kernel import TaskKernel

        visit = 0

        def reply(msgs, tools):
            nonlocal visit
            if msgs[0]["content"].startswith(context.COMPRESS_PROMPT):
                return {"content": "已开始"}
            visit += 1
            if visit <= 7:
                return tc(("read_file", {"path": "报告%d.txt" % visit, "max_chars": 3400}))
            return {"content": "读好了"}

        e = self.lg_env([reply] * 40)
        sid = e.new_session()
        for i in range(1, 8):
            e.write("报告%d.txt" % i, "指标" * 2000)
        fixed = TaskKernel(e.rt.lg, sid).fixed_tokens()
        e.cfg.update({"model": {"context_window": fixed + 9000 + 1024 + 512, "max_output": 512}})
        e.rt.send_message(sid, "依次检查所有报告")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        evs = e.events(sid)
        sums = [ev for ev in evs if ev["type"] == "summary"]
        self.assertTrue(sums)
        for ev in sums:
            latest = max(v["seq"] for v in evs if v["type"] == "tool_result" and v["seq"] < ev["seq"])
            self.assertLess(ev["payload"]["upto_seq"], latest)
            self.assertIn("offset=3400", ev["payload"]["text"])
            self.assertIn("依次检查所有报告", ev["payload"]["text"])
        self.assertFalse(context.validate_messages(context.project(evs)))
