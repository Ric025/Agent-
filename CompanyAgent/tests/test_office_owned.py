"""版本 37：停止或超时以后，后台不留隐藏的 Word / Excel（agent/native/office.py 的 _Owned）。

工作进程把自己启动的那个 Office 进程绑在一起：工作进程一结束它跟着结束；正常做完时先让它自己退出再解除绑定。
这里用假的系统调用和假的 Office 对象，测的是"认得准才绑、绑和解绑的先后"；真的 Windows 上由 windows-acceptance.bat 验。"""
import unittest
from unittest.mock import patch

from agent.native import office
from agent.tools import ToolError

OLD_WORD, OLD_EXCEL, NEW = 48213, 51877, 63204      # 进程号用大数：小数字在测试机上可能真有这个进程


class Job:
    def __init__(self, pid):
        self.pid = pid


class System:
    """假的系统：有哪些进程、哪些窗口，绑过什么、解过什么。"""

    def __init__(self):
        self.running = {OLD_WORD: r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
                        OLD_EXCEL: r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE"}
        self.shown = {}                 # 窗口句柄 → [进程号, 窗口类, 标题]
        self.caption = "Word"
        self.log = []
        self.fail_bind = False

    def pids(self):
        return set(self.running)

    def window_pid(self, hwnd):
        return self.shown[hwnd][0]

    def windows(self):
        return [(h, v[1], v[2]) for h, v in self.shown.items()]

    def image(self, pid):
        return self.running[pid]

    def bind(self, pid):
        if self.fail_bind:
            raise OSError("拒绝访问")
        self.log.append(("bind", pid))
        return Job(pid)

    def unbind(self, job):
        self.log.append(("unbind", job.pid))


class Window:
    def __init__(self, hwnd):
        self.Hwnd = hwnd


class Blank:
    """假的空白文档：开着的时候多一个隐藏的文档窗口，关掉就没了。"""

    def __init__(self, model, hwnd):
        self.model, self.hwnd, self.ActiveWindow = model, hwnd, Window(hwnd)
        if not model.window_handle:
            del self.ActiveWindow                     # 老版本的 Word：窗口没有 Hwnd 这个属性

    def Close(self, save):
        self.model.log.append(("close-blank", save))
        self.model.Count -= 1
        self.model.system.shown.pop(self.hwnd, None)


class Model:
    def __init__(self, system=None, pid=None, log=None):
        self.Count = 0
        self.system, self.pid, self.log = system, pid, log if log is not None else []
        self.window_handle = True

    def Add(self, *args):
        if self.system is None:
            raise AttributeError("Add")
        self.log.append(("add-blank", args[1:]))       # 第一个参数是"缺省"，不比
        self.Count += 1
        hwnd = 0x6B114
        self.system.shown[hwnd] = [self.pid, office.WORD_FRAME, "文档1 - " + self.system.caption]
        return Blank(self, hwnd)


class Client:
    """假的 Excel / Word：启动时在假系统里多出一个进程和一个隐藏的主窗口。"""

    def __init__(self, system, app, pid=NEW, image=None, hwnd=0x5A0F2, fail_quit=False):
        self.system, self.app, self.hwnd, self.fail_quit = system, app, hwnd, fail_quit
        self.Visible = False
        self.Documents = self.Workbooks = Model()
        self.quit = 0
        self.captions = []
        name = image or office.IMAGES[app]
        system.running.setdefault(pid, "C:\\Program Files\\Microsoft Office\\root\\Office16\\" + name)
        system.shown[hwnd] = [pid, office.WORD_FRAME if app == "word" else "XLMAIN", "Word" if app == "word" else "Excel"]

    @property
    def Hwnd(self):
        if self.app == "word":
            raise AttributeError("Hwnd")          # Word 的 Application 没有这个属性
        return self.hwnd

    @property
    def Caption(self):
        return self.system.shown[self.hwnd][2]

    @Caption.setter
    def Caption(self, value):
        self.captions.append(value)
        self.system.caption = value or "Word"
        for window in self.system.shown.values():              # 这个程序的每个窗口标题都跟着变
            if window[0] == self.system.shown[self.hwnd][0] and window[1] == office.WORD_FRAME:
                window[2] = (window[2].rsplit(" - ", 1)[0] + " - " if " - " in window[2] else "") + self.system.caption

    def Quit(self, *args):
        if self.fail_quit:
            raise OSError("RPC 服务器不可用")
        self.system.log.append(("quit", self.system.shown[self.hwnd][0]))
        self.quit += 1


class Owned(unittest.TestCase):
    def run_instance(self, system, make, app, body=lambda client: None):
        """照 automate 的样子走一遍：先建保险，再启动，做事，收尾。返回 (client, 保险对象)。"""
        kept = []

        def guard():
            kept.append(office._Owned(system))
            return kept[-1]

        made = []

        def create(name):
            self.assertTrue(kept, "保险要在启动之前建好，才知道启动前有哪些进程")
            made.append(make())
            return made[-1]

        with office._instance(app, create, guard) as (client, docs):
            body(client)
        return made[0], kept[0]

    def test_excel_is_bound_while_working_and_released_after_it_quits(self):
        s = System()
        seen = []
        client, owned = self.run_instance(s, lambda: Client(s, "excel"), "excel", lambda c: seen.append(list(s.log)))
        self.assertEqual(seen, [[("bind", NEW)]])                       # 做事的时候已经绑上了
        self.assertEqual(s.log, [("bind", NEW), ("quit", NEW), ("unbind", NEW)])   # 先让它自己退出，再解除
        self.assertIsNone(owned.job)
        self.assertEqual(owned.pid, NEW)

    def test_word_is_found_by_a_temporary_title_which_is_put_back(self):
        s = System()
        client, owned = self.run_instance(s, lambda: Client(s, "word"), "word")
        self.assertEqual(s.log, [("bind", NEW), ("quit", NEW), ("unbind", NEW)])
        self.assertEqual(len(client.captions), 2)
        self.assertTrue(client.captions[0].startswith("CompanyAgent-") and len(client.captions[0]) > 30)
        self.assertEqual(client.captions[1], "")                         # 空串：恢复默认标题
        self.assertEqual(client.Caption, "Word")

    def test_word_without_a_main_window_is_found_through_a_hidden_blank_document(self):
        for handle in (True, False):                 # 新版本直接问文档窗口的句柄；问不到就再按标题找一次
            s = System()
            blanks = []

            def bare():
                c = Client(s, "word")
                s.shown[c.hwnd][1] = "NotTheFrame"               # 没有文档时，找不到 Word 的主窗口
                c.Documents = c.Workbooks = Model(s, NEW, blanks)
                c.Documents.window_handle = handle
                return c
            seen = []
            client, owned = self.run_instance(s, bare, "word", lambda c: seen.append((c.AutomationSecurity, c.Documents.Count)))
            self.assertEqual(s.log, [("bind", NEW), ("quit", NEW), ("unbind", NEW)], handle)
            self.assertEqual(blanks, [("add-blank", (False, 0, False)), ("close-blank", 0)])   # 隐藏着开，不保存关
            self.assertEqual(seen, [(3, 0)])                     # 禁宏在前；干活时那个空白文档已经关了
            self.assertEqual(client.Caption, "Word")

    def test_a_process_that_was_already_there_is_never_bound(self):
        for app, old in (("excel", OLD_EXCEL), ("word", OLD_WORD)):
            s = System()
            client, owned = self.run_instance(s, lambda: Client(s, app, pid=old), app)
            self.assertNotIn("bind", [x[0] for x in s.log], app)
            self.assertEqual(s.log, [("quit", old)])                     # 原来的收尾照旧，只是不绑
            self.assertIsNone(owned.pid)

    def test_wrong_program_is_never_bound(self):
        s = System()
        self.run_instance(s, lambda: Client(s, "excel", image="explorer.exe"), "excel")
        self.assertEqual([x[0] for x in s.log], ["quit"])
        s = System()
        self.run_instance(s, lambda: Client(s, "word", image="EXCEL.EXE"), "word")   # 名字对不上这次要的程序
        self.assertEqual([x[0] for x in s.log], ["quit"])

    def test_word_is_not_bound_when_the_title_does_not_single_out_one_process(self):
        # 没有一个窗口带这个标题（窗口类不对）
        s = System()

        def odd():
            c = Client(s, "word")
            s.shown[c.hwnd][1] = "SomethingElse"
            return c
        self.run_instance(s, odd, "word")
        self.assertEqual([x[0] for x in s.log], ["quit"])
        # 两个进程的窗口都带这个标题：不猜
        s = System()

        class Twin(Client):
            @Client.Caption.setter
            def Caption(self, value):
                Client.Caption.fset(self, value)
                s.shown[0x77001] = [OLD_WORD, office.WORD_FRAME, value or "Word"]
        self.run_instance(s, lambda: Twin(s, "word"), "word")
        self.assertEqual([x[0] for x in s.log], ["quit"])

    def test_binding_failure_does_not_stop_the_work(self):
        s = System()
        s.fail_bind = True
        done = []
        client, owned = self.run_instance(s, lambda: Client(s, "excel"), "excel", lambda c: done.append(1))
        self.assertEqual((done, s.log, owned.job), ([1], [("quit", NEW)], None))
        # 保险本身建不起来也一样
        s = System()

        def broken():
            raise ImportError("win32job")
        with office._instance("excel", lambda name: Client(s, "excel"), broken) as (client, docs):
            done.append(2)
        self.assertEqual((done, s.log), ([1, 2], [("quit", NEW)]))

    def test_stays_bound_when_it_cannot_be_asked_to_quit(self):
        """实例卡死、连不上：不解除。工作进程一结束，系统替它结束这个实例。"""
        s = System()
        with self.assertRaises(OSError):
            self.run_instance(s, lambda: Client(s, "word", fail_quit=True), "word")
        self.assertEqual(s.log, [("bind", NEW)])

    def test_released_without_quitting_when_the_employee_now_uses_it(self):
        for change in ("visible", "document"):
            s = System()

            def body(client):
                if change == "visible":
                    client.Visible = True
                else:
                    client.Workbooks.Count = 1
            client, owned = self.run_instance(s, lambda: Client(s, "excel"), "excel", body)
            self.assertEqual(s.log, [("bind", NEW), ("unbind", NEW)], change)    # 不退出它，也不再跟着工作进程结束
            self.assertEqual(client.quit, 0)

    def test_an_instance_that_is_already_in_use_is_refused_before_binding(self):
        s = System()

        def taken():
            c = Client(s, "word")
            c.Visible = True
            return c
        with self.assertRaises(ToolError):
            self.run_instance(s, taken, "word")
        self.assertEqual(s.log, [])

    def test_stand_ins_are_not_bound_and_the_real_start_is(self):
        s = System()
        with patch.object(office, "_guard", side_effect=AssertionError("替身不该绑")):
            with self.assertRaises(AttributeError):           # 走到真正干活的地方才出错：假的 Excel 不会新建工作簿
                office.automate({"app": "excel", "action": "none"}, create=lambda name: Client(s, "excel"))
        self.assertEqual(s.log, [("quit", NEW)])
        s = System()
        with patch.object(office, "_new_application", lambda name: Client(s, "excel")), \
                patch.object(office, "_guard", lambda: office._Owned(s)):
            with self.assertRaises(AttributeError):
                office.automate({"app": "excel", "action": "none"}, create=office._new_application)
        self.assertEqual(s.log, [("bind", NEW), ("quit", NEW), ("unbind", NEW)])


class Handle:
    def __init__(self, log, name):
        self.log, self.name = log, name

    def Close(self):
        self.log.append(("close", self.name))


class Jobs:
    """照 pywin32 的 win32job 的样子：作业对象的限制是一个字典。"""
    JobObjectExtendedLimitInformation = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

    def __init__(self, log, refuse=False):
        self.log, self.refuse, self.flags = log, refuse, 0x0008      # 原来就有的别的限制位要留着

    def CreateJobObject(self, attributes, name):
        self.log.append(("create", attributes, name))
        return Handle(self.log, "job")

    def QueryInformationJobObject(self, job, kind):
        return {"BasicLimitInformation": {"LimitFlags": self.flags}, "kind": kind}

    def SetInformationJobObject(self, job, kind, info):
        self.flags = info["BasicLimitInformation"]["LimitFlags"]
        self.log.append(("limit", kind, self.flags))

    def AssignProcessToJobObject(self, job, handle):
        if self.refuse:
            raise OSError("拒绝访问")
        self.log.append(("assign", job.name, handle.name))


class Api:
    def __init__(self, log):
        self.log = log

    def OpenProcess(self, access, inherit, pid):
        self.log.append(("open", access, inherit, pid))
        return Handle(self.log, "process")


class Calls(unittest.TestCase):
    """绑和解绑各自调哪些系统调用、先后是什么。"""

    def system(self, refuse=False):
        log = []
        s = object.__new__(office._System)          # 不走 __init__：那里要导入 Windows 才有的模块
        s.api, s.jobs = Api(log), Jobs(log, refuse)
        return s, log

    def test_bind_arms_the_job_before_the_process_goes_in(self):
        s, log = self.system()
        job = s.bind(NEW)
        self.assertEqual(log, [("create", None, ""), ("limit", 9, 0x2008),
                               ("open", 0x0101, False, NEW), ("assign", "job", "process"), ("close", "process")])
        self.assertEqual(job.name, "job")           # 作业句柄不关：留给工作进程拿着

    def test_failed_bind_closes_the_empty_job_and_reports(self):
        s, log = self.system(refuse=True)
        with self.assertRaises(OSError):
            s.bind(NEW)
        self.assertEqual(log[-2:], [("close", "process"), ("close", "job")])

    def test_unbind_disarms_before_closing(self):
        s, log = self.system()
        job = s.bind(NEW)
        del log[:]
        s.unbind(job)
        self.assertEqual(log, [("limit", 9, 0x0008), ("close", "job")])    # 先去掉"一关就结束"，再关句柄；别的限制位不动


if __name__ == "__main__":
    unittest.main()
