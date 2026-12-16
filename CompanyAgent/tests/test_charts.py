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

    def test_group_and_signals(self):
        self.assertEqual((toolsets.TOOL_GROUP["xlsx_chart"], toolsets.TOOL_GROUP["pptx_chart"]), ("code", "code"))
        for text in ("把这个表做成柱状图", "PPT 里加一页折线图", "画个饼图"):
            self.assertIn("code", [g for g, _ in toolsets.signals(text)], text)


if __name__ == "__main__":
    unittest.main()
