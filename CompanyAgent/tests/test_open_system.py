"""成品卡片上的"打开"：用这台电脑上的程序打开工作区里的文件（版本 40，agent/sysopen.py + POST /api/open）。

测的是规矩，不是真的弹出 Word：起系统程序的那一下（sysopen._spawn / sysopen._startfile）在这里全部换掉，
只看交给系统的是什么。
"""
import os
import re
import sys
import unittest
from unittest import mock
from urllib.parse import quote

from helpers import ApiCase

from agent import sysopen, policy, tools


class Types(unittest.TestCase):
    def test_documents_open_directly(self):
        for name in ("周报.docx", "明细.XLSX", "汇报.pptx", "合同.pdf", "说明.md", "图.png", "数据.csv", "a.b.txt"):
            self.assertTrue(sysopen.can_open(name), name)

    def test_programs_scripts_shortcuts_and_macro_files_do_not(self):
        for name in ("安装.exe", "run.bat", "run.cmd", "a.ps1", "a.vbs", "a.js", "a.jse", "a.wsf", "a.hta", "a.lnk",
                     "a.url", "a.msi", "a.jar", "a.py", "a.sh", "a.command", "a.app", "a.scr", "a.com", "a.reg",
                     "带宏.docm", "带宏.xlsm", "带宏.pptm", "a.html", "a.htm", "a.svg", "没有后缀", "a.docx.exe"):
            self.assertFalse(sysopen.can_open(name), name)


class Platforms(unittest.TestCase):
    """三种系统各交给谁。"""

    def run_on(self, platform, fn, path, which="/usr/bin/xdg-open"):
        spawned, started = [], []
        with mock.patch.object(sys, "platform", platform), \
                mock.patch.object(sysopen, "_spawn", spawned.append), \
                mock.patch.object(sysopen, "_startfile", started.append), \
                mock.patch.object(sysopen.shutil, "which", lambda name: which):
            fn(path)
        return spawned, started

    def test_windows_opens_like_a_double_click_and_reveals_with_explorer(self):
        spawned, started = self.run_on("win32", sysopen.open_file, r"C:\work\周报.docx")
        self.assertEqual((spawned, started), ([], [r"C:\work\周报.docx"]))
        spawned, started = self.run_on("win32", sysopen.reveal, r"C:\work\周报.docx")
        self.assertEqual(started, [])
        self.assertEqual(spawned[0][0], "explorer.exe")
        self.assertTrue(spawned[0][1].startswith("/select,"))
        self.assertEqual(len(spawned[0]), 2, "路径和 /select, 要在同一个参数里")

    def test_mac(self):
        self.assertEqual(self.run_on("darwin", sysopen.open_file, "/w/周报.docx")[0], [["/usr/bin/open", "/w/周报.docx"]])
        self.assertEqual(self.run_on("darwin", sysopen.reveal, "/w/周报.docx")[0], [["/usr/bin/open", "-R", "/w/周报.docx"]])

    def test_linux_and_missing_helper(self):
        self.assertEqual(self.run_on("linux", sysopen.open_file, "/w/a.pdf")[0], [["/usr/bin/xdg-open", "/w/a.pdf"]])
        self.assertEqual(self.run_on("linux", sysopen.reveal, "/w/a.pdf")[0], [["/usr/bin/xdg-open", "/w"]])
        with self.assertRaises(sysopen.OpenError) as cm:
            self.run_on("linux", sysopen.open_file, "/w/a.pdf", which=None)
        self.assertEqual(str(cm.exception), sysopen.NO_WAY)

    def test_system_refusal_becomes_a_plain_sentence(self):
        def boom(argv):
            raise OSError(2, "没有关联的程序")
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(sysopen, "_spawn", boom):
            with self.assertRaises(sysopen.OpenError) as cm:
                sysopen.open_file("/w/a.pdf")
        self.assertIn("没能打开", str(cm.exception))
        self.assertIn("没有关联的程序", str(cm.exception))

    def test_arguments_are_a_list_never_a_shell_line(self):
        """文件名里有空格、引号、分号也只是一个参数。"""
        name = '/w/a b";rm -rf ~;".pdf'
        argv = self.run_on("darwin", sysopen.open_file, name)[0][0]
        self.assertEqual(argv, ["/usr/bin/open", name])


class Endpoint(ApiCase):
    def setUp(self):
        super().setUp()
        self.opened, self.revealed = [], []
        for name, target in (("open_file", self.opened), ("reveal", self.revealed)):
            p = mock.patch.object(sysopen, name, target.append)
            p.start()
            self.addCleanup(p.stop)
        self.wid = self.e.ws["id"]

    def post(self, path, **extra):
        body = dict({"workspace": self.wid, "path": path}, **extra)
        return self.req("POST", "/api/open", body)

    def real(self, rel):
        return os.path.realpath(os.path.join(self.e.root, rel))

    def test_opens_a_document_in_the_workspace(self):
        self.e.write("成品/周报.docx", "x")
        st, r = self.post("成品/周报.docx")
        self.assertEqual((st, r["how"], r["note"]), (200, "open", ""))
        self.assertEqual([os.path.realpath(p) for p in self.opened], [self.real("成品/周报.docx")])
        self.assertEqual(self.revealed, [])

    def test_reveal_shows_it_in_the_folder_instead(self):
        self.e.write("周报.docx", "x")
        st, r = self.post("周报.docx", reveal=True)
        self.assertEqual((st, r["how"]), (200, "reveal"))
        self.assertEqual((self.opened, [os.path.realpath(p) for p in self.revealed]), ([], [self.real("周报.docx")]))

    def test_reveal_must_be_a_real_true(self):
        self.e.write("周报.docx", "x")
        st, r = self.post("周报.docx", reveal="false")
        self.assertEqual((st, r["how"]), (200, "open"))

    def test_programs_and_macro_files_are_only_pointed_at(self):
        for name in ("工具.bat", "安装.exe", "带宏.xlsm", "链接.lnk", "页面.html"):
            with self.subTest(name=name):
                self.e.write(name, "x")
                st, r = self.post(name)
                self.assertEqual((st, r["how"]), (200, "reveal"))
                self.assertIn("不替你直接打开", r["note"])
        self.assertEqual(self.opened, [])
        self.assertEqual(len(self.revealed), 5)

    def test_a_folder_is_revealed(self):
        self.e.write("成品/a.txt", "x")
        st, r = self.post("成品")
        self.assertEqual((st, r["how"], r["note"]), (200, "reveal", ""))

    def test_missing_file(self):
        st, r = self.post("没有.docx")
        self.assertEqual(st, 404)
        self.assertIn("找不到", r["error"])
        self.assertEqual((self.opened, self.revealed), ([], []))

    def test_cannot_leave_the_workspace(self):
        outside = os.path.join(os.path.dirname(self.e.root), "外面.docx")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("x")
        for path in ("../外面.docx", outside, "成品/../../外面.docx", ""):
            with self.subTest(path=path):
                st, r = self.post(path)
                self.assertGreaterEqual(st, 400)
                self.assertLess(st, 500)
        self.assertEqual((self.opened, self.revealed), ([], []))

    @unittest.skipIf(os.name == "nt", "Windows 上建符号链接要管理员权限")
    def test_a_link_pointing_outside_is_refused(self):
        outside = os.path.join(os.path.dirname(self.e.root), "外面2.docx")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("x")
        os.symlink(outside, os.path.join(self.e.root, "看着在里面.docx"))
        st, r = self.post("看着在里面.docx")
        self.assertGreaterEqual(st, 400)
        self.assertEqual((self.opened, self.revealed), ([], []))

    def test_secret_files_are_refused(self):
        self.e.write("id_rsa", "x")
        st, r = self.post("id_rsa", reveal=True)
        self.assertEqual(st, 403)
        self.assertEqual((self.opened, self.revealed), ([], []))

    def test_needs_the_token_and_a_known_workspace(self):
        self.e.write("周报.docx", "x")
        st, r = self.req("POST", "/api/open", {"workspace": self.wid, "path": "周报.docx"}, token=False)
        self.assertIn(st, (401, 403))
        st, r = self.req("POST", "/api/open", {"workspace": "没有这个", "path": "周报.docx"})
        self.assertEqual(st, 404)
        st, r = self.req("POST", "/api/open", {"path": "周报.docx"})
        self.assertEqual(st, 400)
        self.assertEqual((self.opened, self.revealed), ([], []))

    def test_get_is_not_allowed(self):
        """只能 POST：别的网页用一张图片的地址（GET）够不着它。"""
        self.e.write("周报.docx", "x")
        st, r = self.req("GET", "/api/open?workspace=%s&path=%s" % (self.wid, quote("周报.docx")))
        self.assertIn(st, (404, 405))
        self.assertEqual((self.opened, self.revealed), ([], []))

    def test_system_failure_is_reported_in_words(self):
        self.e.write("周报.docx", "x")

        def boom(path):
            raise sysopen.OpenError("没能打开：没有关联的程序")
        with mock.patch.object(sysopen, "open_file", boom):
            st, r = self.post("周报.docx")
        self.assertEqual(st, 500)
        self.assertIn("没有关联的程序", r["error"])

        def none(path):
            raise sysopen.OpenError(sysopen.NO_WAY)
        with mock.patch.object(sysopen, "open_file", none):
            st, r = self.post("周报.docx")
        self.assertEqual(st, 501)

    def test_opening_is_not_an_agent_action(self):
        """人点的打开不进任何对话的记录，也不是模型能调的工具。"""
        self.e.write("周报.docx", "x")
        sid = self.e.new_session()
        before = len(self.e.events(sid))
        self.post("周报.docx")
        self.assertEqual(len(self.e.events(sid)), before)
        names = set(tools.REGISTRY)
        self.assertIn("read_file", names, "没拿到工具表")
        self.assertFalse([n for n in names if "open_in_system" in n or n in ("open_file", "reveal", "system_open")], names)
        # 工具的代码里没有谁去调 sysopen（模型够不着"用系统程序打开"）
        here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent")
        users = []
        for base, _, files in os.walk(here):
            for name in files:
                if name.endswith(".py") and name != "sysopen.py":
                    with open(os.path.join(base, name), encoding="utf-8") as f:
                        if re.search(r"import sysopen\b|\bsysopen\.(open_file|reveal|can_open)\b", f.read()):
                            users.append(os.path.relpath(os.path.join(base, name), here).replace(os.sep, "/"))
        self.assertEqual(users, ["server.py"])

if __name__ == "__main__":
    unittest.main()
