"""用户原有的文件不动（版本 33）。

起因是用户的话："感觉全放行的权限还是不够（大概 6 个文件，一直弹窗，file in use，问我是 read only 还是什么的，
这个不应该，还动过我的原本文档里的内容）。"

1. 写文件的工具：直接改用户原有的文件（不是助手做出来的），任何批准方式下都先问，"以后都允许"也不放宽；
   被拒绝后模型得到的话是"另存一份"，不是"别做了"。助手自己做出来的文件接着改，和原来一样。
2. run_python 的脚本在护栏里跑：用户原有的文件改不了、删不了、挪不走；不能启动别的程序、不能操控 Office；
   存密码的地方不能读；「资料不外传」开着时只能连公司里面的地址。脚本新建的文件登记成成品。"""
from __future__ import annotations
import json, os, subprocess, sys, unittest
from helpers import Case, HAS_LG, LG_SKIP
from agent import context, policy
from agent.loop import DENIED_TEXT, ORIGINAL_DENIED_TEXT, Runner, denied_text
from agent.tools import REGISTRY
from agent.tools import compute

NEED_LG = unittest.skipUnless(HAS_LG, LG_SKIP)


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


class Policy(unittest.TestCase):
    def test_original_always_asks(self):
        for mode in ("manual", "auto", "full"):
            for setting in (None, "allow", "ask"):
                self.assertEqual(policy.decide("original", mode, setting), "ask", (mode, setting))
        self.assertEqual(policy.decide("original", "full", "deny"), "deny")
        self.assertTrue(policy.always_asks("original"))
        self.assertEqual(policy.decide("overwrite", "full"), "allow")         # 改助手自己做的：和原来一样
        self.assertEqual(policy.decide("create", "auto"), "allow")
        self.assertIn("original", policy.RISK_LABEL)

    def test_denied_text(self):
        self.assertEqual(denied_text("overwrite"), DENIED_TEXT)
        self.assertEqual(denied_text("original"), ORIGINAL_DENIED_TEXT)
        self.assertIn("另存", ORIGINAL_DENIED_TEXT)

    def test_prompt_says_so(self):
        self.assertIn("用户原有的文件不要直接改", context.MAIN_PROMPT)
        self.assertIn("不要写脚本解析", context.MAIN_PROMPT)
        self.assertIn("不要叫用户先转格式", context.MAIN_PROMPT)


class Risk(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx

    def risk(self, tool, **args):
        return REGISTRY[tool].risk_of(self.ctx, args)

    def test_levels(self):
        self.e.write("原件.txt", "用户的")
        self.e.write("助手的.txt", "助手的", own=True)
        self.assertEqual(self.risk("write_file", path="原件.txt", content="x"), "original")
        self.assertEqual(self.risk("write_file", path="助手的.txt", content="x"), "overwrite")
        self.assertEqual(self.risk("write_file", path="新的.txt", content="x"), "create")
        self.assertEqual(self.risk("edit_file", path="原件.txt", old="a", new="b"), "original")
        self.assertEqual(self.risk("edit_file", path="助手的.txt", old="a", new="b"), "overwrite")
        self.assertEqual(self.risk("move_file", src="原件.txt", dst="别处.txt"), "original")
        self.assertEqual(self.risk("move_file", src="助手的.txt", dst="别处.txt"), "overwrite")
        self.assertEqual(self.risk("write_docx", path="原件.txt", markdown="x"), "original")

    def test_file_written_by_the_agent_is_its_own(self):
        REGISTRY["write_file"].handler(self.ctx, path="报告.md", content="第一版")
        self.assertEqual(self.risk("write_file", path="报告.md", content="x"), "overwrite")
        with open(os.path.join(self.e.root, "报告.md"), "a", encoding="utf-8") as f:
            f.write("\n用户自己加的一句")                                     # 用户后来改过：还算助手的，接着改不用每次问
        self.assertEqual(self.risk("write_file", path="报告.md", content="x"), "overwrite")


class Approvals(Case):
    kernel = "builtin"

    def make(self, script, **kw):
        return self.env(script, **kw) if self.kernel == "builtin" else self.lg_env(script, **kw)

    def test_full_mode_still_asks_and_deny_means_save_a_copy(self):
        e = self.make([tc(("write_file", {"path": "合同.txt", "content": "改过的"})),
                       tc(("write_file", {"path": "合同_修改版.txt", "content": "改过的"})), {"content": "另存好了"}], mode="full")
        e.write("合同.txt", "原来的")
        sid = e.start("把合同改一下")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10), e.status(sid))
        a = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertEqual(a["risk"], "original")
        e.rt.decide(a["id"], False)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.read("合同.txt"), "原来的")                        # 原文件没动
        self.assertEqual(e.read("合同_修改版.txt"), "改过的")                 # 新文件不用问（全放行）
        self.assertIn(ORIGINAL_DENIED_TEXT, json.dumps(e.mock.calls[1], ensure_ascii=False))
        self.assertEqual(len(e.events(sid, ("approval_requested",))), 1)

    def test_approve_changes_it_keeps_a_backup_and_always_does_not_stick(self):
        e = self.make([tc(("write_file", {"path": "合同.txt", "content": "第二版"})), {"content": "改好了"}], mode="full")
        e.write("合同.txt", "原来的")
        sid = e.start("直接改合同原件")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10), e.status(sid))
        aid = e.rt.store.actions(sid, states=("awaiting",))[0]["id"]
        e.rt.decide(aid, True, always=True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.read("合同.txt"), "第二版")
        self.assertNotEqual(e.rt.store.tool_setting("write_file"), "allow")   # "以后都允许"不放宽这一级
        saved = []
        for d, _, fs in os.walk(os.path.join(e.root, ".agent", "versions")):
            saved += [os.path.join(d, f) for f in fs]
        self.assertEqual(len(saved), 1)
        with open(saved[0], encoding="utf-8") as f:
            self.assertEqual(f.read(), "原来的")                              # 改之前留了一份

    def test_own_files_are_not_asked_in_full_mode(self):
        e = self.make([tc(("write_file", {"path": "纪要.md", "content": "一"})), tc(("write_file", {"path": "纪要.md", "content": "二"})),
                       {"content": "好了"}], mode="full")
        sid = e.start("写个纪要再改一下")
        self.assertTrue(e.wait_status(sid, "done", timeout=10), e.status(sid))
        self.assertEqual(e.read("纪要.md"), "二")
        self.assertEqual(e.events(sid, ("approval_requested",)), [])


@NEED_LG
class LGApprovals(Approvals):
    kernel = "langgraph"


class ScriptGuard(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.sid = self.e.new_session()
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx

    def run_py(self, code):
        return REGISTRY["run_python"].handler(self.ctx, code=code)

    def test_originals_cannot_be_changed_deleted_or_moved(self):
        self.e.write("预算.csv", "部门,金额\n销售,100\n")
        r = self.run_py(
            "import os, shutil\n"
            "for name, fn in (('改', lambda: open('预算.csv', 'w').write('x')), ('追加', lambda: open('预算.csv', 'a').write('x')),\n"
            "                 ('删', lambda: os.remove('预算.csv')), ('改名', lambda: os.rename('预算.csv', '预算2.csv')),\n"
            "                 ('覆盖', lambda: (open('新.csv', 'w').write('y'), os.replace('新.csv', '预算.csv'))),\n"
            "                 ('复制盖上去', lambda: shutil.copy('新.csv', '预算.csv'))):\n"
            "    try:\n        fn(); print(name, '做了')\n    except PermissionError as e:\n        print(name, '没做')\n"
            "print(open('预算.csv', encoding='utf-8').read())\n")
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        for name in ("改", "追加", "删", "改名", "覆盖", "复制盖上去"):
            self.assertIn(name + " 没做", r["stdout"])
        self.assertEqual(self.e.read("预算.csv"), "部门,金额\n销售,100\n")
        self.assertIn("改用户原有的文件（预算.csv）", r["not_done"])

    def test_error_tells_the_model_to_save_a_copy(self):
        self.e.write("预算.csv", "a")
        r = self.run_py("open('预算.csv', 'w').write('x')\n")
        self.assertNotEqual(r["exit_code"], 0)
        self.assertIn("用户原有的文件", r["stderr"])
        self.assertIn("预算_修改版.csv", r["stderr"])

    def test_new_files_are_registered_and_can_be_changed_by_a_later_script(self):
        self.e.write("预算.csv", "部门,金额\n销售,100\n")
        r = self.run_py("data = open('预算.csv', encoding='utf-8').read()\nopen('预算_修改版.csv', 'w', encoding='utf-8').write(data + '研发,200\\n')\n")
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertEqual(r["files"], ["预算_修改版.csv"])
        self.assertNotIn("not_done", r)
        rows = self.e.rt.store.q("SELECT path, note FROM artifacts WHERE workspace_id=?", (self.e.ws["id"],))
        self.assertEqual([(x["path"], x["note"]) for x in rows], [("预算_修改版.csv", "脚本生成")])
        self.assertTrue(any(ev["payload"]["path"] == "预算_修改版.csv" for ev in self.e.events(self.sid, ("artifact",))))
        r = self.run_py("open('预算_修改版.csv', 'a', encoding='utf-8').write('财务,300\\n')\n")     # 下一段脚本接着改自己做的
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertIn("财务,300", self.e.read("预算_修改版.csv"))
        self.assertEqual(REGISTRY["write_file"].risk_of(self.ctx, {"path": "预算_修改版.csv"}), "overwrite")

    def test_scratch_and_hidden_files_are_not_published(self):
        r = self.run_py("import os, tempfile\nopen(os.path.join(tempfile.gettempdir(), 'ca_guard_tmp.txt'), 'w').write('x')\n"
                        "os.makedirs('.cache', exist_ok=True)\nopen('.cache/a.txt', 'w').write('x')\nprint('ok')\n")
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertNotIn("files", r)

    def test_cannot_start_programs_or_drive_office(self):
        r = self.run_py(
            "import os, subprocess, sys\n"
            "def t(name, fn):\n    try:\n        fn(); print(name, '做了')\n    except (PermissionError, ImportError) as e:\n        print(name, '没做', str(e)[:40])\n"
            "t('起程序', lambda: subprocess.run(['soffice', '--version'], capture_output=True))\n"
            "t('system', lambda: os.system('echo hi'))\n"
            "t('win32com', lambda: __import__('win32com.client'))\n"
            "t('xlwings', lambda: __import__('xlwings'))\n"
            "t('pyautogui', lambda: __import__('pyautogui'))\n"
            "t('python', lambda: subprocess.run([sys.executable, '-c', 'print(1)'], capture_output=True, check=True))\n"
            "t('json', lambda: __import__('json'))\n")
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        for name in ("起程序", "system", "win32com", "xlwings", "pyautogui"):
            self.assertIn(name + " 没做", r["stdout"])
        for name in ("python", "json"):                                      # Python 自己（多进程）和普通的库照常
            self.assertIn(name + " 做了", r["stdout"])
        self.assertIn("启动别的程序", r["not_done"])
        self.assertIn("操控窗口程序", r["not_done"])

    def test_secrets_and_app_data_cannot_be_read(self):
        with open(os.path.join(self.e.home, "config.json"), "a", encoding="utf-8"):
            pass
        r = self.run_py("import sys\nfor p in sys.argv[1:] or [%r, 'id_rsa']:\n    try:\n        open(p).read(); print('读了', p)\n"
                        "    except PermissionError:\n        print('没读')\n    except FileNotFoundError:\n        print('读了（没有这个文件）')\n"
                        % os.path.join(self.e.home, "config.json"))
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertEqual(r["stdout"].split(), ["没读", "没读"])
        self.assertIn("读存密码的地方", r["not_done"])

    def test_network_only_inside_when_keep_inside(self):
        code = ("import socket\n"
                "for host in ('198.51.100.9', '127.0.0.1'):\n"
                "    s = socket.socket(); s.settimeout(0.3)\n"
                "    try:\n        s.connect((host, 9)); print(host, '连了')\n"
                "    except PermissionError as e:\n        print(host, '不让连')\n"
                "    except OSError:\n        print(host, '放行了')\n")
        r = self.run_py(code)
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertIn("127.0.0.1 放行了", r["stdout"].replace("连了", "放行了"))
        self.assertIn("198.51.100.9 不让连", r["stdout"])
        self.assertIn("连公司外面的地址", r["not_done"])
        rules = compute.guard_rules(self.ctx, "x", "y")
        self.assertTrue(rules["inside_only"])
        self.e.cfg.update({"privacy": {"keep_inside": False}})
        self.assertFalse(compute.guard_rules(self.ctx, "x", "y")["inside_only"])

    def test_inside_hosts_from_config(self):
        self.e.cfg.update({"privacy": {"inside_hosts": ["*.example-corp.com"]}})
        self.assertEqual(compute.guard_rules(self.ctx, "x", "y")["inside_hosts"], ["*.example-corp.com"])

    def test_ordinary_analysis_is_untouched(self):
        self.e.write("销售.csv", "区域,金额\n华东,120\n华南,80\n")
        r = self.run_py("import csv, json, os\nrows = list(csv.DictReader(open('销售.csv', encoding='utf-8')))\n"
                        "total = sum(int(r['金额']) for r in rows)\n"
                        "os.makedirs('输出', exist_ok=True)\n"
                        "json.dump({'合计': total}, open('输出/合计.json', 'w', encoding='utf-8'), ensure_ascii=False)\nprint(total)\n")
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertEqual(r["stdout"].strip(), "200")
        self.assertEqual(r["files"], ["输出/合计.json"])

    def test_traceback_points_at_the_script_lines(self):
        r = self.run_py("x = 1\ny = 2\nraise ValueError('第三行出的错')\n")
        self.assertNotEqual(r["exit_code"], 0)
        self.assertIn("line 3", r["stderr"])
        self.assertIn("第三行出的错", r["stderr"])

    def test_plots_do_not_open_windows(self):
        r = self.run_py("import os\nprint(os.environ.get('MPLBACKEND'))\n")
        self.assertEqual(r["stdout"].strip(), "Agg")

    def test_guard_can_be_switched_off_by_the_admin(self):
        self.e.write("预算.csv", "a")
        self.e.cfg.update({"tools": {"script_guard": False}})
        r = self.run_py("open('预算.csv', 'w').write('x')\nprint('ok')\n")
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertEqual(self.e.read("预算.csv"), "x")

    def test_windows_process_creation_quirk(self):
        """Windows + Python 3.12：真正起进程那一下的审计事件，命令行给的是乱码（实测是 "\x02"）。
        subprocess 判过的放行一次；没经过 subprocess 的，给了程序路径按路径判，没给就不让起。"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("_ca_guard_under_test", compute.GUARD)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        g = mod.Guard({"root": self.e.root})
        g.on_program(None, r"C:\hostedtoolcache\Python\3.12.10\x64\python.exe -c print(1)")      # subprocess 那一关：是 Python，放行
        g.on_create_process(None, "\x02")                                                           # 跟着的这一下：放行一次
        with self.assertRaises(PermissionError):
            g.on_create_process(None, "\x02")                                                       # 没经过 subprocess 的：不让起
        g.on_create_process(r"C:\Users\张 三\AppData\Local\Programs\CompanyAgent\runtime\python.exe", "\x02")    # 多进程：给了路径
        with self.assertRaises(PermissionError):
            g.on_create_process(r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE", "\x02")
        with self.assertRaises(PermissionError):
            g.on_program(None, r'"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE" /e')
        g.on_program(None, r'"C:\Users\张 三\AppData\Local\Programs\CompanyAgent\runtime\python.exe" -c "print(1)"')   # 路径里有空格
        self.assertEqual(mod.first_word(r'"C:\a b\python.exe" -c x'), r"C:\a b\python.exe")
        self.assertEqual(mod.first_word("uname -p"), "uname")

    def test_guard_file_stands_alone(self):
        """护栏是单独一个文件，只用标准库：脚本里 import 不到程序自己的模块，也不会被它们重名的模块干扰。"""
        with open(compute.GUARD, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("from agent", src)
        self.assertNotIn("import agent", src)
        self.assertEqual(os.listdir(os.path.dirname(compute.GUARD)), ["run.py"])
        r = self.run_py("try:\n    import policy\n    print('看得到')\nexcept ImportError:\n    print('看不到')\n")
        self.assertEqual(r["stdout"].strip(), "看不到")


if __name__ == "__main__":
    unittest.main()
