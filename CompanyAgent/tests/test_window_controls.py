"""直接测试生产 UIA 遍历、控件定位和动作分发。替换系统边缘的 COM 对象。"""
from __future__ import annotations
import unittest
from types import SimpleNamespace as NS

from agent.tools import ToolError


class Control:
    IsOffscreen = False
    IsEnabled = True
    IsPassword = False
    AutomationId = "body"
    ClassName = "Edit"
    ControlTypeName = "EditControl"
    ProcessId = 3
    Name = "备注"
    BoundingRectangle = NS(left=0, top=0, right=9, bottom=9)
    NativeWindowHandle = 12

    def __init__(self, *children, rid=2):
        self.rid = rid
        self.children = children
        self.next = None
        self.patterns = {}
        for i, child in enumerate(children[1:]):
            children[i].next = child

    def GetFirstChildControl(self):
        return self.children[0] if self.children else None

    def GetNextSiblingControl(self):
        return self.next

    def GetRuntimeId(self):
        return [10, self.rid]

    def GetPattern(self, number):
        return self.patterns.get(number)


class Guarded(unittest.TestCase):
    def setUp(self):
        from agent.native import controls
        self.crossed, self.captures, self.actions = False, [], []
        self.edit = Control()
        self.root = Control(self.edit, rid=1)
        self.root.Name = "测试标题"
        self.root.ControlTypeName = "WindowControl"
        self.value = NS(Value="记录", IsReadOnly=False)
        self.value.SetValue = lambda s: setattr(self.value, "Value", s) or True
        self.edit.patterns["Value"] = self.value
        self.window = {"app": "notepad", "hwnd": 13, "pid": 3, "started": 864, "title": "窗口"}
        self.host = NS(window=lambda: dict(self.window, pid=45) if self.crossed else dict(self.window),
                       root=lambda hwnd: self.root, pattern=lambda c, k: c.GetPattern(k),
                       image=lambda hwnd: self.captures.append(hwnd) or b"window",
                       key=lambda c, k, w: self.actions.append(k))
        self.execute = lambda op, **params: controls.execute(self.host, dict(op=op, window=self.window, **params))

    def pick(self):
        return next(c for c in self.execute("look")["controls"] if c["name"] == "备注")

    def test_write_uses_value_pattern_and_reads_back_matching_value(self):
        t = self.pick()
        self.execute("act", action="type", text="更新 00123", target=t)
        self.assertEqual(self.pick()["value"], "更新 00123")
        with self.assertRaises(ToolError):
            self.execute("act", action="type", text="旧编号", target=t)
        t = self.pick()
        self.value.SetValue = lambda s: True
        with self.assertRaisesRegex(ToolError, "核实"):
            self.execute("act", action="type", text="写入失败", target=t)

    def test_notepad_can_rename_its_own_tab_when_text_is_verified(self):
        t = self.pick()
        self.host.window = lambda: dict(self.window, title="新文本") if self.value.Value == "新文本" else self.window
        result = self.execute("act", action="type", target=t, text="新文本")
        self.assertEqual(result["window"]["title"], "新文本")
        with self.assertRaises(ToolError):
            self.execute("look")

    def test_window_identity_checks_real_install_path_and_package(self):
        from agent.native.win32 import trusted
        known = {"word": r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
                 "notepad": r"C:\Windows\System32\notepad.exe"}
        roots = [r"C:\Program Files"]
        self.assertEqual(trusted(known["word"].lower(), known, roots), "word")
        self.assertEqual(trusted(known["notepad"], known, roots), "notepad")
        self.assertEqual(trusted(r"C:\Program Files\WindowsApps\Microsoft.WindowsNotepad_1.0_x64__8wekyb3d8bbwe\Notepad\Notepad.exe",
                                 known, roots), "notepad")
        for path in (r"D:\tmp\notepad.exe", r"C:\temp\WINWORD.EXE",
                     r"C:\Program Files\WindowsApps\OtherPackage\Notepad.exe",
                     r"C:\Program FilesOther\WindowsApps\Microsoft.WindowsNotepad_1.0_x64__8wekyb3d8bbwe\Notepad.exe"):
            self.assertIsNone(trusted(path, known, roots))

    def test_untrusted_platform_cannot_run_worker_requests(self):
        import sys
        from agent.native import worker
        from unittest.mock import patch
        with patch.object(sys, "platform", "darwin"), self.assertRaises(ToolError):
            worker.dispatch({"op": "open", "app": "word"})
        with patch.object(sys, "platform", "win32"), self.assertRaises(ToolError):
            worker.dispatch({"op": "run_script", "text": "example"})

    def test_snapshot_only_captures_the_target_and_never_a_password(self):
        self.assertNotIn("png", self.execute("look"))
        self.assertTrue(self.execute("look", image=True)["png"])
        self.assertEqual(self.captures, [13])
        self.edit.IsPassword = True
        self.value.Value = "不可见口令"
        self.edit.Name = "私人信息"
        report = self.execute("look", image=True)
        self.assertTrue(report["masked"])
        self.assertNotIn("png", report)
        self.assertNotIn("不可见口令", str(report))
        self.assertNotIn("私人信息", str(report))
        self.assertEqual(self.captures, [13])

    def test_login_code_is_masked_even_in_a_normal_edit_field(self):
        self.edit.Name = "一次性验证码"
        self.value.Value = "651762"
        result = self.execute("look", image=True)
        self.assertNotIn("651762", str(result))
        self.assertTrue(result["masked"])
        self.assertFalse(self.captures)

    def test_separate_private_label_hides_its_unlabelled_sibling_and_revokes_refs(self):
        self.edit.Name = ""
        self.value.Value = "551007"
        target = next(item for item in self.execute("look")["controls"] if item["role"] == "Edit")
        caption = Control(rid=7)
        caption.ControlTypeName = "TextControl"
        caption.Name = "一次性验证码"
        self.edit.next = caption  # 标签在 UIA 遍历里排在输入框后面。
        report = self.execute("look", image=True)
        self.assertTrue(report["masked"])
        self.assertNotIn("551007", str(report))
        self.assertFalse(report["controls"])
        self.assertFalse(self.captures)
        with self.assertRaises(ToolError):
            self.execute("act", action="type", text="正文", target=target)
        self.assertEqual(self.value.Value, "551007")

    def test_new_private_field_appearing_during_capture_discards_image_and_old_text(self):
        def changing(hwnd):
            self.edit.IsPassword = True
            return b"unverified"

        self.host.image = changing
        report = self.execute("look", image=True)
        self.assertTrue(report["masked"])
        self.assertNotIn("png", report)
        self.assertNotIn("记录", str(report))

    def test_screenshot_and_controls_must_refer_to_the_same_observation(self):
        def changing(hwnd):
            self.value.Value = "员工刚刚填写的新内容"
            return b"unverified"

        self.host.image = changing
        report = self.execute("look", image=True)
        self.assertNotIn("png", report)
        self.assertIn("员工刚刚填写的新内容", str(report))

    def test_foreign_provider_suppresses_image_but_keeps_known_controls(self):
        other = Control(rid=7)
        other.ProcessId = 44
        other.Name = "外部进程内容"
        self.edit.next = other
        report = self.execute("look", image=True)
        self.assertIn("记录", str(report))
        self.assertNotIn("外部进程内容", str(report))
        self.assertNotIn("png", report)

    def test_foreground_change_during_traversal_suppresses_action_and_image(self):
        t = self.pick()

        def change():
            self.crossed = True
            return self.edit

        self.root.GetFirstChildControl = change
        with self.assertRaises(ToolError):
            self.execute("act", action="type", target=t, text="不会打字")
        self.crossed = False
        with self.assertRaises(ToolError):
            self.execute("look", image=True)
        self.assertEqual(self.value.Value, "记录")
        self.assertFalse(self.captures)

    def test_no_coordinate_click_when_automation_is_unsupported(self):
        self.edit.ControlTypeName = "ButtonControl"
        t = self.pick()
        with self.assertRaises(ToolError):
            self.execute("act", action="click", target=t)
        self.edit.patterns["Invoke"] = NS(Invoke=lambda: self.actions.append("invoke") or True)
        self.execute("act", action="click", target=t)
        self.assertEqual(self.actions, ["invoke"])
        for flag in ("IsPassword", "IsOffscreen"):
            setattr(self.edit, flag, True)
            with self.assertRaises(ToolError):
                self.execute("act", action="click", target=t)
            setattr(self.edit, flag, False)
        self.assertEqual(self.actions, ["invoke"])

    def test_foreground_changes_while_resolving_action_pattern(self):
        self.edit.ControlTypeName = "ButtonControl"
        t = self.pick()
        def lookup(control, pattern):
            if pattern == "Invoke":
                self.crossed = True
                return NS(Invoke=lambda: self.actions.append("invoked") or True)
            return control.GetPattern(pattern)
        self.host.pattern = lookup
        with self.assertRaises(ToolError):
            self.execute("act", action="click", target=t)
        self.assertFalse(self.actions)

    def test_does_not_replace_truncated_large_edit(self):
        self.value.Value = "员工材料" * 3000
        with self.assertRaises(ToolError):
            self.execute("act", action="type", target=self.pick(), text="替换")
        self.assertEqual(len(self.value.Value), 12000)

    def test_reactivates_only_same_verified_target_from_own_approval_window(self):
        from agent.native.win32 import Windows
        # 当前窗口为批准卡，只有目标的程序、标题、身份均未变时才能切回。
        identity = dict(self.window)
        identity.pop("title")
        host = Windows.__new__(Windows)
        host._identity = lambda hwnd: identity
        host.gui = NS(GetForegroundWindow=lambda: 57, SetForegroundWindow=self.actions.append,
                      GetWindowText=lambda hwnd: self.window["title"], IsWindowEnabled=lambda hwnd: True,
                      IsIconic=lambda hwnd: False)
        host.process = NS(GetWindowThreadProcessId=lambda hwnd: (0, 707))
        host.prepare(self.window, 555)
        host.prepare(dict(self.window, title="已被切换"), 707)
        host.prepare(dict(self.window, started=991), 707)
        self.assertFalse(self.actions)
        host.prepare(self.window, 707)
        self.assertEqual(self.actions, [13])

    def test_id_reuse_focus_change_and_control_from_other_process_fail_closed(self):
        t = self.pick()
        for key, new in (("Name", "确定"), ("rid", 34), ("ProcessId", 45), ("IsEnabled", False)):
            old = getattr(self.edit, key)
            setattr(self.edit, key, new)
            with self.assertRaises(ToolError):
                self.execute("act", action="key", text="enter", target=t)
            setattr(self.edit, key, old)
        self.assertFalse(self.actions)

    def test_key_scroll_and_toggle_are_directed_to_the_same_control(self):
        self.edit.patterns["Scroll"] = NS(Scroll=lambda x, y: self.actions.append((x, y)) or True)
        self.edit.patterns["Toggle"] = NS(Toggle=lambda: self.actions.append("toggle") or True)
        for action, text in (("key", "down"), ("click", ""), ("scroll", "up"), ("scroll", "down")):
            self.execute("act", action=action, target=self.pick(), text=text)
        self.assertEqual(self.actions, [40, "toggle", (2, 0), (2, 3)])
