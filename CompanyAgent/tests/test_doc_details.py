"""版本 38：读 Word 带上脚注、尾注、批注，有没接受的修订时说明；读 PPT 带上图表的标题和数据，隐藏页标出来。"""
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


if __name__ == "__main__":
    unittest.main()
