"""验收工具既要在非 Windows 明确标记未运行，也不能把普通 XLSX 生成当成原生重算。"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent import desktop
from agent.native import acceptance
from helpers import APP
from native_fixtures import OfficeStub


class Acceptance(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_report_cannot_pass_without_native_windows(self):
        with patch.object(acceptance.sys, "platform", "darwin"):
            result = acceptance.run(3)
        self.assertEqual(result["status"], "not_run")
        self.assertFalse(result["passed"])
        self.assertEqual(result["checks"], [])

    def test_batch_is_ready_for_double_click_and_does_not_block_explicit_runs(self):
        raw = (Path(APP) / "windows-acceptance.bat").read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        lines = raw.decode("ascii").splitlines()
        self.assertTrue(any(' -I -B -X utf8 ' in line and 'acceptance.py' in line for line in lines))
        self.assertEqual([line.strip() for line in lines if "pause" in line],
                         ['if "%~1"=="" pause', 'if "%~1"=="" pause'])
        self.assertEqual(lines[-1], "exit /b %RESULT%")

    def test_interrupted_acceptance_keeps_only_started_checks_and_never_passes(self):
        from agent.native import fixture_window
        path = self.root / "验收到一半.json"
        with (patch.object(acceptance.sys, "platform", "win32"),
              patch.object(acceptance, "_driver", return_value={"transport": "windows-uia"}),
              patch.object(fixture_window, "exercise", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            acceptance.write_report(path, 3)
        data = json.loads(path.read_text("utf-8"))
        self.assertFalse(data["passed"])
        self.assertEqual(data["status"], "running")
        self.assertEqual([(x["name"], x["passed"]) for x in data["checks"]],
                         [("driver", True), ("window", False)])
        previous = path.read_bytes()
        with self.assertRaises(FileExistsError):
            acceptance.write_report(path, 3)
        self.assertEqual(previous, path.read_bytes())

    def test_missing_native_driver_finishes_as_failed_without_exposing_local_paths(self):
        path = self.root / "未安装.json"
        with (patch.object(acceptance.sys, "platform", "win32"),
              patch.object(acceptance, "_driver", side_effect=OSError("不应写入报告的路径"))):
            report = acceptance.write_report(path, 3)
        self.assertEqual(report, json.loads(path.read_text("utf-8")))
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["passed"])
        self.assertEqual(report["checks"][0]["reason"], "OSError")
        self.assertNotIn("不应写入报告", path.read_text("utf-8"))

    @unittest.skipIf(sys.platform == "win32", "非 Windows 路径")
    def test_cli_and_isolated_worker_do_not_require_windows_imports(self):
        directory = Path(APP) / "agent" / "native"
        out = self.root / "验收.json"
        base = [sys.executable, "-I", "-B", "-X", "utf8"]
        r = subprocess.run([*base, str(directory / "acceptance.py"), "--rounds", "1", "--out", str(out)],
                           cwd=self.root, capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(json.loads(out.read_text("utf-8"))["status"], "not_run")
        r = subprocess.run([*base, str(directory / "worker.py")], cwd=self.root, input=b'{"op":"look"}',
                           capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Windows", json.loads(r.stdout)["error"])

    def stub(self):
        bridge = OfficeStub()
        desktop.register(bridge.driver)
        self.addCleanup(desktop.unregister, bridge.driver)
        return bridge

    def test_word_fixture_is_valid_with_an_isolated_runtime_and_leaves_no_office_working_file(self):
        bridge = self.stub()
        result = acceptance.office_round(self.root, "word")
        self.assertEqual(result["operations"], 4)
        self.assertEqual(len(bridge.calls), 4)
        self.assertTrue(result["source_unchanged"])
        self.assertFalse([p for p in self.root.rglob("*") if p.name.startswith(".agent-")])

    def test_recalculated_cached_values_are_independently_required(self):
        bridge = self.stub()
        with self.assertRaisesRegex(acceptance.Failed, "缓存"):
            acceptance.office_round(self.root, "excel")
        self.assertEqual(len(bridge.calls), 3)

    def test_excel_format_check_reads_saved_error_codes_and_protects_original(self):
        bridge = self.stub()
        result = acceptance.format_round(self.root)
        self.assertEqual(len(bridge.calls), 1)
        self.assertEqual(bridge.calls[0]["action"], "read")
        for name in ("errors_separated", "numeric_preserved", "date_display", "percent_display", "source_unchanged"):
            self.assertIs(result[name], True)

    def test_excel_format_check_detects_misreported_balance(self):
        bridge = self.stub()
        def damage(job, out):
            out["values"][0][0] = -2146826281

        bridge.after = damage
        with self.assertRaisesRegex(acceptance.Failed, "负数"):
            acceptance.format_round(self.root)

    def test_cli_never_passes_with_a_custom_driver_even_if_platform_was_spoofed(self):
        bridge = self.stub()
        with patch.object(acceptance.sys, "platform", "win32"):
            result = acceptance.run(1)
        self.assertFalse(result["passed"])
        self.assertTrue(result["checks"])
        self.assertFalse(bridge.calls)


class StopCheck(unittest.TestCase):
    """版本 37：验收里多两项——工作进程被结束后，它启动的 Word / Excel 不留在后台（真的要在 Windows 上跑才算数）。"""

    def run_all(self, stop):
        from agent.native import fixture_window
        fine = lambda *a, **k: {}
        with (patch.object(acceptance.sys, "platform", "win32"),
              patch.object(acceptance, "_driver", return_value={"transport": "windows-uia"}),
              patch.object(fixture_window, "exercise", fine),
              patch.object(acceptance, "office_round", fine), patch.object(acceptance, "format_round", fine),
              patch.object(acceptance, "restart_round", fine), patch.object(acceptance, "stop_round", stop)):
            return acceptance.run(1)

    def test_stop_checks_come_last_and_are_required(self):
        report = self.run_all(lambda app: {"bound": True, "ended_with_worker": True})
        names = [x["name"] for x in report["checks"]]
        self.assertEqual(names, ["driver", "window", "word-1", "excel-1", "format-1", "restart-1", "stop-word", "stop-excel"])
        self.assertTrue(report["passed"])

        def left_behind(app):
            if app == "word":
                raise acceptance.Failed("工作进程结束后，隐藏的 Office 进程还留在后台")
            return {}
        report = self.run_all(left_behind)
        self.assertFalse(report["passed"])
        self.assertEqual(report["status"], "failed")
        failed = [x for x in report["checks"] if not x["passed"]]
        self.assertEqual([(x["name"], x["reason"]) for x in failed], [("stop-word", "工作进程结束后，隐藏的 Office 进程还留在后台")])

    def hold(self, system, make, waits):
        from agent.native import office
        sent = []

        class Pipe:
            def send(self, value):
                sent.append(value)

        class Wait:
            def wait(self, seconds):
                waits.append((seconds, list(system.log)))

        with (patch.object(office, "_new_application", lambda name: make()),     # 启动时才多出这个进程
              patch.object(office, "_guard", lambda: office._Owned(system)),
              patch.object(acceptance.threading, "Event", Wait)):
            acceptance._hold_office(Pipe(), "excel")
        return sent

    def test_child_holds_the_bound_office_until_it_is_killed(self):
        from test_office_owned import Client, NEW, System
        system, waits = System(), []
        sent = self.hold(system, lambda: Client(system, "excel"), waits)
        self.assertEqual(sent, [NEW])                                    # 告诉验收：绑的是哪个进程
        self.assertEqual(waits, [(120, [("bind", NEW)])])                # 停在"已经绑上、还没让它退出"的地方

    def test_child_lets_office_quit_when_it_could_not_be_bound(self):
        from test_office_owned import Client, NEW, System
        system, waits = System(), []
        system.fail_bind = True
        sent = self.hold(system, lambda: Client(system, "excel"), waits)
        self.assertEqual((sent, waits), ([0], []))                       # 没绑上：不等着被结束
        self.assertEqual(system.log, [("quit", NEW)])                    # 让它自己退出，不留在后台
