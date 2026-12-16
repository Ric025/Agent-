"""Word / Excel 的真实内核与权限、磁盘、成品和任务恢复。仅 Office 进程使用替身。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import zipfile

from docx import Document
from openpyxl import load_workbook, Workbook

from agent import desktop, browser
from agent.tools import REGISTRY, ToolError
from helpers import Case, HAS_LG, LG_SKIP, wait_until
from native_fixtures import OfficeStub, Application


def tc(tool, **params):
    return {"tool_calls": [(tool, params)]}


def word(**args):
    return tc("desktop_word", **args)


def excel(**args):
    return tc("desktop_excel", **args)


def doc(path, text):
    d = Document()
    d.add_paragraph(text)
    d.save(str(path))


class Office(Case):
    kernel = "builtin"

    def setUp(self):
        super().setUp()
        self.bridge = OfficeStub()
        desktop.register(self.bridge.driver)
        self.addCleanup(desktop.unregister, self.bridge.driver)

    def env_for(self, script, mode="full"):
        env = self.lg_env if self.kernel == "langgraph" else self.env
        self.e = env(script, mode=mode, model={"caps": {"tools": True, "vision": False}})
        self.root = Path(self.e.root)
        return self.e

    def run_task(self, e, text="请用桌面版 Word 和 Excel 核对编号"):
        sid = e.start(text)
        self.assertTrue(e.rt.wait_idle(sid, 20))
        return sid

    def test_word_body_match_cannot_hide_lost_headers_or_tables(self):
        # 测试替身只保存段落，相当于一次正文正确、模板内容丢失的故障。
        e = self.env_for([word(action="replace", source="入职.docx", path="复核.docx", find="甲", text="乙"),
                          {"content": "未能保存核对副本。"}])
        src = self.root / "入职.docx"
        d = Document()
        d.add_paragraph("员工甲")
        d.sections[0].header.paragraphs[0].text = "部门编号 0012"
        d.add_table(1, 1).cell(0, 0).text = "工号 003"
        d.save(src)
        original = src.read_bytes()
        sid = self.run_task(e, "把入职正文员工甲改为员工乙，保留原件并另存复核副本。")
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertIn("结构", e.results(sid)[0]["content"])
        self.assertFalse((self.root / "复核.docx").exists())
        self.assertFalse(e.events(sid, ("artifact",)))
        self.assertEqual(src.read_bytes(), original)

    def test_valid_excel_target_cannot_hide_missing_sheet_or_unrelated_formula(self):
        from native_fixtures import Book
        original_save = Book.SaveAs
        errors = iter(("sheet", "formula", "ok"))

        def save(book, path, fmt):
            fault = next(errors)
            if fault == "sheet":
                del book.wb["依据"]
            elif fault == "formula":
                book.wb["申请"]["B3"] = 42
            original_save(book, path, fmt)

        names = ["副本一.xlsx", "副本二.xlsx", "核对.xlsx"]
        e = self.env_for([excel(action="write", source="资料.xlsx", path=n, sheet="申请", address="B2",
                                rows=[[40 + i]]) for i, n in enumerate(names)] + [{"content": "请核对输出。"}])
        src = self.root / "资料.xlsx"
        wb = Workbook()
        wb.active.title = "申请"
        wb.active.append(["工号", "补贴"])
        wb.active.append(["001", "=1+1"])  # 明确要求改的格子可以替换原公式
        wb.active.append(["合计", "=SUM(B2:B2)"])
        wb.create_sheet("依据").append(["工号表"])
        wb.save(src)
        wb.close()
        original = src.read_bytes()
        with patch.object(Book, "SaveAs", save):
            sid = self.run_task(e, "直接用 Excel 分别另存三份申请副本，保留依据表。")
        results = e.results(sid)
        self.assertEqual([r["ok"] for r in results], [False, False, True], results)
        for n, r in zip(names[:2], results[:2]):
            self.assertIn("结构", r["content"])
            self.assertFalse((self.root / n).exists())
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(src.read_bytes(), original)
        saved = load_workbook(self.root / names[-1])
        try:
            self.assertEqual(saved.sheetnames, ["申请", "依据"])
            self.assertEqual((saved.active["B2"].value, saved.active["B3"].value), (42, "=SUM(B2:B2)"))
        finally:
            saved.close()

    def test_native_apps_roundtrip_save_copy_calculation_and_artifact_ledger(self):
        e = self.env_for([
            word(action="create", path="原稿.docx", text="开头📂\n编号 00123"),
            word(action="replace", source="原稿.docx", path="新稿.docx", find="00123", text="00654"),
            word(action="append", path="新稿.docx", text="已核实"),
            word(action="read", path="新稿.docx"),
            excel(action="create", path="明细.xlsx", sheet="核算", address="A1", rows=[
                ["编号", "件数"], ["00123", 65], ["00789", 23], ["合计", "=SUM(B2:B3)"]]),
            excel(action="write", source="明细.xlsx", path="核实.xlsx", sheet="核算", address="B3", rows=[[27]]),
            excel(action="read", path="核实.xlsx", sheet="核算", address="A1:B4"),
            {"content": "Word 和 Excel 已核对。"}])
        sid = self.run_task(e)
        self.assertEqual(e.status(sid), "done")
        self.assertTrue(all(r["ok"] for r in e.results(sid)), [r["content"][:120] for r in e.results(sid)])
        self.assertEqual(len(e.results(sid)), 7)
        for r in e.results(sid):
            data = json.loads(r["content"])
            self.assertTrue(data["verified"])
            self.assertFalse(e.root in r["content"])
        self.assertEqual([p.text for p in Document(self.root / "原稿.docx").paragraphs], ["开头📂", "编号 00123"])
        self.assertEqual([p.text for p in Document(self.root / "新稿.docx").paragraphs], ["开头📂", "编号 00654", "已核实"])
        self.assertEqual(json.loads(e.results(sid)[3]["content"])["text"], "开头📂\n编号 00654\n已核实")
        self.assertEqual(json.loads(e.results(sid)[4]["content"])["values"][-1], ["合计", 88])
        self.assertEqual(json.loads(e.results(sid)[-1]["content"])["values"][-1], ["合计", 92])
        for file, qty in (("明细.xlsx", 23), ("核实.xlsx", 27)):
            book = load_workbook(self.root / file)
            self.assertEqual(book["核算"]["A2"].value, "00123")
            self.assertEqual(book["核算"]["B3"].value, qty)
            self.assertEqual(book["核算"]["B4"].value, "=SUM(B2:B3)")
            book.close()
        self.assertEqual(len(e.events(sid, ("artifact",))), 5)
        self.assertEqual(len(self.bridge.calls), 7)
        for app in self.bridge.applications:
            self.assertTrue(app.closed)
            self.assertFalse(app.Model.Count)
            self.assertTrue(app.Model.opened)
            for file in app.Model.opened:
                self.assertFalse(os.path.exists(file))
                self.assertNotEqual(Path(file).parent, self.root)
        self.assertFalse(e.events(sid, ("question", "approval_requested")))

    def test_original_requires_specific_approval_even_in_full_mode(self):
        e = self.env_for([word(action="append", path="员工.docx", text="审批后写入"),
                          {"content": "完成"}])
        p = self.root / "员工.docx"
        doc(p, "原件")
        raw = p.read_bytes()
        sid = e.start("用 Word 修改原件")
        self.assertTrue(wait_until(lambda: e.rt.store.actions(sid, states=("awaiting",)), 10))
        a, = e.rt.store.actions(sid)
        self.assertEqual(a["risk"], "original")
        self.assertEqual(p.read_bytes(), raw)
        self.assertFalse(self.bridge.calls)
        e.rt.decide(a["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertTrue(e.results(sid)[0]["ok"], e.results(sid))
        self.assertEqual(Document(p).paragraphs[-1].text, "审批后写入")
        self.assertIsNone(e.rt.store.one("SELECT hash FROM artifacts WHERE session_id=?", (sid,))["hash"])
        self.assertIn(raw, [x.read_bytes() for x in (self.root / ".agent").rglob("*") if x.is_file()])

    def test_equivalent_write_with_new_call_id_is_blocked_but_not_a_correction(self):
        e = self.env_for([
            excel(action="create", path="原.xlsx", sheet="批次", rows=[[10], [11]]),
            excel(action="write", source="原.xlsx", path="核对.xlsx", sheet="批次", address="a2", rows=[[34]]),
            excel(action="read", path="核对.xlsx", address="A2"),
            excel(action="write", path="核对.xlsx", address="A2:A2", rows=[[34.0]]),
            excel(action="write", path="核对.xlsx", sheet="批次", address="A2", rows=[["0034"]]),
            excel(action="write", path="核对.xlsx", sheet="批次", address="A1", rows=[[34]]),
            {"content": "核对结束。"}])
        sid = self.run_task(e, "核对本轮文件")
        results = e.results(sid)
        self.assertEqual([r["ok"] for r in results], [True, True, True, False, True, True])
        self.assertIn("重复", results[3]["content"])
        self.assertEqual(len(self.bridge.calls), 5)
        book = load_workbook(self.root / "核对.xlsx")
        self.assertEqual((book.active["A1"].value, book.active["A2"].value), (34, "0034"))
        book.close()
        self.assertEqual(len(e.events(sid, ("artifact",))), 4)

    def test_repeat_word_copy_after_switching_to_in_place_is_not_a_second_append(self):
        e = self.env_for([
            word(action="create", path="原.docx", text="初稿"),
            word(action="append", source="原.docx", path="清单.docx", text="新行\n下一行"),
            word(action="append", path="清单.docx", text="新行\r\n下一行", offset=0),
            {"content": "本轮结束。"}])
        sid = self.run_task(e, "核对本轮文件")
        self.assertEqual([r["ok"] for r in e.results(sid)], [True, True, False])
        self.assertEqual(len(self.bridge.calls), 2)
        self.assertEqual([p.text for p in Document(self.root / "清单.docx").paragraphs], ["初稿", "新行", "下一行"])
        e.mock.script += [word(action="append", path="清单.docx", text="新行\n下一行"), {"content": "已再次追加。"}]
        e.rt.send_message(sid, "请再追加一次相同的内容")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(len(self.bridge.calls), 3)
        self.assertEqual(len(Document(self.root / "清单.docx").paragraphs), 5)

    def test_direct_office_requires_the_right_backend_and_a_write_receipt(self):
        e = self.env_for([word(action="create", path="原文.docx", text="文字"),
                          {"content": "已直接操作 Excel 写入，全部完成。"},
                          excel(action="create", path="账目.xlsx", rows=[["单号", "件数"]]),
                          {"content": "已直接操作 Excel 写入，全部完成。"}])
        sid = self.run_task(e, "直接操作桌面版 Excel 填上表头。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([c["app"] for c in self.bridge.calls], ["word", "excel"])
        self.assertEqual([ev["payload"].get("reason") for ev in e.events(sid, ("model_retry",))], ["completion"])

    def test_read_receipt_alone_cannot_be_reported_as_native_write(self):
        e = self.env_for([word(action="read", path="输入.docx"),
                          {"content": "已用 Word 追加文字，全部完成。"},
                          {"content": "只读了原件，尚未追加。"}])
        doc(self.root / "输入.docx", "原文")
        sid = self.run_task(e, "请直接用 Word 追加一行文字。")
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "只读了原件，尚未追加。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([c["action"] for c in self.bridge.calls], ["read"])

    def test_full_word_read_needs_middle_even_after_the_last_character(self):
        e = self.env_for([word(action="read", path="长文.docx"),
                          word(action="read", path="长文.docx", offset=12000),
                          {"content": "已全部读完，没有遗漏。"},
                          word(action="read", path="长文.docx", offset=6000),
                          {"content": "已全部读完，末尾编号 610028。"}])
        doc(self.root / "长文.docx", "头" * 6000 + "中" * 6000 + "末尾编号 610028")
        sid = self.run_task(e, "请直接用桌面版 Word 读完长文.docx 全文，核对末尾编号。")
        self.assertEqual([c["offset"] for c in self.bridge.calls], [0, 12000, 6000])
        self.assertEqual(e.status(sid), "done")
        final = e.events(sid, ("assistant_message",))[-1]["payload"]
        self.assertEqual(final["content"], "已全部读完，末尾编号 610028。")
        self.assertFalse(final.get("file_warning"))
        self.assertTrue(all(r.get("source_version") for r in e.results(sid)))

    def test_native_read_satisfies_the_original_attachment_without_text_fallback(self):
        e = self.env_for([word(action="read", path="记录.docx"), {"content": "已全部读完，共 7 件。"}])
        doc(self.root / "记录.docx", "共 7 件")
        sid = e.new_session()
        e.rt.send_message(sid, "请直接用 Word 读完附件全文。", files=["记录.docx"])
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "done")
        self.assertFalse(e.events(sid, ("model_retry",)))
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "已全部读完，共 7 件。")

    def test_full_native_workbook_needs_missing_columns_and_unvisited_sheet(self):
        e = self.env_for([excel(action="read", path="总账.xlsx", sheet="明细", address="B2:B4"),
                          excel(action="read", path="总账.xlsx", sheet="明细", address="D2:D4"),
                          {"content": "已全部读完，全部完成。"},
                          excel(action="read", path="总账.xlsx", sheet="明细", address="C2:C4"),
                          excel(action="read", path="总账.xlsx", sheet="附表", address="F7"),
                          {"content": "已全部读完，两张表均已核对。"}])
        wb = Workbook()
        wb.active.title = "明细"
        wb.active["B2"], wb.active["C3"], wb.active["D4"] = 2, 3, 4
        wb.create_sheet("附表")["F7"] = 7
        wb.save(self.root / "总账.xlsx")
        wb.close()
        sid = self.run_task(e, "请直接用 Excel 读完总账.xlsx 的所有工作表。")
        self.assertEqual([c["address"] for c in self.bridge.calls], ["B2:B4", "D2:D4", "C2:C4", "F7:F7"])
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "已全部读完，两张表均已核对。")

    def test_scoped_read_and_write_require_receipts_for_the_correct_apps_only(self):
        e = self.env_for([excel(action="read", path="数字.xlsx", address="B4"),
                          word(action="create", path="说明.docx", text="计算为 92 件"),
                          {"content": "已核对，全部完成。"}])
        wb = Workbook()
        wb.active["B4"], wb.active["B5"] = 92, 98
        wb.save(self.root / "数字.xlsx")
        wb.close()
        sid = self.run_task(e, "直接用 Excel 读取数字.xlsx 的 B4，再直接用 Word 新建说明.docx。")
        self.assertEqual(e.status(sid), "done")
        self.assertFalse(e.events(sid, ("model_retry",)))
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "已核对，全部完成。")

    def test_direct_word_and_excel_requires_both_even_with_a_shared_verb(self):
        e = self.env_for([word(action="read", path="记录.docx"), {"content": "已核对，全部完成。"},
                          excel(action="read", path="核对.xlsx", address="A1"),
                          {"content": "已核对两份记录。"}])
        doc(self.root / "记录.docx", "数量相符")
        wb = Workbook()
        wb.active["A1"] = 1
        wb.save(self.root / "核对.xlsx")
        wb.close()
        sid = self.run_task(e, "请直接用 Word 和 Excel 核对两份记录。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([c["app"] for c in self.bridge.calls], ["word", "excel"])
        self.assertEqual([ev["payload"].get("reason") for ev in e.events(sid, ("model_retry",))], ["completion"])

    def test_edit_during_office_processing_does_not_clobber_user_data(self):
        e = self.env_for([word(action="append", path="在改.docx", text="助手"), {"content": "未能修改。"}])
        p = self.root / "在改.docx"
        doc(p, "原件")
        self.bridge.after = lambda job, out: doc(p, "员工刚刚修改")
        sid = e.start("用 Word 修改原件")
        self.assertTrue(wait_until(lambda: e.rt.store.actions(sid, states=("awaiting",)), 10))
        e.rt.decide(e.rt.store.actions(sid)[0]["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertEqual(Document(p).paragraphs[0].text, "员工刚刚修改")
        self.assertFalse(e.events(sid, ("artifact",)))

    def test_transient_publish_error_reconciles_installed_copy_without_another_append(self):
        from agent.tools import fs
        e = self.env_for([word(action="create", path="交接.docx", text="首行"),
                          word(action="append", path="交接.docx", text="只追加一次"),
                          word(action="append", path="交接.docx", text="只追加一次"),
                          {"content": "保留首次交接回执。"}])
        publish = fs.publish
        calls = []

        def fail_once(*args, **kwargs):
            calls.append(kwargs["artifact_id"])
            if len(calls) == 2:
                raise OSError("模拟成品登记前暂时失败")
            return publish(*args, **kwargs)

        with patch.object(fs, "publish", side_effect=fail_once):
            sid = self.run_task(e, "请直接用桌面版 Word 交接")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["ok"] for r in e.results(sid)], [True, True, False])
        self.assertEqual(len(self.bridge.calls), 2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1], calls[2])
        self.assertTrue(json.loads(e.results(sid)[1]["content"])["recovered"])
        self.assertEqual([p.text for p in Document(self.root / "交接.docx").paragraphs], ["首行", "只追加一次"])
        self.assertEqual([x["payload"]["version"] for x in e.events(sid, ("artifact",))], [1, 2])

    def test_transient_event_error_after_registration_restores_missing_event(self):
        e = self.env_for([excel(action="create", path="交接.xlsx", rows=[[8, 18]]),
                          {"content": "已用 Excel 创建。"}])
        emit = e.rt.emit
        failures = []

        def fail_once(sid, kind, *args, **kwargs):
            if kind == "artifact" and not failures:
                failures.append(sid)
                raise OSError("模拟登记后事件投递中断")
            return emit(sid, kind, *args, **kwargs)

        with patch.object(e.rt, "emit", side_effect=fail_once):
            sid = self.run_task(e, "请直接用 Excel 新建交接.xlsx")
        self.assertEqual(failures, [sid])
        self.assertTrue(e.results(sid)[0]["ok"], e.results(sid))
        self.assertEqual(len(self.bridge.calls), 1)
        self.assertTrue(json.loads(e.results(sid)[0]["content"])["recovered"])
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(e.rt.store.one("SELECT count(*) AS n FROM artifacts")["n"], 1)

    def test_event_outage_after_commit_does_not_authorize_repeated_append(self):
        e = self.env_for([word(action="create", path="报告.docx", text="开头"),
                          word(action="append", path="报告.docx", text="仅此一行"),
                          word(action="append", path="报告.docx", text="仅此一行"),
                          {"content": "登记通知中断，无法核对。"}])
        emit = e.rt.emit

        def outage(sid, kind, payload, *args, **kwargs):
            if kind == "artifact" and payload["version"] == 2:
                raise OSError("模拟通知故障持续")
            return emit(sid, kind, payload, *args, **kwargs)

        with patch.object(e.rt, "emit", side_effect=outage):
            sid = self.run_task(e, "用 Word 核对")
        self.assertEqual(len(self.bridge.calls), 2)
        self.assertFalse(e.results(sid)[-1]["ok"])
        self.assertEqual([p.text for p in Document(self.root / "报告.docx").paragraphs], ["开头", "仅此一行"])
        self.assertEqual(e.rt.store.one("SELECT count(*) AS n FROM artifacts")["n"], 2)

    def test_staged_document_replaced_after_office_verification_is_never_delivered(self):
        from agent.tools.office_checkpoint import Receipt
        e = self.env_for([word(action="create", path="交付.docx", text="核实过的文字"),
                          {"content": "未能确认交付。"}])
        ready = Receipt.ready

        def swap(receipt, payload):
            ready(receipt, payload)
            staged, = self.root.glob(".agent-*.docx")
            doc(staged, "临时文件已被修改")

        with patch.object(Receipt, "ready", swap):
            sid = self.run_task(e, "直接用 Word 新建交付.docx")
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertFalse((self.root / "交付.docx").exists())
        self.assertFalse(e.events(sid, ("artifact",)))

    def test_stop_after_word_verification_prevents_late_new_file(self):
        from agent.tools.office_checkpoint import Receipt
        e = self.env_for([word(action="create", path="暂停.docx", text="已核对但不要发布"),
                          {"content": "已中断。"}])
        ready = Receipt.ready

        def stop_now(receipt, payload):
            ready(receipt, payload)
            e.rt.control(receipt.ctx.sid, "pause")

        with patch.object(Receipt, "ready", stop_now):
            sid = self.run_task(e)
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse((self.root / "暂停.docx").exists())
        self.assertFalse(e.events(sid, ("artifact",)))
        self.assertFalse(list(self.root.glob(".agent-*")))

    def test_stop_during_backup_keeps_previous_excel_result(self):
        from agent.tools import fs
        e = self.env_for([excel(action="create", path="排程.xlsx", rows=[["已交付"]]),
                          excel(action="write", path="排程.xlsx", rows=[["已停止"]]), {"content": "结束。"}])
        backup = fs.backup

        def stop_now(ctx, path):
            old = backup(ctx, path)
            e.rt.control(ctx.sid, "pause")
            return old

        with patch.object(fs, "backup", stop_now):
            sid = self.run_task(e)
        self.assertEqual(e.status(sid), "paused")
        wb = load_workbook(self.root / "排程.xlsx", read_only=True)
        try:
            self.assertEqual(wb.active["A1"].value, "已交付")
        finally:
            wb.close()
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertFalse(list(self.root.glob(".agent-*")))

    def test_pause_after_install_records_word_once_and_holds_queue(self):
        from agent.tools import fs
        e = self.env_for([word(action="create", path="已经交付.docx", text="保留此稿"),
                          {"content": "已交付。"}, {"content": "收到下一条。"}])
        publish = fs.publish
        held = []

        def after_install(ctx, path, *args, **kwargs):
            held.append(e.rt.submit(ctx.sid, "下一条")["queued"])
            e.rt.control(ctx.sid, "pause")
            return publish(ctx, path, *args, **kwargs)

        with patch.object(fs, "publish", after_install):
            sid = self.run_task(e)
        self.assertEqual(held, [True])
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.rt.mq.count(sid), 1)
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        e.rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) and e.rt.wait_idle(sid, .1), 12))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(len(self.bridge.calls), 1)
        self.assertEqual(Document(self.root / "已经交付.docx").paragraphs[0].text, "保留此稿")

    def test_pause_while_validating_word_package_never_opens_office(self):
        from agent.native import packages
        e = self.env_for([word(action="read", path="待验证.docx"), {"content": "停止读取。"}])
        sid = e.new_session()
        doc(self.root / "待验证.docx", "原件")
        seen, inspect = [], packages._instructions

        def pause_after_part(app, raw):
            inspect(app, raw)
            seen.append(app)
            if len(seen) == 1:
                e.rt.control(sid, "pause")

        with patch.object(packages, "_instructions", pause_after_part):
            e.rt.submit(sid, "请使用 Word 核对这份文档")
            self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(seen, ["word"])
        self.assertFalse(self.bridge.calls)
        self.assertEqual(Document(self.root / "待验证.docx").paragraphs[0].text, "原件")

    def test_new_native_output_is_installed_as_one_file_without_a_second_copy(self):
        from agent import versions
        e = self.env_for([word(action="create", path="一次.docx", text="新文件"), {"content": "已核实。"}])
        with patch.object(versions, "copy_new", side_effect=OSError("不可流式复制到最终名称")):
            sid = self.run_task(e, "用 Word 创建一份文件")
        self.assertTrue(e.results(sid)[0]["ok"], e.results(sid))
        self.assertEqual(Document(self.root / "一次.docx").paragraphs[0].text, "新文件")
        self.assertEqual((self.root / "一次.docx").stat().st_nlink, 1)
        self.assertFalse(list(self.root.glob(".agent-*")))

    def test_post_save_mismatch_or_formula_error_cannot_publish(self):
        self.bridge.break_reopen = True
        e = self.env_for([word(action="create", path="坏.docx", text="要核实"),
                          excel(action="create", path="坏.xlsx", rows=[[998, "=SUM(A1:A1)"]]),
                          {"content": "未成功"}])
        sid = self.run_task(e)
        self.assertEqual([r["ok"] for r in e.results(sid)], [False, False])
        self.assertFalse(e.events(sid, ("artifact",)))
        self.assertFalse(list(self.root.glob("坏.*")))
        self.assertTrue(all(a.closed for a in self.bridge.applications))
        self.bridge.break_reopen = False
        e = self.env_for([excel(action="create", path="报错.xlsx", rows=[["=1/0"]]), {"content": "未成功"}])
        sid = self.run_task(e)
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertFalse((self.root / "报错.xlsx").exists())

    def test_read_error_in_source_not_sent_to_model_as_a_negative_balance(self):
        e = self.env_for([excel(action="read", path="原表.xlsx", address="A1:B1"),
                          {"content": "A1 公式除零，B1 为 36。"}])
        wb = Workbook()
        wb.active.append(["=1/0", 36])
        original = self.root / "原表.xlsx"
        wb.save(original)
        wb.close()
        raw = original.read_bytes()
        sid = self.run_task(e, "请用 Excel 检查原表.xlsx 的第一行")
        result = json.loads(e.results(sid)[0]["content"])
        self.assertEqual(result["values"], [["#DIV/0!", 36]])
        self.assertEqual(result["errors"], {"A1": "#DIV/0!"})
        self.assertEqual(result["formulas"], {"A1": "=1/0"})
        self.assertNotIn("-2146826281", str(result))
        self.assertEqual(original.read_bytes(), raw)

    def test_ambiguous_replace_and_missing_sheet_cannot_report_success(self):
        e = self.env_for([word(action="replace", path="改.docx", source="原.docx", find="A", text="B"),
                          excel(action="read", path="原.xlsx", sheet="不存在", address="A1"),
                          {"content": "未成功"}])
        doc(self.root / "原.docx", "A 和 A")
        wb = Workbook()
        wb.save(self.root / "原.xlsx")
        wb.close()
        sid = self.run_task(e)
        self.assertEqual([r["ok"] for r in e.results(sid)], [False, False])
        self.assertFalse((self.root / "改.docx").exists())
        self.assertTrue(all(a.closed for a in self.bridge.applications))

    def test_exclusive_handoff_blocks_both_office_apps(self):
        e = self.env_for([])
        sid = e.new_session()
        ctx = NS(rt=e.rt, sid=sid, cfg=e.cfg, action_id=None, call_id=None, root=e.root,
                 store=e.rt.store, ws=e.ws, is_sub=False)
        m = browser.get(e.rt)
        other = e.new_session()
        target = m.take_handoff(other, None)
        try:
            for name, path in (("desktop_word", "原.docx"), ("desktop_excel", "原.xlsx")):
                with self.assertRaisesRegex(ToolError, "员工已接管"):
                    REGISTRY[name].handler(ctx, action="read", path=path)
            self.assertFalse(self.bridge.calls)
        finally:
            m.release_handoff(other, target)

    def test_new_office_documents_cannot_be_written_into_a_readonly_library(self):
        from agent import kb
        e = self.env_for([word(action="create", path="制度库/新建.docx", text="测试"),
                          excel(action="create", path="制度库/新建.xlsx", rows=[["测试"]]),
                          word(action="read", path="制度库/已有.docx"), {"content": "资料库只读。"}])
        lib = self.root / "制度库"
        lib.mkdir()
        doc(lib / "已有.docx", "示例")
        row = kb.create_library(e.rt.store, "制度")
        kb.add_source(e.rt.store, row["id"], str(lib))
        sid = self.run_task(e, "检查资料库权限")
        self.assertEqual([r["ok"] for r in e.results(sid)], [False, False, True])
        self.assertEqual([c["action"] for c in self.bridge.calls], ["read"])
        self.assertEqual([p.name for p in lib.iterdir()], ["已有.docx"])

    def test_cannot_read_macros_unsafe_paths_instructions_and_external_objects(self):
        e = self.env_for([])
        ctx = NS(rt=e.rt, sid=e.new_session(), cfg=e.cfg, action_id=None, call_id=None, root=e.root,
                 store=e.rt.store, ws=e.ws, is_sub=False)
        for name, params in [
                ("desktop_word", {"action": "create", "path": "../越界.docx", "text": "test"}),
                ("desktop_word", {"action": "create", "path": ".agent/越界.docx", "text": "test"}),
                ("desktop_excel", {"action": "create", "path": "a.xlsx:隐藏.xlsx", "rows": [[1]]}),
                ("desktop_excel", {"action": "create", "path": "CON.xlsx", "rows": [[1]]}),
                ("desktop_excel", {"action": "read", "path": "宏.xlsm"}),
                ("desktop_excel", {"action": "create", "path": "表.xlsx", "rows": [[1], [2, 3]]}),
                ("desktop_excel", {"action": "create", "path": "表.xlsx", "rows": [["=WEBSERVICE(A1)"]]}),
                ("desktop_excel", {"action": "create", "path": "表.xlsx", "rows": [["=SUM([book]Sheet1!A1)"]]}),
                ("desktop_excel", {"action": "create", "path": "表.xlsx", "rows": [[1]], "address": "XFE1"}),
                ("desktop_excel", {"action": "create", "path": "表.xlsx", "rows": [[1]], "address": "A1:B5"}),
                ("desktop_excel", {"action": "create", "path": "表.xlsx", "rows": [[float("nan")]]})]:
            with self.subTest(params=params), self.assertRaises((ToolError, ValueError)):
                REGISTRY[name].handler(ctx, **params)
        for file in ("word/vbaProject.bin", "word/embeddings/object1.bin"):
            p = self.root / "不安全.docx"
            doc(p, "test")
            with zipfile.ZipFile(p, "a") as z:
                z.writestr(file, b"test stub")
            with self.assertRaises(ToolError):
                REGISTRY["desktop_word"].handler(ctx, action="read", path=p.name)
        self.assertFalse(self.bridge.calls)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphOffice(Office):
    kernel = "langgraph"


class InstanceIsolation(unittest.TestCase):
    def test_semantic_replay_preserves_types_sheet_and_precision(self):
        from agent.tools.office_checkpoint import _same_edit
        args = dict(path="复核.xlsx", source="原.xlsx", sheet="清单", action="write", address="B3", rows=[[1]])
        old = {"args": args, "result": {"content": json.dumps({"sheet": "清单", "first_sheet": False})}}
        def same(**extra):
            return _same_edit(old, {"tool": "desktop_excel", "args": dict(args, **extra)})
        self.assertTrue(same(address="b3:b3", source=None, rows=[[1.0]]))
        for patch_args in (dict(source="其他.xlsx"), dict(sheet=None), dict(sheet="另一张"), dict(rows=[[True]]),
                           dict(rows=[["1"]]), dict(rows=[[1.0000000000000004]]), dict(address="B4")):
            self.assertFalse(same(**patch_args), patch_args)
        old["result"]["content"] = json.dumps({"sheet": "清单", "first_sheet": True})
        self.assertTrue(same(sheet=None))
        self.assertFalse(same(sheet="别名"))
        args["rows"] = [[1, "A"], [2, "B"]]
        self.assertTrue(same(address="B3:C4", rows=[[1.0, "A"], [2, "B"]]))
        self.assertFalse(same(rows=[[1, "A"], [2, "C"]]))
        self.assertFalse(same(rows=[[1, "A"]]))
        self.assertFalse(same(rows=[[1], [2]]))

    def test_never_closes_a_preexisting_office_instance(self):
        from agent.native.office import automate
        for app in ("word", "excel"):
            stub = Application(app, lambda: False)
            stub.Visible = True
            stub.Model.Count = 2
            with self.assertRaises(ToolError):
                automate({"app": app, "action": "read"}, create=lambda _, stub=stub: stub)
            self.assertFalse(stub.closed)
            self.assertEqual(stub.AutomationSecurity, 1)
