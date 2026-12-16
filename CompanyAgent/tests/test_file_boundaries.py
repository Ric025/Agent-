"""办公文件的检索、精确替换和 Windows 设备名。只读本测试的合成数据。"""
import codecs
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent import policy
from agent.tools import ToolError
from test_tools import ToolCase


class Search(ToolCase):
    def test_search_does_not_follow_files_out_of_scope(self):
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other, "外部.txt")
            outside.write_text("交接记录在这里", encoding="utf-8")
            try:
                Path(self.p("交接-引用.txt")).symlink_to(outside)
                Path(self.p("失效.txt")).symlink_to(outside.with_suffix(".csv"))
            except OSError as exc:
                self.skipTest(str(exc))
            self.e.write("已授权.txt", "交接记录 1")
            result = self.run_tool("search_files", query="交接")
            self.assertEqual(result["name_matches"], [])
            self.assertEqual([hit["file"] for hit in result["content_matches"]], ["已授权.txt"])
            self.assertNotIn(str(outside), str(result))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "需要可创建管道的本地文件系统")
    def test_search_skips_fifo_before_open(self):
        pipe = self.p("队列.txt")
        os.mkfifo(pipe)
        real = open

        def check(path, *args, **kwargs):
            if str(path) == pipe:
                self.fail("不应尝试打开管道")
            return real(path, *args, **kwargs)

        with patch("builtins.open", check):
            self.assertFalse(self.run_tool("search_files", query="队列")["name_matches"])

    def test_search_reports_partial_results(self):
        self.e.write("交接.txt", "交接\n" * 42)
        result = self.run_tool("search_files", query="交接")
        self.assertEqual(len(result["content_matches"]), 40)
        self.assertTrue(result["truncated"])
        self.assertIn("40", result["note"])

    def test_stopped_search_yields_no_partial_success(self):
        self.e.write("交接.txt", "交接\n" * 4)
        self.ctx.runner.live().pause = True
        with self.assertRaisesRegex(ToolError, "中断"):
            self.run_tool("search_files", query="交接")


class Edit(ToolCase):
    def test_preserves_file_format_including_bom(self):
        src = "交接目录\r\n一线\r\n二线\r\n结束\r\n"
        for i, (enc, bom) in enumerate([("utf-8", codecs.BOM_UTF8), ("gb18030", b""),
                                        ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE)]):
            with self.subTest(encoding=enc):
                name = f"测试{i}.txt"
                path = Path(self.p(name))
                before = bom + src.encode(enc)
                path.write_bytes(before)
                self.e.own(name)
                r = self.run_tool("edit_file", path=name, old="一线\n二线", new="工程\n支持")
                expected = src.replace("一线\r\n二线", "工程\r\n支持")
                self.assertEqual(path.read_bytes(), bom + expected.encode(enc))
                self.assertEqual(Path(self.p(r["previous_saved_as"])).read_bytes(), before)

    def test_rejects_lossy_or_ambiguous_replacements(self):
        for i, (raw, old) in enumerate([(b"a\xff", "a"), (b"aaaa", "aaa"), (b"", ""), (b"abc\x00", "a")]):
            with self.subTest(raw=raw):
                name = f"样本{i}.txt"
                path = Path(self.p(name))
                path.write_bytes(raw)
                self.e.own(name)
                with self.assertRaises(ToolError):
                    self.run_tool("edit_file", path=name, old=old, new="x")
                self.assertEqual(path.read_bytes(), raw)


class WindowsNames(unittest.TestCase):
    def test_devices_streams_and_namespaces(self):
        for path in [r"c:\工作\CON.txt", "销售/a.txt:stream", r"\\.\pipe\连接", r"\\?\GLOBALROOT\Device",
                     "aux.TXT", r"资料\LPT¹.csv", "NUL", "conout$.txt", "目录/PRN .docx",
                     "report.", "tmp/COM4/report.md", "test.cmd ", "file\x00.txt", "C:relative"]:
            with self.subTest(path=path), self.assertRaises(policy.PathError):
                policy.check_windows_path(path)
        for path in [r"c:\工作\会议 1.docx", "本月.CON.txt", r"\\内网\销售\文件.xlsx", "../测试.txt",
                     "目录/COM12.xlsx", ".", "子目录/COMPOST.md"]:
            policy.check_windows_path(path)

    def test_read_and_write_do_not_fall_through_when_name_is_rejected(self):
        from agent.kb import ReadPathError, resolve_read
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root, patch.object(policy, "WINDOWS", True):
            with self.assertRaises(policy.PathError):
                policy.resolve(root, "NUL.txt", write=True)
            with self.assertRaises(policy.PathError):
                policy.resolve(root, ".AGENT/record", write=True)
            with self.assertRaises(ReadPathError):
                resolve_read(SimpleNamespace(root=root), "内部资料/prn.txt")
