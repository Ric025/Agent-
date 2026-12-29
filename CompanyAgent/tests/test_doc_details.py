"""版本 38：读 Word 带上脚注、尾注、批注，有没接受的修订时说明；读 PPT 带上图表的标题和数据，隐藏页标出来；
读 PDF 带上表单里填的内容和别人加的批注。"""
import os
import re
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from agent import doctext

try:
    import docx
    import pptx
    HAS_OFFICE = True
except ImportError:
    HAS_OFFICE = False

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
TYPES = "application/vnd.openxmlformats-officedocument.wordprocessingml.%s+xml"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"


def patch_docx(path, body=None, parts=None):
    """改 document.xml（body 是一个函数），并加上别的部件（parts：{"footnotes": xml}）。"""
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist()}
    if body:
        files["word/document.xml"] = body(files["word/document.xml"].decode("utf-8")).encode("utf-8")
    for kind, xml in (parts or {}).items():
        name = "word/%s.xml" % kind
        if name not in files:
            files["[Content_Types].xml"] = files["[Content_Types].xml"].replace(
                b"</Types>", ('<Override PartName="/%s" ContentType="%s"/></Types>' % (name, TYPES % kind)).encode())
            files["word/_rels/document.xml.rels"] = files["word/_rels/document.xml.rels"].replace(
                b"</Relationships>", ('<Relationship Id="rIdX%s" Type="%s%s" Target="%s.xml"/></Relationships>' % (kind, REL, kind, kind)).encode())
        files[name] = xml.encode("utf-8")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)


def swap(mark, xml):
    return lambda doc: re.sub(r"<w:r>(?:(?!</w:r>).)*%s</w:t></w:r>" % mark, lambda m: xml, doc, flags=re.S)


@unittest.skipUnless(HAS_OFFICE, "没有 python-docx / python-pptx")
class WordDetails(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "通知.docx")

    def build(self, marks):
        d = docx.Document()
        d.add_paragraph("正文第一段：自 2027 年 1 月 1 日起执行新标准。")
        for mark in marks:
            d.add_paragraph(mark)
        d.add_paragraph("正文最后一段。")
        d.save(self.path)

    def test_footnotes_and_endnotes_are_read_and_marked(self):
        self.build(["MARK_A", "MARK_B"])
        patch_docx(self.path, swap("MARK_A", '<w:r><w:t>住宿标准上浮 10%</w:t></w:r><w:r><w:footnoteReference w:id="3"/></w:r>'
                                             '<w:r><w:t>，交通标准不变</w:t></w:r><w:r><w:footnoteReference w:id="2"/></w:r>'))
        patch_docx(self.path, swap("MARK_B", '<w:r><w:t>另见附件</w:t></w:r><w:r><w:endnoteReference w:id="1"/></w:r>'), parts={
            "footnotes": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:footnotes %s>'
                         '<w:footnote w:type="separator" w:id="0"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                         '<w:footnote w:id="2"><w:p><w:r><w:t>依据集团〔2025〕7 号文。</w:t></w:r></w:p></w:footnote>'
                         '<w:footnote w:id="3"><w:p><w:r><w:t>一线城市另行规定。</w:t></w:r></w:p></w:footnote></w:footnotes>' % W,
            "endnotes": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:endnotes %s>'
                        '<w:endnote w:type="separator" w:id="0"><w:p><w:r><w:separator/></w:r></w:p></w:endnote>'
                        '<w:endnote w:id="1"><w:p><w:r><w:t>附件清单见办公室网站。</w:t></w:r></w:p></w:endnote></w:endnotes>' % W})
        text = doctext.read(self.path, recognize=False).text
        self.assertIn("住宿标准上浮 10%〔注 1〕，交通标准不变〔注 2〕", text)       # 按正文里出现的先后编号，不是文件里的编号
        self.assertIn("另见附件〔尾注 1〕", text)
        self.assertIn("〔脚注 1〕一线城市另行规定。", text)
        self.assertIn("〔脚注 2〕依据集团〔2025〕7 号文。", text)
        self.assertIn("〔尾注 1〕附件清单见办公室网站。", text)
        self.assertLess(text.index("〔脚注 1〕"), text.index("〔脚注 2〕"))
        self.assertLess(text.index("正文最后一段"), text.index("〔脚注 1〕"))      # 注释放在正文后面

    def test_comments_are_read_with_author_and_place(self):
        self.build(["MARK_A"])
        patch_docx(self.path, swap("MARK_A", '<w:commentRangeStart w:id="5"/><w:r><w:t>差旅费按新标准报销</w:t></w:r><w:commentRangeEnd w:id="5"/>'
                                             '<w:r><w:commentReference w:id="5"/></w:r>'), parts={
            "comments": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:comments %s>'
                        '<w:comment w:id="5" w:author="李娜" w:date="2026-12-01T09:00:00Z" w:initials="LN">'
                        '<w:p><w:r><w:t>这个日期要再确认。</w:t></w:r></w:p><w:p><w:r><w:t>财务部也要会签。</w:t></w:r></w:p></w:comment></w:comments>' % W})
        text = doctext.read(self.path, recognize=False).text
        self.assertIn("〔批注〕李娜：这个日期要再确认。\n财务部也要会签。（批在这一段：“差旅费按新标准报销”）", text)

    def test_pending_revisions_are_mentioned(self):
        self.build(["MARK_A"])
        patch_docx(self.path, swap("MARK_A", '<w:r><w:t xml:space="preserve">原文，</w:t></w:r>'
                                             '<w:ins w:id="1" w:author="王强" w:date="2026-12-01T00:00:00Z"><w:r><w:t>新插入的一句。</w:t></w:r></w:ins>'
                                             '<w:del w:id="2" w:author="王强" w:date="2026-12-01T00:00:00Z"><w:r><w:delText>被删掉的一句。</w:delText></w:r></w:del>'))
        doc = doctext.read(self.path, recognize=False)
        self.assertIn("原文，新插入的一句。", doc.text)
        self.assertNotIn("被删掉的一句", doc.text)
        self.assertTrue(any("还没有接受的修订" in n for n in doc.notes), doc.notes)

    def test_plain_document_is_unchanged(self):
        self.build([])
        doc = doctext.read(self.path, recognize=False)
        self.assertEqual(doc.text, "正文第一段：自 2027 年 1 月 1 日起执行新标准。\n\n正文最后一段。")
        self.assertEqual(doc.notes, [])


@unittest.skipUnless(HAS_OFFICE, "没有 python-docx / python-pptx")
class SlideDetails(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "汇报.pptx")

    def deck(self):
        from pptx.chart.data import CategoryChartData
        from pptx.enum.chart import XL_CHART_TYPE
        from pptx.util import Inches
        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = "第三季度经营汇报"
        data = CategoryChartData()
        data.categories = ["华东", "华南", "华北"]
        data.add_series("销售额", (12800, 9600.5, None))
        data.add_series("目标", (12000, 10000, 8000))
        chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(2), Inches(6), Inches(4), data).chart
        chart.has_title = True
        chart.chart_title.text_frame.text = "各地区销售额"
        hidden = prs.slides.add_slide(prs.slide_layouts[6])
        hidden.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "备用数据"
        hidden._element.set("show", "0")
        plain = prs.slides.add_slide(prs.slide_layouts[6])
        plain.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "谢谢"
        prs.save(self.path)

    def test_chart_title_and_numbers_are_read(self):
        self.deck()
        doc = doctext.read(self.path, recognize=False)
        first = doc.segs[0][1]
        self.assertIn("〔图表：各地区销售额〕\n| 类别 | 销售额 | 目标 |", first)
        self.assertIn("| 华东 | 12800 | 12000 |", first)
        self.assertIn("| 华南 | 9600.5 | 10000 |", first)
        self.assertIn("| 华北 |  | 8000 |", first)                      # 空着的数就空着，不写 0、不写 None
        self.assertNotIn("None", first)

    def test_hidden_slide_is_marked(self):
        self.deck()
        doc = doctext.read(self.path, recognize=False)
        self.assertEqual(doc.segs[1], ("第2张", "（这一页在放映时是隐藏的）\n- 备用数据"))
        self.assertNotIn("隐藏", doc.segs[2][1])

    def test_chart_made_by_the_program_reads_back(self):
        """程序自己用 pptx_chart 画的图表页，读回来能看到当初给的数。"""
        from helpers import Env
        script = [{"content": "", "tool_calls": [("write_pptx", {"path": "汇报.pptx", "title": "经营汇报", "slides": [
                      {"title": "概况", "bullets": ["收入增长"]}]})]},
                  {"content": "", "tool_calls": [("pptx_chart", {"path": "汇报.pptx", "title": "各地区销售额", "type": "bar",
                                                                 "categories": ["华东", "华南"], "series": [{"name": "销售额", "values": [12800, 9600]}]})]},
                  {"content": "", "tool_calls": [("read_file", {"path": "汇报.pptx"})]},
                  {"content": "做好了"}]
        env = Env(script, mode="full")
        self.addCleanup(env.close)
        sid = env.start("做一份带图表的汇报")
        self.assertTrue(env.wait_status(sid, "done", timeout=90))
        results = env.results(sid)
        self.assertTrue(all(r.get("ok") for r in results), results)
        back = results[-1]["content"]
        self.assertIn("〔图表", back)
        self.assertIn("| 华东 | 12800 |", back)
        self.assertIn("| 华南 | 9600 |", back)


def raw_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def retype(path, new_path, old_type, new_type):
    """把 Office 文件包里登记的主文档类型换掉，另存成 new_path（做一个带宏的、模板或放映文件的样子）。"""
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist()}
    types = files["[Content_Types].xml"].decode("utf-8")
    assert old_type in types
    files["[Content_Types].xml"] = types.replace(old_type, new_type).encode("utf-8")
    with zipfile.ZipFile(new_path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)


@unittest.skipUnless(HAS_OFFICE, "没有 python-docx / python-pptx")
class Siblings(unittest.TestCase):
    """带宏的（.docm .pptm）、模板（.dotx .potx .xltx）、放映文件（.ppsx）：和 .docx / .pptx / .xlsx 是同一种东西。"""
    WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    SLIDES = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_word_with_macros_and_templates(self):
        base = os.path.join(self.dir, "底稿.docx")
        d = docx.Document()
        d.add_paragraph("董事会决议：同意第三季度分红方案。")
        d.save(base)
        for name, kind in (("带宏的.docm", "application/vnd.ms-word.document.macroEnabled.main+xml"),
                           ("模板.dotx", "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"),
                           ("带宏的模板.dotm", "application/vnd.ms-word.template.macroEnabledTemplate.main+xml")):
            path = os.path.join(self.dir, name)
            retype(base, path, self.WORD, kind)
            with self.assertRaises(Exception):                         # 读的库因为登记的类型不认它
                docx.Document(path)
            before = raw_bytes(path)
            doc = doctext.read(path, recognize=False)
            self.assertEqual(doc.text, "董事会决议：同意第三季度分红方案。", name)
            self.assertFalse(any("后缀" in n for n in doc.notes), doc.notes)      # 它本来就是这一种，不说"后缀对不上"
            self.assertEqual(raw_bytes(path), before)                           # 原文件一个字节都没动

    def test_slide_shows_and_macro_decks(self):
        from pptx.util import Inches
        base = os.path.join(self.dir, "底稿.pptx")
        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "第三季度经营汇报"
        prs.save(base)
        for name, kind in (("放映.ppsx", "application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml"),
                           ("带宏的.pptm", "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml"),
                           ("模板.potx", "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml")):
            path = os.path.join(self.dir, name)
            retype(base, path, self.SLIDES, kind)                      # （python-pptx 的版本不同，有的类型它自己也认；这里不管它）
            doc = doctext.read(path, recognize=False)
            self.assertEqual(doc.segs, [("第1张", "- 第三季度经营汇报")], name)

    def test_sheet_templates(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("没有 openpyxl")
        base = os.path.join(self.dir, "底稿.xlsx")
        wb = openpyxl.Workbook()
        wb.active.title = "分红"
        wb.active.append(["股东", "金额"])
        wb.active.append(["甲公司", 1280])
        wb.save(base)
        wb.close()
        path = os.path.join(self.dir, "模板.xltx")
        retype(base, path, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
               "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml")
        doc = doctext.read(path, recognize=False)
        self.assertIn("甲公司\t1280", doc.text)

    def test_old_excel_with_a_password_says_so(self):
        try:
            import xlrd
        except ImportError:
            self.skipTest("没有 xlrd")
        real = xlrd.open_workbook

        def locked(path, *a, **kw):
            raise xlrd.XLRDError("Workbook is encrypted")
        xlrd.open_workbook = locked
        self.addCleanup(setattr, xlrd, "open_workbook", real)
        with self.assertRaises(doctext.DocError) as c:
            doctext.read_xls(os.path.join(self.dir, "随便.xls"))
        self.assertEqual(str(c.exception), doctext.LOCKED_FILE)


DGM = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
       '<dgm:dataModel xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
       '<dgm:ptLst><dgm:pt modelId="{0}" type="doc"><dgm:prSet/></dgm:pt>'
       '<dgm:pt modelId="{1}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>总经理</a:t></a:r></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{2}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>副总经理</a:t></a:r><a:r><a:t>（销售）</a:t></a:r></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{3}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>副总经理（财务）</a:t></a:r></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{4}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>华东大区</a:t></a:r></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{5}" type="asst"><dgm:t><a:bodyPr/><a:p><a:r><a:t>总经理助理</a:t></a:r></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{6}"><dgm:t><a:bodyPr/><a:p><a:endParaRPr/></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{7}" type="pres"><dgm:t><a:bodyPr/><a:p><a:r><a:t>排版用的，不是内容</a:t></a:r></a:p></dgm:t></dgm:pt>'
       '<dgm:pt modelId="{8}" type="parTrans"/><dgm:pt modelId="{9}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>没有连上的一项</a:t></a:r></a:p></dgm:t></dgm:pt></dgm:ptLst>'
       '<dgm:cxnLst><dgm:cxn modelId="{a}" srcId="{0}" destId="{1}" srcOrd="0" destOrd="0"/>'
       '<dgm:cxn modelId="{b}" srcId="{1}" destId="{3}" srcOrd="2" destOrd="0"/>'
       '<dgm:cxn modelId="{c}" srcId="{1}" destId="{2}" srcOrd="1" destOrd="0"/>'
       '<dgm:cxn modelId="{d}" srcId="{2}" destId="{4}" srcOrd="0" destOrd="0"/>'
       '<dgm:cxn modelId="{e}" srcId="{1}" destId="{5}" srcOrd="0" destOrd="0"/>'
       '<dgm:cxn modelId="{f}" type="presOf" srcId="{1}" destId="{7}" srcOrd="0" destOrd="0"/></dgm:cxnLst></dgm:dataModel>')
DGM_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml"
DGM_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/diagramData"
ORG = "〔图示〕\n- 总经理\n  - 总经理助理\n  - 副总经理（销售）\n    - 华东大区\n  - 副总经理（财务）\n- 没有连上的一项"


@unittest.skipUnless(HAS_OFFICE, "没有 python-docx / python-pptx")
class Diagrams(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_hierarchy_from_diagram_data(self):
        self.assertEqual(doctext.diagram_text(DGM.encode("utf-8")), ORG)
        self.assertEqual(doctext.diagram_text(b"not xml"), "")
        self.assertEqual(doctext.diagram_text(b'<!DOCTYPE x [<!ENTITY a "b">]><x/>'), "")

    def test_smartart_on_a_slide(self):
        from pptx.opc.package import Part
        from pptx.opc.packuri import PackURI
        from pptx.util import Inches
        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = "组织结构"
        part = Part(PackURI("/ppt/diagrams/data1.xml"), DGM_TYPE, prs.part.package, DGM.encode("utf-8"))
        slide.part.relate_to(part, DGM_REL)
        other = prs.slides.add_slide(prs.slide_layouts[6])
        other.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1)).text_frame.text = "别的页"
        path = os.path.join(self.tmp.name, "组织.pptx")
        prs.save(path)
        doc = doctext.read(path, recognize=False)
        self.assertEqual(doc.segs[0][1], "组织结构\n" + ORG)
        self.assertNotIn("图示", doc.segs[1][1])

    def test_smartart_in_a_word_document(self):
        from docx.opc.packuri import PackURI
        from docx.opc.part import Part
        d = docx.Document()
        d.add_paragraph("公司的组织结构如下：")
        holder = d.add_paragraph("MARK_A")
        d.add_paragraph("以上自 2027 年起执行。")
        part = Part(PackURI("/word/diagrams/data1.xml"), DGM_TYPE, DGM.encode("utf-8"), d.part.package)
        rid = d.part.relate_to(part, DGM_REL)
        path = os.path.join(self.tmp.name, "组织.docx")
        d.save(path)
        drawing = ('<w:r><w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><wp:extent cx="5000000" cy="3000000"/>'
                   '<wp:docPr id="7" name="图示 1"/><a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                   '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/diagram">'
                   '<dgm:relIds xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:dm="%s" r:lo="%s" r:qs="%s" r:cs="%s"/>'
                   '</a:graphicData></a:graphic></wp:inline></w:drawing></w:r>' % (rid, rid, rid, rid))
        patch_docx(path, swap("MARK_A", drawing))
        text = doctext.read(path, recognize=False).text
        self.assertEqual(text, "公司的组织结构如下：\n\n" + ORG + "\n\n以上自 2027 年起执行。")     # 图示排在它所在的那一段


def plain_pdf(path, pages):
    """手写的最小 PDF：每页几行 ASCII 文字。"""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        ops = "BT /F1 12 Tf 72 720 Td 16 TL " + " ".join("(%s) Tj T*" % line for line in lines) + " ET"
        objs.append("<< /Length %d >>\nstream\n%s\nendstream" % (len(ops), ops))
        objs.append("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                    "/Contents %d 0 R >>" % len(objs))
        kids.append(len(objs))
    objs[1] = "<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join("%d 0 R" % k for k in kids), len(kids))
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += ("%d 0 obj\n%s\nendobj\n" % (i, o)).encode("latin-1")
    start = len(out)
    out += ("xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)).encode()
    out += b"".join(("%010d 00000 n \n" % o).encode() for o in offs)
    out += ("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, start)).encode()
    with open(path, "wb") as f:
        f.write(out)


try:
    import pypdf
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

LINES = ["Expense claim form. Applicant:            Amount:            Approved:",
         "This printed line is long enough that the page is clearly text and not a scan of a paper form."]


@unittest.skipUnless(HAS_PDF, "没有 pypdf")
class PdfDetails(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "表.pdf")
        plain_pdf(self.path, [LINES, ["Second page with printed words only and nothing filled in at all, long enough to be text."]])

    def annotate(self, *annots):
        from pypdf import PdfWriter
        from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject, TextStringObject
        writer = PdfWriter(clone_from=self.path)
        for spec in annots:
            d = DictionaryObject({NameObject("/Type"): NameObject("/Annot"),
                                  NameObject("/Rect"): ArrayObject([FloatObject(x) for x in (72, 600, 272, 620)])})
            for key, value in spec.items():
                if isinstance(value, str) and value.startswith("/"):
                    d[NameObject(key)] = NameObject(value)
                elif isinstance(value, int):
                    d[NameObject(key)] = NumberObject(value)
                else:
                    d[NameObject(key)] = TextStringObject(value)
            writer.add_annotation(0, d)
        writer.write(self.path)

    def test_filled_form_fields_are_read(self):
        self.annotate({"/Subtype": "/Widget", "/FT": "/Tx", "/T": "applicant", "/TU": "申请人", "/V": "张伟"},
                      {"/Subtype": "/Widget", "/FT": "/Tx", "/T": "amount", "/V": "12800.50"},
                      {"/Subtype": "/Widget", "/FT": "/Tx", "/T": "remark"},
                      {"/Subtype": "/Widget", "/FT": "/Btn", "/T": "approved", "/TU": "已批准", "/V": "/Yes", "/AS": "/Yes"},
                      {"/Subtype": "/Widget", "/FT": "/Btn", "/T": "urgent", "/V": "/Off", "/AS": "/Off"},
                      {"/Subtype": "/Widget", "/FT": "/Btn", "/T": "submit", "/Ff": 65536},
                      {"/Subtype": "/Widget", "/FT": "/Ch", "/T": "dept", "/V": "财务部"},
                      {"/Subtype": "/Widget", "/FT": "/Sig", "/T": "signature"})
        doc = doctext.read(self.path, recognize=False)
        first = doc.segs[0][1]
        self.assertIn("Expense claim form", first)
        self.assertIn("〔表单里填的内容〕\n申请人：张伟\namount：12800.50\n已批准：已勾选\nurgent：未勾选\ndept：财务部\nsignature：未签名\n（另有 1 项没有填）", first)
        self.assertNotIn("submit", first)
        self.assertNotIn("表单里填的内容", doc.segs[1][1])
        self.assertTrue(doc.text.endswith("long enough to be text."))

    def test_review_comments_are_read(self):
        self.annotate({"/Subtype": "/Text", "/Contents": "付款期限太短，\n建议改成 60 天。", "/T": "李娜"},
                      {"/Subtype": "/FreeText", "/Contents": "责任上限需法务确认"},
                      {"/Subtype": "/Highlight", "/T": "王强"},
                      {"/Subtype": "/Link", "/Contents": "不是批注"},
                      {"/Subtype": "/Popup", "/Contents": "弹出框里重复的字"})
        first = doctext.read(self.path, recognize=False).segs[0][1]
        self.assertIn("〔批注〕李娜：付款期限太短， 建议改成 60 天。\n〔批注〕责任上限需法务确认", first)
        self.assertEqual(first.count("〔批注〕"), 2)                       # 没写字的高亮、链接、弹出框不算

    def protect(self, user, algorithm):
        from pypdf import PdfWriter
        writer = PdfWriter(clone_from=self.path)
        writer.encrypt(user_password=user, owner_password="owner-secret", algorithm=algorithm)
        writer.write(self.path)

    def test_copy_restricted_pdf_is_still_read(self):
        """只限制复制、打印的 PDF（打开不用密码）照常读。AES 加密的要 cryptography——以前是靠别的包顺带装上的，现在写进了依赖清单。"""
        try:
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("没有 cryptography")
        for algorithm in ("AES-256", "AES-128", "RC4-128"):
            plain_pdf(self.path, [LINES])
            self.protect("", algorithm)
            self.assertIn(b"/Encrypt", raw_bytes(self.path))
            doc = doctext.read(self.path, recognize=False)
            self.assertEqual(doc.segs[0], ("第1页", "\n".join(LINES)), algorithm)

    def test_pdf_that_needs_a_password_says_so(self):
        try:
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("没有 cryptography")
        self.protect("open-secret", "AES-256")
        with self.assertRaises(doctext.DocError) as c:
            doctext.read(self.path, recognize=False)
        self.assertIn("加了密码", str(c.exception))

    def test_missing_crypto_component_is_named(self):
        import pypdf

        class DependencyError(Exception):
            pass
        real = pypdf.PdfReader

        def broken(path):
            raise DependencyError("cryptography>=3.1 is required for AES algorithm")
        pypdf.PdfReader = broken
        self.addCleanup(setattr, pypdf, "PdfReader", real)
        with self.assertRaises(doctext.DocError) as c:
            doctext.read(self.path, recognize=False)
        self.assertIn("缺少解开它要用的组件（cryptography）", str(c.exception))

    def test_plain_pdf_is_unchanged_and_offsets_still_add_up(self):
        doc = doctext.read(self.path, recognize=False)
        self.assertEqual(doc.segs[0], ("第1页", "\n".join(LINES)))
        self.annotate({"/Subtype": "/Text", "/Contents": "一条批注", "/T": "李娜"})
        whole = doctext.read(self.path, recognize=False)
        part = doctext.read(self.path, need=60, recognize=False)          # 只要前 60 个字：读到第 1 页为止
        self.assertEqual(len(part.segs), 1)
        self.assertFalse(part.complete)
        self.assertTrue(whole.text.startswith(part.text))                 # 续读时前面的内容和位置不变
        self.assertIn("〔批注〕李娜：一条批注", part.text)


if __name__ == "__main__":
    unittest.main()
