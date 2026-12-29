"""成品里的图表（版本 21）：给 Excel 加图、给 PPT 加一页图表。"""
from __future__ import annotations
import os, unittest, zipfile

from helpers import Case
from agent import toolsets

try:
    import openpyxl, pptx          # noqa: F401
    HAS = True
except Exception:
    HAS = False


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


ROWS = [["月份", "收入", "成本"], ["1月", 120, 80], ["2月", 135, 90], ["3月", 150, 95]]


@unittest.skipUnless(HAS, "没有 openpyxl / python-pptx")
class Charts(Case):
    def run_script(self, script):
        e = self.env(list(script) + [{"content": "好了"}], mode="full")
        sid = e.start("做个带图表的表和 PPT")
        self.assertTrue(e.wait_status(sid, "done", timeout=20), e.status(sid))
        return e, e.results(sid)

    def test_excel(self):
        e, res = self.run_script([
            call("write_xlsx", {"path": "经营.xlsx", "sheets": [{"name": "数据", "rows": ROWS}]}),
            call("xlsx_chart", {"path": "经营.xlsx", "range": "A1:C4", "type": "bar", "title": "收入和成本"}),
            call("xlsx_chart", {"path": "经营.xlsx", "range": "$A$1:$C$4", "type": "饼图", "sheet": "数据"}),
            call("xlsx_chart", {"path": "经营.xlsx", "range": "A1:C4", "type": "radar"}),
            call("xlsx_chart", {"path": "经营.xlsx", "range": "A1", "type": "line"}),
            call("xlsx_chart", {"path": "经营.xlsx", "range": "A1:C4", "type": "line", "sheet": "没有这张"}),
        ])                      # 连着失败 4 次会自动停下，所以这里只排 3 个注定失败的
        self.assertEqual([r["ok"] for r in res], [True, True, True, False, False, False], [r["content"][:80] for r in res])
        self.assertIn('"chart":"柱状图"', res[1]["content"])
        self.assertIn('"series":2', res[1]["content"])
        self.assertIn('"points":3', res[1]["content"])
        self.assertIn('"series":1', res[2]["content"])                 # 饼图只画一组
        self.assertIn("bar（柱状图）", res[3]["content"])
        self.assertIn("至少要两列两行", res[4]["content"])
        self.assertIn("有的是：数据", res[5]["content"])
        p = os.path.join(e.ws["path"], "经营.xlsx")
        with zipfile.ZipFile(p) as z:
            charts = [n for n in z.namelist() if n.startswith("xl/charts/chart")]
            xml = z.read(charts[0]).decode("utf-8")
        self.assertEqual(len(charts), 2)
        self.assertIn("barChart", xml)
        self.assertIn("收入和成本", xml)
        wb = openpyxl.load_workbook(p)
        self.assertEqual(wb["数据"]["B3"].value, 135)                    # 数据还在
        # 改之前的那份留着，能恢复
        from agent import versions
        self.assertGreaterEqual(len(versions.list_versions(e.ws["path"], "经营.xlsx")), 2)

    def test_chart_obeys_total_slide_cap_and_leaves_existing_deck_unchanged(self):
        e = self.env([
            call("write_pptx", {"path": "汇报.pptx", "title": "销售汇报",
                                "slides": [{"title": "结论", "bullets": ["增长"]}]}),
            call("pptx_chart", {"path": "汇报.pptx", "title": "收入", "type": "line",
                                "categories": ["一月"], "series": [{"name": "销售额", "values": [100]}]}),
            {"content": "已生成两页，无法加图表页。"}
        ], mode="full")
        sid = e.start("做个汇报 PPT，含封面最多 2 页。")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        results = e.results(sid)
        self.assertEqual([r["ok"] for r in results], [True, False])
        self.assertIn("封面", results[1]["content"])
        self.assertEqual(len(pptx.Presentation(os.path.join(e.root, "汇报.pptx")).slides), 2)
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)

    def test_ppt(self):
        e, res = self.run_script([
            call("write_pptx", {"path": "汇报.pptx", "title": "一季度经营", "slides": [{"title": "概况", "bullets": ["收入增长"]}]}),
            call("pptx_chart", {"path": "汇报.pptx", "title": "收入和成本", "type": "line", "categories": ["1月", "2月", "3月"],
                                "series": [{"name": "收入", "values": [120, 135, 150]}, {"name": "成本", "values": [80, 90, 95]}]}),
            call("pptx_chart", {"path": "汇报.pptx", "title": "成本构成", "type": "pie", "categories": ["人工", "材料"],
                                "series": [{"name": "成本", "values": [60, 40]}]}),
            call("pptx_chart", {"path": "汇报.pptx", "title": "坏的", "type": "bar", "categories": ["a", "b"],
                                "series": [{"name": "x", "values": [1]}]}),
            call("pptx_chart", {"path": "没有.pptx", "title": "x", "type": "bar", "categories": ["a"], "series": [{"name": "x", "values": [1]}]}),
        ])
        self.assertEqual([r["ok"] for r in res], [True, True, True, False, False], [r["content"][:100] for r in res])
        self.assertIn('"chart":"折线图"', res[1]["content"])
        self.assertIn("一一对应", res[3]["content"])
        prs = pptx.Presentation(os.path.join(e.ws["path"], "汇报.pptx"))
        n0 = len(prs.slides) - 2
        charts = []
        for sl in list(prs.slides)[n0:]:
            cs = [sh for sh in sl.shapes if getattr(sh, "has_chart", False) and sh.has_chart]
            self.assertEqual(len(cs), 1)
            charts.append(cs[0].chart)
            titles = [sh.text_frame.text for sh in sl.shapes if sh.has_text_frame and sh.text_frame.text]
            self.assertTrue(titles, "这一页应该有标题")
        self.assertEqual([len(list(c.plots[0].series)) for c in charts], [2, 1])
        self.assertEqual(list(charts[0].plots[0].categories), ["1月", "2月", "3月"])
        self.assertEqual(list(charts[0].plots[0].series[0].values), [120, 135, 150])

    def test_chart_page_matches_a_self_drawn_deck(self):
        """版本 38：write_pptx 不带模板做出来的 PPT，加的图表页和内容页是同一套——红线、同样位置和字体的标题、页码，
        不再用默认版式的标题占位符；只有一组数时不要图表自己的标题，柱子和红线同色。"""
        e, res = self.run_script([
            call("write_pptx", {"path": "汇报.pptx", "title": "三季度经营", "slides": [
                {"title": "结论", "bullets": ["收入增长 12.6%", "  华东、华南贡献七成", "海外回款偏慢"]}]}),
            call("pptx_chart", {"path": "汇报.pptx", "title": "分区收入（万元）", "type": "bar", "categories": ["华东", "华南"],
                                "series": [{"name": "收入", "values": [18460, 12310]}]}),
        ])
        self.assertEqual([r["ok"] for r in res], [True, True], [r["content"][:100] for r in res])
        prs = pptx.Presentation(os.path.join(e.ws["path"], "汇报.pptx"))
        cover, content, chart_page = list(prs.slides)
        self.assertFalse(list(chart_page.placeholders))                       # 没有用默认版式的占位符

        def frame(slide):
            boxes = [sh for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
            rules = [sh for sh in slide.shapes if sh.shape_type == 1 and not sh.has_text_frame or
                     (sh.shape_type == 1 and not sh.text_frame.text.strip())]
            return boxes, rules

        boxes, rules = frame(content)
        chart_boxes, chart_rules = frame(chart_page)
        title, chart_title = boxes[0], chart_boxes[0]
        self.assertEqual(chart_title.text_frame.text, "分区收入（万元）")
        self.assertEqual((chart_title.left, chart_title.top), (title.left, title.top))          # 标题在同一个位置
        run, chart_run = title.text_frame.paragraphs[0].runs[0], chart_title.text_frame.paragraphs[0].runs[0]
        self.assertEqual((chart_run.font.size, chart_run.font.bold, chart_run.font.name), (run.font.size, run.font.bold, run.font.name))
        self.assertEqual(len(chart_rules), 1)                                                  # 标题上面那条红线
        self.assertEqual((chart_rules[0].left, chart_rules[0].top), (rules[0].left, rules[0].top))
        self.assertIn("3", [b.text_frame.text for b in chart_boxes])                           # 页码
        graphic = [sh for sh in chart_page.shapes if getattr(sh, "has_chart", False) and sh.has_chart][0]
        self.assertGreater(graphic.top, chart_title.top + chart_title.height - 1)              # 图表在标题下面，不压住
        self.assertLessEqual(graphic.top + graphic.height, prs.slide_height)
        self.assertFalse(graphic.chart.has_title)
        self.assertEqual(str(graphic.chart.plots[0].series[0].format.fill.fore_color.rgb), str(rules[0].fill.fore_color.rgb))

    def test_chart_page_in_a_template_deck_still_uses_the_template(self):
        """有标题占位符的 PPT（用了模板，或者别处来的）：图表页照旧用它自己的版式，不套我们的画法。"""
        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "已有的一页"
        e = self.env([call("pptx_chart", {"path": "现成.pptx", "title": "收入", "type": "bar", "categories": ["甲", "乙"],
                                          "series": [{"name": "收入", "values": [1, 2]}]}), {"content": "好了"}], mode="full")
        prs.save(os.path.join(e.ws["path"], "现成.pptx"))
        e.own("现成.pptx")
        sid = e.start("给这份 PPT 加一页图表")
        self.assertTrue(e.wait_status(sid, "done", timeout=20), e.status(sid))
        self.assertTrue(e.results(sid)[0]["ok"], e.results(sid)[0]["content"][:200])
        page = list(pptx.Presentation(os.path.join(e.ws["path"], "现成.pptx")).slides)[-1]
        self.assertEqual(page.shapes.title.text_frame.text, "收入")                              # 标题在模板的占位符里

    def test_bullets_hang_and_sub_levels_step_in(self):
        """版本 38：要点用悬挂缩进——下一级明显比上一级靠右，折行的文字和上一行的文字对齐（以前只多 4 个空格）。"""
        e, res = self.run_script([call("write_pptx", {"path": "层级.pptx", "title": "层级", "slides": [
            {"title": "结论", "bullets": ["收入增长", "  华东贡献最大", "    两个大客户续约", "回款偏慢"]}]})])
        self.assertTrue(res[0]["ok"], res[0]["content"][:200])
        prs = pptx.Presentation(os.path.join(e.ws["path"], "层级.pptx"))
        body = [sh for sh in list(prs.slides)[1].shapes if sh.has_text_frame and "收入增长" in sh.text_frame.text][0]
        rows = [(p.text, int(p._p.pPr.get("marL")), int(p._p.pPr.get("indent"))) for p in body.text_frame.paragraphs]
        self.assertEqual([r[0] for r in rows], ["•\t收入增长", "–\t华东贡献最大", "–\t两个大客户续约", "•\t回款偏慢"])
        self.assertTrue(rows[0][1] < rows[1][1] < rows[2][1])                  # 一级比一级靠右
        self.assertEqual(rows[0][1], rows[3][1])
        self.assertTrue(all(r[2] < 0 for r in rows))                           # 悬挂：第一行的圆点在左边距外面
        self.assertGreaterEqual(rows[1][1] - rows[0][1], 380000)               # 每级至少 0.4 英寸（1 英寸 = 914400）

    def test_crowded_slides_shrink_to_fit_and_nothing_is_dropped_silently(self):
        """版本 38：要点多、要点长的页按内容挑字号，不写出页面；超过一页放得下的条数时在结果里说明（以前超过 8 条直接丢掉）。"""
        from agent.tools import office
        long = ["第 %d 条：海外应收账款逾期金额 1,420 万元，其中 860 万元超过 90 天，需要专项小组在 10 月底前给出回款计划并每周通报进度" % i for i in range(1, 11)]
        e, res = self.run_script([call("write_pptx", {"path": "多.pptx", "title": "多", "slides": [
            {"title": "三条短的", "bullets": ["收入增长", "回款偏慢", "成本持平"]},
            {"title": "八条短的", "bullets": ["要点 %d" % i for i in range(1, 9)]},
            {"title": "十条长的", "bullets": long},
            {"title": "十四条", "bullets": ["要点 %d" % i for i in range(1, 15)]}]})])
        self.assertTrue(res[0]["ok"], res[0]["content"][:200])
        self.assertIn("第 5 页给了 14 条要点，只放了前 12 条", res[0]["content"])
        self.assertNotIn("第 4 页", res[0]["content"])                        # 十条长的放得下，不用提
        prs = pptx.Presentation(os.path.join(e.ws["path"], "多.pptx"))

        def body(slide):
            frame = [sh for sh in slide.shapes if sh.has_text_frame and "\t" in sh.text_frame.text][0].text_frame
            return [p.text.split("\t", 1)[1] for p in frame.paragraphs], frame.paragraphs[0].runs[0].font.size.pt

        pages = [body(s) for s in list(prs.slides)[1:]]
        self.assertEqual([size for _, size in pages[:2]], [20, 17])           # 平常的页和以前一样大
        self.assertEqual(pages[2][0], long)                                   # 十条一条不少
        self.assertLessEqual(pages[2][1], 14)
        self.assertEqual(pages[3][0], ["要点 %d" % i for i in range(1, 13)])
        for texts, size in pages:                                             # 按同一套估法，每页都放得下
            self.assertEqual(office._bullet_size(texts, 11.9, 4.8 * 72)[0], size)
            self.assertTrue(office._bullet_size(texts, 11.9, 4.8 * 72)[2])
        size, gap, fits = office._bullet_size(["很长" * 400] * 12, 11.9, 4.8 * 72)
        self.assertEqual((size, fits), (12, False))                           # 最小的字也放不下：照最小的画，并且说出来

    def test_group_and_signals(self):
        self.assertEqual((toolsets.TOOL_GROUP["xlsx_chart"], toolsets.TOOL_GROUP["pptx_chart"]), ("code", "code"))
        for text in ("把这个表做成柱状图", "PPT 里加一页折线图", "画个饼图"):
            self.assertIn("code", [g for g, _ in toolsets.signals(text)], text)


if __name__ == "__main__":
    unittest.main()
