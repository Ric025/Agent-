"""直接读 Word、Excel、PPT、PDF、网页、图片和扫描件（版本 33）。

起因：用户说"不能直接读取和分析 word、pdf、excel、html，得变成 OCR 分析成代码才可以"，又说"用的就是多模态模型，
不应该问我变成 OCR 不"。现在 read_file 一个工具把这些都读成文字；扫描件和图片——模型能看图就直接把图给它看，
不能看图就用本机的文字识别（离线），两样都没有才明说读不出来。任何时候都不叫用户自己去转。"""
from __future__ import annotations
import base64, io, json, os, re, shutil, unittest, zipfile
from helpers import ApiCase, Case, HAS_LG, LG_SKIP, no_ocr
from test_kb import make_pdf
from agent import capability, context, docparse, doctext, ocr, oldformats
from agent.loop import Runner
from agent.tools import REGISTRY, ToolError

try:
    from PIL import Image, ImageDraw
    HAS_PIL = True
except ImportError:                                     # pragma: no cover
    HAS_PIL = False
try:
    import pypdfium2                                    # noqa: F401
    HAS_PDFIUM = True
except ImportError:                                     # pragma: no cover
    HAS_PDFIUM = False
try:
    import xlrd                                         # noqa: F401
    HAS_XLRD = True
except ImportError:                                     # pragma: no cover
    HAS_XLRD = False
NEED_PIL = unittest.skipUnless(HAS_PIL, "没有 Pillow")
NEED_RENDER = unittest.skipUnless(HAS_PIL and HAS_PDFIUM, "没有 Pillow 或 pypdfium2")
NEED_LG = unittest.skipUnless(HAS_LG, LG_SKIP)
SEEN = "合同金额 120 万元"


class FakeOCR:
    """假的文字识别：不管什么图都认出同一段字，记下认了几次（老包的返回形状：(结果, 用时)）。"""

    def __init__(self, text=SEEN):
        self.text, self.calls = text, 0

    def __call__(self, arr):
        self.calls += 1
        return ([[[[10, 10], [300, 10], [300, 40], [10, 40]], self.text, 0.97]], 0.01)


def png(w=400, h=120, text="", color=(255, 255, 255)):
    im = Image.new("RGB", (w, h), color)
    if text:
        ImageDraw.Draw(im).text((10, 10), text, fill=(0, 0, 0))
    b = io.BytesIO()
    im.save(b, format="PNG")
    return b.getvalue()


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def image_parts(messages):
    """一次请求的消息里所有的图片：[(前面那句话, data URL)]。"""
    out = []
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            text = "".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            out += [(text, p["image_url"]["url"]) for p in c if isinstance(p, dict) and p.get("type") == "image_url"]
    return out


class OcrCase(Case):
    def setUp(self):
        super().setUp()
        self.old_cache = ocr.CACHE_DIR
        no_ocr()

    def tearDown(self):
        ocr.CACHE_DIR = self.old_cache
        no_ocr()
        capability._read_cache.clear()
        super().tearDown()


class Lines(unittest.TestCase):
    def test_rows_top_to_bottom_left_to_right(self):
        box = lambda x, y, w=80, h=20: [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]
        res = [[box(300, 12), "金额", 0.9], [box(10, 10), "项目", 0.9], [box(10, 50), "差旅", 0.9], [box(300, 51), "1200", 0.9],
               [box(10, 90), "看不清", 0.2]]
        self.assertEqual(ocr.lines(res), "项目    金额\n差旅    1200")           # 同一行的按从左到右；把握小的不要
        self.assertEqual(ocr.lines((res, 0.1)), ocr.lines(res))                  # 老包：(结果, 用时)
        self.assertEqual(ocr.lines(None), "")
        self.assertEqual(ocr.lines((None, 0.1)), "")

    def test_new_package_shape(self):
        class R:
            boxes = [[[0, 0], [50, 0], [50, 20], [0, 20]]]
            txts = ["你好"]
            scores = [0.99]
        self.assertEqual(ocr.lines(R()), "你好")

    def test_garbage_does_not_crash(self):
        self.assertEqual(ocr.lines([[None, "字", 0.9], [[[1, 2]], "", 0.9], ["乱", "字", "x"]]), "")


class Cache(OcrCase):
    @NEED_PIL
    def test_same_file_recognized_once_and_cache_survives_restart(self):
        e = self.env([])
        ocr.CACHE_DIR = os.path.join(e.home, "cache", "ocr")
        p = os.path.join(e.root, "发票.png")
        with open(p, "wb") as f:
            f.write(png())
        eng = FakeOCR()
        ocr.reset(eng)
        self.assertEqual(ocr.image_text(p), SEEN)
        self.assertEqual(ocr.image_text(p), SEEN)
        self.assertEqual(eng.calls, 1)
        ocr.reset(FakeOCR("不该再认"))                       # 像重启了一次：内存里的没了，磁盘上的还在
        self.assertEqual(ocr.image_text(p), SEEN)
        with open(p, "wb") as f:                            # 文件变了：重新认
            f.write(png(500, 200))
        self.assertEqual(ocr.image_text(p), "不该再认")

    def test_not_installed_says_why(self):
        self.assertFalse(ocr.available())
        self.assertIn("没有装文字识别组件", ocr.why_not())
        with self.assertRaises(ocr.OcrError):
            ocr.recognize(b"x")

    def test_asking_whether_it_exists_does_not_load_it(self):
        """问"有没有文字识别"不能把它加载起来（要两三秒）：界面每次取状态都会问。"""
        old = (ocr._found, ocr._load)
        loads = []
        ocr._load = lambda: loads.append(1)
        try:
            ocr.reset()
            ocr._found = True                               # 装了
            self.assertTrue(ocr.available())
            self.assertEqual(ocr.why_not(), "")
            ocr._found = False                              # 没装
            self.assertFalse(ocr.available())
            self.assertIn("rapidocr-onnxruntime", ocr.why_not())
            self.assertEqual(loads, [])
        finally:
            ocr._found, ocr._load = old


class Formats(OcrCase):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.root = self.e.root

    def p(self, name):
        return os.path.join(self.root, name)

    @NEED_PIL
    def test_docx_in_order_with_tables_and_pictures(self):
        import docx
        d = docx.Document()
        d.add_heading("差旅报销制度", level=1)
        d.add_paragraph("第一条 适用范围：全体员工。")
        t = d.add_table(rows=2, cols=2)
        t.cell(0, 0).text, t.cell(0, 1).text = "级别", "标准"
        t.cell(1, 0).text, t.cell(1, 1).text = "经理", "每晚 600 元"
        d.add_paragraph("第二条 见下图。")
        d.add_picture(io.BytesIO(png()))
        d.add_picture(io.BytesIO(png(20, 20)))             # 小图标：不认
        d.save(self.p("制度.docx"))
        eng = FakeOCR()
        ocr.reset(eng)
        doc = doctext.read(self.p("制度.docx"))
        text = doc.text
        self.assertIn("# 差旅报销制度", text)
        self.assertIn("| 级别 | 标准 |", text)
        self.assertIn("| 经理 | 每晚 600 元 |", text)
        self.assertLess(text.index("第一条"), text.index("| 级别"))          # 表格在它本来的位置上
        self.assertLess(text.index("| 经理"), text.index("第二条"))
        self.assertIn(SEEN, text)
        self.assertEqual(eng.calls, 1)
        self.assertTrue(any("1 张图片上的字是识别出来的" in n for n in doc.notes), doc.notes)
        self.assertIn(SEEN, doctext.read(self.p("制度.docx")).text)
        self.assertEqual(eng.calls, 1)                                       # 认过的记着，再读不重认
        no_ocr()
        shutil.rmtree(ocr.CACHE_DIR, ignore_errors=True)                     # 记着的也没了、组件也没有
        doc = doctext.read(self.p("制度.docx"))
        self.assertNotIn(SEEN, doc.text)
        self.assertTrue(any("1 张图片里的字没读出来" in n for n in doc.notes), doc.notes)

    def test_pptx_slides_and_notes(self):
        import pptx
        pr = pptx.Presentation()
        s = pr.slides.add_slide(pr.slide_layouts[1])
        s.shapes.title.text = "三季度经营情况"
        s.placeholders[1].text = "收入同比增长 12%"
        s.notes_slide.notes_text_frame.text = "讲的时候提一下华东"
        pr.save(self.p("汇报.pptx"))
        text = doctext.read(self.p("汇报.pptx")).text
        for want in ("三季度经营情况", "收入同比增长 12%", "讲的时候提一下华东"):
            self.assertIn(want, text)

    def test_xlsx_values_and_formulas_without_cached_value(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "费用"
        ws.append(["部门", "金额"])
        ws.append(["销售", 1200])
        ws.append(["合计", "=SUM(B2:B2)"])               # openpyxl 写的公式没有算好的值
        wb.save(self.p("费用.xlsx"))
        text = doctext.read(self.p("费用.xlsx")).text
        self.assertIn("费用", text)
        self.assertIn("销售", text)
        self.assertIn("1200", text)
        self.assertIn("=SUM(B2:B2)", text)                 # 没有算好的值：把公式给出来，不给空格子

    def test_html_clean_text_and_raw_source(self):
        html = ("<html><head><title>公告</title><style>p{color:red}</style><script>var a='不该出现';</script></head>"
                "<body><h1>放假安排</h1><p>十月一日至七日放假，八日（星期日）正常上班。各部门安排好值班。</p></body></html>")
        with open(self.p("公告.html"), "w", encoding="utf-8") as f:
            f.write(html)
        doc = doctext.read(self.p("公告.html"))
        self.assertIn("放假安排", doc.text)
        self.assertIn("十月一日至七日放假", doc.text)
        self.assertNotIn("不该出现", doc.text)
        self.assertNotIn("<p>", doc.text)
        self.assertTrue(any("#源码" in n for n in doc.notes))
        raw = doctext.read(self.p("公告.html"), raw=True).text
        self.assertIn("<h1>放假安排</h1>", raw)
        self.assertEqual(doctext.split_raw("公告.html#源码"), ("公告.html", True))
        self.assertEqual(doctext.split_raw("公告.html"), ("公告.html", False))

    def test_pdf_text_pages_and_scanned_pages(self):
        make_pdf(self.p("合同.pdf"), [["Contract between A and B, signed in Shanghai."], [], ["Appendix: payment terms within 30 days."], []])
        doc = doctext.read(self.p("合同.pdf"))             # 没有文字识别：有字的照常读，没字的页明说
        self.assertIn("signed in Shanghai", doc.text)
        self.assertIn("payment terms", doc.text)
        self.assertEqual((doc.unread, doc.scanned, doc.pages), ([2, 4], [], 4))
        self.assertTrue(any("第 2、4 页没有文字" in n for n in doc.notes), doc.notes)

    @NEED_RENDER
    def test_pdf_scanned_pages_recognized(self):
        make_pdf(self.p("合同.pdf"), [["Contract between A and B, signed in Shanghai."], [], []])
        eng = FakeOCR()
        ocr.reset(eng)
        doc = doctext.read(self.p("合同.pdf"))
        self.assertEqual((doc.unread, doc.scanned), ([], [2, 3]))
        self.assertEqual(doc.text.count(SEEN), 2)
        self.assertEqual(eng.calls, 2)
        self.assertTrue(any("第 2–3 页是扫描件" in n or "第 2-3 页是扫描件" in n or "第 2、3 页是扫描件" in n for n in doc.notes), doc.notes)
        doctext.read(self.p("合同.pdf"))                   # 再读一遍：不重认
        self.assertEqual(eng.calls, 2)

    def test_pdf_stops_when_enough(self):
        make_pdf(self.p("长.pdf"), [["Page %d " % i + "word " * 60] for i in range(1, 31)])
        doc = doctext.read(self.p("长.pdf"), need=600)
        self.assertFalse(doc.complete)
        self.assertGreaterEqual(len(doc.text), 600)
        self.assertNotIn("Page 30", doc.text)
        self.assertTrue(any("共 30 页" in n for n in doc.notes), doc.notes)
        self.assertTrue(doctext.read(self.p("长.pdf")).complete)

    def test_unknown_binary_is_refused(self):
        with open(self.p("a.bin"), "wb") as f:
            f.write(bytes(range(256)) * 20)
        with self.assertRaises(doctext.DocError):
            doctext.read(self.p("a.bin"))

    def old(self, name):
        """tests/data/old_formats.zip 里的样本：LibreOffice 存出来的真文件（.doc .rtf .odt .ppt .odp .xls）。"""
        with zipfile.ZipFile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "old_formats.zip")) as z:
            z.extract(name, self.root)
        return self.p(name)

    def test_old_word_formats_read_directly(self):
        for name in ("policy.doc", "policy.rtf", "policy.odt"):
            text = doctext.read(self.old(name)).text
            for want in ("差旅报销制度", "第一条 适用范围：全体员工。English words stay intact.", "级别 | 标准", "经理 | 每晚 600 元",
                         "第二条 超出标准的部分由个人承担。"):
                self.assertIn(want, text, name)
            self.assertLess(text.index("第一条"), text.index("级别 | 标准"), name)
            self.assertLess(text.index("经理 |"), text.index("第二条"), name)
            self.assertFalse(re.search(r"[\x00-\x08\x0b-\x1f]", text), name)        # 没有残留的控制符

    def test_old_powerpoint_read_directly_in_slide_order(self):
        doc = doctext.read(self.old("report.ppt"))
        self.assertEqual(doc.kind, "slides")
        labels = [label for label, _ in doc.segs]
        self.assertEqual(labels, ["第 1 页", "第 2 页", "备注"])
        first, second, notes = [body for _, body in doc.segs]
        for want in ("三季度经营情况", "收入同比增长 12%", "华东区贡献最大", "数据来源：财务部"):       # 最后一个是单独的文本框
            self.assertIn(want, first)
        self.assertIn("下一步计划", second)
        self.assertNotIn("下一步计划", first)
        self.assertIn("讲的时候提一下华东", notes)
        text = doctext.read(self.old("report.odp")).text
        self.assertIn("三季度经营情况", text)
        self.assertNotIn("<number>", text)

    def test_reading_old_formats_never_starts_a_program(self):
        """读旧格式不启动任何程序（原来打算让 Office 另存，用户遇到过后台的 Office 占着文件弹"文件正在使用"）。"""
        import subprocess
        real, seen = subprocess.Popen, []

        class Spy(real):
            def __init__(self, *a, **kw):
                seen.append(a[0] if a else kw.get("args"))
                super().__init__(*a, **kw)
        subprocess.Popen = Spy
        try:
            for name in ("policy.doc", "policy.rtf", "policy.odt", "report.ppt", "report.odp"):
                doctext.read(self.old(name))
                docparse.parse_file(self.p(name))
        finally:
            subprocess.Popen = real
        self.assertEqual(seen, [])
        src = ""
        for mod in (doctext, oldformats):
            with open(mod.__file__, encoding="utf-8") as f:
                src += f.read()
        for bad in ("ComObject", "Word.Application", "PowerPoint.Application", "KWPS", "win32com", "osascript"):
            self.assertNotIn(bad, src)

    def test_old_formats_that_cannot_be_read_say_why(self):
        with open(self.p("坏.doc"), "wb") as f:
            f.write(b"\xd0\xcf\x11\xe0" + b"\0" * 600)
        with open(self.p("假.rtf"), "wb") as f:
            f.write(b"hello")
        old = doctext.converters
        doctext.converters = lambda ext, target: []          # 这台电脑上也没有能转的程序
        try:
            with self.assertRaises(doctext.DocError) as cm:
                doctext.read(self.p("坏.doc"))
            self.assertTrue(str(cm.exception).strip())
            # 版本 38：后缀是 .rtf、里面其实是一段普通文字的，按文字读出来并说明（以前报"这不是 RTF 文件"）
            doc = doctext.read(self.p("假.rtf"))
            self.assertEqual(doc.text, "hello")
            self.assertIn("后缀是 .rtf，里面实际是纯文字", doc.notes[0])
        finally:
            doctext.converters = old

    def test_fallback_converter_never_drives_office(self):
        old = doctext.find_soffice
        try:
            doctext.find_soffice = lambda: "/opt/soffice"
            self.assertEqual([n for n, _ in doctext.converters(".doc", ".docx")][0], "LibreOffice")
            doctext.find_soffice = lambda: None
            names = [n for n, _ in doctext.converters(".ppt", ".pptx")]
            self.assertEqual(names, [])
        finally:
            doctext.find_soffice = old

    @unittest.skipUnless(HAS_XLRD, "没有 xlrd")
    def test_old_excel(self):
        text = doctext.read(self.old("cost.xls")).text
        for want in ("费用", "销售", "1200", "研发", "3400.5"):
            self.assertIn(want, text)

    def test_page_suffix(self):
        self.assertEqual(doctext.split_page("合同.pdf#3"), ("合同.pdf", 3))
        self.assertEqual(doctext.split_page("合同.pdf#第3页"), ("合同.pdf", 3))
        self.assertEqual(doctext.split_page("合同.pdf#p12"), ("合同.pdf", 12))
        self.assertEqual(doctext.split_page("合同.pdf"), ("合同.pdf", None))
        self.assertEqual(doctext.split_page("C#3"), ("C#3", None))               # 没有扩展名的不当成页码
        self.assertEqual(doctext.split_page("说明#2.txt"), ("说明#2.txt", None))


class ReadTool(OcrCase):
    def test_short_plain_text_pages_do_not_trigger_visual_batches_or_ocr(self):
        from unittest.mock import patch
        self.start(model={"caps": {"vision": True}})
        path = os.path.join(self.e.root, "短页.pdf")
        make_pdf(path, [["CODE %06d" % i] for i in range(128)])
        with patch("agent.tools.fs._view_count", return_value=2), \
                patch.object(doctext, "_pdf_picture", return_value=(None, None)) as render, \
                patch.object(ocr, "pdf_page_text", return_value="not expected") as local:
            result = self.run_tool(path="短页.pdf")
            self.assertFalse(result["truncated"])
            self.assertEqual(re.findall(r"CODE (\d+)", result["text"]), ["%06d" % i for i in range(128)])
            self.assertTrue(doctext.read_pdf(path, need=20000).complete)
            self.assertIn("CODE 000127", doctext.pdf_pages_view(path, [128], images=False)[0][0][1])
        render.assert_not_called()
        local.assert_not_called()

    @NEED_RENDER
    def test_short_codes_do_not_exclude_a_drawing_or_a_blank_page(self):
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import DecodedStreamObject
        self.start(model={"caps": {"vision": True}})
        raw = os.path.join(self.e.root, "凭证.pdf")
        make_pdf(raw, [["A123"], ["B423"], [], ["DRAFT"]])
        out = PdfWriter()
        for i, page in enumerate(PdfReader(raw).pages):
            item = out.add_page(page)
            if i == 1:
                data = DecodedStreamObject()
                data.set_data(item.get_contents().get_data() + b"\n10 100 300 300 re S\n")
                item.replace_contents(data)
        out.write(os.path.join(self.e.root, "线框.pdf"))
        from unittest.mock import patch
        with patch("agent.tools.fs._view_count", return_value=4):
            result = self.run_tool(path="线框.pdf")
        self.assertEqual(json.loads(str(result))["view_pages"], [2, 3, 4])
        self.assertEqual(len(result.images), 3)

    def hybrid(self):
        from pypdf import PdfReader, PdfWriter, Transformation
        stamp = os.path.join(self.e.root, "页眉.pdf")
        make_pdf(stamp, [[f"Staff archive - selectable heading and page number {n}"] for n in range(5)])
        layer = io.BytesIO()
        Image.new("RGB", (612, 792), (180, 193, 164)).save(layer, format="PDF", resolution=72)
        image = PdfReader(layer).pages[0]
        out = PdfWriter()
        for n, page in enumerate(PdfReader(stamp).pages):
            page = out.add_page(page)
            if n != 0:  # 纯文字、角落的小标志，然后三张带可选页眉的扫描图。
                page.merge_transformed_page(image, Transformation().scale(.09 if n == 1 else .88), over=False)
        out.write(os.path.join(self.e.root, "混排.pdf"))

    @NEED_RENDER
    def test_large_scanned_body_with_selectable_header_is_not_lost(self):
        from unittest.mock import patch
        self.start(model={"caps": {"vision": True}})
        self.hybrid()
        with patch("agent.tools.fs._view_count", return_value=2), patch.object(ocr, "pdf_page_text") as local:
            first = self.run_tool(path="混排.pdf")
            self.assertEqual(len(getattr(first, "images", [])), 2)
            a = json.loads(str(first))
            self.assertEqual(a["view_pages"], [3, 4])
            second = self.run_tool(path="混排.pdf", offset=a["next_offset"])
            b = json.loads(str(second))
            self.assertEqual(b["view_pages"], [5])
            self.assertFalse(b["truncated"])
            self.assertEqual((a["text"] + b["text"]).count("selectable heading"), 5)
            local.assert_not_called()
        with patch("agent.tools.fs._view_count", return_value=0):
            self.assertEqual(self.run_tool(path="混排.pdf")["visual_pending"], "混排.pdf")

    @NEED_RENDER
    def test_selectable_header_without_vision_cannot_disguise_unread_images(self):
        self.start()
        self.hybrid()
        result = self.run_tool(path="混排.pdf")
        self.assertIn("selectable heading", result["text"])
        self.assertIn("3–5", result["note"])
        self.assertEqual(result["unread_pages"], [3, 4, 5])
        self.assertIn("读不出来", result["note"])
        self.assertIn("读不出来", self.run_tool(path="混排.pdf#3")["note"])

    def start(self, **cfg):
        self.e = self.env([], **cfg)
        self.sid = self.e.new_session()
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx
        return self.e

    def run_tool(self, **args):
        return REGISTRY["read_file"].handler(self.ctx, **args)

    def put(self, name, data):
        with open(os.path.join(self.e.root, name), "wb") as f:
            f.write(data)

    def test_description_tells_the_model_not_to_write_parsers(self):
        d = REGISTRY["read_file"].desc
        for want in ("Word", "Excel", "PDF", "网页", "图片", "扫描件", "别写代码"):
            self.assertIn(want, d)

    @NEED_PIL
    def test_image_without_vision_uses_local_ocr(self):
        self.start()
        self.put("发票.png", png())
        ocr.reset(FakeOCR())
        r = self.run_tool(path="发票.png")
        self.assertIsInstance(r, dict)                      # 模型不能看图：只给认出来的字，不带图
        self.assertEqual(r["text"].strip(), SEEN)
        self.assertIn("识别出来的", r["note"])

    @NEED_PIL
    def test_image_without_vision_or_ocr_says_so_plainly(self):
        self.start()
        self.put("发票.png", png())
        with self.assertRaises(ToolError) as cm:
            self.run_tool(path="发票.png")
        self.assertIn("没有装文字识别组件", str(cm.exception))
        self.assertNotIn("OCR", str(cm.exception))          # 不叫用户自己去转

    @NEED_PIL
    def test_image_with_vision_goes_to_the_model_as_a_picture(self):
        self.start(model={"caps": {"vision": True}})
        self.assertTrue(capability.get(self.e.rt).sees())
        self.put("白板.png", png(3200, 1200))
        r = self.run_tool(path="白板.png")
        self.assertTrue(r.image.startswith("data:image/jpeg;base64,"))
        im = Image.open(io.BytesIO(base64.b64decode(r.image.split(",", 1)[1])))
        self.assertEqual(max(im.size), doctext.VIEW_MAX_SIDE)              # 太大的缩小了再给
        out = json.loads(str(r))
        self.assertIn("直接看图", out["note"])
        self.assertNotIn("text", out)                                       # 没有文字识别：只有图
        ocr.reset(FakeOCR())
        out = json.loads(str(self.run_tool(path="白板.png")))
        self.assertNotIn("text", out)                           # 已安装识别组件也默认只看原图
        self.assertIn("直接看图", out["note"])

    @NEED_RENDER
    def test_pdf_page_as_picture(self):
        self.start(model={"caps": {"vision": True}})
        make_pdf(os.path.join(self.e.root, "合同.pdf"), [["Contract between A and B, signed in Shanghai."], []])
        r = self.run_tool(path="合同.pdf#2")
        self.assertTrue(r.image.startswith("data:image/jpeg;base64,"))
        out = json.loads(str(r))
        self.assertEqual((out["page"], out["pages"]), (2, 2))
        r = self.run_tool(path="合同.pdf#1")
        self.assertIn("signed in Shanghai", json.loads(str(r))["text"])
        with self.assertRaises(ToolError) as cm:
            self.run_tool(path="合同.pdf#9")
        self.assertIn("只有 2 页", str(cm.exception))

    @NEED_RENDER
    def test_scanned_pdf_with_vision_shows_first_unread_page_right_away(self):
        self.start(model={"caps": {"vision": True}})
        make_pdf(os.path.join(self.e.root, "扫描.pdf"), [["Cover page with enough text to count as text."], [], []])
        r = self.run_tool(path="扫描.pdf")
        self.assertTrue(getattr(r, "image", "").startswith("data:image/jpeg"))
        self.assertEqual(len(r.images), 2)                                   # 版本 34：这一段里的扫描页一次都带上（以前只带第一页）
        out = json.loads(str(r))
        self.assertIn("Cover page", out["text"])
        self.assertIn("第 2–3 页是扫描件，原样的图在后面", out["note"])
        self.assertNotIn("读不出来", out["note"])                             # 图带上了，不再说"读不出来"
        r = self.run_tool(path="扫描.pdf", offset=out["total_chars"] - 2)    # 接着往后读：那一段里没有扫描页，不带图
        self.assertIsInstance(r, dict)

    def test_scanned_pdf_without_vision_or_ocr(self):
        self.start()
        make_pdf(os.path.join(self.e.root, "扫描.pdf"), [["Cover page with enough text to count as text."], []])
        r = self.run_tool(path="扫描.pdf")
        self.assertIsInstance(r, dict)
        self.assertIn("第 2 页没有文字", r["note"])
        self.assertNotIn("#2", r["note"])                                    # 模型不能看图：不提看图的办法

    def test_long_text_keeps_offsets(self):
        self.start()
        self.e.write("长.txt", "".join("第%05d行\n" % i for i in range(3000)))
        r = self.run_tool(path="长.txt", offset=8000, max_chars=800)
        self.assertEqual((r["offset"], len(r["text"]), r["truncated"]), (8000, 800, True))
        self.assertEqual(r["total_chars"], 24000)


class ShownToModel(OcrCase):
    """读文件带回来的图，两个内核都要真的放进给模型的消息里，而且只有最近一次的。"""

    def script(self):
        return [tc(("read_file", {"path": "一.png"})), tc(("read_file", {"path": "二.png"})), {"content": "看完了"}]

    def script3(self):
        return [tc(("read_file", {"path": "一.png"})), tc(("read_file", {"path": "二.png"})),
                tc(("read_file", {"path": "三.png"})), {"content": "看完了"}]

    def prepare(self, e):
        for name, color in (("一.png", (255, 0, 0)), ("二.png", (0, 0, 255))):
            with open(os.path.join(e.root, name), "wb") as f:
                f.write(png(300, 200, color=color))

    def check(self, e):
        sid = e.start("看看这两张图")
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        calls = [c for c in e.mock.calls if isinstance(c, dict) and c.get("messages")] or e.mock.calls
        msgs = [c["messages"] if isinstance(c, dict) else c for c in calls]
        second, third = image_parts(msgs[1]), image_parts(msgs[2])
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0][0], context.VIEW_CAPTION)
        self.assertEqual(len(third), 2)                                      # 版本 34：最近两次读到的图都留着（以前只留一次）
        self.assertEqual(third[0][1], second[0][1])
        self.assertNotEqual(third[0][1], third[1][1])
        results = e.results(sid)
        self.assertTrue(all(r.get("image") for r in results))

    @NEED_PIL
    def test_builtin_kernel(self):
        e = self.env(self.script(), model={"caps": {"vision": True}})
        self.prepare(e)
        self.check(e)

    @NEED_PIL
    @NEED_LG
    def test_langgraph_kernel(self):
        e = self.lg_env(self.script(), model={"caps": {"vision": True}})
        self.prepare(e)
        self.check(e)


class AttachedPictures(OcrCase):
    """用户贴了图、模型看不了图：本机有文字识别就把字认出来接着做，不再叫用户"把图里的内容用文字发来"。"""
    IMG = None

    def setUp(self):
        super().setUp()
        if HAS_PIL:
            self.IMG = "data:image/png;base64," + base64.b64encode(png()).decode("ascii")

    def run_one(self, e):
        sid = e.new_session()
        e.rt.send_message(sid, "这张发票多少钱", [self.IMG])
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        calls = [c["messages"] if isinstance(c, dict) else c for c in e.mock.calls]
        self.assertEqual(len(calls), 1)
        self.assertEqual(image_parts(calls[0]), [])                          # 图没有发给看不了图的模型
        flat = json.dumps(calls[0], ensure_ascii=False, default=str)
        self.assertIn(SEEN, flat)
        self.assertIn(capability.READ_NOTE, flat)
        return sid

    @NEED_PIL
    def test_feature_is_on_via_local_ocr(self):
        e = self.env([])
        f = {x["id"]: x for x in capability.get(e.rt).features()}["image_input"]
        self.assertFalse(f["ok"])
        ocr.reset(FakeOCR())
        f = {x["id"]: x for x in capability.get(e.rt).features()}["image_input"]
        self.assertTrue(f["ok"])
        self.assertTrue(f["by_ocr"])
        self.assertEqual(f["via"], capability.OCR_VIA)
        self.assertFalse(capability.get(e.rt).sees())                        # 模型本身还是看不了图
        self.assertNotIn("看图片附件", capability.get(e.rt).prompt_section())   # 提示词里不再说"看不了图"

    @NEED_PIL
    def test_builtin_kernel(self):
        e = self.env([{"content": "120 万元"}])
        ocr.reset(FakeOCR())
        self.run_one(e)

    @NEED_PIL
    @NEED_LG
    def test_langgraph_kernel(self):
        e = self.lg_env([{"content": "120 万元"}])
        ocr.reset(FakeOCR())
        self.run_one(e)


class VisionProbe(unittest.TestCase):
    """多模态模型被当成"不能看图"的两个原因：会思考的模型把 50 个字的额度花在思考上；第一次看图慢，10 秒不够。"""

    def probe(self, reply, code=200):
        seen = {}
        old = capability._chat

        def fake(ep, cfg, messages, tools=None, tool_choice=None, max_tokens=200, timeout=None):
            seen.update(max_tokens=max_tokens, timeout=timeout)
            if isinstance(reply, Exception):
                raise reply
            return code, reply
        capability._chat = fake
        try:
            return capability.probe_vision({"model": "m"}, None), seen
        finally:
            capability._chat = old

    def test_answers(self):
        self.assertIs(self.probe({"content": "红色"})[0], True)
        self.assertIs(self.probe({"content": "Red."})[0], True)
        self.assertIs(self.probe({"content": "", "reasoning_content": "图是纯红色的，所以回答红"})[0], True)   # 字数花在思考上
        self.assertIs(self.probe({"content": ""})[0], None)                  # 没答出来：不知道，不当成"不能"
        self.assertIs(self.probe({"content": None})[0], None)
        self.assertIs(self.probe({"content": "蓝色"})[0], False)
        self.assertIs(self.probe("不支持图片", code=400)[0], False)
        self.assertIs(self.probe("挂了", code=503)[0], None)

    def test_budget_and_patience(self):
        _, seen = self.probe({"content": "红"})
        self.assertGreaterEqual(seen["max_tokens"], 400)
        self.assertEqual(seen["timeout"], capability.VISION_PROBE_TIMEOUT)
        self.assertGreaterEqual(capability.VISION_PROBE_TIMEOUT, 30)

    def test_slow_vision_does_not_mark_endpoint_dead(self):
        old = (capability.ping, capability.probe_tools, capability.probe_vision, capability.probe_pointing,
               capability.native_context)

        def slow(ep, cfg):
            raise capability._Unreachable("timed out")
        capability.ping = lambda ep: {"data": []}
        capability.probe_tools = lambda ep, cfg: True
        capability.probe_vision = slow
        capability.probe_pointing = lambda ep, cfg: None
        capability.native_context = lambda ep: None
        try:
            out = capability.probe_endpoint({"model": "m", "base_url": "http://x/v1"}, None)
        finally:
            (capability.ping, capability.probe_tools, capability.probe_vision, capability.probe_pointing,
             capability.native_context) = old
        self.assertTrue(out["alive"])
        self.assertTrue(out["tools"])
        self.assertNotIn("vision", out)                                      # 不知道：留着"未知"，下次再探；未知时照常放行


class KnowledgeBase(OcrCase):
    @NEED_RENDER
    def test_scanned_pdf_gets_indexed_with_local_ocr(self):
        e = self.env([])
        p = os.path.join(e.root, "扫描.pdf")
        make_pdf(p, [[], []])
        ocr.reset(FakeOCR("差旅标准 每晚 600 元"))
        r = docparse.parse_file(p)
        self.assertEqual(r["meta"].get("ocr_pages"), 2)
        self.assertIn("差旅标准", json.dumps(r, ensure_ascii=False))

    def test_more_formats_accepted(self):
        for ext in (".doc", ".rtf", ".wps", ".html", ".htm", ".xls", ".ppt"):
            self.assertIn(ext, docparse.SUPPORTED)


class Preview(ApiCase):
    def test_preview_reads_documents_and_carries_notes(self):
        make_pdf(os.path.join(self.e.root, "扫描.pdf"), [["Cover page with enough text to count as text."], []])
        no_ocr()
        try:
            ws = self.e.ws["id"]
            from urllib.parse import quote
            code, r = self.req("GET", "/api/preview?workspace=%s&path=%s" % (ws, quote("扫描.pdf")))
        finally:
            no_ocr()
        self.assertEqual(code, 200, r)
        self.assertIn("Cover page", r["text"])
        self.assertIn("第 2 页没有文字", r.get("note") or "")


if __name__ == "__main__":
    unittest.main()
