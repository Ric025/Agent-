"""按工作表统计。按工具回执核对数值，写文件仍须走正常审批。"""
import json
import unittest
from pathlib import Path

from helpers import Case, HAS_LG, LG_SKIP
from agent import program, sheet_totals
from agent.tools import ToolError


class Totals(unittest.TestCase):
    def test_whole_numeric_columns_only(self):
        data = {"columns":["工号","费用"], "sheet":"培训", "path":"材料/表.xlsx", "total_rows":3, "start":1,
                "records":[{"工号":v, "费用":n} for v,n in [("001","0.10"),("002","0.20"),("001","-0.01")]]}
        def stats(**changes):
            return sheet_totals.summarize(dict(data, **changes), "费用", "工号")
        self.assertEqual(stats(), {"file":"表.xlsx","sheet":"培训","column":"费用","n":3,"total":0.29,
                                   "id_column":"工号","ids":["001","002","001"]})
        self.assertEqual(sheet_totals.summarize(data, "费用")["total"], 0.29)
        for patch in ({"total_rows":4}, {"start":2}, {"next_start":31}, {"columns":["工号","工号"]},
                      {"original_columns":["工号","费用","费用"]}, {"note":"使用了缓存值"}, {"truncated":True}, {"next_row_offset":80}, {"start":True}):
            with self.subTest(patch=patch), self.assertRaises(ToolError):
                stats(**patch)
        for record in [{"工号":"合计","费用":"4.00"}, {"费用":"0"}, {"工号":"005","费用":"1元"},
                       {"工号":"004","费用":""}, {"工号":"002","费用":"NaN"}, {"工号":"1","费用":"9e16"},
                       {"工号":"2","费用":"12345678912345678.99"}]:
            with self.subTest(record=record), self.assertRaises(ToolError):
                stats(records=[record, *data["records"][1:]])

    def test_unambiguous_request_and_literal_tool_paths(self):
        text = '逐份核对这些 Excel 的「行政」工作表，统计每张表的编号列表、行数和金额合计。'
        paths = ['数据/a.xlsx', '中"文.xlsx']
        code = sheet_totals.plan(paths, text)
        self.assertEqual(sheet_totals.plan(paths, text.replace("逐份","分别")), code)
        expr = program.Program(code)
        self.assertEqual(len(expr.groups), 1)
        self.assertEqual([s.tool for s in expr.groups[0]], ["excel_read"]*2)
        self.assertEqual([s.arguments["path"] for s in expr.groups[0]], paths)
        self.assertEqual([s.arguments["sheet"] for s in expr.groups[0]], ["行政"]*2)
        for suffix in ["只读第一份", "先别读", "如果通过再处理", "请筛选年龄", "只算高于100元的行", "按产品分组",
                       "以「生产」工作表为准", "只要一个样例", "工时合计也要", "不要调用 run_code", "排除退款",
                       "注意需要确认", "人均金额", "按月汇总", "仅限男员工", "先等我批准","先给我计划","暂时别操作","先等一下","上半年","分部门","工时也统计总和","去掉退款","逐个串行"]:
            self.assertIsNone(sheet_totals.plan(paths, text + suffix), suffix)
        for other in [[], ["a.xlsx"], ["1.xlsx", "1.xlsx"], ["目录/1.xlsx","1.xlsx"], ["a.xlsx","b.docx"],
                      ["/tmp/a.xlsx", "b.xlsx"], ["a.xlsx","../b.xlsx"]]:
            self.assertIsNone(sheet_totals.plan(other, text))


    def test_delivery_rejects_lossy_values_and_duplicates(self):
        stats = [{"file":"甲.xlsx","n":1,"column":"金额","total":1,"id_column":"工号","ids":["003"]},
                 {"file":"乙.xlsx","n":1,"column":"金额","total":0.2,"id_column":"工号","ids":["005"]}]
        rows = [{k:v for k,v in x.items() if k in ("n","file","total","ids")} for x in stats]
        text = "按附件顺序，列出工号列表、行数和金额合计。"
        sheet_totals._compare(json.dumps(rows), stats, text)
        for wrong in [[], rows[::-1], [rows[0]]*2, {}, *[[dict(rows[0],**patch),rows[1]] for patch in
                ({"ids":["3"]},{"total":True},{"total":None},{"n":True},{"n":None},{"n":1.5},
                 {"total":float("nan")},{"ids":[3]},{"file":"错.xlsx"},{"sum":100})]]:
            with self.subTest(bad=wrong), self.assertRaises(ToolError):
                sheet_totals._compare(json.dumps(wrong), stats, text)
        for raw in [json.dumps(rows).replace('"total": 1', '"total": 10,"total": 1'),
                    json.dumps(rows).replace('"total": 1','"total": 1.0000000000000000000001'), "NaN"]:
            with self.assertRaises(ToolError):
                sheet_totals._compare(raw,stats,text)



class Workflow(Case):
    lg = False
    prompt = ("逐份核对这些 Excel「财务」工作表。统计每张表的工号列表、行数和费用合计。"
              "保存为汇总.json，JSON 数组，每份包含 file、ids、n、total。")

    def setup_books(self, script, **cfg):
        from openpyxl import Workbook
        env = (self.lg_env if self.lg else self.env)(script, **cfg)
        paths = ["出勤甲.xlsx","出勤乙.xlsx"]
        for name in paths:
            book = Workbook()
            book.active.title = "财务"
            book.active.append(["工号","费用"])
            book.active.append(["007", 0.20])
            book.save(Path(env.root)/name)
            book.close()
        return env, paths

    def test_fewer_attachments_than_requested(self):
        env, paths = self.setup_books([{"content":"附件少一份。"}]*4, mode="auto")
        sid = env.new_session()
        env.rt.submit(sid, self.prompt.split("保存")[0].replace("这些", "三张"), files=paths)
        self.assertTrue(env.rt.wait_idle(sid, 8))
        self.assertFalse(env.results(sid))

    def test_no_extra_calls_when_manual_or_individually_restricted(self):
        for mode, key, setting in [("manual", "", ""), ("full", "excel_read", "ask"), ("auto", "run_code", "deny"),
                                   ("auto","read_file","deny"), ("auto","excel_read","deny"), ("full","run_code","ask")]:
            with self.subTest(mode=mode,key=key,setting=setting):
                env, names = self.setup_books([{"content":"请确认范围。"}]*4, mode=mode)
                if key:
                    env.rt.store.set_tool_setting(key,setting)
                sid = env.new_session()
                env.rt.submit(sid, self.prompt.split("保存")[0], files=names)
                self.assertTrue(env.rt.wait_idle(sid,8))
                self.assertFalse(env.results(sid))
                self.assertNotIn("approval_requested",env.types(sid))

    def test_newer_source_during_approval_cannot_be_saved_as_matching(self):
        from helpers import wait_until
        rows = [{"file":"出勤"+s+".xlsx","ids":["007"],"n":1,"total":0.2} for s in "甲乙"]
        write = {"tool_calls":[("write_file",{"path":"汇总.json","content":json.dumps(rows,ensure_ascii=False)})]}
        e, names = self.setup_books([write,{"content":"文件没有写入，需重新核实。"}], mode="full")
        e.write("汇总.json","上一版")
        sid = e.new_session()
        e.rt.submit(sid, self.prompt, files=names)
        self.assertTrue(wait_until(lambda: e.rt.store.actions(sid,"awaiting"), 8))
        pending, = e.rt.store.actions(sid,"awaiting")
        self.assertEqual(pending["tool"], "write_file")
        self.assertEqual(e.read("汇总.json"),"上一版")
        # 模拟员工在批准期间从外部替换输入。
        e.write(names[0],"新版本")
        e.rt.decide(pending["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.read("汇总.json"),"上一版")
        self.assertEqual(e.results(sid)[-1]["code"],"stale")


    def test_computed_before_responding_and_wrong_delivery_refused(self):
        from openpyxl import Workbook
        names = ["存档%d.xlsx" % i for i in range(6)]
        facts = [{"file":f, "ids":["002","009","002"], "n":3, "total":(i*100 + 29)/100}
                 for i,f in enumerate(names)]
        bad = [dict(r) for r in facts]
        bad[-1]["total"] = 900
        scripts = [{"tool_calls":[("write_file",{"path":"汇总.json", "content":json.dumps(a, ensure_ascii=False)})]}
                   for a in (bad, facts)]
        e = (self.lg_env if self.lg else self.env)(scripts+[{"content":"汇总.json 已写好。"}], mode="auto")
        for i, name in enumerate(names):
            wb = Workbook()
            ws = wb.active
            ws.title = "财务"
            ws.append(["工号","费用"])
            for row in [["002",0.10],["009",0.2+i],["002",-0.01]]:
                ws.append(row)
            wb.save(Path(e.root)/name)
            wb.close()
        before = [(Path(e.root)/f).read_bytes() for f in names]
        sid = e.new_session()
        e.rt.submit(sid,self.prompt,files=names)
        self.assertTrue(e.rt.wait_idle(sid,24))
        results = e.results(sid)
        self.assertEqual([r["tool"] for r in results], ["excel_read"]*6+["run_code","write_file","write_file"])
        self.assertTrue(all(r["ok"] for r in results[:7]))
        self.assertFalse(results[7]["ok"])
        self.assertEqual(results[7]["code"],"invalid_input")
        self.assertEqual(e.status(sid),"done")
        self.assertTrue(results[8]["ok"])
        self.assertEqual(json.loads(results[8]["content"])["version"],1)
        self.assertEqual(json.loads((Path(e.root)/"汇总.json").read_text(encoding="utf-8")),facts)
        self.assertEqual([(Path(e.root)/f).read_bytes() for f in names],before)
        self.assertNotIn("approval_requested",e.types(sid))


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphWorkflow(Workflow):
    lg = True
