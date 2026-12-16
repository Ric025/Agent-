"""长任务和恢复期间，不能把同名但不同版本的材料拼成一份。"""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from agent import filecontext, visualnotes
from agent.loop import Runner
from agent.tools import REGISTRY, ToolError, to_text
from helpers import Case
from test_doctext import tc, NEED_LG, NEED_PIL, png


NAME = "交接.txt"
OLD = "交接码 123456\n" + "A" * 189 + "\n交接码 678901"
NEW = OLD.replace("123456", "456789").replace("678901", "901234")


class ReadVersion(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([], mode="full")
        self.sid = self.e.new_session()
        self.store = self.e.rt.store
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx

    def request(self, name):
        return self.store.add_event(self.sid, "user_message", {
            "text": "逐份核对全文并抄录交接码原值。", "files": [name]})["seq"]

    def submit(self, name, tool="read_file", **kw):
        result = REGISTRY[tool].handler(self.ctx, path=name, **kw)
        body = to_text(result, 100000)[0]
        self.assertNotIn("source_version", body)
        p = dict(tool=tool, content=body, ok=True, **getattr(result, "extra", {}))
        if getattr(result, "image", None):
            p["image"] = result.image
        return self.store.add_event(self.sid, "tool_result", p)["seq"]

    def notice(self):
        return filecontext.coverage_notice(self.store, self.sid, self.store.last_seq() + 1, "已全部读完")

    def test_two_halves_require_same_source_even_after_replacing_with_same_size_and_mtime(self):
        turn = self.request(NAME)
        path = self.e.write(NAME, OLD)
        st = os.stat(path)
        self.submit(NAME, max_chars=200)
        os.replace(self.e.write("临时.txt", NEW), path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.submit(NAME, offset=200)
        self.assertIn("offset=0", self.notice() or "")
        self.submit(NAME, max_chars=200)
        self.assertIsNone(self.notice())
        self.assertEqual(visualnotes._records(self.store, self.sid, turn)[0][NAME], {"456789", "901234"})

    def test_old_receipt_without_version_cannot_fill_a_new_receipt(self):
        self.request(NAME)
        self.store.add_event(self.sid, "tool_result", {
            "tool": "read_file", "ok": True, "content": json.dumps(
                dict(path=NAME, text=OLD[:200], offset=0, truncated=True, total_chars=len(OLD)))})
        self.e.write(NAME, NEW)
        self.submit(NAME, offset=200)
        self.assertIn("offset=0", self.notice() or "")

    def test_file_replaced_or_removed_after_last_read_is_not_closed_or_reopened(self):
        for change in ("replace", "delete"):
            with self.subTest(change=change):
                self.request(NAME)
                path = self.e.write(NAME, OLD)
                self.submit(NAME)
                if change == "replace":
                    os.replace(self.e.write("新版.txt", NEW), path)
                else:
                    os.unlink(path)
                # 历史记录只反映当时发生的事。正在提交的新答复要和此刻的附件核对。
                self.assertIsNone(self.notice())
                reply, retry, meta = filecontext.review(self.e.rt, self.sid, NAME + " 123456 678901\n已全部读完。", {"read_file"})
                self.assertIsNone(retry)
                self.assertIn(NAME, reply)
                self.assertNotIn("123456", reply)
                self.assertNotIn("已全部读完", reply)
                self.assertIn("版本", meta["file_warning"])

    def test_change_during_a_read_is_reported_to_agent(self):
        self.request(NAME)
        path = self.e.write(NAME, OLD)
        from agent.tools import fs
        real = fs.read_doc

        def swap(*a, **kw):
            doc = real(*a, **kw)
            os.replace(self.e.write("新版.txt", NEW), path)
            return doc

        with patch.object(fs, "read_doc", swap), self.assertRaisesRegex(ToolError, "变化"):
            REGISTRY["read_file"].handler(self.ctx, path=NAME)

    def test_cross_drive_read_is_external_even_when_relative_path_cannot_be_formed(self):
        import ntpath
        import tempfile
        from pathlib import Path
        from agent import policy
        from agent.tools import office
        with self.assertRaises(ValueError):
            ntpath.relpath(r"D:\报销\凭证.txt", r"C:\工作区")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / NAME
            path.write_bytes(OLD.encode("utf-8"))        # 不用 write_text：Windows 上会把换行写成 \r\n
            def approved(tool, **args):
                action = self.store.add_action(self.sid, 1, "test-" + tool, tool, args, "read_outside", "running")
                self.ctx.action_id = action["id"]
                return REGISTRY[tool].handler(self.ctx, **args)

            # 模拟 Windows 两个不同的盘符，实际数据只来自临时测试文件。
            with patch.object(policy, "relpath", side_effect=ValueError("path is on a different mount")):
                result = approved("read_file", path=str(path))
                self.assertEqual(result["text"], OLD)
                self.assertFalse(result.extra["source_local"])
                self.assertEqual(result["path"], str(path))
                self.assertEqual(office._shown(self.ctx, str(path), "外部库/交接.txt"), "外部库/交接.txt")
                listing = approved("list_dir", path=str(path.parent))
                self.assertIn(NAME, [it["name"] for it in listing["items"]])
                hits = approved("search_files", path=str(path.parent), query="交接")
                self.assertTrue(hits["name_matches"])

    def check_receipts(self, make):
        e = make([tc(("read_file", {"path": NAME, "max_chars": 200})),
                  tc(("read_file", {"path": NAME, "offset": 200})), {"content": "全部读完。"}], mode="full")
        e.write(NAME, OLD)
        sid = e.start("请读完 " + NAME + " 的全文。")
        self.assertTrue(e.wait_status(sid, "done"))
        events = e.results(sid)
        self.assertEqual(len(events), 2)
        for event in events:
            self.assertTrue(event["ok"], event["content"][:80])
            self.assertTrue(event.get("source_version"))
            self.assertEqual(event["source_version"], events[0]["source_version"])
            self.assertNotIn(event["source_version"], event["content"])
        self.assertIsNone(filecontext.coverage_notice(e.rt.store, sid, e.rt.store.last_seq()+1, "全部读完。"))

    def test_receipts_builtin(self):
        self.check_receipts(self.env)

    @NEED_LG
    def test_receipts_langgraph(self):
        self.check_receipts(self.lg_env)

    @NEED_PIL
    def test_image_receipt_keeps_preview_and_preserves_original_bytes(self):
        import base64
        from pathlib import Path
        name = "扫描.png"
        e = self.env([tc(("read_file", {"path": name})), {"content":"已查看。"}], mode="full",
                     model={"caps":{"vision":True}})
        raw = png()
        with open(os.path.join(e.root, name), "wb") as f:
            f.write(raw)
        sid = e.start("看这张图 " + name)
        self.assertTrue(e.wait_status(sid, "done"))
        result = e.results(sid)[0]
        self.assertTrue(base64.b64decode(result["image"].split(",", 1)[1]))
        self.assertEqual((Path(e.root) / name).read_bytes(), raw)
        self.assertTrue(result.get("source_version"))

    def test_excel_and_text_reads_share_one_revision(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("没有安装 openpyxl")
        name = "工作簿.xlsx"
        self.request(name)
        book = openpyxl.Workbook()
        sheet = book.active
        for i in range(8):
            sheet.append(["列" if not i else str(i)])
        path = os.path.join(self.e.root, name)
        book.save(path)
        self.submit(name, "excel_inspect")
        self.submit(name, "excel_read", sheet=sheet.title, start=4)
        self.submit(name)
        versions = [x.get("source_version") for x in self.e.results(self.sid)]
        self.assertTrue(versions[0])
        self.assertEqual(len(set(versions)), 1)
        sheet.cell(3, 1).value = "新版"
        book.save(path)
        book.close()
        self.submit(name, "excel_read", sheet=sheet.title, start=4)
        self.assertIn(name, self.notice() or "")
