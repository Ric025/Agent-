"""工具（第 3 项）：文件读写改删、excel_diff、write_docx/pptx/xlsx、资料库检索、run_python、其他小工具。"""
from __future__ import annotations
import os, unittest
from helpers import Case
from agent.tools import REGISTRY, ToolError
from agent.policy import PathError
from agent.loop import Runner


class ToolCase(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.sid = self.e.new_session()
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx

    def run_tool(self, _tool, **args):
        return REGISTRY[_tool].handler(self.ctx, **args)

    def p(self, rel):
        return os.path.join(self.e.root, rel)


class Files(ToolCase):
    def test_staged_document_is_not_a_batch_input(self):
        from unittest.mock import patch
        from agent import versions
        user_file = ".agent-abcdefgh.txt"
        self.e.write(user_file, "批次标识 001")
        install = versions.install
        seen = []

        def check(tmp, *args, **kwargs):
            seen.append(os.path.basename(tmp))
            names = [i["name"] for i in self.run_tool("list_dir")["items"]]
            self.assertEqual(names, [user_file])
            self.assertEqual(self.run_tool("search_files", query=".agent-")["name_matches"], [user_file])
            hits = self.run_tool("search_files", query="批次标识")["content_matches"]
            self.assertEqual([h["file"] for h in hits], [user_file])
            return install(tmp, *args, **kwargs)

        with patch.object(versions, "install", check):
            self.run_tool("write_file", path="成品.txt", content="批次标识 002")
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.e.read("成品.txt"), "批次标识 002")
        self.e.write(seen[0], "员工新建")
        self.assertIn(seen[0], self.run_tool("search_files", query=".agent-")["name_matches"])
        self.assertEqual(self.e.read(user_file), "批次标识 001")
        self.assertFalse(self.ctx.store.q("SELECT key FROM meta WHERE key LIKE 'document_stage:%'"))

    def test_replaced_stage_path_is_visible_after_interruption(self):
        from agent.tools import fs
        name = ".agent-example.txt"
        self.e.write(name, "待交付")
        path = self.p(name)
        self.ctx.store.meta_set(fs._stage_key(path), fs._stage_identity(path, False))
        self.assertFalse(self.run_tool("list_dir")["items"])
        self.assertFalse(self.run_tool("search_files", query="待交付")["content_matches"])
        self.e.write("普通文件.txt", "员工文本")
        os.replace(self.p("普通文件.txt"), path)
        self.assertEqual([i["name"] for i in self.run_tool("list_dir")["items"]], [name])
        self.assertEqual(self.run_tool("search_files", query="员工文本")["content_matches"][0]["file"], name)
        self.assertEqual(self.e.read(name), "员工文本")

    def test_aborted_stage_does_not_hide_any_future_file(self):
        from agent.tools import fs
        def interrupted(_):
            raise RuntimeError("停止")
        with self.assertRaisesRegex(RuntimeError, "停止"):
            fs.save_document(self.ctx, self.p("未生成.txt"), interrupted, "")
        self.assertFalse(self.ctx.store.q("SELECT key FROM meta WHERE key LIKE 'document_stage:%'"))
        self.assertFalse(self.run_tool("list_dir")["items"])

    def test_write_read_edit_versions(self):
        r = self.run_tool("write_file", path="报告/q3.md", content="收入 100 万\n利润 10 万\n")
        self.assertEqual((r["version"], r["previous_saved_as"]), (1, None))
        self.assertEqual(REGISTRY["write_file"].risk_of(self.ctx, {"path": "报告/q3.md"}), "overwrite")
        self.assertEqual(REGISTRY["write_file"].risk_of(self.ctx, {"path": "报告/new.md"}), "create")
        r = self.run_tool("write_file", path="报告/q3.md", content="收入 120 万\n利润 10 万\n")
        self.assertEqual(r["version"], 2)
        self.assertTrue(r["previous_saved_as"].startswith(".agent/versions/"))
        self.assertTrue(os.path.isfile(self.p(r["previous_saved_as"])))
        self.assertEqual(self.run_tool("read_file", path="报告/q3.md")["text"], "收入 120 万\n利润 10 万\n")
        r = self.run_tool("edit_file", path="报告/q3.md", old="利润 10 万", new="利润 12 万")
        self.assertEqual(r["version"], 3)
        self.assertIn("利润 12 万", self.e.read("报告/q3.md"))
        with self.assertRaises(ToolError):
            self.run_tool("edit_file", path="报告/q3.md", old="不存在的话", new="x")
        self.run_tool("write_file", path="dup.txt", content="a a")
        with self.assertRaises(ToolError):
            self.run_tool("edit_file", path="dup.txt", old="a", new="b")
        arts = self.e.rt.store.q("SELECT path, version FROM artifacts ORDER BY created")
        self.assertEqual([a["version"] for a in arts if a["path"] == "报告/q3.md"], [1, 2, 3])
        self.assertTrue(self.e.events(self.sid, ("artifact",)))

    def test_read_segments_and_limits(self):
        self.e.write("long.txt", "字" * 12000)
        r = self.run_tool("read_file", path="long.txt", offset=5000, max_chars=3000)
        self.assertEqual((len(r["text"]), r["total_chars"], r["truncated"]), (3000, 12000, True))
        with self.assertRaises(ToolError):
            self.run_tool("read_file", path="没有.txt")
        with self.assertRaises(PathError):
            self.run_tool("read_file", path="../../etc/passwd")
        with self.assertRaises(PathError):
            self.run_tool("write_file", path=".agent/x.txt", content="x")

    def test_list_search_move_delete(self):
        self.e.write("a/一.txt", "订单号 SO-001 已发货", own=True)
        self.e.write("a/二.csv", "单号,金额\nSO-002,5\n")
        self.e.write(".agent/hidden.txt", "内部")
        r = self.run_tool("list_dir", path=".")
        self.assertEqual([i["name"] for i in r["items"]], ["a/"])
        r = self.run_tool("search_files", query="so-00")
        self.assertEqual(sorted(h["file"] for h in r["content_matches"]), ["a/一.txt", "a/二.csv"])
        self.assertEqual(self.run_tool("search_files", query="二", glob="*.csv")["name_matches"], ["a/二.csv"])
        self.run_tool("move_file", src="a/一.txt", dst="b/一.txt")
        self.assertTrue(os.path.isfile(self.p("b/一.txt")))
        with self.assertRaises(ToolError):
            self.run_tool("move_file", src="b/一.txt", dst="a/二.csv")
        r = self.run_tool("delete_file", path="b/一.txt")
        self.assertFalse(os.path.exists(self.p("b/一.txt")))
        self.assertTrue(os.path.isfile(self.p(r["recoverable_from"])))   # 删除是移进回收目录


class Office(ToolCase):
    def test_office_previous_versions_can_be_read_and_compared_but_not_overwritten(self):
        from pathlib import Path
        from agent import doctext
        for ver in ("第一版", "第二版"):
            word = self.run_tool("write_docx", path="项目/报告.docx", markdown="# 项目\n" + ver)
            excel = self.run_tool("write_xlsx", path="项目/明细.xlsx", sheets=[
                {"name": "记录", "rows": [["工号", "版本", "待算"], ["001", ver, "=1+2"]]}])
        paths = [v["previous_saved_as"] for v in (word, excel)]
        for old in paths:
            with self.subTest(old=old):
                self.assertIn("第一版", self.run_tool("read_file", path=old)["text"])
                self.assertIn("第一版", doctext.read(Path(self.p(old))).text)
                with self.assertRaises(PathError):
                    self.run_tool("write_file", path=old, content="改坏")
                self.assertEqual(doctext.read_extension(self.p(os.path.basename(old))), os.path.splitext(old)[1])
                self.assertEqual(doctext.split_view(old + "#图1"), (old, "pic", [1]))
                self.assertIsNone(doctext.split_view(os.path.basename(old) + "#图1")[1])
        diff = self.run_tool("excel_diff", path_a=paths[1], path_b="项目/明细.xlsx", output_path="对照.xlsx",
                             key_a=["工号"], key_b=["工号"])
        self.assertEqual((diff["matched_keys"], diff["diff_cells"], diff["unverified_cells"]), (1, 1, 2))
        self.assertEqual((diff["samples"][0]["a"], diff["samples"][0]["b"]), ("第一版", "第二版"))

    def _xlsx(self, rel, rows, sheet="Sheet1"):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = sheet
        for r in rows:
            ws.append(r)
        wb.save(self.p(rel))

    def test_excel_diff(self):
        import openpyxl
        self._xlsx("a.xlsx", [["单号", "金额", "客户"], ["0012", 100.004, "甲"], ["0013", 200, "乙"], ["0014", 50, "丙"],
                              ["0014", 51, "丙2"], ["0099", 10, "只在A"]], "台账")
        self._xlsx("b.xlsx", [["编号", "金额", "客户"], ["0012", "100", "甲"], ["0013", 210.5, "乙"], ["12", 1, "前导零不同"],
                              ["0014", "50.00", "丙"], ["0200", 5, "只在B"]], "系统")
        r = self.run_tool("excel_diff", path_a="a.xlsx", sheet_a="台账", path_b="b.xlsx", sheet_b="系统", key_a=["单号"], key_b=["编号"],
                          compare=[{"a": "金额", "b": "金额"}, {"a": "客户", "b": "客户"}], output_path="out/差异.xlsx")
        self.assertEqual((r["rows_a"], r["rows_b"]), (5, 5))
        self.assertEqual(r["matched_keys"], 3)            # 0012、0013、0014；"12" 和 "0012" 不算同一个
        self.assertEqual((r["only_in_a"], r["only_in_b"]), (1, 2))
        self.assertEqual((r["duplicate_keys_a"], r["duplicate_keys_b"]), (1, 0))
        self.assertEqual((r["keys_with_diff"], r["diff_cells"]), (1, 1))   # 100.004 对 100 在容差内
        self.assertEqual(r["samples"][0]["key"], "0013")
        self.assertEqual(r["samples"][0]["diff"], "-10.5")
        s = [x for x in r["sums"] if x["column"] == "金额"][0]
        self.assertEqual((s["sum_a"], s["sum_b"]), ("360.004", "366.50"))
        wb = openpyxl.load_workbook(self.p("out/差异.xlsx"))
        self.assertEqual(wb.sheetnames, ["汇总", "不一致", "仅表A有", "仅表B有", "重复键"])
        self.assertEqual(wb["不一致"].max_row, 2)
        self.assertEqual(sorted(str(c.value) for c in wb["仅表B有"]["B"][1:]), ["0200", "12"])
        with self.assertRaises(ToolError):
            self.run_tool("excel_diff", path_a="a.xlsx", sheet_a="台账", path_b="b.xlsx", sheet_b="系统", key_a=["没这列"], key_b=["编号"],
                          compare=[], output_path="o.xlsx")

    def test_inspect_and_read(self):
        self._xlsx("t.xlsx", [[None, None], ["姓名", "金额"], ["张三", 1.5], ["李四", 2]])
        r = self.run_tool("excel_inspect", path="t.xlsx")
        self.assertEqual(r["sheets"][0]["columns"], ["姓名", "金额"])
        self.assertEqual(r["sheets"][0]["rows"], 2)
        r = self.run_tool("excel_read", path="t.xlsx", sheet="Sheet1", start=2, limit=5)
        self.assertEqual(r["records"], [{"姓名": "李四", "金额": "2"}])

    def test_duplicate_and_blank_columns_keep_all_values(self):
        headers = ["编号", "金额", "金额", "", "金额（第3列）", None]
        values = ["A-1", "12", "15", "折扣", "17", "备注"]
        self._xlsx("重复.xlsx", [headers, values])
        preview = self.run_tool("excel_inspect", path="重复.xlsx")["sheets"][0]
        page = self.run_tool("excel_read", path="重复.xlsx", sheet="Sheet1")
        self.assertEqual(len(set(page["columns"])), len(values))
        self.assertTrue(all(page["columns"]))
        self.assertEqual(preview["columns"], page["columns"])
        self.assertEqual(preview["sample"], [values])
        self.assertEqual(list(page["records"][0].values()), values)
        self.assertEqual(page["original_columns"], [name or "" for name in headers])

    def test_large_sheet_slice_has_correct_next_record_and_empty_rows(self):
        self._xlsx("长.xlsx", [["ID"], [None], [" "]] + [[i] for i in range(1, 2504)])
        result = self.run_tool("excel_inspect", path="长.xlsx")["sheets"][0]
        self.assertEqual(result["rows"], 2503)
        self.assertEqual(result["sample"], [["1"], ["2"], ["3"]])
        self.assertEqual(result["next_start"], 4)
        page = self.run_tool("excel_read", path="长.xlsx", sheet="Sheet1", start=2498, limit=5)
        self.assertEqual(page["total_rows"], 2503)
        self.assertEqual(page["next_start"], 2503)
        self.assertEqual(page["records"][-1], {"ID": "2502"})
        tail = self.run_tool("excel_read", path="长.xlsx", sheet="Sheet1", start=2503)
        self.assertEqual(tail["records"], [{"ID": "2503"}])
        self.assertNotIn("next_start", tail)

    def test_inspect_closes_book_after_xml_error(self):
        from unittest.mock import MagicMock, patch
        book = MagicMock()
        sheet = MagicMock()
        sheet.iter_rows.side_effect = ValueError("cannot decode")
        book.worksheets = [sheet]
        # 保留真实的路径和版本检查，只在打开工作簿的位置模拟解析失败。
        self.e.write("f.xlsx", "测试替身")
        for tool, args in (("excel_inspect", {}), ("excel_read", {"sheet": "明细"})):
            book.reset_mock()
            book.sheetnames = ["明细"]
            book.__getitem__.return_value = sheet
            with self.subTest(tool=tool), patch("openpyxl.load_workbook", return_value=book) as load, \
                    self.assertRaisesRegex(ValueError, "cannot decode"):
                self.run_tool(tool, path="f.xlsx", **args)
            self.assertTrue(load.call_args.kwargs["read_only"])
            book.close.assert_called_once()

    def test_write_xlsx_formula(self):
        import openpyxl
        r = self.run_tool("write_xlsx", path="汇总.xlsx", sheets=[{"name": "合计", "rows": [["a", "b", "和"], [1, 2, "=A2+B2"]]}])
        self.assertEqual(r["cells"], 6)
        wb = openpyxl.load_workbook(self.p("汇总.xlsx"))
        self.assertEqual(wb["合计"]["C2"].value, "=A2+B2")
        self.assertTrue(wb["合计"]["A1"].font.bold)
        with self.assertRaises(ToolError):
            self.run_tool("write_xlsx", path="x.csv", sheets=[{"name": "a", "rows": []}])

    def test_write_docx(self):
        import docx
        md = "# 三季度汇报\n\n结论：**收入增长 20%**。\n\n- 第一点\n- 第二点\n1. 步骤一\n\n| 项目 | 金额 |\n|---|---|\n| 收入 | 120 |\n| 成本 | 80 |\n"
        r = self.run_tool("write_docx", path="汇报.docx", markdown=md)
        d = docx.Document(self.p("汇报.docx"))
        texts = [p.text for p in d.paragraphs]
        self.assertIn("三季度汇报", texts)
        self.assertIn("结论：收入增长 20%。", texts)
        bold = [run.text for p in d.paragraphs for run in p.runs if run.bold]
        self.assertIn("收入增长 20%", bold)
        self.assertEqual(len(d.tables), 1)
        self.assertEqual(d.tables[0].cell(2, 1).text, "80")
        self.assertEqual(r["version"], 1)

    def test_docx_emphasis_preserves_literal_stars(self):
        import docx
        md = ("*数据来源：台账。* **加粗**，*待确认*。\n"
              "A*B*C、4 * 2 * 1、*.pdf 和 *.txt、*未闭合\n"
              "|项目|结果|\n|---|---|\n|抽查|*已核对*|")
        self.run_tool("write_docx", path="说明.docx", markdown=md)
        doc = docx.Document(self.p("说明.docx"))
        p = doc.paragraphs[0]
        self.assertEqual(p.text, "数据来源：台账。 加粗，待确认。")
        self.assertEqual([run.text for run in p.runs if run.italic], ["数据来源：台账。", "待确认"])
        self.assertEqual([run.text for run in p.runs if run.bold], ["加粗"])
        self.assertEqual(doc.paragraphs[1].text, md.splitlines()[1])
        runs = doc.tables[0].cell(1, 1).paragraphs[0].runs
        self.assertEqual([run.text for run in runs if run.italic], ["已核对"])

    def test_docx_lists_do_not_number_across_headings_or_tables(self):
        import docx
        md = ("# 简报\n## 风险\n1. **甲**\n2. 乙\n## 建议\n1. 丙\n\n2. 丁\n"
              "|栏|值|\n|---|---|\n|A|1|\n4) 戊\n5) 己")
        self.run_tool("write_docx", path="建议.docx", markdown=md)
        book = docx.Document(self.p("建议.docx"))
        items = [p for p in book.paragraphs if p.style.name == "List Number"]
        self.assertEqual([p.text for p in items], list("甲乙丙丁戊己"))
        self.assertTrue(items[0].runs[0].bold)
        nums = book.part.numbering_part.element
        groups = []
        for p in items:
            props = p._p.pPr.numPr
            self.assertIsNotNone(props, "每列序号需要独立的 Word 编号定义")
            groups.append(props.numId.val)
        self.assertEqual(groups[::2], groups[1::2])
        self.assertEqual(len(set(groups)), 3)
        starts = [nums.num_having_numId(i).lvlOverride_lst[0].startOverride.val for i in groups[::2]]
        self.assertEqual(starts, [1, 1, 4])

    def test_write_pptx(self):
        import pptx
        self.run_tool("write_pptx", path="汇报.pptx", title="三季度经营", subtitle="管理层会议",
                      slides=[{"title": "收入增长 20%", "bullets": ["新客户贡献一半", "老客户复购稳定"], "notes": "先讲结论"},
                              {"title": "下季度重点", "bullets": ["控制成本"]}])
        prs = pptx.Presentation(self.p("汇报.pptx"))
        alltext = " ".join(sh.text_frame.text for s in prs.slides for sh in s.shapes if sh.has_text_frame)
        for t in ("三季度经营", "收入增长 20%", "新客户贡献一半", "控制成本"):
            self.assertIn(t, alltext)
        self.assertGreaterEqual(len(prs.slides), 3)


class KB(ToolCase):
    """kb_search 的结果改成了规格 3.1 的样子（给模型的文字 + payload 里的 hits），断言随之改写；考的事情不变。"""

    def test_add_and_search(self):
        self.assertIn("资料库是空的", self.run_tool("kb_search", query="任何"))
        self.e.write("资料/售后手册.txt", "设备出现错误码 E-1023 时，先断电重启再联系售后。\n型号 XR-7700 的保修期是两年，电池保修一年。\n")
        self.e.write("资料/财务制度.md", "差旅报销需要发票原件，三十天内提交。超过标准的部分由个人承担。\n")
        r = self.run_tool("kb_add", path="资料")
        self.assertEqual(r["indexed"], 2)
        hit = self.run_tool("kb_search", query="保修期多长").extra["hits"]
        self.assertTrue(hit and hit[0]["path"].endswith("/售后手册.txt"))
        self.assertIn("保修期", hit[0]["text"])
        short = self.run_tool("kb_search", query="报销").extra["hits"]          # 两个字的短词
        self.assertEqual([h["title"] for h in short], ["财务制度.md"])
        self.assertEqual(self.run_tool("kb_search", query="xr").extra["hits"][0]["title"], "售后手册.txt")   # 不区分大小写
        for q in ("E-1023", "XR-7700"):                                  # 错误码、型号
            h = self.run_tool("kb_search", query=q).extra["hits"]
            self.assertTrue(h, q)
            self.assertIn(q, h[0]["text"])
        none = self.run_tool("kb_search", query="火星基地")
        self.assertEqual(none.extra["hits"], [])
        self.assertIn("没有找到", none)
        self.assertIn("不要编造", none)
        # 重新导入同一个文件不会重复
        self.run_tool("kb_add", path="资料/售后手册.txt")
        self.assertEqual(self.e.rt.store.one("SELECT COUNT(*) AS n FROM kb_docs")["n"], 2)


class Compute(ToolCase):
    def test_run_python(self):
        self.e.write("数据.csv", "金额\n1\n2\n3\n")
        r = self.run_tool("run_python", code="import csv\nrows=list(csv.DictReader(open('数据.csv',encoding='utf-8')))\nprint(sum(int(x['金额']) for x in rows))")
        self.assertEqual((r["exit_code"], r["stdout"].strip()), (0, "6"))
        r = self.run_tool("run_python", code="raise SystemExit('出错了')")
        self.assertEqual(r["exit_code"], 1)
        self.assertIn("出错了", r["stderr"])
        self.assertEqual(REGISTRY["run_python"].risk, "exec")


class Misc(ToolCase):
    def test_todo_memory_skill(self):
        r = self.run_tool("todo_write", items=[{"text": "看表", "status": "done"}, {"text": "对账", "status": "doing"}])
        self.assertIn("[x] 看表", r)
        self.assertEqual(self.e.rt.store.session(self.sid)["meta"]["todo"][1]["text"], "对账")
        self.assertEqual(self.e.events(self.sid, ("todo",))[0]["payload"]["items"][0]["status"], "done")
        self.run_tool("memory", action="add", target="workspace", content="汇报用万元为单位")
        self.run_tool("memory", action="add", target="user", content="我是财务总监")
        rows = self.e.rt.store.q("SELECT text, workspace_id FROM memories ORDER BY created")
        self.assertEqual([(r["text"], r["workspace_id"] is None) for r in rows], [("汇报用万元为单位", False), ("我是财务总监", True)])
        with self.assertRaises(ToolError):
            self.run_tool("skill_load", name="没有的技能")

    def test_web_fetch_follows_web_switch(self):
        """版本 29：读网页和联网搜索跟着同一个"允许联网"开关（默认开），不再要文件夹的网络设成开放。"""
        from agent.tools import available
        names = [t.name for t in available(self.ctx)]
        self.assertIn("web_fetch", names)
        self.assertIn("read_file", names)
        self.ctx.cfg.update({"web": {"enabled": False}})
        names = [t.name for t in available(self.ctx)]
        self.assertNotIn("web_fetch", names)
        self.assertNotIn("web_search", names)


if __name__ == "__main__":
    unittest.main()
