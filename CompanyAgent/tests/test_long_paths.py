"""版本 38：Windows 上完整路径超过 260 个字符、系统又没有打开"长路径"开关时——只读的工具照样能读；写的说清楚原因和办法。

在 Windows 构建机上把开关关掉实测过（临时分支上的 probe/long_path.py）。以前：读 →"找不到文件"（文件明明在），
列目录 →"不是目录"，搜索 → 什么都搜不到也不说，写 →"工具内部错误：FileNotFoundError"。
构建机默认开着这个开关，所以以前的测试从没碰到。这里用"假装开关关着"来走同一段代码。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from agent import policy
from helpers import Env

LEVELS = ["2026年度经营分析与预算执行情况汇报材料汇编", "第三季度各事业部及区域公司经营情况专题汇报", "华东大区下属各分公司与办事处提交的原始材料",
          "经总经理办公会审议后修订的正式版本及其附件", "供董事会战略与投资委员会审阅的最终稿", "法务与财务会签意见及修改对照表", "会后补充材料与问题答复汇总"]
LIMIT = "超过了 Windows 的 260 个字符上限"


def deep_rel(root, leaf, over=300):
    rel = ""
    for level in LEVELS * 4:
        rel = rel + "/" + level if rel else level
        if len(os.path.join(root, rel, leaf)) > over:
            return rel
    raise AssertionError("路径不够长")


def raw(path):
    r"""建测试用的文件时用：Windows 上给太长的路径加 \\?\ 前缀（开关开着也认）。"""
    return "\\\\?\\" + os.path.abspath(path) if os.name == "nt" else path


def make_deep(root, files):
    rel = deep_rel(root, max(files, key=len))
    os.makedirs(raw(os.path.join(root, rel)), exist_ok=True)
    for name, text in files.items():
        with open(raw(os.path.join(root, rel, name)), "w", encoding="utf-8") as f:
            f.write(text)
    return rel


class Rule(unittest.TestCase):
    def patch(self, windows, enabled):
        old = policy.WINDOWS, policy._LONG_PATHS
        policy.WINDOWS, policy._LONG_PATHS = windows, enabled
        self.addCleanup(lambda: (setattr(policy, "WINDOWS", old[0]), setattr(policy, "_LONG_PATHS", old[1])))

    def test_only_on_windows_without_the_switch(self):
        long = "D:\\共享盘\\" + "很长的文件夹名字\\" * 40 + "汇报.docx"
        self.assertGreater(len(long), 260)
        self.patch(True, False)
        self.assertTrue(policy.too_long(long))
        text = policy.too_long_text(long)
        self.assertIn("完整路径有 %d 个字符" % len(long), text)
        self.assertIn(LIMIT, text)
        self.assertIn("能读里面的文件，但不能在里面新建、修改文件", text)
        self.assertIn("名字改短", text)
        self.assertIn("启用 Win32 长路径", text)
        self.assertFalse(policy.too_long("D:\\共享盘\\文档\\汇报.docx"))
        self.assertEqual(policy.too_long_text("D:\\共享盘\\文档\\汇报.docx"), "")
        self.assertFalse(policy.too_long("C:\\" + "a" * 256))                    # 259 个字符：还打得开
        self.assertTrue(policy.too_long("C:\\" + "a" * 257))                     # 260 个：打不开了
        self.assertTrue(policy.too_long("\\\\?\\C:\\" + "a" * 257))              # 带前缀的写法按去掉前缀以后的长度算
        self.patch(True, True)
        self.assertFalse(policy.too_long(long))                                  # 系统开了长路径：没有这个限制
        self.assertEqual(policy.io_path(long), long)
        self.patch(False, None)
        self.assertFalse(policy.too_long(long))                                  # 不是 Windows：没有这个限制
        self.assertTrue(policy.long_paths_enabled())
        self.assertEqual(policy.io_path(long), long)

    def test_the_form_used_to_open_files(self):
        self.patch(True, False)
        long = "D:\\共享盘\\" + "很长的文件夹名字\\" * 40 + "汇报.docx"
        self.assertEqual(policy.io_path(long), "\\\\?\\" + long)
        self.assertEqual(policy.io_path("\\\\?\\" + long), "\\\\?\\" + long)     # 已经带了前缀的不重复加
        share = "\\\\文件服务器\\共享\\" + "很长的文件夹名字\\" * 40 + "汇报.docx"
        self.assertEqual(policy.io_path(share), "\\\\?\\UNC\\文件服务器\\共享\\" + share.split("\\共享\\", 1)[1])
        self.assertEqual(policy.strip_long_prefix(policy.io_path(share)), share)   # 去掉前缀还是原来那个位置
        self.assertEqual(policy.strip_long_prefix(policy.io_path(long)), long)
        self.assertEqual(policy.io_path("D:\\共享盘\\汇报.docx"), "D:\\共享盘\\汇报.docx")     # 不长的原样

    def test_setting_is_read_once_and_defaults_to_off_on_windows(self):
        self.patch(False, None)
        self.assertTrue(policy.long_paths_enabled())
        self.assertIs(policy._LONG_PATHS, True)
        if os.name == "nt":
            policy.WINDOWS, policy._LONG_PATHS = True, None
            self.assertIn(policy.long_paths_enabled(), (True, False))            # 读得到注册表，不抛错


class Pretend(unittest.TestCase):
    """假装"长路径"开关关着：真 Windows 上把记下来的开关状态改成关；别的系统上只换掉长度判断（不加前缀，照常能打开）。"""

    def setUp(self):
        if os.name == "nt":
            old = policy._LONG_PATHS
            policy._LONG_PATHS = False
            self.addCleanup(setattr, policy, "_LONG_PATHS", old)
        else:
            real = policy.too_long
            policy.too_long = lambda path: len(str(path)) >= policy.MAX_WINDOWS_PATH
            self.addCleanup(setattr, policy, "too_long", real)


class Resolve(Pretend):
    def test_reading_gets_an_openable_path_and_writing_is_explained(self):
        env = Env([], mode="full")
        self.addCleanup(env.close)
        rel = make_deep(env.root, {"汇报.txt": "营业收入 128.6 亿元"})
        with self.assertRaises(policy.PathError) as c:                           # 没说是只读：照旧先说清楚
            policy.resolve(env.root, rel + "/汇报.txt")
        self.assertIn(LIMIT, str(c.exception))
        with self.assertRaises(policy.PathError) as c:                           # 写：说清楚，不去写
            policy.resolve(env.root, rel + "/新的.txt", write=True, long_ok=True)
        self.assertIn(LIMIT, str(c.exception))
        path = policy.resolve(env.root, rel + "/汇报.txt", long_ok=True)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "营业收入 128.6 亿元")
        if os.name == "nt":
            self.assertTrue(path.startswith("\\\\?\\"))
        self.assertEqual(policy.workspace_relpath(env.root, path), rel + "/汇报.txt")       # 给人看的写法里没有前缀
        self.assertEqual(policy.resolve(env.root, "浅的/汇报.docx", long_ok=True),
                         os.path.join(policy.realpath(env.root), "浅的", "汇报.docx"))      # 不长的路径和以前一样

    @unittest.skipUnless(os.name == "nt", "只有 Windows 有这个限制")
    def test_a_link_deep_inside_cannot_lead_outside(self):
        """很深的地方放一个指向工作区外面的链接：要按链接真正指向的位置判断，不能因为路径太长看不出来就放过去。"""
        import _winapi
        env = Env([], mode="full")
        self.addCleanup(env.close)
        outside = tempfile.mkdtemp(prefix="ca_outside_")
        self.addCleanup(__import__("shutil").rmtree, outside, True)
        with open(os.path.join(outside, "机密.txt"), "w", encoding="utf-8") as f:
            f.write("工作区外面的内容")
        rel = make_deep(env.root, {"汇报.txt": "营业收入 128.6 亿元"})
        link = os.path.join(env.root, rel.replace("/", os.sep), "链接")
        try:
            _winapi.CreateJunction(outside, raw(link))
        except OSError as e:
            self.skipTest("这台机器上建不了这么深的链接：%s" % e)
        self.addCleanup(lambda: os.path.lexists(raw(link)) and os.rmdir(raw(link)))
        self.assertGreater(len(link), 260)
        self.assertEqual(os.path.normcase(policy.realpath(os.path.join(link, "机密.txt"))),
                         os.path.normcase(os.path.join(os.path.realpath(outside), "机密.txt")))
        for long_ok in (False, True):
            with self.assertRaises(policy.PathError) as c:
                policy.resolve(env.root, rel + "/链接/机密.txt", long_ok=long_ok)
            self.assertIn("路径在工作区之外", str(c.exception))
        self.assertTrue(policy.is_secret("\\\\?\\" + os.path.join(os.path.expanduser("~"), ".ssh", "id_rsa")))    # 带前缀也认得出是存密钥的地方


class Tools(Pretend):
    def run_calls(self, calls, prepare):
        env = Env([], mode="full")
        self.addCleanup(env.close)
        made = prepare(env)
        env.mock.script = [{"content": "", "tool_calls": [c]} for c in calls(made)] + [{"content": "完成"}]
        sid = env.start("在很深的文件夹里读和写")
        self.assertTrue(env.wait_status(sid, "done", "paused", timeout=90))
        return env, made, env.results(sid)

    def test_read_and_list_work_and_write_says_why(self):
        env, rel, results = self.run_calls(
            lambda rel: [("list_dir", {"path": rel}), ("read_file", {"path": rel + "/汇报.txt"}),
                         ("write_file", {"path": rel + "/新写的.txt", "content": "内容"})],
            lambda env: make_deep(env.root, {"汇报.txt": "华东大区第三季度营业收入 128.6 亿元"}))
        self.assertEqual(len(results), 3)
        listed, read, written = results
        self.assertTrue(listed["ok"], listed)
        self.assertIn("汇报.txt", listed["content"])
        self.assertTrue(read["ok"], read)
        self.assertIn("营业收入 128.6 亿元", read["content"])
        self.assertNotIn("\\\\?\\", read["content"])                             # 给模型看的路径里没有前缀
        self.assertIn(rel + "/汇报.txt", read["content"])
        self.assertFalse(written["ok"], written)
        self.assertIn(LIMIT, written["content"])
        self.assertIn("要写的文件放到浅一点的位置", written["content"])
        self.assertNotIn("工具内部错误", written["content"])
        self.assertFalse(os.path.exists(raw(os.path.join(env.root, rel, "新写的.txt"))))

    def test_office_files_deep_inside_are_read(self):
        try:
            import docx
            import openpyxl
        except ImportError:
            self.skipTest("没有 python-docx / openpyxl")

        def prepare(env):
            rel = make_deep(env.root, {"关于华东大区第三季度经营情况的汇报.docx": ""})
            d = docx.Document()
            d.add_paragraph("董事会决议：同意第三季度分红方案。")
            d.save(raw(os.path.join(env.root, rel, "关于华东大区第三季度经营情况的汇报.docx")))
            wb = openpyxl.Workbook()
            wb.active.title = "分红"
            wb.active.append(["股东", "金额"])
            wb.active.append(["甲公司", 1280])
            wb.save(raw(os.path.join(env.root, rel, "分红表.xlsx")))
            wb.close()
            return rel
        env, rel, results = self.run_calls(
            lambda rel: [("read_file", {"path": rel + "/关于华东大区第三季度经营情况的汇报.docx"}),
                         ("excel_read", {"path": rel + "/分红表.xlsx", "sheet": "分红"})], prepare)
        self.assertTrue(results[0]["ok"], results[0])
        self.assertIn("同意第三季度分红方案", results[0]["content"])
        self.assertTrue(results[1]["ok"], results[1])
        self.assertIn("甲公司", results[1]["content"])

    def test_search_says_some_places_were_not_reached(self):
        def prepare(env):
            env.write("浅的/说明.txt", "营业收入 128.6 亿元")
            return make_deep(env.root, {"汇报.txt": "营业收入 128.6 亿元"})
        env, rel, results = self.run_calls(lambda rel: [("search_files", {"query": "128.6"})], prepare)
        self.assertTrue(results[0]["ok"], results[0])
        self.assertIn("浅的/说明.txt", results[0]["content"])
        self.assertIn("超过 Windows 的 260 个字符上限，没有搜到里面", results[0]["content"])

    def test_normal_paths_are_untouched(self):
        env, _, results = self.run_calls(
            lambda _: [("write_file", {"path": "浅的/新写的.txt", "content": "内容"}), ("read_file", {"path": "浅的/新写的.txt"})],
            lambda env: None)
        self.assertTrue(all(r["ok"] for r in results), results)


if __name__ == "__main__":
    unittest.main()
