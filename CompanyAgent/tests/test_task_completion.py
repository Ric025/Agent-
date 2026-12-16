"""交付验收独立于模型对完成度的自评。"""
import os
import unittest
from helpers import Case, HAS_LG, LG_SKIP, wait_until
from agent.llm import MockLLM
from agent import completion


class OutputNames(unittest.TestCase):
    def test_new_office_pair_uses_matching_values_without_retrying_other_files(self):
        task = "按文件名逐行列出交接编号的原值，另存为新文件《交接单.docx》和《复核表.xlsx》。"
        hint = completion.delivery_hint(task)
        self.assertIn("Word 和 Excel", hint)
        self.assertIn("只修正未写入的那份", hint)
        for text in (task + "保留标签。", task.replace("新文件", "文件"),
                     task.replace("和《复核表.xlsx》", ""), "保留前导零，问一下编号，不用写文件。"):
            self.assertNotIn("只修正未写入的那份", completion.delivery_hint(text))

    def test_paged_receipts_require_current_version_and_allowed_tools(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from agent import visualnotes as notes
        path = "合成.xlsx"
        inspected = {"path": path, "sheets": [{"name": "登记", "rows": 2,
                     "columns": ["状态", "备注"], "sample": [["已办", "CODE 01 0001"], ["已办", "CODE 02 8100"]]}]}
        def row(seq, tool, data, **kw):
            return dict(dict(seq=seq, tool=tool, data=data, action_id=str(seq), success=True,
                             source_version="now", source_local=True, truncated=False), **kw)
        def check(events, deny=""):
            store = SimpleNamespace(tool_setting=lambda name: "deny" if name == deny else "auto")
            def contents(_store, seqs):
                import json
                return ((r["seq"], json.dumps(r["data"])) for r in events if r["seq"] in seqs)
            with patch.object(notes.readledger, "reads", return_value=events), \
                    patch.object(notes.readledger, "contents", side_effect=contents):
                return notes._workbook_identifiers(store, "s", 1, 99, {path}, {"code"}, 2)
        expected = {path: ["0001", "8100"]}
        single = row(12, "excel_inspect", inspected)
        self.assertEqual(check([single]), expected)
        self.assertEqual(check([single], "excel_inspect"), {})
        for invalid in (dict(single, source_local=False), dict(single, action_id=None), dict(single, success=False),
                        dict(single, source_version=""), dict(single, truncated=True)):
            self.assertEqual(check([invalid]), {})
        def part(start):
            return row(start + 3, "excel_read", dict(path=path, sheet="登记", sheet_names=["登记"],
                       total_rows=2, columns=["备注"], start=start,
                       records=[{"备注": "CODE 01 0001" if start == 1 else "CODE 02 8100"}]))
        a, b = part(1), part(2)
        self.assertEqual(check([b,a]), expected)
        self.assertEqual(check([b,dict(a,source_version="old")]), {})
        self.assertEqual(check([b,a],"excel_read"), {})
        self.assertEqual(check([b,dict(a,action_id=None)]), {})
        self.assertEqual(check([b,dict(a,source_local=False)]), {})
        self.assertEqual(check([b,dict(a,success=False)]), {})
        self.assertEqual(check([b, dict(a, truncated=True)]), {})
        clipped = dict(a, truncated=True, data=dict(a["data"], truncated=True, next_start=2))
        self.assertEqual(check([b, clipped]), expected)
        self.assertEqual(check([b, dict(clipped, data=dict(clipped["data"], next_start=4))]), {})


    def test_paged_identifiers_require_consistent_complete_evidence(self):
        from agent.visualnotes import _paged_identifiers
        a = dict(sheet="乙", sheet_names=["乙","甲"], columns=["摘要"], start=1, total_rows=3,
                 records=[{"摘要":"CODE 01 0007"}, {"摘要":"CODE 02 4010"}], truncated=True, next_start=3)
        b = dict(a, start=2, records=[{"摘要":"CODE 02 4010"}, {"摘要":"CODE 03 4010"}], truncated=False)
        c = dict(sheet="甲", sheet_names=["乙","甲"], columns=["材料"], start=1, total_rows=1,
                 records=[{"材料":"CODE 04 8551"}])
        def ids(*parts):
            return _paged_identifiers(parts, {"code"}, 4)
        self.assertEqual(ids(c,b,a,b), ["0007","4010","4010","8551"])
        conflict = dict(b, records=[{"摘要":""}, {"摘要":"CODE 03 4010"}])
        for trials in [(a,b), (a,c), (b,c), (a,conflict,c), (conflict,a,c), (a,b,dict(c,note="缓存值")),
                       (a,b,dict(c,total_rows=2)), (a,dict(b,columns=["编号"]),c),
                       (a,dict(b,sheet_names=["甲","乙"]),c), (a,dict(b,row_fragment="不完整"),c),
                       (a,b,dict(c,records=[{"材料":"已作废 CODE 04 8551"}])),
                       (a,b,dict(c,records=[{"材料":"CODE 02 8551"}])),
                       (a,dict(b,records=[{"摘要":"CODE 02 4011"}, {"摘要":"CODE 03 4010"}]),c)]:
            with self.subTest(parts=trials):
                self.assertIsNone(ids(*trials))


    def test_numbered_delivery_rejects_ambiguous_evidence_for_preflight(self):
        from agent import visualnotes as vn
        words = "〔页眉〕批次 CODE 01 0019\n| A08 | CODE 02 0038 |"
        def identify(text):
            return vn._indexed_office_list("甲.docx",text,{"code","编号"},["0019","0038"])
        self.assertTrue(identify(words))
        for sample in ("已作废\n"+words, words+"\n金额 7788", words+"\n可能还有编号",
                       words.replace("02","01"), words.replace("02","03"), words.replace("CODE 02","编号 02"),
                       words.replace("0019","编号 9001"),words.replace("A08","示例")):
            self.assertFalse(identify(sample), sample)
        for plain in ("甲.txt A-1111 0038\n乙.txt A-1112 3333", "甲.txt 0019\n乙.txt 0018",
                      "姓名 1111 2222\n应收 1000 2000", "甲.txt 1111 1234 元\n乙.txt 2111 1357 元"):
            self.assertIsNone(vn._word_value_rows(plain))


    def test_incomplete_or_ambiguous_excel_samples_are_not_identifier_proof(self):
        from agent.visualnotes import _inspected_values
        def values(sheet, **extra):
            return _inspected_values({"sheets":[sheet], **extra}, {"code"}, 2)
        sheet = {"name":"行政", "columns":["CODE 01 0016"], "sample":[["CODE 02 0016"]], "rows":1}
        self.assertEqual(values(sheet), ["0016", "0016"])
        for change in ({"next_start":2}, {"rows":9}, {"original_columns":[""]}, {"name":"示例"},
                       {"columns":["CODE 01 ID-0016"]}, {"sample":[["CODE 02 0016","费用"]]},
                       {"sample":[["CODE 01 1020"]]}, {"sample":[["编号 02 0016"]]},
                       {"sample":[["说明 CODE 02 8888"]]}, {"sample":[[1004]]}):
            with self.subTest(change=change):
                self.assertIsNone(values({**sheet, **change}))
        self.assertIsNone(values(sheet, note="仅有缓存"))
        self.assertIsNone(values(sheet, truncated=True))


    def test_delivery_names_with_called_require_the_quoted_paths(self):
        for link in ("叫", "名叫", "叫作"):
            t = f"另存两份新文件，一份 Word {link}“甲.docx”，另一份 Excel {link}「月 报.xlsx」。"
            self.assertEqual(completion._targets(t), (["甲.docx", "月 报.xlsx"], []), t)
            self.assertEqual(completion._targets(t.replace("甲.docx", "甲.xlsx")), (["月 报.xlsx"], []))
        self.assertEqual(completion._targets("一份 Word 叫“甲.docx”，另一份 Excel 叫“月报.xlsx”。"), ([], []))

    def test_compound_output_names_are_not_inputs_or_free_text(self):
        for prompt, targets in (
            ("另存两份新文件，一份 Word 交接单.docx，每行包括文件名，另一份 Excel 复核表.xlsx，保留原件。", ([], ["Word", "Excel"])),
            ("另存两份新文件，一份 Word 生成明细.docx，另一份 Excel 保存回执.xlsx。", ([], ["Word", "Excel"])),
            ("请生成 Word 保存报表.docx。", ([], ["Word"])),
            ("另存两份新文件，Word 文档的文件名必须是“交接单.docx”，输出所有编号。Excel 文件名必须是“复核表.xlsx”，单工作表。", (["交接单.docx", "复核表.xlsx"], [])),
            ("导出两份文件，一份为 Word 文档《目录/总 汇.docx》，另一份为 Excel “每日清单.xlsx”。", (["目录/总 汇.docx", "每日清单.xlsx"], [])),
            ("不用另存两份新文件，一份 Word 交接单.docx，另一份 Excel 复核表.xlsx。", ([], [])),
            ("举例说明如何另存两份新文件，一份 Word 交接单.docx，另一份 Excel 复核表.xlsx。", ([], [])),
            ("核对两份新文件，一份 Word 交接单.docx，另一份 Excel 复核表.xlsx。", ([], [])),
            ("另存两份文件，保留一份 Word 原件.docx 和 Excel 旧表.xlsx。", ([], [])),
            ("保存以下两份文件，一份 Word 报告的摘要，另一份 Excel 公式的说明。", ([], [])),
            ("生成两份文件，一份 Word 报告.docx 的摘要，另一份 Excel 明细.xlsx 的说明。", ([], [])),
            ("另存两份新文件，第一份内容请参照 Word 原文.docx，第二份参照 Excel 源表.xlsx。", ([], [])),
            ("另存两份文件，一份 Word 交接单.docx。不要生成 Excel 文件名为“旧表.xlsx”。", ([], ["Word"])),
            ("把文字写在聊天里。Word 文件名必须是“范例.docx”。", ([], [])),
            ("生成两份新文件，分别为“数据.xlsx”和“文档.docx”。", (["数据.xlsx", "文档.docx"], [])),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(completion._targets(prompt), targets)


    def test_a_verb_in_a_filename_is_not_another_output(self):
        for prompt, paths in (
            ("另存“第一份，导出表.xlsx”。", ["第一份，导出表.xlsx"]),
            ("生成「是否核准，合并统计.xlsx」并且导出结论.docx。", ["是否核准，合并统计.xlsx", "结论.docx"]),
            ("用 Word 生成报告.docx。", ["报告.docx"]),
            ("核对本期费用，另存为另存表.xlsx。", ["另存表.xlsx"]),
            ("生成“生成明细.docx”。", ["生成明细.docx"]),
            ("生成“导出文件.xlsx”和“保存回执.docx”。", ["导出文件.xlsx", "保存回执.docx"]),
            ("生成“对账 另存报表.xlsx”后另存交付.pdf。", ["对账 另存报表.xlsx", "交付.pdf"]),
            ("把导出明细.xlsx作为来源生成核对表.xlsx", ["核对表.xlsx"]),
            ("请检查“保存表.xlsx”", []),
            ("创建一份“新建文件.xlsx”。", ["新建文件.xlsx"]),
            ("另存为“另存表.xlsx” 同时生成 预算.xlsx。", ["另存表.xlsx", "预算.xlsx"]),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(completion._targets(prompt), (paths, []))

    def test_format_hint_is_limited_to_unquoted_typed_outputs(self):
        from agent import context
        text = "请另存两份新文件，一份 Word 项目简报.docx，每行列一个项目，另一份 Excel 查询表.xlsx。"
        cases = (text.replace("一份 Word", "一份“Word").replace("简报.docx", "简报.docx”"),
                 text.replace("一份 Word", "一份 Word 文件名为"),
                 text.replace("请另存", "不要另存"), text.replace("请另存", "如何另存"),
                 text.replace("请另存", "核对"), text.replace("查询表.xlsx", "目录/查询表.xlsx"),
                 text.replace("查询表.xlsx", "查询表.xlsx 的摘要"),
                 text.replace("项目简报.docx", "需要 保留空格.docx"),
                 "只看材料。" + "附件名为" + text[1:].replace("另存两份新文件", "两份文件"))
        original = {"text": text, "files": ["输入.pdf"]}
        shown = context.user_text(original)
        self.assertIn("文件名提示", shown)
        self.assertIn("Word 的 path 建议填“项目简报.docx”", shown)
        self.assertIn("Excel 的 path 建议填“查询表.xlsx”", shown)
        self.assertEqual(original, {"text": text, "files": ["输入.pdf"]})
        self.assertEqual(completion._targets(text), ([], ["Word", "Excel"]))
        for disabled in cases:
            with self.subTest(prompt=disabled):
                self.assertNotIn("文件名提示", context.user_text({"text": disabled, "files": [text]}))

    def test_word_layout_hint_for_sequential_source_names(self):
        plain = "按文件名顺序逐行列出完整文件名和四个交接码 CODE，保留原值。请另存为新文件《交接单.docx》和《复核表.xlsx》。"
        self.assertIn("同一行", completion.delivery_hint(plain))
        for task in ("逐行列出文件名。每个编号另起一行。请另存为《交接单.docx》。",
                     "逐行列出文件名和编号，但 Word 用多行。请另存为《交接单.docx》。",
                     "不要逐行列出文件名和编号。请另存为《交接单.docx》。",
                     "逐行列出文件名和编号，只在表格内处理。请另存为《交接单.docx》。"):
            self.assertNotIn("同一行", completion.delivery_hint(task))

    def test_identifier_guidance_requires_a_matching_output_request(self):
        from agent import context
        def hint(prompt):
            return context.user_text({"text": prompt, "files": ["核对.pdf"]})
        self.assertIn("前导零", hint("按原值把工号抄入明细，另存为“结果.xlsx”。"))
        self.assertIn("前导零", hint("保留原值，表头有编号。另存两份文件，一份 Word 简报.docx，另一份 Excel 表.xlsx。"))
        for request in ("查看 工号.xlsx 中的原值。", "请提取工号原值并写入原始.txt。",
                        "请新建报表.xlsx，编号按标签和原值一起抄。", "如何另存为报表.xlsx，工号保留原值？",
                        "新建一份名册.xlsx，核对工号。", "只给计划。按原值保留工号，导出名册.xlsx。"):
            self.assertNotIn("前导零", hint(request))

    def test_only_explicit_word_rows_receive_layout_hint(self):
        from agent import context
        text = "逐份核对材料，每份一行，文件名后列全部编号。请生成明细.docx。"
        hint = context.user_text({"text": text, "files": ["甲.xlsx", "乙.pdf"]})
        self.assertIn("同一行", hint[len(text):])
        self.assertEqual(context.user_text({"text": text}), text)
        for task in ("每份一行，带文件名。生成明细.xlsx。", "请生成明细.docx，每份分两段写文件名与内容。",
                     "每份一行含文件名。只给计划，先不生成明细.docx。", "读取每份一行的 Word 文件，按文件名排序。",
                     "表格中每份一行列文件名。另存为报告.docx，Word 里不要求一行。"):
            with self.subTest(task=task):
                self.assertNotIn("同一行", completion.delivery_hint(task))

    def test_new_file_phrase_and_named_conversion_targets(self):
        for prompt, paths in (
            ("写入新文件写在读取之后.txt，再读回它。", ["写在读取之后.txt"]),
            ("重算到新文件 复核.xlsx。", ["复核.xlsx"]),
            ("请将原始.docx 转成新的交接.pdf", ["交接.pdf"]),
            ("把明细.xlsx转换为「按月 归档.ods」", ["按月 归档.ods"]),
            ("创建新文件1.txt 和 新文件2.txt", ["新文件1.txt", "新文件2.txt"]),
            ("写入新文件.txt", ["新文件.txt"]),
            ("写入“新文件清单.txt”", ["新文件清单.txt"]),
            ("保存为新文件夹/简报.pdf", ["新文件夹/简报.pdf"]),
            ("把结果写入文件夹/新文件1.md", ["文件夹/新文件1.md"]),
            ("如何把原件.xlsx 转为新的数据.ods？", []),
            ("禁止把记录.docx转成归档.pdf。", []),
            ("把文字转换为 CSV 字符串。", []),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(completion._targets(prompt), (paths, []))

    def test_open_document_containers_cannot_be_plain_text(self):
        import tempfile
        from pathlib import Path
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            for ext, kind in (("odt","text"), ("ods","spreadsheet"), ("odp","presentation")):
                path = Path(tmp)/("交付." + ext)
                path.write_text("这是纯文本", encoding="utf-8")
                self.assertFalse(completion._valid_container(path))
                with zipfile.ZipFile(path, "w") as z:
                    z.writestr("mimetype", "application/vnd.oasis.opendocument." + kind)
                    z.writestr("content.xml", "<doc/>")
                self.assertTrue(completion._valid_container(path))

    def test_explicit_slide_cap_includes_cover_only_for_output(self):
        for prompt, limit in (
            ("把 季度数据.md 做成 5 页以内的 PPT，存到 简报/季度分析.pptx。", 5),
            ("做一份汇报 PPT，含封面最多 4 页。", 4),
            ("生成演示文稿，页数不超过十页", 10),
            ("请制作不超过五页的幻灯片", 5),
            ("制作 PPT，最多十二页，含封面和结尾。", 12),
            ("做个二十五页以内的 PPT。", 25),
            ("Create a presentation with at most 6 slides.", 6),
            ("请总结这份 5 页以内的 PPT。", None),
            ("把这份 PPT 的前 3 页导出为 PDF，最多 2 页。", None),
            ("从 5 页以内的 PPT 提取文字，生成简报.docx。", None),
            ("做个 PPT，正文最多 5 页，不含封面。", None),
            ("做个 PPT，最多 4 页。另一份 PPT 最多 7 页。", None),
            ("只列计划，生成 5 页以内的 PPT。", None),
            ("帮我做 5 页以内的 PPT 大纲，先只给文字。", None),
            ("请勿制作 5 页以内的 PPT。", None),
            ("如何制作 4 页以内的 PPT？", None),
            ("新建一份 PPT，再补一张图表页。", None),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(completion.slide_limit(prompt), limit)

    def test_numbered_delivery_names_are_separate_from_inputs_and_instructions(self):
        for prompt, paths in (
            ("核对《原始.xlsx》后，在工作区新建以下两份成品，原件不动。\n一、核对后.xlsx。逐行写出。\n"
             "二、交接报告.docx。列出原始.xlsx 的名称。\n请在回复中注明合计。", ["核对后.xlsx", "交接报告.docx"]),
            ("新建下面的文件：\n1. 可交付.xlsx\n2. 《交接 报告.docx》", ["可交付.xlsx", "交接 报告.docx"]),
            ("生成两份成品，分别为“数据.xlsx”和“文档.docx”。", ["数据.xlsx", "文档.docx"]),
            ("新建以下文件:结果.xlsx 和 简报.docx", ["结果.xlsx", "简报.docx"]),
            ("生成文件:核对.xlsx", ["核对.xlsx"]),
            ("生成以下文件，原件甲.xlsx不动。\n1. 副本.xlsx", ["副本.xlsx"]),
            ("生成文件，清单.xlsx 是原件。", []),
            ("生成两份成品，原件.xlsx 不要覆盖。\n1. 交接.md\n2. 汇报.md", ["交接.md", "汇报.md"]),
            ("新建以下文件：\n- x.md\n- y.md\n\n输入附件\n- z.md", ["x.md", "y.md"]),
            ("Create the following files:\n1) scores.csv\n2) summary.md", ["scores.csv", "summary.md"]),
            ("请生成以下文件的摘要：\n一、甲.xlsx\n二、乙.md", []),
            ("请不要新建以下两份成品：\n1. 原件.docx\n2. 清单.xlsx", []),
            ("如何新建以下文件？\n1) 产出.pdf\n2) 清单.xlsx", []),
            ("请分析以下资料，分别为“图.png”和“说明.docx”。", []),
            ("新建以下两个文件：\n1. 参照 A.xlsx 的内容\n2. 禁止覆盖 B.docx", []),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(completion._targets(prompt)[0], paths)
        self.assertEqual(completion._targets("请生成 Excel 明细和 Word 简报。")[1], ["Excel", "Word"])

    def test_saving_an_open_application_does_not_require_a_new_file(self):
        for text in ("保存 Excel", "保存 Word", "Save PowerPoint"):
            self.assertEqual(completion._targets(text), ([], []))
        self.assertEqual(completion._targets("保存为 Excel")[1], ["Excel"])
        self.assertEqual(completion._targets("保存 Excel 文件")[1], ["Excel"])

    def test_multiple_names_and_input_are_separate(self):
        for prompt, paths in [
            ("根据原始.xlsx 创建 A.md 和 B.md", ["A.md", "B.md"]),
            ("新建文件1.md、文件2.md 和 子目录/文件3.txt", ["文件1.md", "文件2.md", "子目录/文件3.txt"]),
            ("请生成一份名为“第 1 周.xlsx”的文件，另存为《存档 文件.xlsx》。", ["第 1 周.xlsx", "存档 文件.xlsx"]),
            ("请把汇总保存到 ./结果/总表.xlsx。", ["结果/总表.xlsx"]),
            ("生成 交接.xlsx 的摘要", []),
            ("生成合同.docx的副本", []),
            ("如何新建文件？不要写入数据.xls", []),
            ("禁止创建报告.md，别生成文件。", []),
            ("怎么写入 data.csv?", []),
            ("不要改原件，生成一个副本.xlsx。", ["副本.xlsx"]),
        ]:
            with self.subTest(prompt=prompt):
                self.assertEqual(completion._targets(prompt)[0], paths)


def tool(name, **args):
    return {"tool_calls": [(name, args)]}


def reply(text="交接清单已全部完成。"):
    return {"content": text}


class Completion(Case):
    lg = False

    def make(self, script):
        return (self.lg_env if self.lg else self.env)(script, mode="full")

    def plan(self, done=False):
        if self.lg:
            return tool("write_todos", todos=[{"content": "整理交接清单", "status": "completed" if done else "pending"}])
        return tool("todo_write", items=[{"text": "整理交接清单", "status": "done" if done else "pending"}])

    def run_task(self, e, prompt):
        sid = e.start(prompt)
        self.assertTrue(e.rt.wait_idle(sid, 25))
        return sid

    def test_denied_rewrite_cannot_loop_by_toggling_an_open_plan(self):
        from unittest.mock import patch
        def gate(ctx, action, args, risk, cid):
            if action.name == "write_docx" and args["markdown"] == "改写":
                return {"decision":"deny", "hook":"试验", "text":"禁止再次写入。"}
        doing = (tool("write_todos", todos=[{"content":"整理交接清单","status":"in_progress"}]) if self.lg else
                 tool("todo_write", items=[{"text":"整理交接清单","status":"doing"}]))
        blocked = tool("write_docx", path="交接单.docx", markdown="改写")
        script = [self.plan(), tool("read_file", path="资料.txt"), tool("write_docx", path="交接单.docx", markdown="原值"),
                  blocked, blocked, doing, blocked, self.plan(), blocked, doing, blocked, self.plan(), reply("尚未完成。")]
        e = self.make(script)
        sid = e.new_session()
        e.write("资料.txt", "原值")
        with patch("agent.hooks.pre_tool", side_effect=gate):
            e.rt.send_message(sid, "逐份读取附件全文，另存为新文件《交接单.docx》。", files=["资料.txt"])
            self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual([t["payload"]["reason"] for t in e.events(sid, ("model_retry",))],
                         ["saved_before_denial", "completion_blocked"])
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(len(e.events(sid, ("todo",))), 2)
        self.assertEqual(len(e.mock.calls), 7)

    def test_todo_updates_do_not_clear_consecutive_tool_failures(self):
        from unittest.mock import patch
        rejected = {"decision": "deny", "hook": "验收", "text": "不允许此次写入。"}
        def gate(ctx, action, *args):
            return rejected if action.name == "write_docx" else None
        for different in (False, True):
            with self.subTest(different=different):
                bad = tool("write_docx", path="记录.docx", markdown="甲")
                next_try = tool("write_docx", path="记录.docx", markdown="乙") if different else bad
                script = [bad, self.plan(), next_try, self.plan(), bad, reply("未创建文件。")]
                e = (self.lg_env if self.lg else self.env)(script, mode="auto", budgets={"max_failures": 2})
                with patch("agent.hooks.pre_tool", side_effect=gate):
                    sid = self.run_task(e, "试着整理记录，受限就说明。")
                self.assertEqual(e.status(sid), "paused")
                self.assertEqual(e.rt.store.session(sid)["meta"]["reason"], "连续失败")
                self.assertEqual([r["code"] for r in e.results(sid)], ["hook_denied", "ok", "hook_denied"])
                self.assertFalse(e.events(sid, ("artifact",)))

    def test_successful_work_resets_the_failure_counter_after_a_plan(self):
        bad = tool("read_file", path="不存在.txt")
        e = (self.lg_env if self.lg else self.env)(
            [bad, self.plan(), tool("list_dir", path="."), bad, self.plan(True), reply("未找到文件。")],
            mode="auto", budgets={"max_failures": 2})
        sid = self.run_task(e, "找找笔记，找不到就告诉我。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([r["ok"] for r in e.results(sid)], [False, True, True, False, True])

    def test_denied_rewrite_of_delivered_files_goes_to_plan_review(self):
        from unittest.mock import patch
        from pathlib import Path
        import json
        todo = "write_todos" if self.lg else "todo_write"
        for situation in ("retry", "stale", "different", "missing", "stubborn"):
            with self.subTest(situation=situation):
                proposed = []
                def gate(ctx, action, args, risk, cid):
                    if action.name == "write_docx" and args["markdown"] != "原值":
                        proposed.append(cid)
                        return {"decision": "deny", "hook": "试验", "text": "本次只准新建。"}
                word = tool("write_docx", path="交接单.docx", markdown="原值")
                blocked = tool("write_docx", path="交接单.docx", markdown="另一个写法")
                book = tool("write_xlsx", path="复核表.xlsx", sheets=[{"name":"表","rows":[["状态"],["已交接"]]}])
                replies = [self.plan(), tool("read_file", path="资料.txt"), word, blocked]
                if situation != "missing":
                    replies.append(book)
                attempts = []
                def next_step(messages, tools):
                    if situation == "stale":
                        Path(e.root, "复核表.xlsx").write_bytes(b"externally changed")
                    return tool("write_docx", path="交接单.docx", markdown="第三个写法") if situation == "different" else blocked
                def review(messages, tools):
                    names = [t["function"]["name"] for t in tools or []]
                    attempts.append(names)
                    if situation == "stubborn":
                        return blocked
                    if names == [todo]:
                        self.assertIn("整理交接清单", json.dumps(messages[-1], ensure_ascii=False))
                        return self.plan(True)
                    return reply("已生成交接单.docx 和复核表.xlsx。" if situation == "retry" else "未完成改写。")
                e = (self.lg_env if self.lg else self.env)(replies + [next_step] + [review]*5, mode="auto")
                e.write("资料.txt", "原值")
                sid = e.new_session()
                with patch("agent.hooks.pre_tool", side_effect=gate):
                    e.rt.send_message(sid, "逐份读取所选材料。另存为新文件《交接单.docx》和《复核表.xlsx》。不要改原件。",
                                      files=["资料.txt"])
                    self.assertTrue(e.rt.wait_idle(sid, 18))
                reasons = [r["payload"]["reason"] for r in e.events(sid, ("model_retry",))]
                if situation in ("retry", "stubborn"):
                    self.assertIn("saved_before_denial", reasons)
                    self.assertEqual(attempts[0], [todo])
                    self.assertEqual(len(set(proposed)), 1)
                    if situation == "retry":
                        self.assertEqual(e.status(sid), "done")
                        self.assertEqual(attempts[-1], [])
                    else:
                        self.assertEqual(e.status(sid), "paused")
                        self.assertEqual(len(e.events(sid, ("todo",))), 1)
                else:
                    self.assertNotIn("saved_before_denial", reasons)
                    self.assertEqual(len(set(proposed)), 2)
                self.assertEqual(len(e.events(sid, ("artifact",))), 1 if situation == "missing" else 2)
                self.assertEqual(Path(e.root, "资料.txt").read_text(encoding="utf-8"), "原值")
                from docx import Document
                self.assertEqual(Document(os.path.join(e.root, "交接单.docx")).paragraphs[0].text, "原值")


    def test_unchanged_after_rejected_overwrite_does_not_strand_a_truthful_reply(self):
        for answer, status in (("此次未覆盖，保留旧版本。", "done"),
                               ("没有替换原文件，已保留原件。", "done"),
                               ("如果未覆盖，则保留旧版本。", "paused"),
                               ("此次未覆盖，保留旧版本。已全部完成。", "paused"),
                               ("此次未覆盖，保留旧版本。另存了副本。", "paused"),
                               ("已经替换完成。", "paused")):
            with self.subTest(answer=answer):
                e = self.make([tool("write_file",path="核验.json",content="[]"),reply(answer)])
                e.write("核验.json", "旧内容")
                sid = e.start("请将结果写入核验.json。")
                self.assertTrue(e.wait_status(sid,"waiting_approval"))
                pending, = e.rt.store.actions(sid,states=("awaiting",))
                e.rt.decide(pending["id"],False)
                self.assertTrue(e.rt.wait_idle(sid,10))
                self.assertEqual(e.status(sid),status)
                self.assertEqual(e.read("核验.json"),"旧内容")
                self.assertEqual(len(e.events(sid, ("approval_requested",))), 1)
                if status == "done":
                    final=e.events(sid,("assistant_message",))[-1]["payload"]
                    self.assertEqual(final["content"],answer)
                    self.assertIn("核验.json",final["goal_warning"])


    def test_latest_spreadsheet_version_wins_over_older_plain_text(self):
        from pathlib import Path
        from openpyxl import Workbook, load_workbook
        prompt = ("请逐份核对所有材料全文，按文件名排序，每份一行，按原文顺序列出全部编号（CODE），"
                  "保留原值。生成清单.xlsx，表头为文件名、编号1、编号2。")
        files = ["甲.txt", "乙.xlsx"]
        expected = [["文件名","编号1","编号2"],["乙.xlsx","0022","1133"],["甲.txt","7120","8002"]]
        e = self.make([])
        e.cfg.update({"subagents":{"auto_split":False}})
        e.write(files[0], "CODE 01 7120\nCODE 02 8002")
        def replace(first):
            book=Workbook()
            book.active.append(["CODE 01 " + first, "CODE 02 1133"])
            book.save(Path(e.root, files[1]))
            book.close()
        replace("099999")
        def revised(*args, **kwargs):
            replace("0022")
            return tool("excel_inspect", path=files[1])
        e.mock.script.extend([tool("read_file",path=files[0]),tool("read_file",path=files[1]),revised,
                              tool("write_xlsx",path="清单.xlsx",sheets=[{"name":"复核","rows":expected}]),
                              reply("已生成清单.xlsx。")])
        sid=e.new_session()
        e.rt.submit(sid,prompt,files=files)
        self.assertTrue(e.rt.wait_idle(sid,12))
        writes=[x for x in e.results(sid) if x["tool"]=="write_xlsx"]
        self.assertEqual([x["ok"]for x in writes], [True], writes)
        saved=load_workbook(Path(e.root,"清单.xlsx"),read_only=True)
        try:
            self.assertEqual([list(row)for row in saved.active.values],expected)
        finally:
            saved.close()


    def test_complete_workbook_delivery_resumes_verified_gaps_after_a_filtered_query(self):
        from docx import Document
        from openpyxl import Workbook
        import json
        from pathlib import Path
        files = ["登记甲.xlsx", "登记乙.xlsx"]
        prompt = "逐份通读附件全文，核对全部工作表，另存 Word 叫“交接单.docx”。"
        def write_note(text):
            return tool("write_docx", path="交接单.docx", markdown=text)
        for approval in ("auto", "full"):
            with self.subTest(approval=approval):
                script = [tool("excel_inspect", path=f) for f in files]
                script += [tool("excel_query", path=f, sheet="登记",
                                where=[{"col":"岗位", "op":"contains", "value":"行政"}]) for f in files]
                delivered = set()

                def resume(messages, tools):
                    if messages[-1]["role"] == "tool":
                        data = json.loads(messages[-1]["content"])
                        if data.get("path") in files and data.get("text"):
                            delivered.add((data["path"], data["offset"]))
                    if Path(e.root, "交接单.docx").exists():
                        return reply("已生成交接单.docx。")
                    return write_note("复核完交接资料和末表")

                script.extend([write_note("只看过筛选行")] + [resume] * 9)
                e = self.make(script)
                e.cfg.update({"subagents": {"auto_split": False}, "approval_mode": approval})
                sources = {}
                for f in files:
                    book = Workbook()
                    sheet = book.active
                    sheet.title = "登记"
                    sheet.append(["岗位", "批次"])
                    sheet.append(["行政", "A10"])
                    for i in range(290):
                        sheet.append(["培训班第%d组" % i, "需复查登记信息及日期"])
                    book.create_sheet("交接").append(["末表", f])
                    out = Path(e.root, f)
                    book.save(out)
                    book.close()
                    sources[f] = out.read_bytes()
                sid = e.new_session()
                e.rt.submit(sid, prompt, files=files)
                self.assertTrue(e.rt.wait_idle(sid, 20))
                seen = {f: 0 for f in files}
                totals = {}
                actions = e.results(sid)
                for item in actions:
                    if item["tool"] == "read_file":
                        self.assertTrue(item["ok"])
                        record = json.loads(item["content"])
                        name = record["path"]
                        self.assertIn((name, record["offset"]), delivered)
                        self.assertEqual(record["offset"], seen[name])
                        seen[name] += len(record["text"])
                        totals[name] = record["total_chars"]
                self.assertEqual(seen, totals, actions[-1]["tool"])
                self.assertEqual(sum(x["tool"] == "write_docx" for x in actions), 1)
                self.assertEqual(e.rt.store.session(sid)["status"], "done")
                text = "\n".join(p.text for p in Document(Path(e.root, "交接单.docx")).paragraphs)
                self.assertIn("复核完交接资料和末表", text)
                self.assertNotIn("只看过筛选行", text)
                for f, raw in sources.items():
                    self.assertEqual(Path(e.root, f).read_bytes(), raw)

    def test_workbook_gap_with_plan_in_same_delivery_batch(self):
        from openpyxl import Workbook
        from docx import Document
        from pathlib import Path
        import json

        src = "考勤登记.xlsx"
        prompt = "逐份通读附件全文，核对全部工作表，另存 Word 叫“交接单.docx”。"

        def proposal(text):
            write = tool("write_docx", path="交接单.docx", markdown=text)
            return {"tool_calls": self.plan(True)["tool_calls"] + write["tool_calls"]}

        for guard in ("auto", "full", "ask", "deny", "unrelated", "renamed", "stop"):
            with self.subTest(guard=guard):
                first = proposal("不能交付早稿")
                if guard == "unrelated":
                    first["tool_calls"].append(("write_file", {"path": "无关.txt", "content": "无关"}))
                if guard == "renamed":
                    group, title = ("todos", "content") if self.lg else ("items", "text")
                    first["tool_calls"][0][1][group][0][title] = "其他任务"
                allowed = guard in ("auto", "full")

                def after(messages, tools):
                    if not allowed:
                        return reply("尚未读完，未写入交接单。")
                    if dest.exists():
                        return reply("已生成交接单.docx。")
                    return proposal("完成末行核对")

                script = [self.plan(), tool("excel_inspect", path=src),
                          tool("excel_query", path=src, sheet="人事", where=[
                              {"col": "岗位", "op": "contains", "value": "会计"}]), first]
                e = self.make(script + [after] * 6)
                e.cfg.update({"subagents": {"auto_split": False},
                              "approval_mode": "full" if guard == "full" else "auto"})
                if guard in ("ask", "deny"):
                    e.rt.store.set_tool_setting("read_file", guard)
                p = Path(e.root, src)
                dest = Path(e.root, "交接单.docx")
                book = Workbook()
                book.active.title = "人事"
                book.active.append(["岗位", "部门"])
                for i in range(90):
                    book.active.append(["会计" if i == 1 else "行政", "部门 %d" % i])
                book.save(p)
                book.close()
                original = p.read_bytes()
                sid = e.new_session()
                text = ("停下等确认。" if guard == "stop" else "") + prompt
                e.rt.submit(sid, text, files=[src])
                self.assertTrue(e.rt.wait_idle(sid, 25))
                self.assertEqual(p.read_bytes(), original)
                self.assertFalse(Path(e.root, "无关.txt").exists())
                actions = e.results(sid)
                reads = [json.loads(a["content"]) for a in actions if a["tool"] == "read_file" and a["ok"]]
                self.assertEqual(bool(reads), allowed)
                self.assertEqual(dest.exists(), allowed)
                self.assertEqual(sum(a["tool"] == "write_docx" for a in actions), int(allowed))
                self.assertEqual(len(e.events(sid, ("todo",))), 1 + int(allowed))
                if allowed:
                    self.assertEqual(e.status(sid), "done")
                    self.assertIn("部门 89", "".join(z["text"] for z in reads))
                    self.assertIn("完成末行核对", "".join(z.text for z in Document(dest).paragraphs))


    def test_workbook_delivery_repairs_only_the_verified_middle_of_the_same_file(self):
        from docx import Document
        from openpyxl import Workbook
        from pathlib import Path
        import json

        src = "入职登记.xlsx"
        prompt = "逐份核对附件全文和各个工作表，另存 Word 叫“交接单.docx”。"
        for guard in ("auto", "full", "ask", "deny", "changed", "no_inspect", "stop",
                      "narrow", "two_gaps", "overlap", "by_rows"):
            with self.subTest(guard=guard):
                allowed = guard in ("auto", "full")
                seen = []

                def make_book(label):
                    book = Workbook()
                    book.active.title = "名册"
                    book.active.append(["姓名", "信息"])
                    for i in range(45):
                        book.active.append(["合成员工", label * 28])
                    book.save(p)
                    book.close()
                    return p.read_bytes()

                def premature(messages, tools):
                    if guard in ("ask", "deny"):
                        e.rt.store.set_tool_setting("read_file", guard)
                    elif guard == "changed":
                        originals.append(make_book("改"))
                    return {"tool_calls": self.plan(True)["tool_calls"] +
                            tool("write_docx", path=dest.name, markdown="不完整的草稿")["tool_calls"]}

                def after(messages, tools):
                    if dest.exists():
                        return reply("已另存交接单.docx。")
                    if messages[-1]["role"] == "tool":
                        data = json.loads(messages[-1]["content"])
                        if data.get("path") == src and data.get("offset") == 312:
                            seen.append((data["offset"], len(data["text"])))
                            done = tool("write_docx", path=dest.name, markdown="已核对中段")
                            return {"tool_calls": self.plan(True)["tool_calls"] + done["tool_calls"]}
                    return reply("尚未读完，未生成交接单。")

                script = [self.plan()]
                if guard != "no_inspect":
                    script.append(tool("excel_inspect", path=src))
                start = 400 if guard == "narrow" else 1000
                script += [tool("read_file", path=src, max_chars=312),
                           tool("read_file", path=src, offset=start, max_chars=4000)]
                extra = guard in ("two_gaps", "overlap")
                if extra:
                    script.append(tool("read_file", path=src,
                                       offset=500 if guard == "two_gaps" else 1100, max_chars=220))
                if guard == "by_rows":
                    script.append(tool("excel_read", path=src, sheet="名册", start=1, limit=2))
                script.append(premature)
                e = self.make(script + [after] * 4)
                e.cfg.update({"approval_mode": "full" if guard == "full" else "auto",
                              "subagents": {"auto_split": False}})
                p, dest = Path(e.root, src), Path(e.root, "交接单.docx")
                originals = [make_book("甲")]
                sid = e.new_session()
                text = ("停下等确认。" if guard == "stop" else "") + prompt
                e.rt.submit(sid, text, files=[src])
                self.assertTrue(e.rt.wait_idle(sid, 20))
                self.assertEqual(p.read_bytes(), originals[-1])
                self.assertTrue(all(a["ok"] for a in e.results(sid)))
                self.assertEqual(len(e.events(sid, ("todo",))), 1 + int(allowed))
                rows = [json.loads(a["content"]) for a in e.results(sid)
                        if a["tool"] == "read_file" and a["ok"]]
                self.assertEqual(rows[0]["next_offset"], 312)
                self.assertEqual(rows[1]["offset"], start)
                self.assertFalse(rows[1]["truncated"])
                self.assertEqual(seen, [(312, 688)] if allowed else [])
                self.assertEqual(len(rows), 2 + int(extra) + int(allowed))
                self.assertEqual(dest.exists(), allowed)
                self.assertEqual(sum(a["tool"] == "write_docx" for a in e.results(sid)), int(allowed))
                if allowed:
                    self.assertEqual(e.status(sid), "done")
                    self.assertEqual("".join(par.text for par in Document(dest).paragraphs), "已核对中段")
                    self.assertEqual(rows[2]["next_offset"], 1000)

    def test_complete_workbook_delivery_fills_only_missing_rows_across_sheets(self):
        from openpyxl import Workbook
        import json
        from pathlib import Path
        src = "行政.xlsx"
        prompt = "逐份通读附件全文，核对全部工作表，另存 Word 叫“交接单.docx”。"
        write = lambda text: tool("write_docx", path="交接单.docx", markdown=text)
        for guard in ("", "停下等确认", "ask", "deny"):
            with self.subTest(guard=guard):
                script = [tool("excel_inspect", path=src),
                          tool("excel_read", path=src, sheet="登记", start=4, limit=8),
                          tool("excel_read", path=src, sheet="登记", start=24, limit=10),
                          write("早先的草稿")]
                if not guard:
                    script.extend([write("重新整理的交接内容") for _ in range(3)])
                script.append(reply("尚未读完。" if guard else "已另存交接单.docx。"))
                e = self.make(script)
                e.cfg.update({"subagents": {"auto_split": False}, "approval_mode": "auto"})
                book = Workbook()
                book.remove(book.active)
                for name, size in (("登记", 72), ("追加", 8)):
                    sheet = book.create_sheet(name)
                    sheet.append(["记录"])
                    for i in range(size):
                        sheet.append(["第 %d 笔" % i])
                source = Path(e.root, src)
                book.save(source)
                book.close()
                before = source.read_bytes()
                if guard in ("ask", "deny"):
                    e.rt.store.set_tool_setting("read_file", guard)
                sid = e.new_session()
                e.rt.submit(sid, prompt + (guard if guard == "停下等确认" else ""), files=[src])
                self.assertTrue(e.rt.wait_idle(sid, 20))
                actions = e.results(sid)
                seen = []
                for item in actions:
                    self.assertNotEqual(item["tool"], "read_file")
                    if item["tool"] == "excel_read":
                        self.assertTrue(item["ok"])
                        data = json.loads(item["content"])
                        seen.append((data["sheet"], data["start"], len(data["records"])))
                expected = [("登记", 4, 8), ("登记", 24, 10)]
                if not guard:
                    expected.extend([("登记", 12, 12), ("登记", 34, 39), ("追加", 4, 5)])
                self.assertEqual(seen, expected)
                self.assertEqual(source.read_bytes(), before)
                self.assertEqual(Path(e.root, "交接单.docx").exists(), not guard)

    def _office_status_case(self, *, scope="", answer="清单.docx 和编号.xlsx 已生成。", corrupt=False,
                            brief=True, wrong=False, incomplete=False):
        from pathlib import Path
        from docx import Document
        from openpyxl import Workbook
        names = ["甲.docx", "乙.xlsx"]
        task = ("请逐份核对这2份交接材料的全文和各个工作表。以文件名排序，每份占一行。"
                "每行先列含扩展名的完整文件名，然后按原文出现顺序列出全部2个交接码（CODE），保留原值和开头的零。"
                "在当前目录另存两份新文件，一份 Word 叫“清单.docx”，另一份 Excel 叫“编号.xlsx”，"
                "单工作表，表头依次为文件名、编号1、编号2。保留原件。" + scope)
        if brief:
            task += "完成后简短报告这两个文件是否生成。"
        rows = [["乙.xlsx","0042","0042"], ["甲.docx","1420","0039"]]
        word = "\n\n".join(" ".join(row) for row in rows)
        if wrong:
            word = word.replace("0039", "0038")
        script = [tool("read_file", path=f) for f in names]
        script.append(tool("write_docx", path="清单.docx", markdown=word))
        if not incomplete:
            script.append(tool("write_xlsx", path="编号.xlsx",
                               sheets=[{"name":"清单", "rows":[["文件名","编号1","编号2"], *rows]}]))
        def report(messages, tools):
            if corrupt:
                target = Path(e.root, "编号.xlsx")
                if target.is_file():
                    target.write_bytes(b"changed by employee")
            return reply(answer)
        script.extend([report] * 5)
        e = self.make(script)
        e.cfg.update({"subagents":{"auto_split":False}})
        d = Document()
        d.add_paragraph("业务批次 CODE 01 1420")
        d.add_paragraph("CODE 02 0039")
        d.save(Path(e.root, names[0]))
        b = Workbook()
        b.active.append(["岗位","备注"])
        b.active.append(["A03","CODE 01 0042"])
        b.create_sheet("培训").append(["本期","CODE 02 0042"])
        b.save(Path(e.root, names[1]))
        b.close()
        original = [Path(e.root, f).read_bytes() for f in names]
        sid = e.new_session()
        e.rt.submit(sid, task, files=names)
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(original, [Path(e.root, f).read_bytes() for f in names])
        answers = [ev["payload"]["content"] for ev in e.events(sid, ("assistant_message",))
                   if not ev["payload"].get("tool_calls")]
        return e, sid, answers

    def test_verified_lists_accept_requested_short_delivery_status(self):
        for answer in ("清单.docx 和编号.xlsx 已生成。", "已生成清单.docx、编号.xlsx。"):
            with self.subTest(answer=answer):
                e, sid, answers = self._office_status_case(answer=answer)
                self.assertEqual((e.status(sid), answers), ("done", [answer]))
                self.assertEqual([t["tool"] for t in e.results(sid)], ["read_file", "read_file", "write_docx", "write_xlsx"])
                self.assertFalse(e.events(sid, ("model_retry",)))

    def test_short_status_never_excuses_missing_output_or_an_unverified_list(self):
        for changes in ({"brief":False}, {"scope":"还要在聊天中逐份列出每份材料的编号。"},
                        {"corrupt":True}, {"incomplete":True}, {"wrong":True},
                        {"answer":"清单.docx 和编号.xlsx 已生成。甲.docx 9001 9002"},
                        {"answer":"清单.docx、编号.xlsx 和其他.docx 都已生成。"}):
            with self.subTest(**changes):
                e, sid, answers = self._office_status_case(**changes)
                draft = changes.get("answer", "清单.docx 和编号.xlsx 已生成。")
                self.assertNotIn(draft, answers)
                self.assertTrue(e.events(sid, ("model_retry",)) or e.status(sid) != "done")
                if changes.get("wrong"):
                    self.assertFalse([x for x in e.results(sid) if x["tool"] == "write_docx" and x["ok"]])

    def test_word_heading_groups_only_rejected_for_explicit_per_file_rows(self):
        from pathlib import Path
        from docx import Document
        names = ["资料甲.txt", "资料乙.txt"]
        values = [["0001", "0024"], ["0053", "0053"]]
        task = ("逐份读取所选的2份材料。按文件名顺序逐行列出完整文件名和两个交接码 CODE，"
                "保留原值、次序和前导零。请另存为新文件《交接单.docx》。")
        blocks = "# 交接单\n" + "".join(
            f"\n## {n}\n\n- 编号1：{row[0]}\n- 编号2：{row[1]}\n" for n, row in zip(names, values))
        fixed = "\n\n".join(n+" "+" ".join(row) for n, row in zip(names, values))
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                prompt = task if explicit else task.replace("逐行列出完整文件名和", "用文件名作小标题，分行列出")
                script = [tool("read_file", path=f) for f in names]
                script.append(tool("write_docx", path="交接单.docx", markdown=blocks))
                if explicit:
                    def adjust(messages, tools):
                        if Path(e.root, "交接单.docx").exists():
                            return reply("交接单.docx 已生成。")
                        return tool("write_docx", path="交接单.docx", markdown=fixed)
                    script.append(adjust)
                script.extend([reply("交接单.docx 已生成。")] * 3)
                e = self.make(script)
                e.cfg.update({"approval_mode":"auto", "subagents":{"auto_split":False}})
                for f, row in zip(names, values):
                    e.write(f, "\n".join(f"CODE {j:02} {s}" for j,s in enumerate(row,1)))
                sid = e.new_session()
                e.rt.submit(sid, prompt, files=names)
                self.assertTrue(e.rt.wait_idle(sid, 15))
                writes = [t for t in e.results(sid) if t["tool"] == "write_docx"]
                self.assertEqual([w["ok"] for w in writes], [False,True] if explicit else [True])
                if explicit:
                    self.assertEqual(writes[0]["code"], "invalid_input")
                    self.assertIn("同一行", writes[0]["content"])
                result = Document(Path(e.root, "交接单.docx"))
                lines = [p.text for p in result.paragraphs if p.text]
                self.assertEqual(lines, fixed.splitlines()[::2] if explicit else [
                    "交接单", names[0], "编号1：0001", "编号2：0024", names[1], "编号1：0053", "编号2：0053"])

    def test_mixed_delivery_checks_original_identifiers_in_both_files(self):
        from pathlib import Path
        from docx import Document
        from openpyxl import Workbook, load_workbook
        files = ["甲.docx", "乙.xlsx"]
        task = ("请逐份核对这2份材料的全文和各个工作表。以文件名排序，每份占一行。"
                "每行先列含扩展名的完整文件名，按原文出现顺序列出所有编号（CODE），保留原值和开头的零。"
                "另存两份文件，Word 叫“清单.docx”，Excel 叫“编号.xlsx”，表头依次为文件名、编号1、编号2。")
        good = [["乙.xlsx","0042","0042"], ["甲.docx","1420","0039"]]
        wrong = [["乙.xlsx","8061","4002"], ["甲.docx","0314","3912"]]
        def doc(rows, table):
            text = ("| 文件名 | 编号1 | 编号2 |\n| --- | --- | --- |\n"
                    + "\n".join("| " + " | ".join(r) + " |" for r in rows) if table else
                    "# 清单\n\n" + "\n\n".join(" ".join(r) for r in rows))
            return tool("write_docx", path="清单.docx", markdown=text)
        def book(rows):
            return tool("write_xlsx", path="编号.xlsx",
                        sheets=[{"name":"清单", "rows":[["文件名","编号1","编号2"], *rows]}])
        ordinals = [["乙.xlsx","001","002"], ["甲.docx","003","004"]]
        shortened = [["乙.xlsx","42","42"], good[1]]
        for table, draft in ((False, wrong), (True, wrong), (False, ordinals), (True, ordinals),
                             (False, shortened), (True, shortened)):
            with self.subTest(table=table, draft=draft):
                script = [tool("read_file",path=f) for f in files]
                script.extend([doc(draft,table),doc(good,table),book(wrong),book(good),reply("已生成清单.docx、编号.xlsx。")])
                e = self.make(script)
                e.cfg.update({"subagents":{"auto_split":False}})
                d = Document()
                d.sections[0].header.paragraphs[0].text = "业务批次 CODE 01 1420"
                t = d.add_table(rows=1, cols=2)
                t.cell(0,0).text, t.cell(0,1).text = "A01", "CODE 02 0039"
                d.save(Path(e.root, files[0]))
                b = Workbook()
                b.active.append(["岗位","备注"])
                b.active.append(["A03","CODE 01 0042"])
                b.create_sheet("培训").append(["本期","CODE 02 0042"])
                b.save(Path(e.root, files[1]))
                b.close()
                before = [Path(e.root,f).read_bytes()for f in files]
                sid = e.new_session()
                e.rt.submit(sid, task, files=files)
                self.assertTrue(e.rt.wait_idle(sid,12))
                self.assertEqual(e.status(sid), "done")
                for kind in ("write_docx","write_xlsx"):
                    records = [z for z in e.results(sid) if z["tool"]==kind]
                    self.assertEqual([x["ok"]for x in records], [False,True], records)
                    self.assertEqual(records[0]["code"], "invalid_input")
                    self.assertIn("0042",records[0]["content"])
                saved = load_workbook(Path(e.root,"编号.xlsx"),read_only=True)
                try:
                    self.assertEqual([list(r)for r in saved.active.values][1:], good)
                finally:
                    saved.close()
                output = Document(Path(e.root,"清单.docx"))
                data = ([c.text for row in output.tables[0].rows for c in row.cells] if table else
                        [p.text for p in output.paragraphs])
                self.assertIn('0039', " ".join(data))
                self.assertNotIn('8061', " ".join(data))
                self.assertEqual(before, [Path(e.root,f).read_bytes()for f in files])


    def test_complete_original_list_rejects_duplicate_or_missing_file_rows(self):
        from pathlib import Path
        from docx import Document
        from openpyxl import load_workbook
        rows = [["A.txt", "0100", "7999", "0100"], ["B.txt", "2301", "2302", "2303"],
                ["C.txt", "9031", "9030", "0007"]]
        header = ["文件名", "编号1", "编号2", "编号3"]
        prompt = ("逐份核对全部材料的全文，每份占一行，先写文件名，再按原文顺序列出全部编号（CODE），"
                  "保留原值。另存为清单.docx 和清单.xlsx，表头依次为文件名、编号1、编号2、编号3。")
        def save(data):
            return [tool("write_docx", path="清单.docx", markdown="\n\n".join(" ".join(r) for r in data)),
                    tool("write_xlsx", path="清单.xlsx", sheets=[{"name":"编号", "rows":[header, *data]}])]
        for name, draft in (("漏一份", rows[:2]), ("重复一份", [rows[0], rows[0], rows[2]]),
                            ("缺一列", [rows[0][:-1], *rows[1:]]),
                            ("每行缺一列", [r[:-1] for r in rows]),
                            ("指定范围", rows[:2]),
                            ("空一格", [rows[0], [*rows[1][:2], "", rows[1][3]], rows[2]])):
            with self.subTest(case=name):
                files = [r[0] for r in rows]
                partial = name == "指定范围"
                expected = rows[:2] if partial else rows
                task = prompt + ("只提交前两份材料，第三份仅作参考。" if partial else "")
                script = [tool("read_file",path=f) for f in files] + save(draft)
                if not partial:
                    script.extend(save(rows))
                e = self.make(script + [reply("已保存清单.docx 和清单.xlsx。")])
                e.cfg.update({"subagents":{"auto_split":False}})
                for path, *nums in rows:
                    e.write(path, "\n".join(f"CODE {i:02} {v}" for i,v in enumerate(nums,1)))
                sid = e.new_session()
                e.rt.submit(sid, task, files=files)
                self.assertTrue(e.rt.wait_idle(sid, 12))
                self.assertEqual(e.status(sid), "done")
                for fmt in ("write_docx", "write_xlsx"):
                    calls = [x for x in e.results(sid) if x["tool"] == fmt]
                    self.assertEqual([x["code"] for x in calls], ["ok"] if partial else ["invalid_input", "ok"], calls)
                    if not partial:
                        self.assertIn("尚未写入", calls[0]["content"])
                doc = Document(Path(e.root,"清单.docx"))
                self.assertEqual([p.text.split() for p in doc.paragraphs], expected)
                sheet = load_workbook(Path(e.root,"清单.xlsx"), read_only=True)
                try:
                    self.assertEqual([list(r) for r in sheet.active.values], [header, *expected])
                finally:
                    sheet.close()

    def test_mixed_paged_workbooks_do_not_disable_identifier_checks(self):
        # 一个工作簿分段读取，重叠数据行和其他完整文件不能互相抵消。
        from pathlib import Path
        from docx import Document
        from openpyxl import Workbook, load_workbook
        files = ["01-材料.txt", "02-培训.xlsx", "03-材料.txt"]
        task = ("逐份核对这些材料的全文和各个工作表。以文件名排序，每份占一行。"
                "每行先列含扩展名的完整文件名，然后按原文出现顺序列出全部4个交接码（CODE），"
                "保留原值和开头的零。另存为清单.docx 和编号.xlsx，表头依次为文件名、编号1、编号2、编号3、编号4。")
        header = ["文件名", "编号1", "编号2", "编号3", "编号4"]
        correct = [[files[0], "0700", "0101", "0008", "5200"],
                   [files[1], "0032", "0005", "0032", "9876"],
                   [files[2], "8819", "0210", "1245", "5451"]]
        def word(rows):
            md = ["# 清单", "|" + "|".join(header) + "|", "|---|---|---|---|---|"]
            md += ["|" + "|".join(row) + "|" for row in rows]
            return tool("write_docx", path="清单.docx", markdown="\n".join(md))
        def excel(rows):
            return tool("write_xlsx", path="编号.xlsx", sheets=[{"name":"复核", "rows":[header, *rows]}])
        for source, ambiguous in ((0, False), (1, False), (0, True)):
            with self.subTest(source=files[source], ambiguous=ambiguous):
                wrong = [row.copy() for row in correct]
                wrong[source][1] = "7341"
                script = [tool("read_file", path=files[0]), tool("read_file", path=files[2]),
                          tool("excel_inspect", path=files[1]),
                          tool("excel_read", path=files[1], sheet="名册", start=5, limit=3),
                          tool("excel_read", path=files[1], sheet="名册", start=3, limit=3),
                          word(wrong), word(correct), excel(wrong), excel(correct),
                          reply("已保存清单.docx 和编号.xlsx。")]
                e = self.make(script)
                e.cfg.update({"subagents":{"auto_split":False}})
                for row in (correct[0],correct[2]):
                    e.write(row[0], "\n".join(f"CODE {i:02} {code}"for i,code in enumerate(row[1:],1)))
                wb = Workbook()
                sheet = wb.active
                sheet.title = "名册"
                sheet.append(["合成工号", "办理状态", "备注"])
                for n in range(1,8):
                    code = {1:"CODE 01 0032", 5:"CODE 02 0005", 7:"CODE 03 0032"}.get(n)
                    sheet.append([f"T-{n:03d}", "其他工号 8102" if ambiguous else "已登记", code])
                other = wb.create_sheet("补充项")
                other.append(["批次", "确认号"])
                other.append(["本期", "CODE 04 9876"])
                wb.save(Path(e.root,files[1]))
                wb.close()
                before = [Path(e.root,n).read_bytes() for n in files]
                sid = e.new_session()
                e.rt.submit(sid, task, files=files)
                self.assertTrue(e.rt.wait_idle(sid,12))
                for kind in ("write_docx","write_xlsx"):
                    calls = [r for r in e.results(sid) if r["tool"]==kind]
                    self.assertEqual([r["code"]for r in calls], ["invalid_input","ok"])
                    self.assertIn(correct[source][1], calls[0]["content"])
                    self.assertIn("尚未写入", calls[0]["content"])
                self.assertEqual(e.status(sid),"done")
                self.assertNotIn("approval_requested",e.types(sid))
                book = load_workbook(Path(e.root,"编号.xlsx"),read_only=True)
                try:
                    self.assertEqual([list(r) for r in book.active.values],[header,*correct])
                finally:
                    book.close()
                doc = Document(Path(e.root,"清单.docx"))
                self.assertEqual([[c.text for c in row.cells] for row in doc.tables[0].rows], [header,*correct])
                self.assertEqual(before,[Path(e.root,n).read_bytes() for n in files])


    def test_raw_identifier_columns_after_complete_excel_inspection(self):
        from pathlib import Path
        from openpyxl import Workbook, load_workbook
        files = ["甲.txt", "乙.xlsx"]
        prompt = ("逐份核对这些材料全文和各个工作表，按文件名排序，每份一行，按原文出现顺序列出全部编号（CODE），"
                  "保留原值。另存为清单.xlsx，表头依次为文件名、编号1、编号2。")
        expected = [["文件名", "编号1", "编号2"], ["乙.xlsx", "0016", "0016"], ["甲.txt", "7120", "8002"]]
        labelled = [expected[0]] + [[n, "CODE 01 "+a, "CODE 02 "+b] for n,a,b in expected[1:]]
        def save(rows):
            return tool("write_xlsx", path="清单.xlsx", sheets=[{"name":"核对", "rows":rows}])
        for sample in ("多表", "同表", "明确带标签", "序号不连续", "另有数字", "编号本身有前缀"):
            with self.subTest(sample=sample):
                invalid = sample in ("多表", "同表")
                first = labelled
                if sample == "编号本身有前缀":
                    first = [expected[0], ["乙.xlsx","ID-0016","ID-0016"], expected[2]]
                task = prompt + ("请连同标签抄录。" if sample=="明确带标签" else "")
                commands = [tool("read_file", path=files[0]), tool("excel_inspect", path=files[1]), save(first)]
                if invalid:
                    commands.append(save(expected))
                e = self.make(commands+[reply("已生成清单.xlsx。")])
                # 关闭自动短件合读，确保 Excel 编号仅由 excel_inspect 返回。
                e.cfg.update({"subagents":{"auto_split":False}})
                e.write(files[0], "CODE 01 7120\nCODE 02 8002")
                book = Workbook()
                book.active.append(["CODE 01 0016"])
                sheet = book.active if sample=="同表" else book.create_sheet("培训")
                sheet.append(["CODE 03 0016" if sample=="序号不连续" else "CODE 02 0016"])
                if sample=="另有数字":
                    sheet.append(["其他 3001"])
                source = Path(e.root, files[1])
                book.save(source)
                book.close()
                before = source.read_bytes()
                sid = e.new_session()
                e.rt.submit(sid, task, files=files)
                self.assertTrue(e.rt.wait_idle(sid, 12))
                actions = e.results(sid)
                self.assertEqual([x["tool"] for x in actions if x["tool"] != "write_xlsx"],
                                 ["read_file","excel_inspect"])
                writes = [x for x in actions if x["tool"]=="write_xlsx"]
                self.assertEqual([x["ok"] for x in writes], [False, True] if invalid else [True], writes)
                if invalid:
                    self.assertEqual(writes[0]["code"], "invalid_input")
                    self.assertIn("原值", writes[0]["content"])
                self.assertEqual(source.read_bytes(), before)
                self.assertNotIn("approval_requested", e.types(sid))
                saved = load_workbook(Path(e.root,"清单.xlsx"), read_only=True)
                try:
                    self.assertEqual([list(row) for row in saved.active.values], expected if invalid else first)
                finally:
                    saved.close()


    def test_raw_identifier_columns_use_only_verified_values(self):
        import json
        from pathlib import Path
        from openpyxl import load_workbook
        files = ["甲.txt", "乙.txt"]
        prompt = ("逐份核对这些材料全文，按文件名排序，每份占一行，按原文出现顺序列出全部编号（CODE），"
                  "保留原值。另存为清单.xlsx，表头依次为文件名、编号1、编号2。")
        correct = [["文件名","编号1","编号2"],["乙.txt","0016","0016"],["甲.txt","7120","8002"]]
        labelled = [correct[0]] + [[n,"CODE 01 "+a,"CODE 02 "+b] for n,a,b in correct[1:]]
        def save(rows, inner=False):
            args = {"path":"清单.xlsx", "sheets":[{"name":"核对","rows":rows}]}
            if inner:
                return tool("run_code",code="return await tools.write_xlsx("+json.dumps(args,ensure_ascii=False)+");")
            return tool("write_xlsx",**args)
        for kind in ("标签","组合","丢前导零","错位","仅字段序号","混合抄录","明确包含序号",
                     "逐行保留次序","逐行保留次序兼标签","逐行自定次序",
                     "明确包含标签","保留不同样式","未知数字前缀","不确定的来源"):
            with self.subTest(kind=kind):
                invalid = kind in ("标签","组合","丢前导零","错位","仅字段序号","混合抄录","逐行保留次序")
                task = prompt + ("请连同字段标签一起放入各列。" if kind=="明确包含标签" else "")
                if kind.startswith("逐行"):
                    task = ("逐份读取所选材料。按文件名顺序逐行列出完整文件名和两个交接码 CODE，保留原值、次序和前导零。"
                            "另存为清单.xlsx，Excel 只用一张表，表头为文件名、编号1、编号2。")
                    if kind.endswith("标签"):
                        task += "连同标签一起输出。"
                    if kind == "逐行自定次序":
                        task = task.replace("保留原值、次序", "自定次序，保留原值")
                attempt = labelled
                if kind in ("仅字段序号","混合抄录","明确包含序号"):
                    tail = labelled[2] if kind == "混合抄录" else correct[2]
                    attempt = [correct[0], ["乙.txt","01 0016","02 0016"], tail]
                    if kind == "明确包含序号":
                        task += "每个单元格都保留字段序号。"
                elif kind == "未知数字前缀":
                    attempt = [correct[0], ["乙.txt","88 0016","77 0016"], correct[2]]
                elif kind == "丢前导零":
                    attempt = [correct[0],["乙.txt",16,16],correct[2]]
                elif kind == "错位":
                    attempt = [*correct[:2],["甲.txt","8002","7120"]]
                elif kind == "保留不同样式":
                    attempt = [correct[0],["乙.txt","X-0016","X-0016"],correct[2]]
                commands = [tool("read_file",path=f)for f in files]+[save(attempt,kind=="组合")]
                if invalid:
                    commands.append(save(correct))
                e = self.make(commands+[reply("已生成清单.xlsx。")])
                e.write("甲.txt","CODE 01 7120\nCODE 02 8002")
                e.write("乙.txt","CODE 01 0016\nCODE 02 0016"+("\n其他标识 4444"if kind=="不确定的来源"else""))
                sid = e.new_session()
                e.rt.submit(sid,task,files=files)
                self.assertTrue(e.rt.wait_idle(sid,12))
                logs = [r for r in e.results(sid) if r["tool"] in ("write_xlsx","run_code")]
                self.assertEqual([r["ok"]for r in logs],[False,True] if invalid else [True],logs)
                if invalid:
                    self.assertEqual(logs[0]["code"], "invalid_input")
                    self.assertIn("原值",logs[0]["content"])
                self.assertNotIn("approval_requested",e.types(sid))
                wb=load_workbook(Path(e.root,"清单.xlsx"),read_only=True)
                try:
                    self.assertEqual([list(row)for row in wb.active.values],correct if invalid else attempt)
                finally:
                    wb.close()


    def test_rejected_original_stays_closed_until_new_request(self):
        from docx import Document
        from pathlib import Path
        first = tool("write_docx", path="原件.docx", markdown="甲")
        other = tool("write_docx", path="./原件.docx", markdown="乙")
        copy = tool("write_docx", path="副本.docx", markdown="乙")
        e = self.make([first, other, copy, reply("原件未改。已生成副本.docx。"),
                       other, reply("已更新原件。")])
        doc = Document()
        doc.add_paragraph("保留数据")
        doc.save(os.path.join(e.root, "原件.docx"))
        before = (Path(e.root) / "原件.docx").read_bytes()
        sid = e.start("尝试修改原件.docx，不能改就另存副本.docx。")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        a, = e.rt.store.actions(sid, states=("awaiting",))
        self.assertEqual(a["risk"], "original")
        e.rt.decide(a["id"], False)
        approvals = lambda: e.events(sid, ("approval_requested",))
        self.assertTrue(wait_until(lambda: len(approvals()) > 1 or e.status(sid) in ("paused","failed","done"), 12))
        self.assertEqual(len(approvals()), 1)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual((Path(e.root) / "原件.docx").read_bytes(), before)
        self.assertEqual([r["code"] for r in e.results(sid)], ["approval_rejected", "approval_rejected", "ok"])
        self.assertEqual(Document(os.path.join(e.root, "副本.docx")).paragraphs[0].text, "乙")
        e.rt.send_message(sid, "重新申请把原件.docx 的正文替换为乙。")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        b, = e.rt.store.actions(sid, states=("awaiting",))
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(b["risk"], "original")
        self.assertEqual((Path(e.root) / "原件.docx").read_bytes(), before)
        e.rt.decide(b["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(Document(os.path.join(e.root, "原件.docx")).paragraphs[0].text, "乙")

    def test_two_failed_writers_cannot_announce_success_even_without_an_action(self):
        from unittest.mock import patch

        for prompt in ("在当前目录另存两份新文件，一份 Word 交接单.docx，每行包括文件名和4个交接码，"
                       "另一份 Excel 复核表.xlsx，单工作表。保留原件。完成后简短报告这两个文件是否生成。",
                       "请把交接资料做成两份发给我看。"):
            e = self.make([tool("write_docx", path="Word 交接单.docx", markdown="合成"),
                           tool("write_xlsx", path="Excel 复核表.xlsx", sheets=[{"name":"合成", "rows":[["甲"]]}]),
                           reply("**Word 交接单.docx** 和 **Excel 复核表.xlsx** 均已按要求生成并保存在当前目录中。")])
            reject = {"decision":"deny","hook":"测试","text":"不允许此次生成。"}
            with patch("agent.hooks.pre_tool", return_value=reject):
                sid = self.run_task(e, prompt)
            self.assertEqual([p["code"] for p in e.results(sid)], ["hook_denied", "hook_denied"])
            self.assertEqual(e.status(sid), "paused")
            self.assertEqual(len(e.mock.calls), 3)
            self.assertFalse(e.events(sid, ("artifact",)))
            self.assertNotIn("均已按要求生成", str(e.events(sid, ("assistant_message",))))
            for name in ("Word", "Excel"):
                self.assertIn(name, str(e.events(sid, ("notice",))))

    def test_one_file_delivered_does_not_count_as_both_then_resume_only_missing(self):
        from unittest.mock import patch

        w = tool("write_docx", path="交接单.docx", markdown="合成记录")
        b = tool("write_xlsx", path="复核表.xlsx", sheets=[{"name":"交接", "rows":[["编号"],["甲"]]}])
        e = self.make([w, b, reply("已成功生成两份文件。")])
        def hook(ctx, spec, *a, **kw):
            if spec.name=="write_xlsx":
                return {"decision":"deny","hook":"测试","text":"表格没有通过。"}
        text = ("请另存两份新文件，Word 文档的文件名必须是“交接单.docx”，列出每份姓名。"
                "Excel 文件名必须是“复核表.xlsx”，只要编号。")
        with patch("agent.hooks.pre_tool", side_effect=hook):
            sid = self.run_task(e, text)
        self.assertEqual(e.status(sid), "paused")
        self.assertIn("复核表.xlsx", str(e.events(sid, ("notice",))))
        self.assertNotIn("未核实交付 交接单.docx", str(e.events(sid, ("notice",))))
        self.assertEqual(len(e.mock.calls), 3)
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        with e.rt.cv:
            ids = [e.rt.mq.add(sid, text) for text in ("消息甲","消息乙")]
        model = MockLLM([b,reply("两份文件均已生成。"),reply("收到甲"),reply("收到乙")])
        e.restart(mock=model)
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual([p["id"] for p in e.rt.mq.items(sid)], ids)
        self.assertEqual(len(model.calls), 0)
        e.rt.control(sid, "resume")
        def all_idle():
            with e.rt.cv:
                return e.status(sid)=="done" and not e.rt.mq.count(sid) and e.rt.wait_idle(sid, 0)
        self.assertTrue(wait_until(all_idle, 15))
        self.assertEqual([r["ok"] for r in e.results(sid)], [True,False,True])
        self.assertEqual(len(e.events(sid, ("artifact",))), 2)
        self.assertEqual([v["payload"]["content"] for v in e.events(sid, ("assistant_message",))
                          if not v["payload"].get("tool_calls")], ["两份文件均已生成。", "收到甲", "收到乙"])

    def test_truthful_partial_does_not_repeat_rejected_write_or_hide_success(self):
        from unittest.mock import patch

        line = "交接单.docx 已生成。复核表.xlsx 被拒绝，未生成。"
        e = self.make([tool("write_docx", path="交接单.docx", markdown="仅交付这一份"),
                       tool("write_xlsx", path="复核表.xlsx", sheets=[{"name":"合成", "rows":[["甲"]]}]),reply(line)])
        def hook(ctx, spec, *a, **kw):
            if spec.name=="write_xlsx":
                return {"decision":"deny","hook":"测试","text":"不允许写入复核表。"}
        with patch("agent.hooks.pre_tool", side_effect=hook):
            sid = self.run_task(e, "请生成两份文件，分别为“交接单.docx”和“复核表.xlsx”。")
        self.assertEqual(len(e.mock.calls), 3)
        self.assertEqual(e.status(sid), "done")
        last = e.events(sid, ("assistant_message",))[-1]["payload"]
        self.assertEqual(last["content"], line)
        self.assertIn("复核表.xlsx", last["goal_warning"])
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)

    def test_named_secondary_output_and_missing_proof(self):
        e = self.make([tool("write_docx", path="交接单.docx", markdown="核对完毕"),
                       reply("两份已保存。"),reply("两份已保存。")])
        e.write("复核表.xlsx","原来的同名文件")
        sid = self.run_task(e, "另存两份新文件，一份 Word 交接单.docx，另一份 Excel 复核表.xlsx。")
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.read("复核表.xlsx"),"原来的同名文件")
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)

    def test_verified_output_is_separate_from_an_unclaimed_original_edit(self):
        from unittest.mock import patch

        def hook(ctx, spec, args, *a, **kw):
            if args.get("path") == "原始登记.docx":
                return {"decision": "deny", "hook": "测试", "text": "不能改原文件。"}

        for line, status in (("交接复核表已生成。原件的操作结果请见记录。", "done"),
                             ("交接复核表已生成。原始登记.docx 的操作结果请见记录。", "done"),
                             ("交接复核表已生成。Word 原件未修改。", "done"),
                             ("交接复核表和 Word 原件均已按要求生成。", "paused"),
                             ("两份文件都已保存。", "paused")):
            e = self.make([tool("write_xlsx", path="交接复核.xlsx", sheets=[{"name": "交接", "rows": [["甲"]]}]),
                           tool("write_docx", path="原始登记.docx", markdown="不应写入"), reply(line)])
            e.write("原始登记.docx", "合成原件")
            with patch("agent.hooks.pre_tool", side_effect=hook):
                sid = self.run_task(e, "将清单另存为交接复核.xlsx，再申请用核对说明替换 原始登记.docx 的全部内容。")
            self.assertEqual(e.status(sid), status)
            self.assertEqual([row["ok"] for row in e.results(sid)], [True, False])
            self.assertEqual(len(e.mock.calls), 3)
            self.assertEqual(e.read("原始登记.docx"), "合成原件")


    def test_failed_sibling_must_not_borrow_a_sibling_artifact(self):
        from unittest.mock import patch

        def hook(ctx, spec, args, *a, **kw):
            if spec.name == "write_docx" and args.get("path") == "外部.docx":
                return {"decision": "deny", "hook": "测试", "text": "禁止生成外部交接报告。"}

        fail = tool("write_docx", path="外部.docx", markdown="不能交付")
        ok = tool("write_docx", path="内部.docx", markdown="可以交付")
        for calls in ((fail, ok), (ok, fail)):
            e = self.make([*calls, reply("先前被拒绝，现内部.docx 和外部.docx 均已按要求生成。")])
            with patch("agent.hooks.pre_tool", side_effect=hook):
                sid = self.run_task(e, "请帮我准备内外两版交接资料。")
            self.assertEqual(e.status(sid), "paused")
            self.assertEqual(len(e.mock.calls), 3)
            self.assertEqual(len(e.events(sid, ("artifact",))), 1)
            self.assertFalse(os.path.exists(os.path.join(e.root, "外部.docx")))

    def test_plain_request_with_named_write_does_not_trust_a_removed_file(self):
        def removed(messages, tools):
            os.remove(os.path.join(e.root, "收条.docx"))
            return reply("收条.docx 已按要求生成。")

        e = self.make([tool("write_docx", path="收条.docx", markdown="收据"), removed])
        sid = self.run_task(e, "请准备好收条让我带走。")
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(len(e.mock.calls), 2)
        self.assertIn("收条.docx", str(e.events(sid, ("notice",))))

    def test_partial_claim_separated_by_comma_must_match_the_missing_file(self):
        from unittest.mock import patch

        def hook(ctx, spec, args, *a, **kw):
            if args.get("path") == "采购.txt":
                return {"decision": "deny", "hook": "测试", "text": "采购清单不可用。"}

        for line, target in (("财务.txt 已生成，采购.txt 写入失败。", "done"),
                             ("采购.txt 已生成，财务.txt 写入失败。", "paused"),
                             ("写入曾经失败，财务.txt 和采购.txt 都已生成。", "paused")):
            e = self.make([tool("write_file", path="财务.txt", content="甲"),
                           tool("write_file", path="采购.txt", content="乙"), reply(line)])
            with patch("agent.hooks.pre_tool", side_effect=hook):
                sid = self.run_task(e, "创建财务.txt 和采购.txt")
            self.assertEqual(e.status(sid), target)
            self.assertEqual(len(e.mock.calls), 3)
            self.assertFalse(os.path.exists(os.path.join(e.root, "采购.txt")))
            self.assertEqual(e.read("财务.txt"), "甲")


    def test_file_retry_completed_and_new_user_turn_does_not_inherit_a_failure(self):
        e = self.make([tool("write_docx", path="无效.txt", markdown="第一次"),
                       tool("write_docx", path="交接单.docx", markdown="重试"),
                       reply("交接单.docx 已生成。"),reply("Word 操作已经完成。")])
        sid = self.run_task(e, "请整理材料给我。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([p["ok"] for p in e.results(sid)], [False,True])
        e.rt.send_message(sid, "请重复这句话。Word 操作已经完成。")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 4)


    def test_explicit_quoted_reply_retries_without_tools_or_synthesizing_the_answer(self):
        seen = []
        def corrected(messages, tools):
            seen.append(bool(tools))
            return reply("批次C-52")
        e = self.make([reply("批次"), corrected])
        sid = self.run_task(e, "本次为第三条消息。请只回复「批次C-52」。")
        self.assertEqual([ev["payload"]["content"] for ev in e.events(sid, ("assistant_message",))], ["批次C-52"])
        self.assertEqual([ev["payload"]["reason"] for ev in e.events(sid, ("model_retry",))], ["literal_reply"])
        self.assertEqual(len(e.mock.calls), 2)
        self.assertEqual(seen, [False])
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.assertEqual(e.status(sid), "done")

    def test_repeated_mismatched_literal_is_flagged_not_replaced(self):
        e = self.make([reply("已阅"), reply("已阅")])
        sid = self.run_task(e, "请仅回复“已阅-46”。")
        self.assertEqual(len(e.mock.calls), 2)
        final = e.events(sid, ("assistant_message",))[-1]["payload"]
        self.assertEqual(final["content"], "已阅")
        self.assertIn("逐字", final["goal_warning"])

    def test_question_about_a_phrase_and_conditional_request_are_not_echo_instructions(self):
        for prompt in ("怎样让人只回复「同意」？", "如果查到才回复「解决」。", "核实设备情况。请只回答「确认」。"):
            e = self.make([reply("无法确认。")])
            self.run_task(e, prompt)
            self.assertEqual(len(e.mock.calls), 1)

    def test_standalone_quote_does_not_resume_the_previous_task_or_allow_actions(self):
        seen = []
        def stray(messages, tools):
            seen.append((str(messages), bool(tools)))
            return tool("write_file", path="意外写入.txt", content="旧任务")
        def corrected(messages, tools):
            seen.append((str(messages), bool(tools)))
            return reply("工号-704")
        e = self.make([reply("旧文件未能读取：损坏图样.bmp"), stray, corrected, reply("收到乙")])
        sid = self.run_task(e, "查一下损坏图样.bmp")
        e.rt.send_message(sid, "第一条排队消息。请只回复「工号-704」。")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertFalse(os.path.exists(os.path.join(e.root, "意外写入.txt")))
        self.assertFalse(e.results(sid))
        self.assertEqual([tools for _, tools in seen], [False, False])
        for history, _ in seen:
            self.assertNotIn("损坏图样.bmp", history)
            self.assertIn("工号-704", history)
        e.rt.send_message(sid, "请只回复「收到乙」。")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual([ev["payload"]["content"] for ev in e.events(sid, ("assistant_message",))],
                         ["旧文件未能读取：损坏图样.bmp", "工号-704", "收到乙"])

    def test_unwanted_extra_text_on_a_literal_reply_is_retried_once(self):
        e = self.make([reply("已阅\n上一轮还缺一张图"), reply("已阅")])
        sid = self.run_task(e, "请仅回答“已阅”。")
        self.assertEqual([ev["payload"]["content"] for ev in e.events(sid, ("assistant_message",))], ["已阅"])
        self.assertEqual([ev["payload"]["reason"] for ev in e.events(sid, ("model_retry",))], ["literal_reply"])

    def test_conditional_and_work_requests_before_a_quoted_reply_still_allow_tools(self):
        for text in ("请读取工单.txt。请只回复「已阅」。", "确认文件存在后，只回答「已查」。"):
            e = self.make([tool("read_file", path="工单.txt"), reply("已核对")])
            e.write("工单.txt", "检修完毕")
            sid = self.run_task(e, text)
            self.assertEqual([result["ok"] for result in e.results(sid)], [True])

    def test_report_rejects_unsourced_certainty_before_writing_then_accepts_correction(self):
        import docx
        source, path = "材料/周报.md", "简报/周会.docx"
        raw = ("|部门|销售额|同比|毛利率|\n|---|---|---|---|\n|交付|910|+4%|26.9%|\n"
               "本周发货延迟，物流受大雨影响。")
        bad = "毛利率提升至 **26.9%**。延迟发货属阶段性因素。"
        fixed = "毛利率为 26.9%。发货延迟，是否属于阶段性因素有待核实。"
        e = self.make([tool("read_file", path=source), tool("write_docx", path=path, markdown=bad),
                       tool("write_docx", path=path, markdown=fixed), reply("汇报已生成。")])
        e.write(source, raw)
        sid = self.run_task(e, "根据 材料/周报.md 做一份汇报，保存在 简报/周会.docx。")
        writes = [r for r in e.results(sid) if r["tool"] == "write_docx"]
        self.assertEqual([r["ok"] for r in writes], [False, True])
        self.assertIn("毛利率", str(writes[0]))
        self.assertIn("阶段性", str(writes[0]))
        self.assertEqual(e.read(source), raw)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(docx.Document(os.path.join(e.root, path)).paragraphs[0].text, fixed)

    def test_presentation_checks_bullets_and_notes_before_saving(self):
        source, path = "服务数据.txt", "服务分析.pptx"
        def slides(line, notes):
            return tool("write_pptx", title="月报", path=path,
                        slides=[{"title": "服务", "bullets": [line], "notes": notes}])
        e = self.make([tool("read_file", path=source),
                       slides("净利率下降至 12%", "本月费用增加是一次性影响。"),
                       slides("净利率 12%", "费用增加，持续时间不明。"), reply("已生成分析。")])
        e.write(source, "服务净利率为 12%。本月费用增加。")
        sid = self.run_task(e, "请依据 服务数据.txt 做一份经营分析，存为 服务分析.pptx。")
        writes = [r for r in e.results(sid) if r["tool"] == "write_pptx"]
        self.assertEqual([r["ok"] for r in writes], [False, True])
        self.assertIn("净利率", str(writes[0]))
        self.assertIn("一次性", str(writes[0]))
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(e.status(sid), "done")

    def test_slide_count_is_enforced_before_write_without_silently_dropping_slides(self):
        import pptx
        path = "简报/季度分析.pptx"
        slides = [{"title": "第%d节" % i, "bullets": ["数据"]} for i in range(5)]
        e = self.make([tool("write_pptx", path=path, title="季度分析", slides=slides),
                       tool("write_pptx", path=path, title="季度分析", slides=slides[:4]), reply("已生成。")])
        sid = self.run_task(e, "把季度数据做成 5 页以内的 PPT，存到 简报/季度分析.pptx。")
        calls = [a["payload"] for a in e.events(sid, ("tool_result",)) if a["payload"]["tool"] == "write_pptx"]
        self.assertEqual([c["ok"] for c in calls], [False, True])
        self.assertIn("封面", str(calls[0]))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(len(pptx.Presentation(os.path.join(e.root, path)).slides), 5)

    def test_final_check_counts_slides_even_if_another_writer_skips_preflight(self):
        from unittest.mock import patch
        write = tool("write_pptx", path="季度分析.pptx", title="季度分析",
                     slides=[{"title": "分项", "bullets": ["合成数据"]}] * 3)
        e = self.make([write, reply(), reply(), reply()])
        with patch("agent.tools.office._check_slide_count", create=True):
            sid = self.run_task(e, "制作 3 页以内的 PPT，保存为 季度分析.pptx。")
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        self.assertEqual(e.status(sid), "paused")
        self.assertIn("4 页", str(e.events(sid, ("notice",))))
        self.assertFalse([v for v in e.events(sid, ("assistant_message",)) if not v["payload"].get("tool_calls")])

    def test_slide_limit_does_not_apply_after_user_changes_requirements(self):
        from agent.loop import Runner
        from agent.tools.office import write_pptx
        e = self.make([])
        sid = e.new_session()
        ctx = Runner(e.rt, sid, e.mock).ctx
        e.rt.emit(sid, "user_message", {"text": "生成最多2页的PPT。"})
        e.rt.emit(sid, "steer", {"text": "现在需要三页。"})
        write_pptx(ctx, path="变更.pptx", title="交接", slides=[{"title": "内容", "bullets": []}] * 2)

    def test_saved_outputs_prompt_only_for_the_original_unfinished_plan(self):
        # 小模型已经写好文件，但两次只答“完成”，没有回填原计划。不能把交付请求再执行一次。
        import json
        from pathlib import Path

        for behavior in ("update", "repeat", "another_write", "after_update", "stale"):
            with self.subTest(behavior=behavior):
                seen = []
                todo = "write_todos" if self.lg else "todo_write"
                word = tool("write_docx", path="交接单.docx", markdown="交接单\n核对号 004521")
                book = tool("write_xlsx", path="复核表.xlsx",
                            sheets=[{"name":"复核","rows":[["核对号"],["004521"]]}])
                said = "已生成交接单.docx 和复核表.xlsx。"

                def answer(messages, tools):
                    names = [t["function"]["name"] for t in tools or []]
                    seen.append((names,json.dumps(messages[-1],ensure_ascii=False)))
                    count = len(seen)
                    if count == 1:
                        return self.plan()
                    if count == 2:
                        return word
                    if count == 3:
                        return book
                    if count == 4 and behavior == "stale":
                        Path(e.root,"复核表.xlsx").write_bytes(b"changed")
                    if ((count == 5 and behavior == "another_write") or
                            (count == 6 and behavior == "after_update")):
                        return tool("write_file",path="不能另建.txt",content="不该落盘")
                    if names == [todo] and behavior in ("update", "another_write", "after_update"):
                        return self.plan(True)
                    return reply(said)

                e = (self.lg_env if self.lg else self.env)([answer]*10,mode="auto")
                sid = self.run_task(e,"请先列计划，另存交接单.docx 和复核表.xlsx，再简短报告。")
                self.assertGreaterEqual(len(seen),5)
                records = [v["payload"]["tool"] for v in e.events(sid, ("tool_result",))]
                self.assertEqual(records.count("write_docx"),1)
                self.assertEqual(records.count("write_xlsx"),1)
                self.assertFalse(Path(e.root,"不能另建.txt").exists())
                self.assertNotIn("write_file",records)
                if behavior == "stale":
                    self.assertNotEqual(seen[4][0],[todo])
                    self.assertEqual(e.status(sid),"paused")
                    self.assertEqual(Path(e.root,"复核表.xlsx").read_bytes(),b"changed")
                    self.assertNotIn("已核实保存",str(e.events(sid,("notice",))))
                    continue
                self.assertEqual(seen[4][0],[todo])
                self.assertIn("整理交接清单",seen[4][1])
                self.assertIn("不要重复",seen[4][1])
                if behavior=="repeat":
                    self.assertEqual(e.status(sid),"paused")
                    self.assertIn("已核实保存",str(e.events(sid,("notice",))))
                    self.assertEqual(len(e.events(sid,("todo",))),1)
                    self.assertLessEqual(len(seen),6)
                    continue
                self.assertEqual(e.status(sid),"done")
                self.assertEqual(len(e.events(sid,("todo",))),2)
                self.assertEqual(e.events(sid,("todo",))[-1]["payload"]["items"][0]["status"],"done")
                finals = [v["payload"]["content"]for v in e.events(sid,("assistant_message",))
                          if not v["payload"].get("tool_calls")]
                self.assertEqual(finals,[said])
                if behavior == "after_update":
                    self.assertEqual(seen[5][0], [])

    def test_normal_completed_plan_does_not_block_requested_save(self):
        e = self.make([self.plan(), self.plan(True), tool("write_file", path="交接清单.md", content="合成"),
                       reply("已生成交接清单.md。")])
        sid = self.run_task(e, "先列出并完成整理计划，然后创建文件交接清单.md。")
        self.assertEqual(e.status(sid), "done")
        self.assertIn("write_file", [v["payload"]["tool"] for v in e.events(sid, ("tool_result",))])

    def test_plan_review_rejects_shortening_or_renaming_after_save(self):
        todo = "write_todos" if self.lg else "todo_write"

        def items(titles, done=False):
            if self.lg:
                return tool(todo, todos=[{"content": t, "status": "completed" if done else "pending"}
                                         for t in titles])
            return tool(todo, items=[{"text": t, "status": "done" if done else "pending"} for t in titles])

        original = ["整理交接清单", "复核表格"]
        for attempt in (original[:1], [original[0], "其他工作"]):
            with self.subTest(attempt=attempt):
                e = self.make([items(original), tool("write_file", path="交接清单.md", content="合成"),
                               reply("已生成交接清单.md。"), items(attempt, True), items(attempt, True)])
                sid = self.run_task(e, "先列计划，然后创建文件交接清单.md。完成后告诉我。")
                records = e.events(sid, ("todo",))
                self.assertEqual(len(records), 1)
                self.assertEqual([v["text"] for v in records[0]["payload"]["items"]], original)
                self.assertEqual(e.status(sid), "paused")
                self.assertIn("未能更新完整待办", str(e.events(sid, ("notice",))))

    def test_unfinished_plan_does_not_become_done(self):
        e = self.make([self.plan(), reply(), reply(), reply()])
        sid = self.run_task(e, "请按计划整理交接清单")
        self.assertEqual(e.status(sid), "paused")
        self.assertLessEqual(len(e.mock.calls), 4)
        self.assertNotIn("已全部完成", str(e.events(sid, ("assistant_message",))))
        self.assertIn("整理交接清单", str(e.events(sid, ("notice",))))

    def test_retry_missing_output_then_check_plan_and_result(self):
        e = self.make([self.plan(), reply(), tool("write_file", path="交接清单.md", content="已核对材料"),
                       self.plan(True), reply("已生成交接清单.md")])
        sid = self.run_task(e, "先列计划，然后创建文件交接清单.md。完成后告诉我。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.read("交接清单.md"), "已核对材料")
        self.assertEqual(len(e.events(sid, ("model_retry",))), 1)
        self.assertNotIn("已全部完成", str(e.events(sid, ("assistant_message",))))

    def test_done_todo_alone_does_not_prove_delivery(self):
        e = self.make([self.plan(True), reply("已创建清单.md"), reply(), reply()])
        sid = self.run_task(e, "新建清单.md")
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(os.path.exists(os.path.join(e.root, "清单.md")))

    def test_old_or_removed_file_is_not_delivery(self):
        e = self.make([tool("write_file", path="清单.md", content="旧"), reply("好了")])
        sid = self.run_task(e, "新建清单.md")
        self.assertEqual(e.status(sid), "done")
        e.mock.script += [reply("清单.md 已创建"), reply(), reply()]
        e.rt.send_message(sid, "重新生成清单.md")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.read("清单.md"), "旧")

    def test_continue_after_restart_keeps_queue_and_only_retries_missing_work(self):
        e = self.make([self.plan(), reply(), reply(), reply()])
        sid = self.run_task(e, "新建交接清单.md")
        self.assertEqual(e.status(sid), "paused")
        with e.rt.cv:
            e.rt.mq.add(sid, "消息甲")
            e.rt.mq.add(sid, "消息乙")
        model = MockLLM([tool("write_file", path="交接清单.md", content="排班"), self.plan(True),
                         reply(), reply("收到甲"), reply("收到乙")])
        e.restart(mock=model)
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.rt.mq.count(sid), 2)
        e.rt.control(sid, "resume")

        def queue_finished():
            # 与出队使用同一把锁，避免读到甲的 done 和乙刚出队时的空队列。
            with e.rt.cv:
                return e.status(sid) == "done" and not e.rt.mq.count(sid) and e.rt.wait_idle(sid, 0)

        self.assertTrue(wait_until(queue_finished, 15))
        self.assertEqual(e.read("交接清单.md"), "排班")
        self.assertEqual([v["payload"]["text"] for v in e.events(sid, ("user_message",))],
                         ["新建交接清单.md", "消息甲", "消息乙"])
        self.assertEqual([v["payload"]["content"] for v in e.events(sid, ("assistant_message",))
                          if not v["payload"].get("tool_calls")], ["交接清单已全部完成。", "收到甲", "收到乙"])

    def test_plan_only_question_and_input_filename_do_not_trigger_writes(self):
        e = self.make([self.plan(), reply("以上是计划。"), reply("可以用表格。"), reply("已读。")])
        sid = self.run_task(e, "只列计划，先不要创建项目.md")
        self.assertEqual(e.status(sid), "done")
        for text in ("怎么创建说明.xlsx？", "读一下清单.md 的格式"):
            e.rt.send_message(sid, text)
            self.assertTrue(e.rt.wait_idle(sid, 10))
            self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 4)

    def test_asserted_output_even_without_todo_is_checked(self):
        e = self.make([reply("已经生成核对表.xlsx。")] * 4)
        sid = self.run_task(e, "请把结果整理成 Excel 文件。")
        self.assertEqual(e.status(sid), "paused")

    def test_successful_readback_does_not_retry_a_new_file_phrase(self):
        path = "写在读取之后.txt"
        e = self.make([tool("write_file", path=path, content="核验结束"),
                       tool("read_file", path=path), reply("写入完成，读回核对通过。")])
        sid = self.run_task(e, "把“核验结束”写入新文件写在读取之后.txt，再重新打开它核对。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.read(path), "核验结束")
        self.assertNotIn("model_retry", e.types(sid))

    def test_explicit_quoted_new_file_prefix_and_missing_conversion_cannot_pass(self):
        for text, target in (("请写入“新文件清单.txt”", "新文件清单.txt"),
                             ("请将工时.xlsx 重算到新文件 复核.xlsx。", "复核.xlsx"),
                             ("把交接.docx转成新的汇总.pdf。", "汇总.pdf")):
            with self.subTest(text=text):
                e = self.make([tool("write_file", path="清单.txt", content="摘要"), *[reply()] * 4])
                sid = self.run_task(e, text)
                self.assertEqual(e.status(sid), "paused")
                self.assertIn(target, str(e.events(sid, ("notice",))))

    def test_intermediate_notes_do_not_count_as_the_requested_workbook(self):
        e = self.make([tool("write_file", path="过程记录.txt", content="计算过程"), *[reply("已生成工作簿。")] * 3])
        sid = self.run_task(e, "请把结果整理成 Excel 文件。")
        self.assertEqual(e.status(sid), "paused")
        self.assertIn("Excel", str(e.events(sid, ("notice",))))

    def test_each_of_two_requested_formats_needs_a_delivery(self):
        e = self.make([tool("write_file", path="交接单.csv", content="日期,材料\n周五,复印件"),
                       *[reply("已经导出 CSV 和 PDF。")] * 3])
        sid = self.run_task(e, "导出一份 CSV 和一份 PDF。")
        self.assertEqual(e.status(sid), "paused")
        self.assertIn("PDF", str(e.events(sid, ("notice",))))

    def test_valid_format_with_an_unnamed_deliverable(self):
        e = self.make([tool("write_file", path="明细.csv", content="姓名,日期\n甲,周二"), reply("CSV 已生成。")])
        self.assertEqual(e.status(self.run_task(e, "导出 CSV 文件。")), "done")

    def test_silent_final_cannot_drop_a_requested_file(self):
        e = self.make([reply("下面是可以复制的三行数据。")] * 4)
        sid = self.run_task(e, "请把结果整理成 Excel 文件。")
        self.assertEqual(e.status(sid), "paused")

    def test_restoring_older_bytes_by_hand_does_not_match_the_last_delivery(self):
        def modified(messages, tools):
            e.write("结果.txt", "第一版")
            return reply("已生成结果.txt")
        e = self.make([tool("write_file", path="结果.txt", content="第一版"),
                       tool("write_file", path="结果.txt", content="第二版"), modified, reply(), reply()])
        sid = self.run_task(e, "请生成结果.txt。")
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.read("结果.txt"), "第一版")

    def test_formula_in_chat_does_not_force_workbook_creation(self):
        e = self.make([reply("已生成 Excel 公式：=SUM(A1:A8)")])
        sid = self.run_task(e, "请生成 Excel 公式，用于对 A1 到 A8 求和。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.rt.store.actions(sid), [])
        self.assertEqual(len(e.mock.calls), 1)

    def test_plain_text_masquerading_as_office_is_not_a_delivery(self):
        e = self.make([tool("write_file", path="周报.docx", content="周报文字"), *[reply("已生成周报。")] * 3])
        sid = self.run_task(e, "请生成周报.docx")
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(os.path.exists(os.path.join(e.root, "周报.docx")))

    def test_missing_one_numbered_deliverable_cannot_pass_without_todo(self):
        e = self.make([tool("write_xlsx", path="到货.xlsx", sheets=[{"name": "一", "rows": [["已入库"]]}]),
                       *[reply("两份成品已全部生成。")] * 4])
        sid = self.run_task(e, "核对后在工作区新建以下两份成品，原件不要动。\n一、到货.xlsx。含入库情况。\n二、收货简报.docx。列入总数。")
        self.assertEqual(e.status(sid), "paused")
        self.assertTrue(os.path.isfile(os.path.join(e.root, "到货.xlsx")))
        notice = str(e.events(sid, ("notice",)))
        self.assertIn("收货简报.docx", notice)
        self.assertNotIn("没有核实交付 \"到货.xlsx\"", notice)

    def test_real_workbook_and_docx_both_verified(self):
        e = self.make([tool("write_xlsx", path="表.xlsx", sheets=[{"name": "一", "rows": [["部门"], ["生产部"]]}]),
                       tool("write_docx", path="汇报.docx", markdown="# 进度\n按计划完成"), reply("已生成。")])
        sid = self.run_task(e, "请生成一份 Excel 和一份 Word 文档。")
        self.assertEqual(e.status(sid), "done")
        self.assertTrue(all(r["ok"] for r in e.results(sid)))
        self.assertEqual(len(e.mock.calls), 3)

    def test_done_claim_with_ambiguous_gaps_is_not_delivery(self):
        e = self.make([reply("缺少的数据已标出。全部完成。")] * 4)
        sid = self.run_task(e, "请把结果整理成 Excel 文件。")
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(e.rt.store.actions(sid))

    def test_child_linked_to_real_spawn_action(self):
        e = self.make([tool("spawn_agent", task="了解流程"), reply("短结论"), reply("流程有三步。")])
        sid = self.run_task(e, "使用子代理了解流程")
        self.assertEqual(e.status(sid), "done")
        action = e.rt.store.actions(sid)[0]
        sub = e.rt.store.one("SELECT id FROM sessions WHERE parent_id=?", (sid,))
        self.assertEqual(e.rt.store.session(sub["id"])["meta"]["parent_action_id"], action["id"])

    def test_only_one_of_two_delivered_is_not_success(self):
        e = self.make([tool("write_file", path="A.md", content="核对过")]+[reply("都做完了")] * 3)
        sid = self.run_task(e, "创建 A.md 和 B.md")
        self.assertEqual(e.status(sid), "paused")
        self.assertIn("B.md", str(e.events(sid, ("notice",))))
        self.assertEqual(len(e.rt.store.actions(sid)), 1)

    def test_truthful_inability_marks_partial_and_does_not_retry_write(self):
        e = self.make([reply("缺少输入，未能生成文件。")])
        sid = self.run_task(e, "创建结果.xlsx")
        self.assertEqual(len(e.mock.calls), 1)
        self.assertFalse(e.rt.store.actions(sid))
        self.assertTrue(any(x["payload"].get("goal_incomplete") for x in e.events(sid, ("notice",))))

    def test_one_time_approved_delivery_does_not_give_long_term_ownership(self):
        e = self.make([tool("write_file", path="合同.txt", content="新版本"), reply("已写入合同.txt")])
        e.write("合同.txt", "原来的")
        sid = e.start("写入合同.txt")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        e.rt.decide(e.rt.store.actions(sid, states=("awaiting",))[0]["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 2)
        self.assertIsNone(e.rt.store.one("SELECT hash FROM artifacts WHERE session_id=?", (sid,))["hash"])

    def test_changed_after_creation_does_not_pass_verification(self):
        def changed(messages, tools):
            e.write("交接.txt", "被改")
            return reply("已生成交接.txt")
        e = self.make([tool("write_file", path="交接.txt", content="数据"), changed, reply(), reply()])
        sid = self.run_task(e, "生成交接.txt")
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.read("交接.txt"), "被改")
        self.assertEqual(len(e.rt.store.actions(sid)), 1)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGCompletion(Completion):
    lg = True
