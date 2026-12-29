"""版本 38：Windows 上完整路径超过 260 个字符、系统又没有打开"长路径"开关时，说清楚原因和办法。

在 Windows 构建机上把开关关掉实测过（probe/long_path.py）：读 →"找不到文件"（文件明明在），列目录 →"不是目录"，
搜索 → 什么都搜不到也不说，写 →"工具内部错误：FileNotFoundError"。构建机默认开着这个开关，所以以前的测试从没碰到。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from agent import policy
from helpers import Env

LEVELS = ["2026年度经营分析与预算执行情况汇报材料汇编", "第三季度各事业部及区域公司经营情况专题汇报", "华东大区下属各分公司与办事处提交的原始材料",
          "经总经理办公会审议后修订的正式版本及其附件", "供董事会战略与投资委员会审阅的最终稿", "法务与财务会签意见及修改对照表", "会后补充材料与问题答复汇总"]


def deep_rel(root, leaf, over=300):
    rel = ""
    for level in LEVELS * 4:
        rel = rel + "/" + level if rel else level
        if len(os.path.join(root, rel, leaf)) > over:
            return rel
    raise AssertionError("路径不够长")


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
        self.assertIn("超过了 Windows 的 260 个字符上限", text)
        self.assertIn("名字改短", text)
        self.assertIn("启用 Win32 长路径", text)
        self.assertFalse(policy.too_long("D:\\共享盘\\文档\\汇报.docx"))
        self.assertEqual(policy.too_long_text("D:\\共享盘\\文档\\汇报.docx"), "")
        self.assertFalse(policy.too_long("C:\\" + "a" * 256))                    # 259 个字符：还打得开
        self.assertTrue(policy.too_long("C:\\" + "a" * 257))                     # 260 个：打不开了
        self.assertTrue(policy.too_long("\\\\?\\C:\\" + "a" * 257))              # 带前缀的写法按去掉前缀以后的长度算
        self.patch(True, True)
        self.assertFalse(policy.too_long(long))                                  # 系统开了长路径：没有这个限制
        self.patch(False, None)
        self.assertFalse(policy.too_long(long))                                  # 不是 Windows：没有这个限制
        self.assertTrue(policy.long_paths_enabled())

    def test_setting_is_read_once_and_defaults_to_off_on_windows(self):
        self.patch(False, None)
        self.assertTrue(policy.long_paths_enabled())
        self.assertIs(policy._LONG_PATHS, True)
        if os.name == "nt":
            policy.WINDOWS, policy._LONG_PATHS = True, None
            self.assertIn(policy.long_paths_enabled(), (True, False))            # 读得到注册表，不抛错


class Tools(unittest.TestCase):
    def setUp(self):
        real = policy.too_long
        policy.too_long = lambda path: len(policy.strip_long_prefix(str(path))) >= policy.MAX_WINDOWS_PATH
        self.addCleanup(setattr, policy, "too_long", real)

    def run_calls(self, calls, prepare=None):
        env = Env([{"content": "", "tool_calls": [c]} for c in calls] + [{"content": "完成"}], mode="full")
        self.addCleanup(env.close)
        if prepare:
            prepare(env)
        sid = env.start("在很深的文件夹里读和写")
        self.assertTrue(env.wait_status(sid, "done", "paused", timeout=60))
        return env, env.results(sid)

    def test_resolve_explains_instead_of_not_found(self):
        env = Env([], mode="full")
        self.addCleanup(env.close)
        rel = deep_rel(env.root, "汇报.docx")
        with self.assertRaises(policy.PathError) as c:
            policy.resolve(env.root, rel + "/汇报.docx")
        self.assertIn("超过了 Windows 的 260 个字符上限", str(c.exception))
        self.assertEqual(policy.resolve(env.root, "浅的/汇报.docx"), os.path.join(os.path.realpath(env.root), "浅的", "汇报.docx"))

    def test_read_list_and_write_say_why(self):
        made = {}

        def prepare(env):
            made["rel"] = rel = deep_rel(env.root, "汇报.txt")
            if os.name != "nt":                         # 别的系统上这么深的路径是建得出来的：文件确实在
                os.makedirs(os.path.join(env.root, rel))
                with open(os.path.join(env.root, rel, "汇报.txt"), "w", encoding="utf-8") as f:
                    f.write("营业收入 128.6 亿元")
        env = Env([], mode="full")
        env.close()
        rel_probe = deep_rel(env.root, "汇报.txt")
        calls = [("read_file", {"path": rel_probe + "/汇报.txt"}), ("list_dir", {"path": rel_probe}),
                 ("write_file", {"path": rel_probe + "/新写的.txt", "content": "内容"})]
        # 每个 Env 的根目录不一样长，但深的那一段是按"超过 300"算的，换一个根目录照样超过 260
        env, results = self.run_calls(calls, prepare)
        self.assertEqual(len(results), 3)
        for r in results:
            self.assertFalse(r["ok"], r)
            self.assertIn("超过了 Windows 的 260 个字符上限", r["content"])
            self.assertIn("名字改短", r["content"])
            self.assertNotIn("找不到文件", r["content"])
            self.assertNotIn("工具内部错误", r["content"])
            self.assertNotIn("FileNotFoundError", r["content"])

    def test_search_says_some_places_were_not_reached(self):
        def prepare(env):
            env.write("浅的/说明.txt", "营业收入 128.6 亿元")
            if os.name != "nt":
                rel = deep_rel(env.root, "汇报.txt")
                os.makedirs(os.path.join(env.root, rel))
                with open(os.path.join(env.root, rel, "汇报.txt"), "w", encoding="utf-8") as f:
                    f.write("营业收入 128.6 亿元")
        env, results = self.run_calls([("search_files", {"query": "128.6"})], prepare)
        self.assertTrue(results[0]["ok"], results[0])
        self.assertIn("浅的/说明.txt", results[0]["content"])
        if os.name != "nt":
            self.assertIn("超过 Windows 的 260 个字符上限，没有搜到里面", results[0]["content"])

    def test_normal_paths_are_untouched(self):
        env, results = self.run_calls([("write_file", {"path": "浅的/新写的.txt", "content": "内容"}), ("read_file", {"path": "浅的/新写的.txt"})])
        self.assertTrue(all(r["ok"] for r in results), results)


if __name__ == "__main__":
    unittest.main()
