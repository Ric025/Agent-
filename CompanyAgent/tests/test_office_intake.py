"""合成入职表及行政登记册。针对转入系统的 Word 和来自导出工具的 Excel。"""
import hashlib
import io
import json
from pathlib import Path
import re
from zipfile import ZipFile

from agent import docparse, doctext
from agent.loop import Runner
from agent.tools import office
from helpers import Case, HAS_LG


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


def office_register(path):
    import openpyxl
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "入职登记"
    sheet.append(["工号", "组别"])
    for n in range(1, 1032):
        sheet.append([f"TEST-{n:04}", "行政" if n % 2 else "HR"])
    # 尾列只有最后一条记录有值，表头没有单元格。
    sheet["C1032"] = "FIELD-TAIL-714"
    more = book.create_sheet("说明")
    more.append(["字段", "取值"])
    more.append(["批次", "BATCH-443"])
    buf = io.BytesIO()
    book.save(buf)
    book.close()
    # 部分导出工具对使用范围的声明错误。实际行/列仍在 XML 里。
    with ZipFile(buf) as src, ZipFile(path, "w") as dst:
        for file in src.infolist():
            data = src.read(file.filename)
            if file.filename == "xl/worksheets/sheet1.xml":
                data, count = re.subn(br'<dimension ref="[^"]+"', b'<dimension ref="A1:A1"', data, count=1)
                assert count == 1
            dst.writestr(file, data)


def onboarding(path):
    import docx
    from docx.oxml import OxmlElement
    d = docx.Document()
    sec = d.sections[0]
    sec.header.paragraphs[0].text = "FORM-HR-013"
    sec.footer.paragraphs[0].text = "REV-2026-A"
    sec.different_first_page_header_footer = True
    sec.first_page_header.paragraphs[0].text = "FIRST-PAGE-827"
    p = d.add_paragraph("工号 SIM-045")
    field = OxmlElement("w:sdt")
    inner = OxmlElement("w:sdtContent")
    field.append(inner)
    inner.append(p.add_run(" / 入职批次 INLINE-194")._r)
    p._p.append(field)
    p = d.add_paragraph("所属组别 BLOCK-HR-849")
    field = OxmlElement("w:sdt")
    inner = OxmlElement("w:sdtContent")
    field.append(inner)
    p._p.addnext(field)
    inner.append(p._p)
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "行政检查 MERGED-051"
    table.cell(1, 0).text = "签收位置"
    table.cell(1, 1).add_table(1, 1).cell(0, 0).text = "DESK-NESTED-326"
    d.add_section()
    d.add_paragraph("END-658")
    d.save(path)


class OfficeIntake(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx

    def test_word_fields_headers_and_nested_cells_both_readers(self):
        path = Path(self.e.root, "合成入职表.docx")
        onboarding(path)
        before = fingerprint(path)
        text = doctext.read(str(path), recognize=False).text
        sections, _ = docparse.parse_docx(str(path))
        index = "\n".join(s["text"] for s in sections)
        for reader, content in (("对话", text), ("知识库", index)):
            for field in ("FORM-HR-013", "REV-2026-A", "FIRST-PAGE-827", "SIM-045", "INLINE-194",
                          "BLOCK-HR-849", "MERGED-051", "DESK-NESTED-326", "END-658"):
                with self.subTest(reader=reader, field=field):
                    self.assertEqual(content.count(field), 1, content[:450])
        self.assertEqual(fingerprint(path), before)

    def test_vertical_merge_and_structured_rows_are_not_lost_or_duplicated(self):
        import docx
        from docx.oxml import OxmlElement
        path = Path(self.e.root, "合成培训回执.docx")
        d = docx.Document()
        table = d.add_table(rows=4, cols=2)
        table.cell(0, 0).merge(table.cell(1, 0)).text = "DEPT-023"
        table.cell(0, 1).text = "培训一"
        table.cell(1, 1).text = "培训二"
        table.cell(2, 1).text = "ROW-663"
        table.cell(3, 1).text = "CELL-021"
        for node in (table.rows[2]._tr, table.cell(3, 1)._tc):
            control, value = OxmlElement("w:sdt"), OxmlElement("w:sdtContent")
            control.append(value)
            node.addnext(control)
            value.append(node)
        d.save(path)
        before = fingerprint(path)
        chat = doctext.read(path, recognize=False)
        sections, _ = docparse.parse_docx(path)
        for text in (chat.text, "\n".join(s["text"] for s in sections)):
            for label in ("ROW-663", "CELL-021", "DEPT-023", "培训一", "培训二"):
                with self.subTest(label=label):
                    self.assertEqual(text.count(label), 1, text[:160])
        self.assertEqual(before, fingerprint(path))

    def test_formula_cache_keeps_zero_false_and_precision_in_all_readers(self):
        import openpyxl
        import xml.etree.ElementTree as ET
        path = Path(self.e.root, "合成预算.xlsx")
        wb = openpyxl.Workbook()
        sheet = wb.active
        sheet.title = "预算"
        sheet.append(["结余", "是否逾期", "待算", "年度预算", "比例"])
        # 模拟第三方导出的 Excel 里缓存的数值、布尔值，及没有缓存的公式。
        sheet.append(["=1-1", "=1>2", "=2+3", 123456789.87, 0.00000027])
        raw = io.BytesIO()
        wb.save(raw)
        wb.close()
        with ZipFile(raw) as src, ZipFile(path, "w") as dst:
            for file in src.infolist():
                data = src.read(file.filename)
                if file.filename == "xl/worksheets/sheet1.xml":
                    root = ET.fromstring(data)
                    for address, kind in (("A2", "n"), ("B2", "b")):
                        cell = root.find(".//{*}c[@r='%s']" % address)
                        cell.set("t", kind)
                        cell.find("{*}v").text = "0"
                    data = ET.tostring(root)
                dst.writestr(file, data)
        before = fingerprint(path)
        row = office.excel_read(self.ctx, path.name, "预算")["records"][0]
        self.assertEqual(row["结余"], "0")
        self.assertEqual(row["是否逾期"], "False")
        self.assertIn("未计算", row["待算"])
        doc = doctext.read_xlsx(path)
        secs, _ = docparse.parse_xlsx(path)
        for reader, content in (("会话", doc.text), ("分页", str(row)),
                                ("索引", "\n".join(s["text"] for s in secs))):
            with self.subTest(reader=reader):
                self.assertNotIn("=1-1", content)
                self.assertIn("False", content)
                self.assertIn("=2+3", content)
                self.assertIn("123456789.87", content)
                self.assertIn("0.00000027", content)
        self.assertEqual(before, fingerprint(path))

    def test_qa_sheets_do_not_drop_values_in_late_columns_or_note_only_rows(self):
        rows = [(1, ["问题", "答案"]), (2, ["收据", "要留", "凭据 Z-937"]),
                (3, ["", "", "另附备注 N-303"])]
        sections, _ = docparse._table_sections("问答", docparse._trim_rows(rows), "")
        text = "\n".join(s["text"] for s in sections)
        self.assertIn("第3列：凭据 Z-937", text)
        self.assertIn("另附备注 N-303", text)

    def test_malformed_sheet_is_reported_as_a_document_error(self):
        import openpyxl
        path = Path(self.e.root, "合成损坏.xlsx")
        wb, raw = openpyxl.Workbook(), io.BytesIO()
        wb.active.append(["首行"])
        wb.save(raw)
        wb.close()
        with ZipFile(raw) as src, ZipFile(path, "w") as dst:
            for file in src.infolist():
                data = src.read(file.filename)
                if file.filename == "xl/worksheets/sheet1.xml":
                    data = data.replace(b"</sheetData>", b"</broken>")
                dst.writestr(file, data)
        with self.assertRaises(doctext.DocError):
            doctext.read_xlsx(path)

    def test_uncached_formula_past_preview_is_not_silently_counted_as_an_empty_row(self):
        import openpyxl
        path = Path(self.e.root, "合成月报.xlsx")
        wb = openpyxl.Workbook()
        sheet = wb.active
        sheet.title = "合计"
        sheet.append(["数量"])
        for i in range(1, 2011):
            sheet.append([i])
        sheet.append(["=SUM(A2:A2011)"])
        wb.save(path)
        wb.close()
        before = fingerprint(path)
        meta = office.excel_inspect(self.ctx, path.name)["sheets"]
        page = office.excel_read(self.ctx, path.name, "合计", start=2011)
        sections, _ = docparse.parse_xlsx(path)
        text = "\n".join(s["text"] for s in sections)
        with self.subTest(source="结构"):
            self.assertEqual(meta[0]["rows"], 2011)
        with self.subTest(source="分页"):
            self.assertIn("SUM(A2:A2011)", str(page["records"]))
            self.assertIn("未计算", str(page))
        with self.subTest(source="知识库"):
            self.assertIn("SUM(A2:A2011)", text[-180:])
            self.assertIn("未计算", text[-180:])
        self.assertEqual(before, fingerprint(path))

    def test_oversized_row_can_resume_without_skipping_missing_middle_or_changing_source(self):
        import openpyxl
        from agent import filecontext, context
        from agent.tools import to_text
        path = Path(self.e.root, "合成年度评语.xlsx")
        original = '一段很长的员工评语 "甲"\n' * 1280 + "末尾字段-04777"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "考评表"
        ws.append(["工号", "备注"])
        ws.append(["F001", original])
        ws.append(["F002", "正常"])
        wb.save(path)
        wb.close()
        before = fingerprint(path)
        sid, store = self.ctx.sid, self.ctx.store
        self.e.cfg.update({"budgets": {"tool_result_chars": 1800}})
        cap = context.result_chars(self.e.cfg, self.e.rt)
        user = {"files": [path.name], "text": "核对每份文件的全文。"}
        store.add_event(sid, "user_message", user)
        pending, pieces = 0, []
        for _ in range(50):
            args = {"row_offset": pending} if pending else {}
            page = office.excel_read(self.ctx, path.name, ws.title, start=1, **args)
            body, cut = to_text(page, cap)
            self.assertFalse(cut, "一条长评语导致整批工具回执被截断")
            self.assertEqual(page["row_offset"], pending)
            pieces.append((page, body))
            if "next_row_offset" not in page:
                self.assertEqual(page["next_start"], 2)
                break
            self.assertEqual(page["next_start"], 1)
            pending += len(page["row_fragment"])
            self.assertEqual(page["next_row_offset"], pending)
        self.assertGreater(len(pieces), 2)
        self.assertEqual(json.loads("".join(p["row_fragment"] for p, _ in pieces)), {"工号": "F001", "备注": original})

        def receipt(body):
            store.add_event(sid, "tool_result", {"tool": "excel_read", "ok": True, "content": body})

        rest = office.excel_read(self.ctx, path.name, ws.title, start=2)
        receipt(json.dumps(rest, ensure_ascii=False))
        for _, body in pieces[:1] + pieces[2:]:
            receipt(body)
        def notice():
            return filecontext.coverage_notice(store, sid, store.last_seq() + 1, "全部读完。")
        self.assertIn("row_offset=%d" % len(pieces[0][0]["row_fragment"]), notice())
        receipt(pieces[1][1])
        self.assertFalse(notice())
        self.assertEqual(before, fingerprint(path))

    def test_both_kernels_pass_long_row_positions_to_the_next_request(self):
        import openpyxl
        from test_doctext import tc
        name = "绩效回执.xlsx"
        original = "部门反馈，已校验。\n" * 800 + "END-X46"
        for kernel in (("builtin", "langgraph") if HAS_LG else ("builtin",)):
            with self.subTest(kernel=kernel):
                received = []
                def read(messages, tools):
                    args = {"path": name, "sheet": "回执"}
                    if messages[-1]["role"] == "tool":
                        part = json.loads(messages[-1]["content"])
                        if "row_fragment" in part:
                            received.append(part["row_fragment"])
                            if "next_row_offset" in part:
                                args["row_offset"] = part["next_row_offset"]
                            else:
                                return {"content": "已读到评语末尾 END-X46。"}
                        else:
                            return {"content": "没有收到记录。"}
                    return tc(("excel_read", args))

                env = self.env([read] * 16, mode="full", kernel=kernel, budgets={"tool_result_chars": 1800})
                path = Path(env.root, name)
                wb = openpyxl.Workbook()
                wb.active.title = "回执"
                wb.active.append(["评语"])
                wb.active.append([original])
                wb.save(path)
                wb.close()
                before = fingerprint(path)
                sid = env.new_session()
                env.rt.send_message(sid, "请用 Excel 分页核对全文，给出末尾标记。", files=[name])
                self.assertTrue(env.rt.wait_idle(sid, 20))
                self.assertEqual(env.rt.store.session(sid)["status"], "done")
                self.assertGreater(len(received), 3)
                self.assertEqual(json.loads("".join(received))["评语"], original)
                self.assertFalse(any(e["payload"].get("file_coverage") for e in env.events(sid)))
                self.assertEqual(fingerprint(path), before)

    def test_misreported_sheet_dimensions_do_not_truncate(self):
        path = Path(self.e.root, "HR导出.xlsx")
        office_register(path)
        before = fingerprint(path)
        text = doctext.read(str(path)).text
        sections, details = docparse.parse_xlsx(str(path))
        index = "\n".join(s["text"] for s in sections)
        for reader, content in (("对话", text), ("知识库", index)):
            for field in ("TEST-0001", "TEST-0510", "TEST-1031", "FIELD-TAIL-714", "BATCH-443"):
                with self.subTest(reader=reader, field=field):
                    self.assertIn(field, content, reader)
        self.assertEqual(details["sheets"], 2)
        meta = office.excel_inspect(self.ctx, path.name)["sheets"]
        self.assertEqual(meta[0]["rows"], 1031)
        self.assertEqual(meta[0]["columns"], ["工号", "组别", "第3列"])
        first = office.excel_read(self.ctx, path.name, "入职登记", limit=4)
        self.assertEqual(first["next_start"], 5)
        last = office.excel_read(self.ctx, path.name, "入职登记", start=1031)
        self.assertEqual(last["records"], [{"工号": "TEST-1031", "组别": "行政", "第3列": "FIELD-TAIL-714"}])
        self.assertNotIn("next_start", last)
        self.assertEqual(fingerprint(path), before)
