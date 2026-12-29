"""实际经过两个工具内核，检查超时、错误分类与回执一致性。"""
import json
import time
import unittest
from unittest.mock import patch

from agent import cancellation, tools
from helpers import Case, HAS_LG, LG_SKIP
from test_subagents import tc
from test_tool_batch import read


class ReceiptContracts(unittest.TestCase):
    def test_private_spill_is_exclusive_rejects_redirects_and_cleans_up_failed_writes(self):
        import os
        from pathlib import Path
        import tempfile
        from agent import reading
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            one = reading._save_full(root, "s_first", "第一份")
            two = reading._save_full(root, "s_first", "第二份")
            self.assertNotEqual(one, two)
            self.assertEqual((root / one).read_text(encoding="utf-8"), "第一份")
            with self.assertRaises(UnicodeError):
                reading._save_full(root, "s_first", "\ud800")
            self.assertEqual(len(list((root / one).parent.iterdir())), 2)
            with patch.object(os, "supports_dir_fd", set()):
                copy = reading._save_full(root, "s_new", "另一份")
                self.assertEqual((root / copy).read_text(encoding="utf-8"), "另一份")
            if os.name == "posix":
                # 模拟用户把暂存目录改为链接，即使指向同一工作区也不应写入。
                alt = root / "其他"
                alt.mkdir(mode=0o700)
                second = (root / one).parent.with_name((root / one).parent.name.replace("s_first", "s_second"))
                second.symlink_to(alt, target_is_directory=True)
                with self.assertRaises(OSError):
                    reading._save_full(root, "s_second", "第三份")
                with patch.object(os, "supports_dir_fd", set()), self.assertRaises(OSError):
                    reading._save_full(root, "s_second", "第三份")
                self.assertEqual(list(alt.iterdir()), [])


    def setUp(self):
        tools.load_all()

    def test_all_registered_tools_reject_non_results_before_recording(self):
        from agent.toolflow import check_output
        for name, tool in tools.REGISTRY.items():
            with self.subTest(name=name):
                self.assertIsNotNone(tool.output_schema)
                for invalid in (None, object(), float("nan")):
                    with self.assertRaises(tools.ToolError) as err:
                        check_output(tool, invalid)
                    self.assertEqual(err.exception.code, "invalid_output")
        # 纯文字可以是 JSON 形式的文档内容，不再解析成对象；结构化工具需验证原始内容。
        check_output(tools.REGISTRY["browser_look"], '{"title": "示例网页"}')
        check_output(tools.REGISTRY["kb_search"], tools.WithData("内容", {"hits":[]}))
        with self.assertRaises(tools.ToolError):
            check_output(tools.REGISTRY["kb_search"], tools.WithData("内容", {"hits": [float("nan")]}))
        with self.assertRaises(tools.ToolError):
            check_output(tools.REGISTRY["browser_look"], {"title": "这个字段不能代替文本"})

    def test_variant_keeps_output_contract_and_does_not_change_the_registered_tool(self):
        from agent.tools import browser
        from types import SimpleNamespace
        original = tools.REGISTRY["browser_look"]
        with patch.object(browser, "_vision", return_value=True):
            with_image = original.variant(object(), original)
        self.assertIn("image", with_image.props)
        self.assertNotIn("image", original.props)
        original_desktop = tools.REGISTRY["desktop_look"]
        with patch("agent.capability.get", side_effect=RuntimeError("没有模型")):
            without = original_desktop.variant(SimpleNamespace(rt=None), original_desktop)
        self.assertNotIn("image", without.props)
        self.assertIn("image", original_desktop.props)
        for variant, base in ((with_image, original),(without, original_desktop)):
            self.assertIsNotNone(variant.output_schema)
            self.assertEqual(variant.output_schema, base.output_schema)
            self.assertIs(variant.handler,base.handler)
            self.assertIs(variant.display,base.display)
            self.assertIsNone(variant.variant)


    def test_missing_or_malformed_fields_never_count_as_success(self):
        from agent.toolflow import check_output
        for name, incomplete in {
                "edit_file": {"path": "a", "version": True},
                "search_files": {"name_matches": ["a"], "content_matches": [{"file": "a", "line": "x"}]},
                "move_file": {"moved": "a"}, "save_copy": {"from": "a"},
                "restore_file": {"restored": "a", "from": "2", "versions": [False]},
                "delete_file": {"deleted": "a"},
                "excel_diff": {"output": "a.xlsx", "version": "1"},
                "excel_query": {"source": {"path": "a.xlsx"}, "columns": [], "rows": [],
                                "rows_total": 4, "rows_used": 2},
                "write_pptx": {"path": "b.pptx", "version": 1},
                "pptx_outline": {"slides_total": 1, "path": "b", "slides": ["fake"]},
                "xlsx_chart": {"path": "a", "chart": "a", "version": 2, "sheet": "b"},
                "pptx_chart": {"path": "a", "chart": "a", "version": 1, "slide": "b"},
                "kb_list": {"libraries": [], "files": [1]},
        }.items():
            with self.subTest(name=name):
                for payload in (incomplete, json.dumps(incomplete), "not json"):
                    with self.assertRaises(tools.ToolError) as err:
                        check_output(tools.REGISTRY[name], payload)
                    self.assertEqual(err.exception.code, "invalid_output")
                    self.assertNotIn("fake", str(err.exception))

    def test_delivery_version_comes_only_from_an_intact_receipt(self):
        from agent.toolflow import result_details
        for name in ("edit_file", "excel_diff", "write_pptx", "xlsx_chart", "pptx_chart"):
            with self.subTest(name=name):
                key = "output" if name == "excel_diff" else "path"
                text = json.dumps({key: "交付件", "version": 2})
                self.assertEqual(result_details(name, text, False, None)["delivery"],
                                 {"path":"交付件", "version":2})
                for body in (text[:-1], '{}', json.dumps({key: "x", "version": True})):
                    self.assertNotIn("delivery", result_details(name, body, True, None) or {})



class Contract(Case):
    lg = False

    def make(self, *calls, **cfg):
        e = (self.lg_env if self.lg else self.env)([tc(*calls), {"content": "已返回结果"}], **cfg)
        for path in ("短.txt", "慢.txt", "尾.txt"):
            e.write(path, "内部编号 135711")
        return e

    def test_long_read_still_returns_an_offset_when_private_cache_unavailable(self):
        e = self.make(("read_file", {"path": "长.txt", "max_chars": 20000}), budgets={"tool_result_chars": 1000})
        e.write("长.txt", "甲" * 9000)
        e.write(".agent/scratch", "已有的普通文件")
        result, = self.run_check(e)
        self.assertTrue(result["ok"] and result["truncated"])
        value = json.loads(result["content"])
        self.assertNotIn("完整内容在", value["notice"])
        self.assertEqual(value["next_offset"], len(value["text"]))
        self.assertEqual(result["progress"]["next"]["offset"], value["next_offset"])
        self.assertTrue(result["progress"]["partial"])
        self.assertTrue(0 < value["next_offset"] < 1000)
        self.assertEqual(e.read(".agent/scratch"), "已有的普通文件")

    def test_completed_write_is_not_retried_if_oversize_receipt_cannot_be_cached(self):
        e = self.make(("write_file", {"path": "记录.txt", "content": "只写一次"}),
                      budgets={"tool_result_chars": 1000})
        fn = tools.REGISTRY["write_file"]
        put = fn.handler
        def verbose(ctx, **args):
            return dict(put(ctx, **args), note="附加回执" * 500)
        with patch.object(fn, "handler", verbose), patch("agent.reading._save_full", side_effect=PermissionError):
            result, = self.run_check(e)
        self.assertEqual(e.read("记录.txt"), "只写一次")
        self.assertTrue(result["ok"] and result["truncated"])
        self.assertIn("不要重复写入", result["content"])
        self.assertFalse(result["retryable"])
        self.assertEqual(len(e.rt.store.q("SELECT id FROM artifacts")), 1)

    def test_large_workspace_read_continues_by_offset_without_a_spill(self):
        """版本 38：读工作区里的文件，截短后带着续读位置沿用原路径，不往 .agent/scratch 另存一份（以前只有附件这样）。"""
        import os
        e = self.make(("read_file", {"path": "长.txt", "max_chars": 20000}), budgets={"tool_result_chars": 1000})
        raw = "九月份交接单\n" * 1200
        e.write("长.txt", raw)
        result, = self.run_check(e)
        self.assertTrue(result["ok"] and result["truncated"])
        self.assertLessEqual(len(result["content"]), 1000)
        data = json.loads(result["content"])
        self.assertIn("本批已截断", data["notice"])
        self.assertNotIn("scratch", data["notice"])
        self.assertGreater(data["next_offset"], 100)
        self.assertEqual(data["text"], raw[:data["next_offset"]])            # 给出去的字和续读位置对得上，接着读不丢不重
        self.assertFalse(os.path.exists(os.path.join(e.root, ".agent", "scratch")))

    def test_large_result_without_offsets_spill_is_private_and_complete(self):
        """没有续读位置的结果（搜索）截短时，完整的那份存在只有自己能读的暂存目录里。"""
        import os
        from pathlib import Path
        e = self.make(("search_files", {"query": "交接单"}), budgets={"tool_result_chars": 1000})
        for i in range(40):
            e.write("交接%02d.txt" % i, "九月份交接单第 %d 份：库存、在途、应收逐项核对无误。\n" % i)
        old = os.umask(0o022)
        try:
            result, = self.run_check(e)
        finally:
            os.umask(old)
        self.assertTrue(result["ok"] and result["truncated"])
        rel = result["content"].split("完整内容在 ")[1].split("，")[0]
        full = Path(e.root) / rel
        self.assertTrue(rel.startswith(".agent/scratch/"))
        saved = json.loads(e.read(rel))
        self.assertGreaterEqual(len(saved["content_matches"]), 20)
        self.assertGreater(len(e.read(rel)), 1000)
        if os.name == "posix":
            self.assertEqual(full.stat().st_mode & 0o077, 0)
            self.assertEqual(full.parent.stat().st_mode & 0o077, 0)


    def run_check(self, e):
        sid = e.start("核对材料")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        results = e.results(sid)
        for p in results:
            self.assertIsInstance(p["code"], str)
            self.assertEqual(p["ok"], p["code"] == "ok")
            self.assertIs(type(p["retryable"]), bool)
            if p["action_id"]:
                record = e.rt.store.action(p["action_id"])
                if record["state"] in ("done", "failed"):
                    self.assertEqual(record["result"]["code"], p["code"])
        return results


    def test_spurious_excel_offsets_do_not_drip_short_row_fragments(self):
        """模型把 row_offset 当行号累加时，两次相同的完整行已足够。"""
        from pathlib import Path
        import openpyxl
        from agent import toolsets
        from test_office_intake import fingerprint
        name = "行政费用.xlsx"
        first = {"path": name, "sheet": "行政", "start": 1, "limit": 200}
        args = [dict(first, row_offset=i) for i in (1, 2, 3)]
        args.extend((dict(first, start=2), dict(first, row_offset=0)))
        e = (self.lg_env if self.lg else self.env)(
            [tc(("excel_read", a)) for a in args] + [{"content": "已返回结果"}], mode="full")
        f = Path(e.root, name)
        wb = openpyxl.Workbook()
        wb.active.title = "行政"
        wb.active.append(["编号", "金额"])
        for n in range(1, 19):
            wb.active.append(["%05d" % n, n])
        wb.save(f)
        wb.close()
        before = fingerprint(f)
        sid = e.start("核对费用")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        out = e.results(sid)
        self.assertEqual(len(out), 5)
        self.assertEqual([x["ok"] for x in out], [True, True, False, True, True])
        for record in out[:2]:
            body = json.loads(record["content"])
            self.assertNotIn("row_fragment", body)
            self.assertTrue(body["row_offset_ignored"])
            self.assertEqual(body["records"], [{"编号": "00001", "金额": "1"}])
            self.assertEqual(body["next_start"], 2)
            self.assertIn("next_row_offset", body["notice"])
        self.assertEqual(out[2]["content"], toolsets.GUARD_TEXT)
        self.assertEqual(json.loads(out[3]["content"])["records"][0]["编号"], "00002")
        self.assertEqual(len(json.loads(out[-1]["content"])["records"]), 18)
        self.assertEqual(before, fingerprint(f))

    def test_sheet_fragment_offsets_never_collapse_real_page_boundaries(self):
        from agent.toolsets import LoopGuard
        g = LoopGuard(2)
        first = {"path": "表.xlsx", "sheet": "行政", "start": 1, "limit": 200}
        for pos in range(0, 6000, 100):
            args = dict(first, row_offset=pos)
            self.assertFalse(g.check("excel_read", args))
            g.record("excel_read", args, True, json.dumps({"row_offset":pos, "row_fragment":"甲" * 100}))
        brief = json.dumps({"row_offset_ignored": True, "records":[{"编号":"00111"}]}, ensure_ascii=False)
        g.record("excel_read", dict(first, row_offset=1), True, brief)
        self.assertEqual(g.check("excel_read",dict(first, row_offset=2)), 2)
        self.assertFalse(g.check("excel_read", first))
        self.assertFalse(g.check("excel_read", dict(first, start=2, row_offset=2)))
        self.assertFalse(g.check("excel_read", dict(first, sheet="其他", row_offset=2)))
        g.reset()
        self.assertFalse(g.check("excel_read",dict(first, row_offset=2)))
        g = LoopGuard(3)
        for n in (1, 2):
            g.record("excel_read", dict(first, row_offset=n), True, brief.replace("00111",str(n)))
        self.assertFalse(g.check("excel_read", dict(first, row_offset=3)))

    def test_unknown_invalid_and_success(self):
        e = self.make(("x_unknown", {}), ("read_file", {"path": 12}),
                      ("read_file", {"path": "短.txt", "unsafe": True}), read("尾.txt"))
        receipts = self.run_check(e)
        self.assertEqual([p["code"] for p in receipts], ["tool_not_found", "invalid_input", "invalid_input", "ok"])
        self.assertFalse(any(p["retryable"] for p in receipts))
        self.assertIn("135711", json.loads(receipts[-1]["content"])["text"])

    def test_invalid_output_drops_malformed_read_before_evidence(self):
        e = self.make(read("短.txt"), read("慢.txt"), read("尾.txt"))
        fn = tools.REGISTRY["read_file"].handler

        def malformed(ctx, path, **kw):
            if path == "短.txt":
                return {"path": "短.txt", "text": ["伪造"]}
            if path == "慢.txt":
                return {"text": "伪造"}
            return fn(ctx, path, **kw)
        with patch.object(tools.REGISTRY["read_file"], "handler", malformed):
            out = self.run_check(e)
        self.assertEqual([p["code"] for p in out], ["invalid_output", "invalid_output", "ok"])
        self.assertNotIn("伪造", str(out))

    def test_deadline_is_local_and_cannot_leak_to_next_operation(self):
        for width in (1, 3):
            with self.subTest(width=width):
                e = self.make(read("短.txt"), read("慢.txt"), read("尾.txt"),
                              tools={"max_parallel": width, "timeouts": {"read_file": .12}})
                fn = tools.REGISTRY["read_file"].handler
                stopped = []

                def reader(ctx, path, **kw):
                    if path == "慢.txt":
                        end = time.monotonic() + 1
                        try:
                            while time.monotonic() < end:
                                cancellation.checkpoint()
                                time.sleep(.01)
                        except cancellation.Cancelled:
                            stopped.append(path)
                            raise
                    return fn(ctx, path, **kw)
                with patch.object(tools.REGISTRY["read_file"], "handler", reader):
                    results = self.run_check(e)
                self.assertEqual(stopped, ["慢.txt"])
                self.assertEqual([p["code"] for p in results], ["ok", "timeout", "ok"])
                self.assertTrue(results[1]["retryable"])
                self.assertIn("超时", results[1]["content"])
                self.assertNotIn("source_version", results[1])

    def test_clipped_receipts_expose_only_the_returned_range_and_cursor(self):
        e = self.make(("list_dir", {"path":"."}), ("read_file", {"path":"短.txt","max_chars":300}),
                      ("write_file", {"path":"新建.txt","content":"只写一份"}))
        e.write("短.txt", "合成资料。" * 200)
        listing, doc, created = self.run_check(e)
        self.assertEqual(listing["progress"]["items"], 3)
        raw = json.loads(doc["content"])
        self.assertTrue(doc["progress"]["partial"])
        self.assertEqual(doc["progress"]["characters"], [0,len(raw["text"])])
        self.assertEqual(doc["progress"]["next"]["offset"], raw["next_offset"])
        self.assertNotIn("合成资料", str(doc["progress"]))
        self.assertEqual(created["delivery"], {"path":"新建.txt","version":1})
        for receipt in (listing,doc,created):
            saved = e.rt.store.action(receipt["action_id"])["result"]
            self.assertEqual(saved["retryable"], receipt["retryable"])
            for key in ("progress","delivery","source_version"):
                self.assertEqual((saved.get("extra") or {}).get(key), receipt.get(key))

    def test_queries_and_writes_reject_broken_receipts_without_blind_retry(self):
        e = self.make(("list_dir", {"path":"."}), ("write_file", {"path":"新建.txt","content":"只写一次"}))
        put = tools.REGISTRY["write_file"].handler
        def bad_write(ctx, **kw):
            val = put(ctx, **kw)
            return {"path":val["path"],"version":"无效"}
        with patch.object(tools.REGISTRY["list_dir"], "handler", return_value={"items":None}), \
                patch.object(tools.REGISTRY["write_file"], "handler", bad_write):
            query, write = self.run_check(e)
        self.assertEqual(query["code"], "invalid_output")
        self.assertIn(write["code"], ("invalid_output","committed_unverified"))
        self.assertFalse(write["retryable"])
        self.assertNotIn("delivery", write)
        self.assertEqual(e.read("新建.txt"), "只写一次")
        self.assertEqual(len(e.rt.store.q("SELECT id FROM artifacts")),1)

    def test_late_result_does_not_validate_as_read_or_replay_write(self):
        e = self.make(read("慢.txt"), ("write_file", {"path": "新文件.txt", "content": "输出"}),
                      tools={"timeouts": {"read_file": .02, "write_file": .01}})
        slow_read, write = tools.REGISTRY["read_file"].handler, tools.REGISTRY["write_file"].handler
        written = []

        def slow(ctx, **kw):
            value = slow_read(ctx, **kw)
            time.sleep(.05)
            return value

        def delayed_receipt(ctx, **kw):
            value = write(ctx, **kw)
            written.append(ctx.action_id)
            time.sleep(.05)
            return value

        with patch.object(tools.REGISTRY["read_file"], "handler", slow), \
                patch.object(tools.REGISTRY["write_file"], "handler", delayed_receipt):
            results = self.run_check(e)
        self.assertEqual([p["code"] for p in results], ["timeout", "ok"])
        self.assertEqual(written, [results[1]["action_id"]])
        self.assertEqual(e.read("新文件.txt"), "输出")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphContract(Contract):
    lg = True
