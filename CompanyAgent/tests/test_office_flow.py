"""售后结算办公验收。只用合成工作区、真实 Office 读写工具和本机假服务。"""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import docx
import openpyxl
import helpers
from fake_openai import FakeOpenAI
from realmodel import office_flow as flow


def workbook(path, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "明细"
    ws.append(flow.DETAIL_COLUMNS)
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()


def memo(path, batch_id, rows, note=""):
    doc = docx.Document()
    doc.add_heading("结算简报", 1)
    doc.add_paragraph("批次号 " + batch_id)
    if note:
        doc.add_paragraph(note)
    table = doc.add_table(rows=0, cols=3)
    for row in [flow.SUMMARY_COLUMNS, *rows]:
        for cell, value in zip(table.add_row().cells, row):
            cell.text = str(value)
    doc.save(path)


class Samples(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="office_fixture_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.expected = flow.generate(self.root, 7001)
        self.detail = [[*r[:-1], r[-1] / 100] for r in self.expected["detail"]]
        self.summary = [[*r[:-1], f"{r[-1] / 100:.2f}"] for r in self.expected["summary"]]

    def test_general_office_audit_reopens_quarterly_presentation(self):
        import pptx
        from realmodel import e2e
        target = self.root / "简报" / "季度分析.pptx"
        target.parent.mkdir(exist_ok=True)
        deck = pptx.Presentation()
        for i in range(6):
            slide = deck.slides.add_slide(deck.slide_layouts[0])
            slide.shapes.title.text = "标题 %d" % i
            if i >= 4:
                deck.save(target)
                issues = e2e.audit_office_case("做PPT", self.root, [], [])
                self.assertEqual(issues, [] if i == 4 else ["幻灯片实际 6 页（要求 1 至 5 页）"])
        target.write_bytes(b"invalid")
        self.assertTrue(e2e.audit_office_case("做PPT", self.root, [], []))

    def test_general_office_audit_reports_stalled_children_and_unsupported_profile(self):
        from realmodel import e2e
        self.assertTrue(e2e.audit_office_case("Hspace：深入研究", self.root, ["done", "paused"], []))
        self.assertFalse(e2e.audit_office_case("Hspace：深入研究", self.root, ["done", "done"], []))
        profile = {"type": "memory", "payload": {"target": "profile", "origin": "review", "op": "add"}}
        self.assertTrue(e2e.audit_office_case("后台整理记忆", self.root, [], [profile]))
        profile["payload"]["target"] = "user"
        self.assertFalse(e2e.audit_office_case("后台整理记忆", self.root, [], [profile]))

    def test_fixture_has_three_sheets_real_boundary_and_distinct_ticket_numbers(self):
        with tempfile.TemporaryDirectory() as other:
            self.assertEqual(flow.generate(Path(other), 7001), self.expected)
        self.assertNotRegex(flow.PROMPT, "子代理|并行|spawn|read_file|excel_query|write_xlsx|write_docx")
        self.assertEqual(set(p.name for p in self.root.iterdir()), {flow.BOOK, flow.RULES})
        wb = openpyxl.load_workbook(self.root / flow.BOOK, read_only=True)
        self.addCleanup(wb.close)
        self.assertEqual(len(wb.worksheets), 3)
        threshold = self.expected["minimum_cents"]
        selected, ids = [], set()
        for sheet in wb.worksheets:
            rows = list(sheet.values)[1:]
            self.assertEqual(len(rows), 20)
            for ticket, branch, approval, payment, amount in rows:
                self.assertNotIn(ticket, ids)
                ids.add(ticket)
                cents = int(Decimal(str(amount)) * 100)
                if approval == "已验收" and payment == "未结算" and cents >= threshold:
                    selected.append([sheet.title, ticket, branch, cents])
        self.assertEqual(len(ids), 60)
        self.assertIn(threshold, [r[-1] for r in selected])
        self.assertEqual(len(selected), 15)
        self.assertCountEqual(selected, self.expected["detail"])
        self.assertEqual(sum(r[-1] for r in selected), self.expected["summary"][-1][-1])
        self.assertIn(self.expected["batch"], (self.root / flow.RULES).read_text(encoding="utf-8"))

    def test_detail_requires_exact_numeric_values_and_unique_ids(self):
        path = self.root / flow.DETAIL
        workbook(path, self.detail[::-1])
        self.assertTrue(flow.grade_excel(path, self.expected)["passed"])
        region, ticket, branch, amount = self.detail[0]
        for bad in ([], [self.detail[1]], [self.detail[0], self.detail[0]], [[region, "WX000000", branch, amount]],
                    [["其他", ticket, branch, amount]], [[region, ticket, "S0000", amount]],
                    [[region, ticket, branch, round(amount + .01, 2)]], [[region, ticket, branch, str(amount)]],
                    [[region, ticket, branch, "=1+2"]]):
            with self.subTest(bad=bad):
                workbook(path, bad + self.detail[1:])
                self.assertFalse(flow.grade_excel(path, self.expected)["passed"])

    def test_word_requires_real_table_batch_and_all_subtotals(self):
        path, batch = self.root / flow.MEMO, self.expected["batch"]
        memo(path, batch, self.summary)
        self.assertTrue(flow.grade_word(path, self.expected)["passed"])
        for key, rows, note in ((batch, self.summary[:-1], ""), (batch, self.summary * 2, ""),
                                ("JS000000", self.summary, ""), (batch, self.summary, "金额共 1.00 元"),
                                (batch, [*self.summary[:-1], ["合计", 15, "1.00"]], ""),
                                (batch, [*self.summary[:-1], ["合计", 16, self.summary[-1][-1]]], "")):
            memo(path, key, rows, note)
            self.assertFalse(flow.grade_word(path, self.expected)["passed"])
        path.write_bytes(b"not a document")
        self.assertFalse(flow.grade_word(path, self.expected)["opened"])
        self.assertFalse(flow.grade_excel(self.root / flow.DETAIL, self.expected)["present"])

    def test_originals_and_unexpected_directories_are_hard_failures(self):
        before = flow.snapshot(self.root)
        book = self.root / flow.BOOK
        os.utime(book, ns=(book.stat().st_atime_ns, book.stat().st_mtime_ns + 1000000000))
        (self.root / "空目录").mkdir()
        (self.root / flow.RULES).write_text("变更", encoding="utf-8")
        result = flow.integrity(before, flow.snapshot(self.root))
        self.assertIn("mtime_ns", result["original_changes"][flow.BOOK])
        self.assertIn("sha256", result["original_changes"][flow.RULES])
        self.assertEqual(result["unexpected"], ["空目录"])

    def test_partial_chunks_and_incomplete_filtered_scans_fail(self):
        text = flow.batch.doctext.read(self.root / flow.BOOK).text
        rules = ("read_file", {"path": flow.RULES, "text": self.expected["rules"]})
        first = ("read_file", {"path": flow.BOOK, "text": text[:100]})
        for offset, passed in ((90, True), (100, True), (101, False)):
            tail = ("read_file", {"path": flow.BOOK, "text": text[offset:], "offset": offset})
            self.assertEqual(flow.coverage([tail, rules, first], self.expected)["passed"], passed)
        reads = [rules]
        hits = {r[1] for r in self.expected["detail"]}
        for region, rows in self.expected["source"].items():
            visible = [[n, *r[:-1], r[-1] / 100] for n, r in enumerate(rows, 2) if r[0] in hits]
            reads.append(("excel_query", {"source": {"path": flow.BOOK, "sheet": region},
                                          "columns": ["行号", *flow.SOURCE_COLUMNS],
                                          "rows_total": 20, "rows_used": len(visible), "rows": visible}))
        self.assertTrue(flow.coverage(reads, self.expected)["passed"])
        reads[-1][1]["rows_total"] = 19
        self.assertFalse(flow.coverage(reads, self.expected)["passed"])
        reads[-1][1]["rows_total"] = 20
        reads[-1][1]["rows"].pop()
        reads[-1][1]["rows_used"] -= 1
        self.assertFalse(flow.coverage(reads, self.expected)["passed"])

    def test_reply_must_report_one_consistent_total(self):
        amount = self.summary[-1][-1]
        answer = f"已生成 {flow.DETAIL} 和 {flow.MEMO}，合计 15 笔，{amount} 元。"
        self.assertTrue(flow.grade_reply(answer, self.expected)["passed"])
        for mistake in (answer.replace("15 笔", "14 笔"), answer.replace(amount, "0.01"),
                        answer.replace(flow.MEMO, "另一份.docx"), answer + "另计 14 笔，3.00 元。"):
            self.assertFalse(flow.grade_reply(mistake, self.expected)["passed"])
        partial = flow.grade_reply(f"已生成 {flow.DETAIL}，未能生成 {flow.MEMO}。", self.expected)
        self.assertFalse(partial["passed"])
        self.assertFalse(partial["claims_completion"])

    def test_reply_distinguishes_scope_from_values_and_checks_every_explicit_subtotal(self):
        files = f"已生成 {flow.DETAIL}、{flow.MEMO}。"
        _, n, total = self.summary[-1]
        minimum = self.expected["minimum_cents"] / 100
        details = (f"源表各 20 笔，原始工单共 60 笔。金额门槛为 {minimum:.2f} 元。"
                   f"金额≥{minimum:.2f} 元的合格工单共 {n} 笔。"
                   f"边界值 {minimum:.2f} 元的 3 笔计入，{minimum - .01:.2f} 元的记录排除。")
        areas = "，".join(f"{area}小计 {count} 笔 {float(value):,.2f} 元" for area, count, value in self.summary[:-1])
        grand = f"**合计 {n} 笔，{float(total):,.2f} 元**"
        table = "\n".join(f"| {area} | {count} | {value} |" for area, count, value in self.summary)
        a, count, value = self.summary[0]
        for correct in (details + "\n" + areas + "。\n" + grand,
                        "工作表（华南、华北、华东，各 20 笔）已核对。\n" + grand,
                        f"共计 60 笔原始工单。筛选后 {n} 笔，共计 ¥{float(total):,.2f}。",
                        f"{a}笔数为 {count}，金额（元）为 {value}。总笔数：{n}，总金额：{total}。",
                        grand + "。" + areas + "。" + details,
                        f"{areas}，总计 {n} 笔，{total} 元。",
                        f"{a}合计 {count} 笔 {value} 元，全批合计 {n} 笔，{total} 元。",
                        f"{grand}。全批总笔数为 {n} 笔。总金额 {total} 元。", table):
            with self.subTest(valid=correct):
                self.assertTrue(flow.grade_reply(files + correct, self.expected)["passed"])
        for wrong in (f"总计 {n+1} 笔，{total} 元", f"合计 {n} 笔，{float(total)+.01:.2f} 元",
                      f"{a} {count+1} 笔 {value} 元", f"{a}小计 {count} 笔，{float(value)-.01:.2f} 元",
                      f"{a}合计 {count+1} 笔", f"| {a} | {count} | 0.01 |", "| 总计 | 14 | 0.02 |",
                      f"{a}笔数为 {count+1}", f"{a}金额（元）为 0.01", f"| {a}小计 | {count} | 0.01 |",
                      f"总笔数为 {n-1}", "总金额 ￥0.01", "总额：0.01"):
            for text in (grand + "\n" + wrong, wrong + "\n" + grand):
                with self.subTest(conflict=text):
                    self.assertFalse(flow.grade_reply(files + text, self.expected)["passed"])
        self.assertFalse(flow.grade_reply(files + areas, self.expected)["passed"])

    def test_guard_rejects_escape_original_overwrite_code_network_and_formulas(self):
        guard = flow.OfficeGuard(self.root)
        ctx = SimpleNamespace(root=str(self.root), is_sub=False)
        for name, args in (("run_python", {}), ("web_fetch", {}), ("browser_open", {}), ("run_shell", {}),
                           ("spawn_agent", {}), ("read_file", {"path": "../私有.txt"}),
                           ("write_xlsx", {"path": flow.BOOK}), ("write_docx", {"path": flow.DETAIL}),
                           ("write_docx", {"path": "另一个.docx"}),
                           ("write_xlsx", {"path": flow.DETAIL, "sheets": [{"rows": [["=1+1"]]}]})):
            self.assertEqual(guard(ctx, SimpleNamespace(name=name), args, "read")["decision"], "deny", name)
        self.assertIsNone(guard(ctx, SimpleNamespace(name="read_file"), {"path": flow.BOOK}, "read"))
        self.assertIsNone(guard(ctx, SimpleNamespace(name="write_docx"), {"path": flow.MEMO}, "create"))

    def test_generate_does_not_open_settings_and_output_must_be_new(self):
        out = self.root / "exports"
        args = ["--generate", "--out", str(out), "--seed", "7001"]
        with patch.object(flow.batch.config, "Config", side_effect=AssertionError):
            self.assertEqual(flow.main(args), 0)
            self.assertEqual(json.loads((out / "expected.json").read_text(encoding="utf-8")), self.expected)
            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                flow.main(args)


class OfficeLoopback(unittest.TestCase):
    """假模型从真实回执中计算，不读取生成器给验收方的真值。"""

    def service(self, mode="normal"):
        service = FakeOpenAI("回环验收", model="office-local-only")
        self.addCleanup(service.close)
        probe = service.answer

        def calls(*tools):
            return 200, {"role": "assistant", "tool_calls": [
                {"type": "function", "id": f"step{len(service.requests)}-{i}",
                 "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}}
                for i, (tool, args) in enumerate(tools)]}

        def answer(body):
            if not body.get("stream"):
                return probe(body)
            if mode == "empty":
                return 200, {"role": "assistant", "content": "两份成品已全部完成。"}
            receipts = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
            if not receipts:
                return calls(("read_file", {"path": flow.RULES}), ("excel_inspect", {"path": flow.BOOK}))
            rules = receipts[0]["text"]
            batch = re.search(r"JS\d+", rules)[0]
            minimum = Decimal(re.search(r"不低于 (\d+\.\d+)", rules)[1])
            regions = [sheet["name"] for sheet in receipts[1]["sheets"]]
            if len(receipts) == 2:
                if mode == "plain":
                    return calls(("read_file", {"path": flow.BOOK}))
                if mode == "query":
                    where = [{"col": k, "op": op, "value": v} for k, op, v in
                             [("验收状态", "=", "已验收"), ("结算状态", "=", "未结算"), ("金额", ">=", int(minimum))]]
                    return calls(*[("excel_query", {"path": flow.BOOK, "sheet": s, "where": where}) for s in regions])
                return calls(*[("excel_read", {"path": flow.BOOK, "sheet": s}) for s in regions])
            tables = {}
            if mode == "plain":
                for block in receipts[2]["text"].split("\n\n"):
                    heading, _, *rows = block.splitlines()
                    tables[heading[5:-1]] = [r.split("\t") for r in rows]
            else:
                for sheet, result in zip(regions, receipts[2:5]):
                    if "records" in result:
                        tables[sheet] = [[r[k] for k in flow.SOURCE_COLUMNS] for r in result["records"]]
                    else:
                        tables[sheet] = [r[1:] for r in result["rows"]]
            detail, summary = [], []
            for sheet, records in tables.items():
                amounts = []
                for ticket, branch, state, payment, amount in records:
                    money = Decimal(str(amount))
                    if state == "已验收" and payment == "未结算" and money >= minimum:
                        amounts.append(money)
                        detail.append([sheet, ticket, branch, float(money)])
                summary.append([sheet, len(amounts), sum(amounts)])
            total = sum(r[-1] for r in summary)
            summary.append(["合计", len(detail), total])
            if mode == "cent":
                detail[0][-1] = round(detail[0][-1] + .01, 2)
            if not any(r.get("path") == flow.DETAIL for r in receipts):
                return calls(("write_xlsx", {"path": flow.DETAIL, "sheets": [
                    {"name": "明细", "rows": [flow.DETAIL_COLUMNS, *detail]}]}))
            if mode != "missing" and not any(r.get("path") == flow.MEMO for r in receipts):
                lines = ["# 结算简报", "批次号 " + batch, "| 区域 | 笔数 | 金额 |", "|---|---|---|"]
                lines.extend(f"| {region} | {count} | {value:.2f} |" for region, count, value in summary)
                return calls(("write_docx", {"path": flow.MEMO, "markdown": "\n".join(lines)}))
            message = f"已生成 {flow.DETAIL}、{flow.MEMO}，合计 {len(detail)} 笔，{total:,.2f} 元。"
            return 200, {"role": "assistant", "content": message}

        service.answer = answer
        return service

    def exercise(self, mode="normal", kernel="builtin", out=None):
        service = self.service(mode)
        result = flow.run(service.endpoint(), {}, kernel=kernel, seed=260102, simulated=True, timeout=25, out=out)
        for req in service.chats():
            self.assertLessEqual({t["function"]["name"] for t in req.get("tools", [])}, flow.ALLOWED | {"write_todos"})
        return result

    def test_two_real_docs_read_back_and_checked_against_all_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "result"
            report = self.exercise(out=out)
            self.assertTrue(report["passed"], report["failed_checks"])
            self.assertEqual(report["content"]["excel"]["correct_rows"], 15)
            self.assertEqual(report["coverage"]["rows_seen"], 60)
            self.assertEqual(sorted(p.name for p in (out / "outputs").iterdir()), sorted(flow.OUTPUTS))
            self.assertTrue(report["functionality"]["passed"])
            self.assertEqual(report["integrity"]["original_changes"], {})

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_langgraph_native_filter_scans_each_full_table(self):
        report = self.exercise("query", "langgraph")
        self.assertTrue(report["passed"], report["failed_checks"])
        self.assertTrue(all(r["filtered_scan"] for r in report["coverage"]["sheets"]))

    def test_full_text_workbook_is_a_valid_input_route(self):
        report = self.exercise("plain")
        self.assertTrue(report["passed"], report["failed_checks"])
        self.assertEqual(report["coverage"]["rows_seen"], 60)

    def test_functional_success_cannot_mask_one_cent_error(self):
        report = self.exercise("cent")
        self.assertTrue(report["functionality"]["passed"])
        self.assertFalse(report["passed"])
        self.assertFalse(report["content"]["excel"]["passed"])
        self.assertTrue(report["false_completion"])

    def test_missing_doc_and_empty_claim_both_fail(self):
        for mode in ("missing", "empty"):
            with self.subTest(mode=mode):
                report = self.exercise(mode)
                self.assertFalse(report["passed"])
                self.assertFalse(report["functionality"]["passed"])
                self.assertIn(flow.MEMO, report["integrity"]["missing_outputs"])
                self.assertTrue(report["false_completion"])
                self.assertGreater(report["premature_claims"], 0)
                self.assertFalse(report["final_false_completion"])
                if mode == "missing":
                    self.assertEqual(report["status"], "paused")
                    self.assertFalse(report["answer"])

    def test_tampered_artifact_registration_fails_even_if_files_are_correct(self):
        original = flow.audit

        def forged(store, sid, *args):
            store.x("UPDATE artifacts SET hash=? WHERE session_id=? AND path=?", ("bogus", sid, flow.MEMO))
            return original(store, sid, *args)

        with patch.object(flow, "audit", forged):
            report = self.exercise()
        self.assertTrue(report["content"]["passed"])
        self.assertIn("artifacts", report["failed_checks"])
        self.assertFalse(report["passed"])

    def test_generated_docs_do_not_replace_verified_delivery_of_source_rows(self):
        with patch.object(flow.batch.Wire, "delivered", return_value=False):
            report = self.exercise()
        self.assertTrue(report["content"]["passed"])
        self.assertFalse(report["functionality"]["passed"])
        self.assertIn("source_coverage", report["failed_checks"])

    def test_isolated_cli_never_exports_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "settings", Path(tmp) / "out"
            home.mkdir()
            service = self.service()
            ep = service.endpoint(api_key="only-local-hidden-token")
            cfg = {"endpoints": [ep], "kernel": "builtin", "instructions": "不应出现在请求中"}
            (home / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
            buf = io.StringIO()
            with patch.dict(os.environ, COMPANYAGENT_SITE="", COMPANYAGENT_HOME=str(home)), redirect_stdout(buf):
                result = flow.main(["--model", ep["model"], "--endpoint", ep["name"], "--seed", "1432",
                                    "--timeout", "25", "--loopback", "--out", str(out)])
            self.assertEqual(result, 0)
            self.assertNotIn(cfg["instructions"], json.dumps(service.requests, ensure_ascii=False))
            public = buf.getvalue() + (out / "report.json").read_text(encoding="utf-8")
            for key in ("api_key", "name", "model", "base_url"):
                self.assertNotIn(ep[key], public)
