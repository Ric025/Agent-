"""真实办公失败形态。仅合成 PDF、合成编号和内置脚本模型。"""
from __future__ import annotations
import json
from pathlib import Path
import unittest

from helpers import Case, HAS_LG, LG_SKIP
from test_kb import make_pdf
from agent import doctext, filecontext, visualnotes


class SourceEcho(Case):
    def test_ordinal_picture_citation_only_collapses_matching_reference_in_delegated_row(self):
        name = "上传/检查记录.docx"
        request = "请逐份核对材料的全文，包括所有页和嵌图。按顺序抄录每个交接码（CODE）原值。每份文件单独一行，写出含后缀的文件名。"
        row = "**检查记录.docx**：按出现顺序，交接码为 CODE 01 → 001122、CODE 02 → 334455、CODE 03 → 001122"
        echo = "（第 3 个 CODE 03 及其数值 001122 来自正文内嵌图片）"
        tail = "。全文及嵌图均已读完，无缺口。"
        item = {"files": json.dumps([name]), "text": request, "parent_id": "group"}
        answer = row + echo + tail
        expected = row + "（第 3 个 CODE 03 来自正文内嵌图片）" + tail
        self.assertEqual(visualnotes.join_file_rows(item, answer, {}), expected)
        # 升级前的任务可能已经保存了带出处的子答复。相同原值在不同序号出现时必须保留。
        self.assertEqual(visualnotes._row_numbers(answer, name), ["001122", "334455", "001122"])
        self.assertEqual(visualnotes.join_file_rows(dict(item, parent_id=None), answer, {}), answer)
        self.assertEqual(visualnotes.join_file_rows(item, answer, {name:"读取失败"}), answer)
        for change in (echo.replace("001122", "334455"), echo.replace("001122", "991122"),
                       echo.replace("3 个", "2 个"), echo.replace("03", "01"), echo.replace("来自", "可能来自"),
                       echo[:-1], echo+" 998877", "（另有 001122）", "、001122"):
            with self.subTest(source=change):
                other = row + change + tail
                self.assertEqual(visualnotes.join_file_rows(item, other, {}), other)
                self.assertNotEqual(visualnotes._row_numbers(other, name), ["001122", "334455", "001122"])
        missing = row.rsplit("、", 1)[0] + echo + tail
        self.assertEqual(visualnotes.join_file_rows(item, missing, {}), missing)

    def test_image_caption_must_repeat_one_numbered_field_exactly(self):
        from realmodel.batch_reading import grade
        name = "上传/检查单.docx"
        request = "逐份核对材料的全文和嵌图，按顺序抄录所有交接码（CODE）原值，每份文件单独一行，写出文件名。"
        user = {"files": json.dumps([name]), "text": request, "parent_id": "group"}
        line = "- 检查单.docx：按出现顺序，交接码为 CODE 01＝001122、CODE 02＝334455、CODE 03＝001122。"
        caption = "正文61字符已全部读完；嵌图1张已查看，图中显示 CODE 03＝001122。无缺口。"
        original = ["001122", "334455", "001122"]
        for eq in ("＝", "=", "："):
            raw = (line + caption).replace("＝", eq)
            normalized = visualnotes.join_file_rows(user, raw, {})
            self.assertEqual(normalized, (line + caption.replace("＝001122", "")).replace("＝", eq))
            self.assertEqual(visualnotes._row_numbers(raw, name), original)
            self.assertEqual(grade({name: original}, normalized, child=True)["complete_files"], 1)
            self.assertEqual(visualnotes.join_file_rows(dict(user, parent_id=None), raw, {}), raw)
            self.assertEqual(visualnotes.join_file_rows(user, raw, {name: "读取失败"}), raw)
        for bad in (caption.replace("03", "02"), caption.replace("03", "04"),
                    caption.replace("CODE", "编号"), caption.replace("001122", "334455"),
                    caption.replace("001122", "01122"), caption.replace("显示", "可能显示"),
                    caption.replace("已查看", "未能核实"), caption.replace("显示", "另列"),
                    caption + "另有 001122。", "图中另有 CODE 03＝001122。", "、001122"):
            candidate = line + bad
            with self.subTest(wrong=bad):
                self.assertEqual(visualnotes.join_file_rows(user, candidate, {}), candidate)
                self.assertNotEqual(visualnotes._row_numbers(candidate, name), original)
        for bad in (line.replace("、CODE 03＝001122", ""), line.replace("02", "03"),
                    line.replace("CODE 02＝334455、", ""), line + "CODE 04＝334455。"):
            candidate = bad + caption
            self.assertEqual(visualnotes.join_file_rows(user, candidate, {}), candidate)

    def test_no_outstanding_items_is_not_a_conflict_but_the_next_clause_still_counts(self):
        for line in ("未发现缺口或无法核实之处", "没有任何漏项和未能核实的部分", "无遗漏及未核对的条目"):
            with self.subTest(text=line):
                self.assertTrue(filecontext._claimed(line))
                self.assertNotIn(line, filecontext._qualified(line + "。"))
                self.assertIsNone(filecontext._conflicting_summary(None, None, {}, "均已完整读取。" + line + "。", (), False))
                for issue in ("，附件未能核实。", "。另有一处无法读取。", "为第三张表。"):
                    result = filecontext._conflicting_summary(None, None, {}, "均已完整读取。" + line + issue, (), False)
                    self.assertIn("file_warning", result[2])

    def test_claim_to_have_read_in_order_to_end_does_not_survive_a_gap(self):
        for claim in ("我按顺序核对到末页", "已核对到最后一页", "已按顺序读至末页", "我按顺序核对到了末页", "我按页码顺序读取到了最后一页"):
            self.assertTrue(filecontext._claimed(claim))
            self.assertNotIn(claim, filecontext._qualified(claim + "。\n末页编号 123456。"))
            self.assertFalse(filecontext._claimed("还没有" + claim))
        for preview in ("接下来我将按顺序核对到末页", "我先按顺序读到最后一页", "请从头检查到最后"):
            self.assertFalse(filecontext._claimed(preview), preview)


class OrderedPdf(Case):
    lg = False
    request = "逐项核对这份材料的全文，按顺序读到最后，最后一页回执号是什么？"

    def trial(self, prompt, *, jump=True, mode="full", expect_all=True, from_last=False, numeric=None, caption="", pages=()):
        name = "交接.pdf"
        replies = []

        def step(messages, tools):
            receipts = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            replies.append(len(receipts))
            if numeric is not None and len(receipts) < 2:
                start = numeric[len(receipts)]
                return {"content": caption, "tool_calls": [("read_file", {"path": name, "offset": start, "max_chars": 450})]}
            if not receipts and from_last:
                return {"tool_calls": [("read_file", {"path": name + "#12"})]}
            if not receipts:
                return {"tool_calls": [("read_file", {"path": name, "max_chars": 450})]}
            if len(receipts) == 1 and pages:
                return {"tool_calls": [("read_file", {"path": name + "#" + str(page)}) for page in pages]}
            if len(receipts) == 1 and jump:
                return {"tool_calls": [("read_file", {"path": name + "#12"})]}
            return {"content": "我按顺序核对到末页。回执号 890012。"}

        e = (self.lg_env if self.lg else self.env)([step]*28, mode=mode)
        file = Path(e.root)/name
        make_pdf(str(file), [[f"PAGE {i} line {j} " + "K"*33 for j in range(22)] + [f"END {890000+i}"]
                             for i in range(1, 13)])
        saved = file.read_bytes()
        source = doctext.read_pdf(str(file), recognize=False).text
        self.assertGreater(len(source), 11000)
        sid = e.new_session()
        e.rt.submit(sid, prompt, files=[name])
        self.assertTrue(e.rt.wait_idle(sid, 40))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(file.read_bytes(), saved)
        results = [json.loads(r["content"]) for r in e.results(sid)]
        self.assertFalse(any(k in e.types(sid) for k in ("question", "approval_requested", "error")))
        if expect_all:
            delivered = ""
            for record in results:
                self.assertEqual(record["path"], name)
                self.assertFalse(record.get("view_pages"))
                self.assertEqual(record["offset"], len(delivered))
                delivered += record["text"]
            self.assertEqual(delivered, source)
            if numeric is not None:
                self.assertEqual([len(r["text"]) for r in results[:2]], [450, 450])
            self.assertEqual(replies[-1], len(results))
            self.assertIn("890012", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])
            self.assertFalse(any(e["payload"].get("file_coverage") for e in e.events(sid, ("notice",))))
        else:
            self.assertEqual(len(results), 1 + (len(pages) if pages else 1))
            if pages:
                self.assertEqual([record["page"] for record in results[1:]], list(pages))
            elif numeric is None:
                self.assertEqual(results[1]["page"], 12)
            else:
                self.assertEqual(results[1]["offset"], numeric[1])

    def test_ordered_full_pdf_is_not_replaced_by_the_pages_selected_for_the_answer(self):
        # 线上曾读完开头一段，随后同一批只查答复涉及的页，答对编号却中断了全文核对。
        request = ("逐页核对附件全文，按顺序读完 12 页。请按顺序列出第 3、6、8、10、12 页各自的六位回执号。"
                   "每行写“第几页 回执号”，只列所问的记录，不能推算。不确定请标明。")
        self.trial(request, pages=(3, 6, 8, 10, 12))
        self.trial(self.request, pages=(6, 12))
        self.trial(self.request + "仅输出所问的记录。")

    def test_batch_with_nonpage_actions_is_not_replaced_by_a_pdf_read(self):
        from unittest.mock import Mock
        from agent import reading
        ctx = Mock(is_sub=False, cfg={"approval_mode":"full"})
        ctx.store.tool_setting.return_value = None
        def read(path, **args):
            return {"name":"read_file", "args":{"path":path, **args}}
        for other in (read("另一份.pdf#4"), read("交接.pdf"), read("交接.pdf#图3"),
                      read("交接.pdf#0"), read("交接.pdf#1-3"), read("交接.pdf#6", offset=10),
                      {"name":"write_file", "args":{}}, {"name":"read_file","error":"拒绝","args":{}}):
            self.assertIsNone(reading._ordered_text_step(ctx, [read("交接.pdf#3"), other], "args"))
        ctx.store.last_seq.assert_not_called()

    def test_page_batches_without_permission_to_read_everything_stay_scoped(self):
        for prompt, mode in [("只看第 3 和第 12 页。", "full"), (self.request, "auto"),
                             (self.request + "只列所问的记录。先等我确认。", "full"),
                             (self.request + "遇到签名就停下。只列所问的记录。", "full"),
                             (self.request + "只读第 3、12 页，只列所问的记录。", "full"),
                             (self.request + "只列所问的记录，别读第 5 页。", "full")]:
            with self.subTest(prompt=prompt, mode=mode):
                self.trial(prompt, mode=mode, pages=(3, 12), expect_all=False)

    def test_starting_with_last_page_does_not_skip_the_rest(self):
        self.trial(self.request, from_last=True)

    def test_skipping_to_a_late_character_or_beyond_the_end_uses_actual_next_offset(self):
        # 实测曾在读完第一段后要求直接跳到 150000，再跳到文件末尾以外。
        for offsets, caption in [((0, 10000), ""), ((0, 150000), "继续按顺序读。"), ((10000, 150000), ""),
                                 ((0, 0), ""), ((0, 450), "")]:
            with self.subTest(offsets=offsets):
                self.trial(self.request, numeric=offsets, caption=caption)

    def test_character_offset_is_preserved_without_full_sequential_read_permission(self):
        for text, mode in [("只读指定段落。", "full"), (self.request, "auto"),
                           (self.request + "从 offset=10000 开始。", "full"),
                           (self.request + "先跳过开头。", "full"),
                           ("按顺序阅读全文，遇到金额先停下来。", "full")]:
            with self.subTest(prompt=text):
                self.trial(text, mode=mode, numeric=(0, 10000), expect_all=False)

    def test_missed_middle_is_read_before_finishing(self):
        for jump in (True, False):
            with self.subTest(jump=jump):
                self.trial(self.request, jump=jump)

    def test_restrictions_and_an_explicit_last_page_request_are_not_expanded(self):
        for prompt, mode in [("只查最后一页的回执号。", "full"), (self.request, "auto"),
                             ("按顺序阅读全文，如果遇到数字就停止。", "full"),
                             ("通读全文，先等我确认后再按顺序读到最后。", "full")]:
            with self.subTest(prompt=prompt):
                self.trial(prompt, mode=mode, expect_all=False)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphOrdered(OrderedPdf):
    lg = True
