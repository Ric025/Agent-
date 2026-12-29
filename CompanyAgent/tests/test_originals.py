"""用户原有的文件不动（版本 33）。

起因是用户的话："感觉全放行的权限还是不够（大概 6 个文件，一直弹窗，file in use，问我是 read only 还是什么的，
这个不应该，还动过我的原本文档里的内容）。"

1. 直接改用户原有的文件、员工改过的成品，任何批准方式下都先问，"以后都允许"也不放宽。
   被拒绝后模型得到的话是"另存一份"。仍与最新登记内容一致的助手成品可以接着改。
2. run_python 的脚本在护栏里跑：用户原有的文件改不了、删不了、挪不走；不能启动别的程序、不能操控 Office；
   存密码的地方不能读；「资料不外传」开着时只能连公司里面的地址。脚本新建的文件登记成成品。"""
from __future__ import annotations
import hashlib, json, os, subprocess, sys, unittest
from unittest.mock import patch
from helpers import Case, HAS_LG, LG_SKIP, wait_until
from agent import context, policy
from agent.loop import DENIED_TEXT, ORIGINAL_DENIED_TEXT, Runner, denied_text
from agent.tools import REGISTRY, ToolError, load_all

load_all()
from agent.tools import compute, fs

NEED_LG = unittest.skipUnless(HAS_LG, LG_SKIP)


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


class Policy(unittest.TestCase):
    def test_original_always_asks(self):
        for mode in ("manual", "auto", policy.Mode("full", ["original"])):
            for setting in (None, "allow", "ask"):
                self.assertEqual(policy.decide("original", mode, setting), "ask", (mode, setting))
        # 全放行（版本 39）不弹卡：用户的话里说了直接改才改，没说的不改（另存一份），都不停下来等人
        for setting in (None, "allow"):
            self.assertEqual(policy.decide("original", "full", setting), "refuse")
            self.assertEqual(policy.decide("original", "full", setting, wanted=True), "allow")
        self.assertEqual(policy.decide("original", "full", "ask", wanted=True), "ask")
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

    def test_agent_output_becomes_original_after_user_edit(self):
        REGISTRY["write_file"].handler(self.ctx, path="报告.md", content="第一版")
        self.assertEqual(self.risk("write_file", path="报告.md", content="x"), "overwrite")
        with open(os.path.join(self.e.root, "报告.md"), "a", encoding="utf-8") as f:
            f.write("\n用户自己加的一句")
        for name in ("write_file", "edit_file", "restore_file"):
            self.assertEqual(self.risk(name, path="报告.md"), "original", name)
        self.assertEqual(self.risk("move_file", src="报告.md", dst="另一个名字.md"), "original")

    def test_only_latest_version_counts_even_after_restart_and_same_size_edit(self):
        for content in ("第一版", "第二版"):
            fs.write_file(self.ctx, "报告.md", content)
        self.e.restart()
        self.ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        self.assertEqual(self.risk("write_file", path="报告.md"), "overwrite")
        p = os.path.join(self.e.root, "报告.md")
        before = os.stat(p)
        self.e.write("报告.md", "第一版")
        os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.risk("write_file", path="报告.md"), "original")
        self.assertEqual(self.e.rt.store.one("SELECT COUNT(*) AS n FROM artifacts")["n"], 2)
        self.assertEqual(self.e.read("报告.md"), "第一版")

    def test_invalid_or_unreadable_latest_signature_fails_closed(self):
        fs.write_file(self.ctx, "报告.md", "已登记")
        with patch.object(fs, "file_hash", side_effect=PermissionError("占用")):
            self.assertEqual(self.risk("write_file", path="报告.md"), "original")
        for bad in (None, "", "1234"):
            with self.subTest(bad=bad):
                self.e.rt.store.x("UPDATE artifacts SET hash=?", (bad,))
                self.assertEqual(self.risk("write_file", path="报告.md"), "original")

    def test_modified_office_output_takes_priority_even_with_external_input(self):
        outside = os.path.join(self.e.tmp, "外部模板.pptx")
        for path, tools in (("报告.docx", ("write_docx",)), ("统计.xlsx", ("write_xlsx", "xlsx_chart")),
                            ("演示.pptx", ("write_pptx", "pptx_chart"))):
            self.e.write(path, "助手第一版", own=True)
            self.assertTrue(fs._own_hash(self.ctx, os.path.join(self.e.root, path)))
            self.e.write(path, "员工修改版")
            for name in tools:
                self.assertEqual(self.risk(name, path=path), "original", name)
        self.assertEqual(self.risk("write_pptx", path="演示.pptx", template=outside), "original")
        self.assertEqual(self.risk("excel_diff", path_a="../外部.xlsx", path_b="表.xlsx", output_path="统计.xlsx"), "original")
        self.assertEqual(self.risk("write_pptx", path="另存.pptx", template=outside), "read_outside")

    def test_moving_a_folder_must_not_bypass_protection_of_its_contents(self):
        fs.write_file(self.ctx, "资料/一.txt", "助手")
        self.e.write("资料/一.txt", "员工")
        self.assertEqual(self.risk("move_file", src="资料", dst="另一个名字"), "original")

    def test_moved_agent_file_is_editable_until_modified(self):
        fs.write_file(self.ctx, "原名.txt", "助手")
        fs.move_file(self.ctx, "原名.txt", "新名.txt")
        self.assertEqual(self.risk("write_file", path="新名.txt"), "overwrite")
        self.e.write("新名.txt", "员工")
        self.assertEqual(self.risk("write_file", path="新名.txt"), "original")

    def test_restore_user_backup_keeps_it_protected_and_temp_names_are_safe(self):
        self.e.write("报告.txt", "用户原件")
        fs.delete_file(self.ctx, "报告.txt")
        self.e.write("报告.txt.restore-tmp", "同名文件")
        fs.restore_file(self.ctx, "报告.txt")
        self.assertEqual(self.e.read("报告.txt"), "用户原件")
        self.assertTrue(os.path.isfile(os.path.join(self.e.root, "报告.txt.restore-tmp")))
        self.assertEqual(self.e.read("报告.txt.restore-tmp"), "同名文件")
        self.assertEqual(self.risk("write_file", path="报告.txt"), "original")

    def test_write_rechecks_when_file_is_modified_after_automatic_approval(self):
        fs.write_file(self.ctx, "稿.txt", "助手")
        args = {"path": "稿.txt", "content": "新稿"}
        action = self.e.rt.store.add_action(self.ctx.sid, 1, "c1", "write_file", args, "overwrite")
        self.e.rt.store.set_action(action["id"], "running")
        self.ctx.action_id = action["id"]
        self.e.write("稿.txt", "员工")
        with self.assertRaises(ToolError):
            fs.write_file(self.ctx, **args)
        self.assertEqual(self.e.read("稿.txt"), "员工")

    def test_office_checks_original_after_rendering_before_replacing(self):
        import openpyxl
        args = {"path": "报表.xlsx", "sheets": [{"name": "数据", "rows": [["第一版"]]}]}
        handler = REGISTRY["write_xlsx"].handler
        handler(self.ctx, **args)
        action = self.e.rt.store.add_action(self.ctx.sid, 1, "c1", "write_xlsx", args, "overwrite")
        self.e.rt.store.set_action(action["id"], "running")
        self.ctx.action_id = action["id"]
        save = openpyxl.Workbook.save

        def edit_during_save(book, path):
            self.e.write("报表.xlsx", "员工刚保存的内容")
            save(book, path)

        with patch.object(openpyxl.Workbook, "save", edit_during_save), self.assertRaises(ToolError):
            handler(self.ctx, **args)
        self.assertEqual(self.e.read("报表.xlsx"), "员工刚保存的内容")
        self.assertEqual(self.risk("write_xlsx", path="报表.xlsx"), "original")

    def test_office_original_approval_does_not_authorize_external_reads(self):
        args = {"path_a": "../外面.xlsx", "path_b": "表.xlsx", "output_path": "统计.xlsx"}
        self.e.write("统计.xlsx", "用户原件")
        action = self.e.rt.store.add_action(self.ctx.sid, 1, "c1", "excel_diff", args, "original")
        self.e.rt.store.set_action(action["id"], "running")
        self.ctx.action_id = action["id"]
        with self.assertRaisesRegex(ToolError, "另存"):
            REGISTRY["excel_diff"].handler(self.ctx, **args)
        self.assertEqual(self.e.read("统计.xlsx"), "用户原件")

    def test_direct_or_unbound_action_cannot_write_or_move_original(self):
        self.e.write("原件.txt", "员工")
        for name, args in (("write_file", {"path": "原件.txt", "content": "覆盖"}),
                           ("move_file", {"src": "原件.txt", "dst": "别处.txt"})):
            self.ctx.action_id = None
            with self.assertRaises(ToolError):
                REGISTRY[name].handler(self.ctx, **args)
            action = self.e.rt.store.add_action(self.ctx.sid, 1, name, name, args, "original")
            self.e.rt.store.set_action(action["id"], "running")
            self.ctx.action_id = action["id"]
            with self.assertRaises(ToolError):
                REGISTRY[name].handler(self.ctx, **args)
            self.assertEqual(self.e.read("原件.txt"), "员工")

    def test_late_destination_cannot_be_overwritten_by_move(self):
        fs.write_file(self.ctx, "原名.txt", "助手")
        check = fs._check_change

        def another_copy(ctx, path):
            digest = check(ctx, path)
            self.e.write("新名.txt", "员工")
            return digest

        with patch.object(fs, "_check_change", side_effect=another_copy), self.assertRaises(ToolError):
            fs.move_file(self.ctx, "原名.txt", "新名.txt")
        self.assertEqual(self.e.read("原名.txt"), "助手")
        self.assertEqual(self.e.read("新名.txt"), "员工")

    def test_late_source_edit_aborts_move_in_place(self):
        fs.write_file(self.ctx, "稿.txt", "助手")
        check = fs._check_change

        def change_after_check(ctx, path):
            digest = check(ctx, path)
            self.e.write("稿.txt", "员工")
            return digest

        with patch.object(fs, "_check_change", side_effect=change_after_check), self.assertRaises(ToolError):
            fs.move_file(self.ctx, "稿.txt", "新名.txt")
        self.assertTrue(os.path.isfile(os.path.join(self.e.root, "稿.txt")))
        self.assertEqual(self.e.read("稿.txt"), "员工")
        self.assertFalse(os.path.exists(os.path.join(self.e.root, "新名.txt")))

    def test_copy_no_clobber_if_employee_saves_to_destination_during_staging(self):
        from agent import versions
        self.e.write("来源.txt", "合成内容")
        copy = versions.copy_to_stage

        def race(src, tmp):
            digest = copy(src, tmp)
            self.e.write("副本.txt", "员工先保存了")
            return digest

        with patch.object(versions, "copy_to_stage", race), self.assertRaises(ToolError):
            fs.save_copy(self.ctx, "来源.txt", "副本.txt")
        self.assertEqual(self.e.read("副本.txt"), "员工先保存了")
        self.assertEqual(self.e.read("来源.txt"), "合成内容")
        self.assertEqual(self.risk("write_file", path="副本.txt"), "original")

    @unittest.skipIf(os.name == "nt", "Windows 同目录排他重命名")
    def test_simple_copy_on_volume_without_hardlinks_still_reserves_target(self):
        self.e.write("来源.txt", "保留文本")
        with patch.object(os, "link", side_effect=OSError("卷不支持硬链接")):
            fs.save_copy(self.ctx, "来源.txt", "副本.txt")
            self.assertEqual(self.e.read("副本.txt"), "保留文本")
            self.assertNotEqual(self.risk("write_file", path="副本.txt"), "original")

        def employee_save(tmp, dst):
            self.e.write("另存.txt", "员工")
            raise OSError("卷不支持硬链接")

        with patch.object(os, "link", employee_save), self.assertRaises(ToolError):
            fs.save_copy(self.ctx, "来源.txt", "另存.txt")
        self.assertEqual(self.e.read("另存.txt"), "员工")

    def test_late_edit_of_a_copy_is_not_registered_as_agent_content(self):
        from agent import versions
        self.e.write("原件.txt", "用户")
        copy = versions.copy_new

        def edit_after_copy(src, dst):
            result = copy(src, dst)
            self.e.write("副本.txt", "员工")
            return result

        with patch.object(versions, "copy_new", side_effect=edit_after_copy), self.assertRaises(ToolError):
            fs.save_copy(self.ctx, "原件.txt", "副本.txt")
        self.assertEqual(self.e.read("副本.txt"), "员工")
        self.assertEqual(self.risk("write_file", path="副本.txt"), "original")

    def test_edit_after_backup_is_not_lost_by_write_or_restore(self):
        keep = fs.backup

        def edit_after_backup(ctx, path):
            rel = keep(ctx, path)
            with open(path, "w", encoding="utf-8") as f:
                f.write("员工")
            return rel

        for name in ("write_file", "restore_file"):
            with self.subTest(name=name):
                path = name + ".txt"
                fs.write_file(self.ctx, path, "初稿")
                fs.write_file(self.ctx, path, "二稿")
                args = {"content": "覆盖"} if name == "write_file" else {}
                with patch.object(fs, "backup", side_effect=edit_after_backup), self.assertRaises(ToolError):
                    REGISTRY[name].handler(self.ctx, path=path, **args)
                self.assertEqual(self.e.read(path), "员工")
                self.assertEqual(self.risk("write_file", path=path), "original")

    def test_move_without_hardlinks_ignores_changes_to_read_access_time(self):
        from agent import versions
        src = self.e.write("原名.txt", "助手")
        dst = os.path.join(self.e.root, "新名.txt")
        copy = versions.copy_new

        def copy_and_access(a, b):
            result = copy(a, b)
            os.utime(a, ns=(1, os.stat(a).st_mtime_ns))
            return result

        with patch.object(os, "link", side_effect=OSError("跨盘")), patch.object(versions, "copy_new", side_effect=copy_and_access):
            versions.move_new(src, dst)
        self.assertEqual(self.e.read("新名.txt"), "助手")
        self.assertFalse(os.path.exists(src))


class Approvals(Case):
    kernel = "builtin"

    def make(self, script, **kw):
        return self.env(script, **kw) if self.kernel == "builtin" else self.lg_env(script, **kw)

    def test_disabling_tool_after_approval_blocks_paused_action_on_resume(self):
        from agent.llm import MockLLM
        e = self.make([tc(("write_file", {"path": "合同.txt", "content": "旧批准"}))], mode="full")
        e.write("合同.txt", "原来的")
        sid = e.start("更新合同原件")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        aid = e.rt.store.actions(sid, states=("awaiting",))[0]["id"]
        rt = e.restart(MockLLM([{"content": "没有改动。"}]))
        rt.recover()
        rt.decide(aid, True)
        self.assertEqual(rt.store.action(aid)["state"], "approved")
        rt.store.set_tool_setting("write_file", "deny")
        rt.control(sid, "resume")
        self.assertTrue(rt.wait_idle(sid, 15))
        self.assertEqual(e.read("合同.txt"), "原来的")
        self.assertFalse(e.events(sid, ("tool_started",)))
        self.assertEqual(rt.store.action(aid)["state"], "denied")
        self.assertIn("禁用", e.events(sid, ("tool_result",))[0]["payload"]["content"])

    def test_stale_always_allow_cannot_reenable_a_disabled_tool(self):
        e = self.make([tc(("read_file", {"path": "交接.txt"})), {"content": "没有读取。"}], mode="manual")
        e.write("交接.txt", "SYNTHETIC-9108")
        sid = e.start("读取交接.txt")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        aid = e.rt.store.actions(sid, states=("awaiting",))[0]["id"]
        e.rt.store.set_tool_setting("read_file", "deny")
        with self.assertRaisesRegex(ValueError, "禁用"):
            e.rt.decide(aid, True, always=True)
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.rt.store.tool_setting("read_file"), "deny")
        self.assertEqual(e.rt.store.action(aid)["state"], "denied")
        self.assertNotIn("SYNTHETIC-9108", str(e.mock.calls))
        self.assertFalse(e.events(sid, ("tool_started",)))
        self.assertIn("禁用", e.events(sid, ("tool_result",))[0]["payload"]["content"])

    def check_setting_during_preflight(self, change):
        e = self.make([tc(("write_file", {"path": "副本.txt", "content": "不该发出"})),
                       {"content": "读取到新的权限设置，未写入。"}], mode="full")
        sid = e.new_session()
        tool = REGISTRY["write_file"]
        original, changed = tool.risk_of, []

        def recheck(ctx, args):
            risk = original(ctx, args)
            if not changed and e.rt.store.actions(sid, states=("approved",)):
                changed.append(True)
                change(e.rt)
            return risk

        with patch.object(tool, "risk_of", recheck):
            e.rt.submit(sid, "另存副本.txt")
            self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(changed, [True])
        self.assertFalse(os.path.exists(os.path.join(e.root, "副本.txt")))
        self.assertFalse(e.events(sid, ("tool_started",)))
        self.assertEqual(len(e.events(sid, ("tool_result",))), 1)
        self.assertFalse(e.events(sid, ("tool_result",))[0]["payload"]["ok"])

    def test_reenable_does_not_restore_an_unstarted_approval(self):
        def revoke(rt):
            rt.set_tool_setting("write_file", "deny")
            rt.set_tool_setting("write_file", "default")
        self.check_setting_during_preflight(revoke)

    def test_manual_mode_chosen_before_an_automatic_action_prevents_it_starting(self):
        self.check_setting_during_preflight(lambda rt: rt.cfg.update({"approval_mode": "manual"}))

    def test_tool_revocation_rolls_back_on_failure_and_leaves_running_actions_alone(self):
        e = self.make([])
        store = e.rt.store
        ids = [store.add_action(e.new_session(), 1, "run", "write_file", {}, "create", state)["id"]
               for state in ("awaiting", "approved", "running")]
        def states():
            return [store.action(key)["state"] for key in ids]
        with patch.object(store, "add_event", side_effect=OSError("测试中断")):
            with self.assertRaises(OSError):
                e.rt.set_tool_setting("write_file", "deny")
        self.assertIsNone(store.tool_setting("write_file"))
        self.assertEqual(states(), ["awaiting", "approved", "running"])
        e.rt.set_tool_setting("write_file", "deny")
        self.assertEqual(states(), ["denied", "denied", "running"])
        self.assertEqual(store.tool_setting("write_file"), "deny")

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
        event = e.events(sid, ("artifact",))[-1]["payload"]
        self.assertEqual(event.get("delivered_hash"), hashlib.sha256("第二版".encode()).hexdigest())

    def test_original_changed_while_waiting_for_approval_is_left_untouched(self):
        e = self.make([tc(("write_file", {"path": "稿.txt", "content": "覆盖"})), {"content": "完成"}], mode="full")
        p = e.write("稿.txt", "甲稿")
        sid = e.start("直接改稿")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        req = e.rt.store.actions(sid, states=("awaiting",))[0]
        before = os.stat(p)
        e.write("稿.txt", "乙稿")
        os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))
        e.rt.decide(req["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.read("稿.txt"), "乙稿")
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertFalse(e.events(sid, ("artifact",)))

    def test_approved_move_preserves_user_ownership_at_reused_destination(self):
        e = self.make([tc(("move_file", {"src": "手改.txt", "dst": "报告.txt"})), {"content": "完成"}], mode="full")
        ctx = Runner(e.rt, e.new_session(), e.mock).ctx
        fs.write_file(ctx, "报告.txt", "内容")
        os.unlink(os.path.join(e.root, "报告.txt"))
        e.write("手改.txt", "内容")
        sid = e.start("直接改文件名")
        self.assertTrue(e.wait_status(sid, "waiting_approval", timeout=10))
        req = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertEqual(req["risk"], "original")
        e.rt.decide(req["id"], True)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.read("报告.txt"), "内容")
        self.assertEqual(fs.path_risk(ctx, "报告.txt"), "original")

    def test_own_files_are_not_asked_in_full_mode(self):
        e = self.make([tc(("write_file", {"path": "纪要.md", "content": "一"})), tc(("write_file", {"path": "纪要.md", "content": "二"})),
                       {"content": "好了"}], mode="full")
        sid = e.start("写个纪要再改一下")
        self.assertTrue(e.wait_status(sid, "done", timeout=10), e.status(sid))
        self.assertEqual(e.read("纪要.md"), "二")
        self.assertEqual(e.events(sid, ("approval_requested",)), [])

    def test_full_mode_asks_before_changing_user_edited_output(self):
        e = self.make([tc(("write_file", {"path": "纪要.md", "content": "覆盖"})),
                       tc(("write_file", {"path": "纪要_修改版.md", "content": "另存"})), {"content": "完成"}], mode="full")
        fs.write_file(Runner(e.rt, e.new_session(), e.mock).ctx, "纪要.md", "原稿")
        e.write("纪要.md", "手改")
        sid = e.start("修改纪要")
        self.assertTrue(e.wait_status(sid, "waiting_approval", "done", timeout=10))
        self.assertEqual(e.read("纪要.md"), "手改")
        self.assertEqual(e.status(sid), "waiting_approval")
        req = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertEqual(req["risk"], "original")
        e.rt.decide(req["id"], False)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.read("纪要.md"), "手改")
        self.assertEqual(e.read("纪要_修改版.md"), "另存")
        self.assertEqual(e.rt.store.one("SELECT COUNT(*) AS n FROM artifacts WHERE path='纪要.md'")["n"], 1)

    def test_one_approval_never_turns_user_content_into_an_agent_owned_file(self):
        e = self.make([tc(("write_file", {"path": "纪要.md", "content": "同意这次修改"})),
                       tc(("write_file", {"path": "纪要.md", "content": "第二次"})), {"content": "完成"}], mode="full")
        fs.write_file(Runner(e.rt, e.new_session(), e.mock).ctx, "纪要.md", "原稿")
        e.write("纪要.md", "员工手改")
        sid = e.start("修改纪要")
        self.assertTrue(e.wait_status(sid, "waiting_approval", "done", timeout=10))
        self.assertEqual(e.status(sid), "waiting_approval")
        req = e.rt.store.actions(sid, states=("awaiting",))[0]
        e.rt.decide(req["id"], True, always=True)
        self.assertTrue(wait_until(lambda: len(e.events(sid, ("approval_requested",))) == 2 or e.status(sid) == "done", 10))
        self.assertEqual(e.read("纪要.md"), "同意这次修改")
        req = e.rt.store.actions(sid, states=("awaiting",))[0]
        self.assertEqual(req["risk"], "original")
        e.rt.decide(req["id"], False)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        e.restart()
        ctx = Runner(e.rt, e.new_session(), e.mock).ctx
        self.assertEqual(fs.path_risk(ctx, "纪要.md"), "original")
        self.assertNotIn(os.path.realpath(os.path.join(e.root, "纪要.md")), compute.own_files(ctx))


@NEED_LG
class LGApprovals(Approvals):
    kernel = "langgraph"


class Downloads(Case):
    def test_edit_between_download_and_registration_is_not_claimed(self):
        from agent.browser import PlaywrightDriver
        from test_browser import HAS_PW, PW_SKIP, do, ref
        if not HAS_PW:
            self.skipTest(PW_SKIP)
        from websites import Site
        site = Site()
        self.addCleanup(site.close)
        e = self.env([tc(("browser_open", {"url": site.url("/download")})),
                      do(lambda messages: {"action": "click", "ref": ref(messages, "下载报表")}),
                      {"content": "完成"}], mode="full",
                     browser={"allow_local": True, "headless": True, "allowed_domains": ["127.0.0.1"]})
        save = PlaywrightDriver.save_download

        def edit_after_download(*args, **kwargs):
            result = save(*args, **kwargs)
            e.write("下载/report.csv", "员工")
            return result

        with patch.object(PlaywrightDriver, "save_download", edit_after_download):
            sid = e.start("下载报表")
            self.assertTrue(e.rt.wait_idle(sid, 30))
        self.assertEqual(e.read("下载/report.csv"), "员工")
        self.assertFalse(e.events(sid, ("artifact",)))
        self.assertEqual(fs.path_risk(Runner(e.rt, sid, e.mock).ctx, "下载/report.csv"), "original")

    def test_download_keeps_users_part_file_and_does_not_replace_a_late_target(self):
        from agent.browser import PlaywrightDriver
        from types import SimpleNamespace
        for race in (False, True):
            with self.subTest(race=race):
                e = self.env([])
                driver = PlaywrightDriver(e.cfg, e.home)
                target = os.path.join(e.root, "报表.csv")
                e.write("报表.csv.part", "员工暂存")

                def download(path):
                    with open(path, "w", encoding="utf-8") as f:
                        f.write("下载结果")
                    if race:
                        e.write("报表.csv", "刚到的员工文件")

                dl = SimpleNamespace(save_as=download)
                if race:
                    with self.assertRaises(FileExistsError):
                        driver.save_download(dl, target)
                    self.assertEqual(e.read("报表.csv"), "刚到的员工文件")
                else:
                    self.assertEqual(driver.save_download(dl, target), target)
                    self.assertEqual(e.read("报表.csv"), "下载结果")
                self.assertEqual(sorted(os.listdir(e.root)), ["报表.csv", "报表.csv.part"])
                self.assertEqual(e.read("报表.csv.part"), "员工暂存")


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
        self.assertEqual(self.e.rt.store.one("SELECT MAX(version) AS v FROM artifacts")["v"], 2)
        self.assertEqual(self.run_py("open('预算_修改版.csv', 'a').write('x')")["exit_code"], 0)

    def test_edited_output_is_protected_for_every_script_operation(self):
        fs.write_file(self.ctx, "报告.txt", "第一版")
        self.e.write("报告.txt", "手改版")
        result = self.run_py(
            "import os\n"
            "open('新.txt','w').write('x')\n"
            "for fn in (lambda: open('报告.txt','a').write('x'), lambda: os.truncate('报告.txt',0),\n"
            "           lambda: os.rename('报告.txt','别处.txt'), lambda: os.replace('新.txt','报告.txt'),\n"
            "           lambda: os.remove('报告.txt')):\n"
            "    try: fn()\n"
            "    except PermissionError: print('没动')\n")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(result["stdout"].split(), ["没动"] * 5)
        self.assertEqual(self.e.read("报告.txt"), "手改版")
        self.assertEqual(result["files"], ["新.txt"])
        self.assertEqual(self.e.rt.store.one("SELECT COUNT(*) AS n FROM artifacts WHERE path='报告.txt'")["n"], 1)

    def test_guard_rechecks_just_before_mutation(self):
        fs.write_file(self.ctx, "稿.txt", "助手")
        run = subprocess.Popen

        def edit_before_start(*a, **kw):
            self.e.write("稿.txt", "手改")
            return run(*a, **kw)

        with patch.object(compute.subprocess, "Popen", side_effect=edit_before_start):
            result = self.run_py("open('稿.txt', 'w').write('覆盖')")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertEqual(self.e.read("稿.txt"), "手改")
        self.assertNotIn("files", result)

    def test_unrelated_or_late_user_edit_not_claimed_as_script_output(self):
        fs.write_file(self.ctx, "其他.txt", "助手")
        run = subprocess.Popen.communicate

        def edit_after_finish(*a, **kw):
            result = run(*a, **kw)
            self.e.write("其他.txt", "手改")
            self.e.write("新稿.txt", "手改")
            return result

        with patch.object(compute.subprocess.Popen, "communicate", new=edit_after_finish):
            result = self.run_py("open('新稿.txt', 'w').write('助手')")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertNotIn("files", result)
        self.assertEqual(self.e.rt.store.one("SELECT COUNT(*) AS n FROM artifacts")["n"], 1)
        for name in ("新稿.txt", "其他.txt"):
            self.assertEqual(self.e.read(name), "手改")
            self.assertEqual(fs.path_risk(self.ctx, name), "original")

    def test_failed_open_and_moved_away_paths_do_not_claim_later_employee_files(self):
        import threading
        def employee():
            if wait_until(lambda: os.path.exists(os.path.join(self.e.root, ".ready")), 5):
                self.e.write("未创建.txt", "员工")
                self.e.write("旧名.txt", "员工")
                self.e.write(".done", "")

        worker = threading.Thread(target=employee)
        worker.start()
        try:
            result = self.run_py(
                "import os, shutil, time\n"
                "try: open('未创建.txt','r+')\n"
                "except FileNotFoundError: pass\n"
                "open('旧名.txt','w').write('助手')\n"
                "shutil.move('旧名.txt','新名.txt')\n"
                "open('.ready','w').close()\n"
                "end = time.monotonic() + 6\n"
                "while not os.path.exists('.done') and time.monotonic() < end: time.sleep(0.01)\n")
        finally:
            worker.join(6)
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(result["files"], ["新名.txt"])
        for name in ("未创建.txt", "旧名.txt"):
            self.assertEqual(self.e.read(name), "员工")
            self.assertEqual(fs.path_risk(self.ctx, name), "original")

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
