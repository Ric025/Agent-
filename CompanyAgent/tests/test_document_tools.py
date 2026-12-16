"""真实本地版式引擎和公式重算。无 LibreOffice 时只跳过依赖它的用例，不能静默联网安装。"""
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import csv
import unittest
from unittest.mock import patch
import zipfile

from agent import doctext, tools
from helpers import Case, HAS_LG, LG_SKIP
from test_subagents import tc
from test_kb import make_pdf

HAVE_OFFICE = all(importlib.util.find_spec(m) for m in ("docx", "pptx", "openpyxl", "pypdf"))
HAVE_IMAGES = all(importlib.util.find_spec(m) for m in ("PIL", "pypdfium2", "pypdf"))
ENGINE = bool(doctext.find_soffice() and HAVE_OFFICE)


def stamp(path):
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


def stale_book(path, *, formula="=SUM(D2:D3)"):
    from openpyxl import Workbook
    w = Workbook()
    sheet = w.active
    sheet.title = "行政"
    sheet.append(["编号", "数量", "单价", "合计"])
    sheet.append(["005", 3, 6.25, "=B2*C2"])
    sheet.append(["006", 7, 2, "=B3*C3"])
    sheet.append(["总额", None, None, formula])
    w.create_sheet("另一页").append(["保留", "A100"])
    w.save(path)
    w.close()
    with zipfile.ZipFile(path) as src:
        parts = {name:src.read(name) for name in src.namelist()}
    key = "xl/worksheets/sheet1.xml"
    parts[key] = parts[key].replace(b"</f><v></v>", b"</f><v>999</v>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, content in parts.items():
            dst.writestr(name, content)


class Documents(Case):
    graph = False

    def make(self, *calls, vision=True, mode="auto"):
        return (self.lg_env if self.graph else self.env)([tc(*calls), {"content": "已收到回执"}], mode=mode,
               model={"context_window": 65536, "caps":{"vision":vision, "tools":True}}, tools={"lazy":"off"})

    def run_tools(self, e):
        sid = e.start("复核文档版式和公式")
        self.assertTrue(e.rt.wait_idle(sid, 55))
        self.assertEqual(e.status(sid), "done")
        return e.results(sid)

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "需安装原有 PDF 组件")
    def test_repeated_pdf_prefix_is_parsed_once_per_run_and_replaced_content_is_fresh(self):
        def pages(key):
            return [[f"RECORD {key} {i:02}", "Synthetic QA entry. " * 9] for i in range(1,13)]
        calls = [("read_file", {"path":"连续.pdf","offset":n, "max_chars":500}) for n in (0,500,1000,1500,2000,2500)]
        e = self.make(*calls, ("read_file", {"path":"连续.pdf","max_chars":500}))
        path = Path(e.root, "连续.pdf")
        make_pdf(path, pages(403177))
        original = path.stat()
        real = tools.REGISTRY["read_file"].handler
        times = []
        def read(ctx, **kwargs):
            if len(times) == len(calls):
                make_pdf(path, pages(906221))
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
            val = real(ctx, **kwargs)
            times.append(layout.call_count)
            return val
        with patch.object(doctext, "_pdf_layout", wraps=doctext._pdf_layout) as layout, \
                patch.object(tools.REGISTRY["read_file"], "handler", read):
            results = self.run_tools(e)
        self.assertTrue(all(r["ok"] for r in results), [r["content"][:60] for r in results])
        self.assertEqual(len(times), len(calls)+1)
        body = "".join(json.loads(r["content"])["text"] for r in results[:-1])
        self.assertIn("403177 12", body)
        self.assertEqual(body.count("RECORD"), 12)
        self.assertEqual(times[-2], 12)
        self.assertGreater(times[-1], 12)
        self.assertIn("906221 01", results[-1]["content"])
        self.assertNotIn("403177", results[-1]["content"])
        self.assertEqual(path.stat().st_size, original.st_size)

    def test_disabled_or_workspace_office_engine_never_runs(self):
        for local in (False,True):
            with self.subTest(ambiguous_path=local):
                e = self.make(("document_convert", {"path":"名单.docx","output_path":"名单.pdf"}),
                              ("run_code", {"code":'return await tools.document_recalculate({path:"名册.xlsx",output_path:"新表.xlsx"});'}),
                              ("read_file", {"path":"说明.txt"}))
                e.write("说明.txt", "仍能读取")
                binary = Path(e.root, "soffice")
                binary.write_text("synthetic non-executable", encoding="utf-8")
                with patch.object(doctext, "find_soffice", return_value=str(binary) if local else None), \
                        patch("agent.cancellation.run_local") as run:
                    result = self.run_tools(e)
                run.assert_not_called()
                self.assertEqual([r["code"] for r in result], ["tool_not_found","tool_not_found","ok"])
                self.assertIn("仍能读取", result[-1]["content"])
                self.assertFalse(e.rt.store.q("SELECT id FROM artifacts"))

    def test_layout_cache_is_bounded_and_has_a_fallback_for_other_readers(self):
        cache = doctext.PDFLayoutCache()
        cache.MAX_PAGES, cache.MAX_CHARS = 2, 10
        self.assertIsNone(cache.identity(object()))
        with patch.object(doctext, "_pdf_layout", side_effect=lambda text:(text,False)) as parse:
            for number, text in enumerate(("aa","bb","cc","123456789","01234567890")):
                self.assertEqual(cache.layout(text,b"id",number),(text,False))
                self.assertLessEqual(cache.chars,10)
                self.assertLessEqual(len(cache.pages),2)
            self.assertEqual(cache.chars,9)
            cache.layout("123456789",b"id",3)
            self.assertEqual(parse.call_count,5)
            cache.layout("123456789",b"other",3)
            self.assertEqual(parse.call_count,6)

    @unittest.skipUnless(HAVE_IMAGES, "无本地 PDF 渲染库")
    def test_pdf_pages_selected_and_image_input_required(self):
        from PIL import Image
        for vision in (True, False):
            e = self.make(("document_render", {"path":"原件.pdf","pages":[3,1]}), vision=vision)
            path = Path(e.root, "原件.pdf")
            make_pdf(path, [["A610001"],["B610002"],["C610003"]])
            before = stamp(path)
            p, = self.run_tools(e)
            self.assertEqual(stamp(path), before)
            if not vision:
                self.assertFalse(p["ok"])
                self.assertEqual(p["code"], "vision_required")
                self.assertNotIn("image", p)
                continue
            self.assertTrue(p["ok"], p["content"])
            self.assertEqual(json.loads(p["content"])["pages"], [3,1])
            self.assertEqual(len(p["images"]), 2)
            self.assertNotEqual(p["images"][0], p["images"][1])
            for url in p["images"]:
                with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as im:
                    im.verify()
            self.assertEqual(len(list(Path(e.root).glob("*.png"))), 0)
            self.assertIn("image_url", str(e.mock.calls[-1]))

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice 与 Office 读写库")
    def test_recalculate_replaces_wrong_cache_in_new_copy_only(self):
        from openpyxl import load_workbook
        e = self.make(("document_recalculate", {"path":"输入.xlsx","output_path":"新表.xlsx"}))
        path = Path(e.root, "输入.xlsx")
        stale_book(path)
        before = stamp(path)
        p, = self.run_tools(e)
        self.assertTrue(p["ok"], p["content"])
        self.assertEqual(json.loads(p["content"])["formulas"], 3)
        self.assertEqual(before, stamp(path))
        for name, data, expected in (("输入.xlsx",True,999), ("新表.xlsx",True,32.75),
                                     ("新表.xlsx",False,"=SUM(D2:D3)")):
            book = load_workbook(Path(e.root, name), data_only=data)
            self.assertEqual(book.sheetnames, ["行政","另一页"])
            self.assertEqual(book["行政"]["A2"].value, "005")
            self.assertEqual(book["行政"]["D4"].value, expected)
            book.close()

    @unittest.skipUnless(ENGINE and HAVE_IMAGES, "需要现有 LibreOffice 与 PDF 渲染库")
    def test_convert_word_and_preview_selected_slides_range(self):
        from docx import Document
        from pptx import Presentation
        from pypdf import PdfReader
        e = self.make(("document_convert", {"path":"说明.docx","output_path":"导出.pdf"}),
                      ("document_render", {"path":"演示.pptx","pages":[2]}),
                      ("document_render", {"path":"表格.xlsx","sheet":"行政","cell_range":"A1:D4","pages":[1]}))
        p = Path(e.root)
        doc = Document()
        doc.add_paragraph("QA RECORD 700025")
        doc.add_page_break()
        doc.add_paragraph("END 700026")
        doc.save(p/"说明.docx")
        slides = Presentation()
        for title in ("PAGE 1", "PAGE 2"):
            slides.slides.add_slide(slides.slide_layouts[0]).shapes.title.text = title
        slides.save(p/"演示.pptx")
        stale_book(p/"表格.xlsx")
        sources = {f:stamp(f) for f in p.iterdir() if f.is_file()}
        results = self.run_tools(e)
        self.assertEqual([r["ok"] for r in results], [True]*3, [r["content"] for r in results])
        pdf = PdfReader(p/"导出.pdf")
        self.assertEqual(len(pdf.pages), 2)
        self.assertIn("700026", pdf.pages[1].extract_text())
        self.assertEqual(json.loads(results[1]["content"])["total_pages"], 2)
        self.assertEqual(json.loads(results[1]["content"])["pages"], [2])
        self.assertEqual(json.loads(results[2]["content"])["cell_range"], "A1:D4")
        self.assertTrue(all(r.get("image") for r in results[1:]))
        self.assertEqual({f:stamp(f) for f in sources}, sources)

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice")
    def test_output_collisions_active_content_and_outside_paths_are_blocked(self):
        e = self.make(("document_recalculate", {"path":"输入.xlsx","output_path":"输入.xlsx"}),
                      ("document_recalculate", {"path":"输入.xlsx","output_path":"原件.xlsx"}),
                      ("document_recalculate", {"path":"输入.xlsx","output_path":"../越界.xlsx"}),
                      ("document_recalculate", {"path":"输入.xlsx","output_path":"不安全.xlsx"}), mode="full")
        p = Path(e.root)
        stale_book(p/"输入.xlsx", formula='=WEBSERVICE("https://example.invalid")')
        e.write("原件.xlsx", "不可覆盖")
        before = stamp(p/"输入.xlsx")
        with patch("agent.cancellation.run_local") as backend:
            sid = e.start("复核这些材料")
            self.assertTrue(e.rt.wait_idle(sid, 8))
            backend.assert_not_called()
        self.assertEqual(len(e.results(sid)),4)
        self.assertFalse(any(r["ok"] for r in e.results(sid)))
        self.assertEqual(before, stamp(p/"输入.xlsx"))
        self.assertEqual(e.read("原件.xlsx"),"不可覆盖")
        self.assertFalse((p/"不安全.xlsx").exists() or (p.parent/"越界.xlsx").exists())

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice")
    def test_unsupported_formula_never_publishes_success(self):
        e = self.make(("document_recalculate", {"path":"输入.xlsx","output_path":"输出.xlsx"}))
        stale_book(Path(e.root, "输入.xlsx"), formula="=1/0")
        p, = self.run_tools(e)
        self.assertFalse(p["ok"])
        self.assertEqual(p["code"], "office_invalid_output")
        self.assertFalse(Path(e.root, "输出.xlsx").exists())

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice")
    def test_text_csv_named_sheet_and_no_partial_ambiguous_export(self):
        from docx import Document
        e = self.make(("document_convert", {"path":"数据.xlsx", "output_path":"缺少表名.csv"}),
                      ("document_convert", {"path":"数据.xlsx","sheet":"行政", "output_path":"明细.csv"}),
                      ("document_convert", {"path":"请假.docx", "output_path":"请假.txt"}))
        p = Path(e.root)
        stale_book(p/"数据.xlsx")
        d = Document()
        d.add_paragraph("假期 123457")
        d.save(p/"请假.docx")
        before = stamp(p/"数据.xlsx")
        results = self.run_tools(e)
        self.assertEqual([r["code"] for r in results], ["invalid_input", "ok", "ok"], results)
        self.assertFalse((p/"缺少表名.csv").exists())
        self.assertIn("假期 123457", (p/"请假.txt").read_text(encoding="utf-8-sig"))
        with (p/"明细.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[1][0], "005")
        self.assertEqual(rows[3][3], "32.75")
        self.assertEqual(before, stamp(p/"数据.xlsx"))

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice")
    def test_file_appears_between_export_and_install(self):
        from agent import versions
        e = self.make(("document_recalculate", {"path":"输入.xlsx","output_path":"已占用.xlsx"}), mode="full")
        stale_book(Path(e.root,"输入.xlsx"))
        real = versions.install

        def race(tmp, dst, *args, **kwargs):
            Path(dst).write_bytes(b"user-owned")
            return real(tmp, dst, *args, **kwargs)

        with patch.object(versions, "install", race):
            result, = self.run_tools(e)
        self.assertFalse(result["ok"])
        self.assertEqual(Path(e.root,"已占用.xlsx").read_bytes(), b"user-owned")
        self.assertFalse(e.rt.store.q("SELECT id FROM artifacts"))

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice")
    def test_open_formats_keep_key_data_in_separate_files(self):
        from docx import Document
        from pptx import Presentation
        from xml.etree import ElementTree as ET
        e = self.make(("run_code", {"code":'return await tools.document_convert({path:"人员.docx",output_path:"名单.odt"});'}),
                      ("document_convert", {"path":"工时.xlsx","output_path":"工时.ods"}),
                      ("document_convert", {"path":"宣讲.pptx","output_path":"宣讲.odp"}))
        folder = Path(e.root)
        doc = Document()
        doc.add_paragraph("HR-607839")
        doc.save(folder/"人员.docx")
        slides = Presentation()
        slides.slides.add_slide(slides.slide_layouts[0]).shapes.title.text = "END-890512"
        slides.save(folder/"宣讲.pptx")
        stale_book(folder/"工时.xlsx")
        originals = {f:stamp(f) for f in folder.iterdir() if f.is_file()}
        results = self.run_tools(e)
        self.assertEqual([p["code"] for p in results], ["ok"]*4, [p["content"] for p in results])
        for file, marker in (("名单.odt","HR-607839"), ("工时.ods","005"), ("宣讲.odp","END-890512")):
            with zipfile.ZipFile(folder/file) as parts:
                text = "".join(ET.fromstring(parts.read("content.xml")).itertext())
            self.assertIn(marker, text)
        self.assertEqual(originals, {f:stamp(f) for f in originals})

    @unittest.skipUnless(HAVE_IMAGES, "需要 PDF 渲染库")
    def test_render_and_composition_share_the_round_image_budget(self):
        for nested_first in (True, False):
            with self.subTest(nested_first=nested_first):
                direct = ("document_render", {"path":"甲.pdf","pages":[1,2]})
                parent = ("run_code", {"code":'return await tools.document_render({path:"乙.pdf",pages:[2,1]});'})
                e = self.make(*([parent,direct] if nested_first else [direct,parent]))
                for name in ("甲", "乙"):
                    make_pdf(Path(e.root, name+".pdf"), [["START"], ["END"]])
                from agent import capability
                with patch.object(capability.Capabilities, "batch_images", return_value=1):
                    receipts = self.run_tools(e)
                main = [p for p in receipts if not p.get("parent_action_id")]
                self.assertEqual([p["code"] for p in main], ["ok", "image_budget"])
                body = json.loads(main[0]["content"])
                self.assertEqual(body.get("result", body)["pending_pages"], [1 if nested_first else 2])
                self.assertEqual(str(e.mock.calls[-1]).count("'type': 'image_url'"), 1)
                self.assertFalse(any(p["tool"]=="read_file" for p in receipts))

    @unittest.skipUnless(ENGINE, "需要现有 LibreOffice")
    def test_source_changes_and_deadline_abort_without_delivery(self):
        from agent.native import conversion
        import subprocess
        e = self.make(("document_recalculate", {"path":"输入.xlsx", "output_path":"不得发布.xlsx"}),
                      ("document_recalculate", {"path":"原件.xlsx", "output_path":"超时.xlsx"}))
        p = Path(e.root)
        for n in ("输入.xlsx", "原件.xlsx"):
            stale_book(p/n)
        real = conversion.convert
        attempts = []

        def late(*args):
            attempts.append(True)
            result = real(*args)
            (p/"输入.xlsx").write_bytes(b"new")
            return result

        from agent import cancellation
        invoke = cancellation.run_local

        def timeout(*args, **kwargs):
            if len(attempts) > 1:
                raise subprocess.TimeoutExpired(["synthetic"], 1)
            return invoke(*args, **kwargs)

        with patch.object(conversion, "convert", late), patch.object(cancellation, "run_local", timeout):
            results = self.run_tools(e)
        self.assertEqual([r["code"] for r in results], ["office_source_changed", "office_timeout"])
        self.assertEqual((p/"输入.xlsx").read_bytes(), b"new")
        self.assertFalse((p/"不得发布.xlsx").exists() or (p/"超时.xlsx").exists())

    @unittest.skipUnless(ENGINE and HAVE_IMAGES, "需要现有 LibreOffice 与 PDF 渲染库")
    def test_bound_office_tools_have_durable_receipts_and_forward_explicit_images(self):
        e = self.make(("run_code", {"code":'return await tools.document_recalculate({path:"输入.xlsx",output_path:"重算.xlsx"});'}),
                      ("run_code", {"code":'return await tools.document_render({path:"核实.pdf",pages:[2]});'}))
        p = Path(e.root)
        stale_book(p/"输入.xlsx")
        make_pdf(p/"核实.pdf", [["0001"],["0002"]])
        old = stamp(p/"输入.xlsx")
        results = self.run_tools(e)
        self.assertEqual([r["tool"] for r in results], ["document_recalculate","run_code","document_render","run_code"])
        self.assertTrue(all(r["ok"] for r in results), [r["content"] for r in results])
        self.assertEqual(results[2]["image"], results[3]["image"])
        self.assertEqual(json.loads(results[1]["content"])["result"]["formulas"], 3)
        self.assertTrue((p/"重算.xlsx").is_file())
        self.assertEqual(stamp(p/"输入.xlsx"), old)
        self.assertIn("image_url", str(e.mock.calls[-1]))


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphDocuments(Documents):
    graph = True
