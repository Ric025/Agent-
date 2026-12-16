"""run_code 和普通调用共用审批与账本。模型只看到外层结果。"""
import json
import os
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from agent import tools
from helpers import Case, HAS_LG, LG_SKIP, wait_until
from test_subagents import tc


PARALLEL = ('const [a,b] = await Promise.all([tools.read_file({path:"甲.txt"}),'
            'tools.read_file({path:"乙.txt"})]);')
OUTPUT = ('const f = await tools.write_file({path:"结果.txt",content:a.text + "/" + b.text});'
          'return {output:f.path, sources:[a.path,b.path]};')
COPY = 'const a=await tools.read_file({path:"甲.txt"});'
SIMPLE = 'return await tools.read_file({path:"甲.txt"});'


class Programs(Case):
    graph = False

    def make(self, code=PARALLEL+OUTPUT, **cfg):
        e = (self.lg_env if self.graph else self.env)(
            [tc(("run_code", {"code": code})), {"content": "收到记录"}], **cfg)
        e.write("甲.txt", "A-190766")
        e.write("乙.txt", "B-249831")
        return e

    def run_program(self, e):
        sid = e.start("使用 run_code 汇总这两份数据")
        self.assertTrue(e.rt.wait_idle(sid, 9))
        self.assertEqual(e.status(sid), "done")
        return sid

    def test_nested_batch_returns_only_projection_in_model_history(self):
        e = self.make()
        wrapped = tools.REGISTRY["read_file"].handler
        barrier = threading.Barrier(2, timeout=3)

        def reader(ctx, **args):
            barrier.wait()
            return wrapped(ctx, **args)
        with patch.object(tools.REGISTRY["read_file"], "handler", reader):
            sid = self.run_program(e)
        self.assertEqual(e.read("结果.txt"), "A-190766/B-249831")
        self.assertEqual([p["tool"] for p in e.results(sid)], ["read_file", "read_file", "write_file", "run_code"])
        outer = e.results(sid)[-1]
        self.assertTrue(outer["ok"], outer)
        self.assertEqual(json.loads(outer["content"])["result"], {"output": "结果.txt", "sources": ["甲.txt","乙.txt"]})
        self.assertEqual(len(e.mock.calls), 2)
        receipts = [m for m in e.mock.calls[-1] if m["role"] == "tool"]
        self.assertEqual(len(receipts), 1)
        self.assertNotIn("190766", str(receipts))
        self.assertEqual([p.get("parent_action_id") for p in e.results(sid)[:-1]], [outer["action_id"]]*3)
        self.assertEqual(len(set(p["action_id"] for p in e.results(sid))), 4)

    def test_manual_step_and_denial_in_full_mode_cannot_be_bypassed(self):
        for mode in ("manual", "full"):
            with self.subTest(mode=mode):
                e = self.make(COPY + 'return await tools.write_file({path:"结果.txt",content:a.text});', mode=mode)
                e.write("结果.txt", "原件")
                sid = e.start("核实后写文件")
                for name in (["read_file", "write_file"] if mode == "manual" else ["write_file"]):
                    def current():
                        return next((a for a in e.rt.store.actions(sid, "awaiting") if a["tool"] == name), None)
                    self.assertTrue(wait_until(current, 6))
                    a = current()
                    self.assertEqual(e.read("结果.txt"), "原件")
                    if name == "write_file":
                        self.assertEqual(a["risk"], "original")
                    e.rt.decide(a["id"], name != "write_file")
                self.assertTrue(e.rt.wait_idle(sid, 8))
                self.assertEqual(e.read("结果.txt"), "原件")
                self.assertEqual([p["code"] for p in e.results(sid)[-2:]], ["approval_rejected","approval_rejected"])

    def test_forbidden_bindings_and_invalid_program_have_no_partial_writes(self):
        for bad in ('return await tools.run_python({code:"print(1)"});',
                    'return await tools.run_code({code:""});',
                    'return await tools.web_fetch({url:"https://example.invalid"});',
                    'return await tools.read_file({path:"../外部.txt"});',
                    'return await tools.write_file({path:"bad.txt",content:"a"}); process.exit();',
                    'const q=await tools.write_file({path:"bad.txt",content:"a"});return q.__class__;',
                    COPY + 'return await tools.write_file({path:a.text,content:"a"});',
                    'while (true) {}', 'return globalThis;',
                    'return await tools.read_file({path:"乙.txt",path:"甲.txt"});',
                    'return ' + '['*300 + '1' + ']'*300 + ';'):
            with self.subTest(code=bad[:38]):
                e = self.make(bad, mode="full")
                sid = self.run_program(e)
                self.assertEqual([p["tool"] for p in e.results(sid)], ["run_code"])
                self.assertFalse(e.results(sid)[0]["ok"])
                self.assertEqual(sorted(os.listdir(e.root)), sorted(["甲.txt","乙.txt"]))

    def test_unavailable_binding_and_disabled_parent(self):
        for disabled in ("read_file", "write_file", "run_code"):
            with self.subTest(disabled=disabled):
                e = self.make()
                e.rt.set_tool_setting(disabled, "deny")
                sid = self.run_program(e)
                self.assertFalse(e.results(sid)[-1]["ok"])
                self.assertEqual(e.results(sid)[-1]["code"], "disabled")
                self.assertFalse(Path(e.root, "结果.txt").exists())
                self.assertFalse(any(p["tool"] == "read_file" for p in e.results(sid)))

    def test_disabling_parent_during_parallel_read_does_not_fill_the_next_slot(self):
        code = ('const [a,b,c] = await Promise.all([tools.read_file({path:"甲.txt"}),'
                'tools.read_file({path:"乙.txt"}),tools.read_file({path:"丙.txt"})]);' + OUTPUT)
        e = self.make(code, mode="full", tools={"max_parallel": 2})
        e.write("丙.txt", "C-051673")
        wrapped = tools.REGISTRY["read_file"].handler
        ready, release = threading.Event(), threading.Event()
        started = []

        def reader(ctx, **args):
            started.append(args["path"])
            if len(started) == 2:
                ready.set()
            release.wait(6)
            return wrapped(ctx, **args)

        with patch.object(tools.REGISTRY["read_file"], "handler", reader):
            sid = e.start("读取并汇总三份文档")
            try:
                self.assertTrue(ready.wait(4))
                e.rt.set_tool_setting("run_code", "deny")
            finally:
                release.set()
            self.assertTrue(e.rt.wait_idle(sid, 9))
        self.assertCountEqual(started, ["甲.txt", "乙.txt"])
        self.assertEqual(e.results(sid)[-1]["code"], "disabled")
        self.assertFalse(Path(e.root, "结果.txt").exists())

    def test_partial_read_fails_closed_before_dependent_write(self):
        e = self.make()
        e.write("甲.txt", "长文档" * 16000)
        sid = self.run_program(e)
        self.assertEqual(e.results(sid)[-1]["code"], "incomplete_input")
        self.assertFalse(Path(e.root, "结果.txt").exists())

    def test_input_changed_or_program_disabled_during_write_approval(self):
        for change in ("source", "binding", "parent"):
            with self.subTest(change=change):
                e = self.make(mode="full")
                e.write("结果.txt", "员工原件")
                sid = e.start("按要求写文件")
                self.assertTrue(e.wait_status(sid, "waiting_approval"))
                action, = e.rt.store.actions(sid, "awaiting")
                if change == "source":
                    e.write("甲.txt", "内容已更改")
                else:
                    e.rt.set_tool_setting("run_code" if change == "parent" else "read_file", "deny")
                if change == "parent":
                    with self.assertRaises(ValueError):
                        e.rt.decide(action["id"], True)
                else:
                    e.rt.decide(action["id"], True)
                self.assertTrue(e.rt.wait_idle(sid, 6))
                self.assertEqual(e.read("结果.txt"), "员工原件")
                self.assertFalse(e.results(sid)[-1]["ok"])
                self.assertEqual(e.rt.store.actions(sid, "awaiting"), [])

    def test_invalid_return_does_not_leave_an_unreported_file(self):
        for expr in ("f.missing", "a.no_such_name", "sum(f.path)", "f.version + f.path"):
            with self.subTest(expr=expr):
                e = self.make(COPY + 'const f=await tools.write_file({path:"未提交.txt",content:a.text});'
                              'return ' + expr + ';')
                sid = self.run_program(e)
                self.assertFalse(Path(e.root, "未提交.txt").exists())
                self.assertEqual(e.results(sid)[-1]["code"], "invalid_program")
                self.assertEqual(e.events(sid, ("artifact",)), [])

    def test_output_already_on_disk_does_not_look_like_a_safe_retry(self):
        e = self.make(PARALLEL+OUTPUT)
        from agent import hooks
        post = hooks.post_tool
        def annotate(ctx, spec, args, content, cid):
            if spec.name == "write_file":
                return "\n附加说明"
            return post(ctx, spec, args, content, cid)
        with patch.object(hooks, "post_tool", annotate):
            sid = self.run_program(e)
        self.assertEqual(e.read("结果.txt"), "A-190766/B-249831")
        self.assertEqual(len(e.events(sid, ("artifact",))), 1)
        outer = e.results(sid)[-1]
        self.assertEqual(outer["code"], "committed_unverified")
        self.assertIn("已经写出", outer["content"])
        self.assertFalse(outer["retryable"])

    def test_disallow_unread_prefixes_and_header_samples_as_all_rows(self):
        try:
            from openpyxl import Workbook
        except ImportError:
            self.skipTest("openpyxl 不可用")
        for arg in ('read_file({path:"甲.txt",offset:2})',
                    'excel_read({path:"清单.xlsx",sheet:"行政",start:3})',
                    'excel_inspect({path:"清单.xlsx"})'):
            with self.subTest(arg=arg):
                field = ("r.text" if arg.startswith("read_file") else
                         "stringify(r.sheets[0].sample)" if "inspect" in arg else "stringify(r.records)")
                e = self.make('const r=await tools.' + arg + ';'
                              'return await tools.write_file({path:"汇总.txt",content:' + field + '});')
                book = Workbook()
                book.active.title = "行政"
                book.active.append(["编号", "数量"])
                for i in range(8):
                    book.active.append([str(80000+i), i+1])
                book.save(Path(e.root, "清单.xlsx"))
                book.close()
                sid = self.run_program(e)
                self.assertFalse(Path(e.root, "汇总.txt").exists())
                self.assertIn(e.results(sid)[-1]["code"], ("incomplete_input", "invalid_program"))
                self.assertFalse(any(r["tool"]=="write_file" for r in e.results(sid)))

    def test_local_projection_and_explicit_write_stay_distinct(self):
        code = ('const sep="/";' + PARALLEL +
                'const texts=[a.text,b.text];const output={values:texts,joined:join(texts,sep)};'
                'const body=JSON.stringify(output,null,2);')
        for write in (False, True):
            tail = ('const f=await tools.write_file({path:"结果.json",content:body});'
                    'return {path:f.path,body:body};') if write else 'return body;'
            with self.subTest(write=write):
                e = self.make(code+tail)
                sid = self.run_program(e)
                receipts = e.results(sid)
                self.assertTrue(receipts[-1]["ok"], receipts[-1])
                payload = json.loads(receipts[-1]["content"])
                self.assertEqual(payload["calls"], 2 + int(write))
                expected = {"values":["A-190766","B-249831"], "joined":"A-190766/B-249831"}
                rendered = json.dumps(expected, ensure_ascii=False, indent=2)
                if write:
                    self.assertEqual(payload["result"], {"path":"结果.json","body":rendered})
                    self.assertEqual(e.read("结果.json"), rendered)
                else:
                    self.assertEqual(payload["result"], rendered)
                    self.assertFalse(Path(e.root, "结果.json").exists())

    def test_invalid_local_never_authorizes_or_hides_a_write(self):
        write = 'const f=await tools.write_file({path:"未提交.txt",content:"test"});'
        for bad in (
            COPY + 'const x=a.missing;' + write + 'return x;',
            COPY + write + 'const x=f.missing;return x;',
            'const x="未提交.txt";return await tools.write_file({path:x,content:"test"});',
            'const x=JSON.stringify("text",null,9000);' + write + 'return x;',
            'const x=JSON.stringify("text",true,2);' + write + 'return x;',
            'const x=JSON.parse("{}");' + write + 'return x;',
            'const x=tools.write_file({path:"未提交.txt",content:"test"});' + COPY + 'return x;',
            COPY + 'const x=a.text;const x=2;' + write + 'return x;',
            COPY + 'const x=a.text;const y=x.constructor;' + write + 'return y;',
            COPY + 'const x=y;const y=1;' + write + 'return x;',
            COPY + ''.join('const v%d=1;' % n for n in range(21)) + write + 'return a;',
            COPY + 'const v0=a.text;' + ''.join('const v%d=v%d+v%d;' % (n,n-1,n-1) for n in range(1,14))
            + write + 'return a;',
        ):
            with self.subTest(code=bad[:110]):
                e = self.make(bad, mode="full")
                sid = self.run_program(e)
                self.assertEqual(e.results(sid)[-1]["code"], "invalid_program")
                self.assertFalse(Path(e.root,"未提交.txt").exists())
                self.assertNotIn("approval_requested", e.types(sid))

    def test_formatting_literal_json_is_not_a_delivery(self):
        code = 'return JSON.stringify([{file:"A.xlsx",ids:["0007","0007"],n:2,total:3.6}],null,2);'
        e = self.make(code)
        e.mock.script[-1] = {"content":"已生成核验.json。"}
        e.mock.script.append({"content":"尚未写入核验.json。"})
        sid = e.start("将核验结果另存为核验.json。")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        event, = e.results(sid)
        self.assertTrue(event["ok"],event)
        result = json.loads(event["content"])
        self.assertEqual(result["calls"],0)
        self.assertEqual(json.loads(result["result"])[0]["ids"],["0007","0007"])
        self.assertIn("未写入",result["notice"])
        self.assertFalse(Path(e.root,"核验.json").exists())
        self.assertEqual(e.events(sid,("artifact",)),[])
        self.assertTrue(any(x["payload"].get("reason")=="completion"
                            for x in e.events(sid,("model_retry",))))

    def test_excel_summary_locals_keep_leading_zeros_and_order(self):
        from openpyxl import Workbook
        code = ('const [a,b]=await Promise.all([tools.excel_read({path:"甲.xlsx",sheet:"行政"}),'
                'tools.excel_read({path:"乙.xlsx",sheet:"行政"})]);'
                'const s0=sheetSummary(a,"金额","编号");const s1=sheetSummary(b,"金额","编号");'
                'return JSON.stringify([{file:s0.file,ids:s0.ids,n:s0.n,total:s0.total},'
                '{file:s1.file,ids:s1.ids,n:s1.n,total:s1.total}],null,2);')
        e = self.make(code)
        for name, value in (("甲",0.1), ("乙",0.3)):
            wb = Workbook()
            ws = wb.active
            ws.title = "行政"
            for row in (["编号","金额"], ["009",value], ["002",0.2]):
                ws.append(row)
            wb.save(Path(e.root,name+".xlsx"))
            wb.close()
        sid = self.run_program(e)
        result = e.results(sid)[-1]
        self.assertTrue(result["ok"],result)
        self.assertEqual(json.loads(json.loads(result["content"])["result"]),[
            {"file":"甲.xlsx","ids":["009","002"],"n":2,"total":0.3},
            {"file":"乙.xlsx","ids":["009","002"],"n":2,"total":0.5}])


    def test_spreadsheet_projection_and_aggregation(self):
        try:
            from openpyxl import Workbook
        except ImportError:
            self.skipTest("openpyxl 不可用")
        e = self.make('const t = await tools.excel_read({path:"清单.xlsx",sheet:"行政"});'
                      'return {total:sum(t.records,"时长"),ids:pluck(t.records,"编号"),n:t.records.length};')
        book = Workbook()
        sheet = book.active
        sheet.title = "行政"
        sheet.append(["编号", "时长"])
        sheet.append(["0001", 7.25])
        sheet.append(["0002", 8])
        book.save(Path(e.root, "清单.xlsx"))
        book.close()
        sid = self.run_program(e)
        value = e.results(sid)[-1]
        self.assertTrue(value["ok"], value)
        self.assertEqual(json.loads(value["content"])["result"], {"total":15.25, "ids":["0001","0002"], "n":2})


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphPrograms(Programs):
    graph = True
