"""全放行到底放行了什么；程序不预填模型；公司内网的域名算里面（版本 34）。

起因是用户的三句话：
· "再次检查我们全放行后，是否能获得最大的权限"——查下来有一处确实不够：全放行也只能在工作区里新建文件，
  "存到桌面"做不到（脚本却能）。现在做好的文件可以用 save_copy 另存一份到外面；这里也把全放行下还会问、
  还会拦的每一样列成表，改动了就会有测试不过。
· "模型里还有预填写的我测试用的小型机上的 ip 地址和配置"——程序默认一条模型都不预填，语音、向量、重排的模型名也不预填，
  界面的灰字提示里没有哪台机器的名字和地址。
· （接着上一版的「资料不外传」）在界面上加的模型，地址是域名的会被当成"公司外面"悄悄跳过，实际干活的是排在后面的
  小模型——现在：只解析到内网地址的域名算里面；被跳过时在对话里说一句。"""
from __future__ import annotations
import json, os, shutil, tempfile, unittest
from unittest import mock

from helpers import ApiCase, Case, Env, HAS_LG, LG_SKIP, no_dns, APP
from agent import capability, config as config_mod, context, egress, policy, toolsets, voice
from agent.config import Config
from agent.loop import Runner
from agent.runtime import Runtime
from agent.tools import REGISTRY, ToolError

NEED_LG = unittest.skipUnless(HAS_LG, LG_SKIP)
OUT = "https://api.model-vendor.example/v1"
IN = "http://10.0.0.8:8000/v1"


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


# ---------------------------------------------------------------- 全放行

class FullModeTable(unittest.TestCase):
    """批准方式是「全放行」时，每一级动作怎么判。这张表就是"全放行的权限有多大"。"""

    FREE = ("none", "read", "create", "overwrite", "exec", "external", "memory", "web", "submit", "read_outside", "write_outside")
    STILL_ASK = {"delete": "删除（哪种批准方式都问）",
                 "native_input": "在原生窗口点击、输入或按键（哪种批准方式都问）",
                 "original": "直接改你原有的文件（哪种批准方式都问；改之前会留旧的一份）",
                 "own_submit": "在你自己的 Chrome 里提交、发送（用的是你登录着的账号）",
                 "skill": "存、改、装技能（会影响以后所有同类任务）"}
    # 版本 39：全放行下唯一还弹确认卡的一种
    PAY = {"pay": "网页上付款、转账、下单、注销账号（哪种批准方式都问，全放行也问）"}

    def test_everything_else_is_done_without_asking(self):
        for risk in self.FREE:
            self.assertEqual(policy.decide(risk, "full"), "allow", risk)

    def test_the_things_that_still_ask(self):
        """版本 39：全放行不弹确认卡。以前"仍然要问"的这几种，现在是用户的话里要了才做（没要的系统不做，不停下来等人）；
        操作桌面控件直接做。公司在 full_confirm 里点了名的，照旧弹卡。别的方式一直是问。"""
        for risk in self.STILL_ASK:
            want = "allow" if risk in policy.FULL_FREE else "refuse"
            self.assertEqual(policy.decide(risk, "full"), want, risk)
            self.assertEqual(policy.decide(risk, "full", None, wanted=True), "allow", risk)
            self.assertEqual(policy.decide(risk, policy.Mode("full", self.STILL_ASK), None, wanted=True), "ask", risk)
            self.assertEqual(policy.decide(risk, "auto", None, wanted=True), "ask", risk)
        self.assertEqual(set(policy.ALWAYS_ASK) | {"skill"}, set(self.STILL_ASK) | set(self.PAY))
        self.assertEqual(set(policy.FULL_FREE) | set(policy.FULL_WANTED), set(self.STILL_ASK))
        # 动钱的：全放行下也问，用户的话里说了也问，工具设成"总是允许"也问
        for mode in ("manual", "auto", "full"):
            for setting in (None, "allow", "ask"):
                self.assertEqual(policy.decide("pay", mode, setting, wanted=True), "ask", (mode, setting))
        self.assertEqual(policy.sub_decide("pay", "full"), "refuse")
        self.assertTrue(policy.always_asks("pay"))

    def test_the_table_covers_every_level(self):
        self.assertEqual(set(self.FREE) | set(self.STILL_ASK) | set(self.PAY), set(policy.RISK_LABEL))

    def test_your_own_per_tool_choice_still_counts(self):
        self.assertEqual(policy.decide("create", "full", "ask"), "ask")          # 你把某个工具设成"每次都问"
        self.assertEqual(policy.decide("create", "full", "deny"), "deny")
        self.assertEqual(policy.decide("skill", "full", "allow"), "allow")       # 技能设成"总是允许"才不问
        self.assertEqual(policy.decide("delete", "auto", "allow"), "ask")        # 删除没有"总是允许"
        self.assertEqual(policy.decide("delete", "full", "allow"), "refuse")     # 全放行：看用户的话里要没要，工具设置不顶用
        self.assertEqual(policy.decide("delete", "full", "ask", wanted=True), "ask")      # 单独设成"每次都问"的，全放行也问

    def test_other_modes_ask_before_saving_outside(self):
        self.assertEqual(policy.decide("write_outside", "auto"), "ask")
        self.assertEqual(policy.decide("write_outside", "manual"), "ask")
        self.assertEqual(policy.sub_decide("write_outside", "auto"), "refuse")   # 派出去的助手不能问：不做
        self.assertEqual(policy.sub_decide("write_outside", "full"), "allow")

    def test_prompt_tells_the_model_it_can_save_outside(self):
        for mode in ("full", "auto", "manual"):
            self.assertIn("save_copy", context.READ_SCOPE[mode], mode)
        self.assertIn("任何地方的文件都可以直接读", context.READ_SCOPE["full"])
        self.assertIn("系统会先问用户", context.READ_SCOPE["auto"])


class FakeHome:
    """把"用户主目录"换成一个临时目录：另存到外面的规矩是按主目录判的。"""

    def setUp(self):
        super().setUp()
        self.fake_home = os.path.realpath(tempfile.mkdtemp(prefix="ca_home_"))
        self.desktop = os.path.join(self.fake_home, "Desktop")
        os.makedirs(self.desktop)
        self._env = mock.patch.dict(os.environ, {"HOME": self.fake_home, "USERPROFILE": self.fake_home})
        self._env.start()
        self._kf = mock.patch.object(policy, "known_folder", lambda name: os.path.join(self.fake_home, policy.KNOWN_FOLDERS[name][0]))
        self._kf.start()

    def tearDown(self):
        self._kf.stop()
        self._env.stop()
        shutil.rmtree(self.fake_home, ignore_errors=True)
        super().tearDown()


class KnownFolderReal(unittest.TestCase):
    def test_the_real_lookup_gives_absolute_paths(self):
        """不换成假的，真去问一次（Windows 上是问系统）：给的是完整路径，不报错。"""
        for name in policy.KNOWN_FOLDERS:
            p = policy.known_folder(name)
            self.assertTrue(isinstance(p, str) and os.path.isabs(p), (name, p))


class OutsideTarget(FakeHome, unittest.TestCase):
    def ok(self, *parts, **kw):
        return policy.outside_target(os.path.join(self.fake_home, *parts), **kw)

    def test_document_places_are_fine(self):
        for parts in (("Desktop", "报告.docx"), ("Documents", "2026", "汇报.pptx"), ("Downloads", "表.xlsx"),
                      ("OneDrive - 某某公司", "桌面", "报告.docx"), ("工作", "a.pdf")):
            self.assertIsNone(self.ok(*parts), parts)

    def test_settings_and_hidden_places_are_refused(self):
        for parts in (("AppData", "Roaming", "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "报告.docx"),
                      ("Library", "LaunchAgents", "a.txt"), (".config", "a.txt"), ("Documents", ".hidden", "a.txt")):
            self.assertIn("程序放设置的地方", self.ok(*parts), parts)

    def test_secret_places_are_refused(self):
        self.assertIn("密码", self.ok(".ssh", "notes.txt"))
        self.assertIn("密码", self.ok("Desktop", "id_rsa"))

    def test_programs_and_scripts_are_refused(self):
        for name in ("开机.bat", "setup.exe", "报价单.pdf.exe", "快捷方式.lnk", "a.ps1", "a.vbs", "run.command", "a.py", "a.sh"):
            self.assertIn("程序、脚本", self.ok("Desktop", name), name)

    def test_personal_cloud_folders_follow_keep_inside(self):
        for parts in (("OneDrive", "Desktop", "报告.docx"), ("Dropbox", "报告.docx"), ("BaiduSyncdisk", "报告.docx"),
                      ("Library", "Mobile Documents", "报告.docx")):
            why = self.ok(*parts)
            self.assertTrue(why and ("网盘" in why or "程序放设置" in why), parts)
        self.assertIn("资料不外传", self.ok("OneDrive", "Desktop", "报告.docx"))
        self.assertIsNone(self.ok("OneDrive", "Desktop", "报告.docx", keep_inside=False))      # 关了「资料不外传」就不拦

    def test_own_program_dirs_are_refused(self):
        data = os.path.join(self.fake_home, "数据")
        self.assertIn("本程序自己", policy.outside_target(os.path.join(data, "x", "a.txt"), own_dirs=(data,)))

    @unittest.skipIf(os.name == "nt", "非 Windows 的路径")
    def test_system_places_are_refused_posix(self):
        for p in ("/etc/a.txt", "/usr/local/bin/a.txt", "/tmp/a.txt", "/a.txt"):
            self.assertIn("只能存到你自己的文件夹", policy.outside_target(p), p)
        self.assertIsNone(policy.outside_target("/Volumes/移动硬盘/备份/a.docx"))
        self.assertIsNone(policy.outside_target("/mnt/share/a.docx"))
        self.assertIsNotNone(policy.outside_target("/mnt/a.docx"))

    @unittest.skipUnless(os.name == "nt", "Windows 的路径")
    def test_system_places_are_refused_windows(self):
        sysdrive = os.environ.get("SystemDrive") or "C:"
        for p in (sysdrive + "\\Windows\\a.txt", sysdrive + "\\Program Files\\x\\a.txt", sysdrive + "\\a.txt",
                  sysdrive + "\\Users\\Public\\a.txt"):
            self.assertIn("系统的地方", policy.outside_target(p), p)
        other = "D:" if sysdrive.upper() != "D:" else "E:"
        self.assertIsNone(policy.outside_target(other + "\\工作\\a.docx"))
        self.assertIsNone(policy.outside_target("\\\\fileserver\\share\\部门\\a.docx"))
        self.assertIsNotNone(policy.outside_target(other + "\\$Recycle.Bin\\a.docx"))

    def test_known_folder_names(self):
        self.assertEqual(policy.expand_known("桌面"), self.desktop)
        self.assertEqual(policy.expand_known("桌面/报告.docx"), os.path.join(self.desktop, "报告.docx"))
        self.assertEqual(policy.expand_known("~/Desktop/报告.docx"), os.path.join(self.desktop, "报告.docx"))
        self.assertEqual(policy.expand_known("~/Desktop"), self.desktop)
        self.assertEqual(policy.expand_known("下载/a/b.xlsx"), os.path.join(self.fake_home, "Downloads", "a/b.xlsx"))
        self.assertEqual(policy.expand_known("文档"), os.path.join(self.fake_home, "Documents"))
        self.assertEqual(policy.expand_known("~/别的/a.txt").replace("\\", "/"), self.fake_home.replace("\\", "/") + "/别的/a.txt")


class SaveCopy(FakeHome, Case):
    def start(self, mode="full", **cfg):
        self.e = self.env([], mode=mode, **cfg)
        self.sid = self.e.new_session()
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx
        self.e.write("报告.md", "季度报告", own=True)
        return self.e

    def run_tool(self, **args):
        return REGISTRY["save_copy"].handler(self.ctx, **args)

    def risk(self, **args):
        return REGISTRY["save_copy"].risk(self.ctx, args)

    def test_the_tool_is_there_with_the_file_tools(self):
        self.assertEqual(toolsets.TOOL_GROUP["save_copy"], "files")
        self.assertIn("files", toolsets.MODE_DEFAULT["cariai"])
        self.assertIn("另存", REGISTRY["save_copy"].desc)

    def test_saves_a_copy_to_the_desktop(self):
        self.start()
        r = self.run_tool(path="报告.md", to="桌面")
        dst = os.path.join(self.desktop, "报告.md")
        self.assertEqual(r["saved"], dst.replace("\\", "/"))
        self.assertEqual(open(dst, encoding="utf-8").read(), "季度报告")
        self.assertEqual(self.e.read("报告.md"), "季度报告")                      # 原件还在工作区里
        r = self.run_tool(path="报告.md", to="~/Desktop/2026/三季度报告.md")     # 带文件名、要新建文件夹
        self.assertTrue(os.path.isfile(os.path.join(self.desktop, "2026", "三季度报告.md")))
        r = self.run_tool(path="报告.md", to=os.path.join(self.fake_home, "Documents") + "/")
        self.assertTrue(os.path.isfile(os.path.join(self.fake_home, "Documents", "报告.md")))

    def test_external_copy_is_not_confirmed_after_the_employee_replaced_it(self):
        import json
        from agent import completion
        self.start()
        rt = self.e.rt
        start = rt.emit(self.sid, "user_message", {"text": "另存为桌面/报告.md"})["seq"]
        a = rt.store.add_action(self.sid, 1, "s", "save_copy", {"path": "报告.md", "to": "桌面"}, "write_outside")
        receipt = self.run_tool(path="报告.md", to="桌面")
        body = json.dumps(receipt, ensure_ascii=False)
        rt.mq.record_action_result(self.ctx, a["id"], "s", True, body, False, getattr(receipt, "extra", None))
        rt.emit(self.sid, "tool_result", {"tool": "save_copy", "action_id": a["id"], "call_id": "s",
                                          "ok": True, "content": body})
        self.assertEqual(completion._files(self.ctx, start), {receipt["saved"]})
        self.assertEqual(completion._issues(self.ctx, {"seq": start, "text": "另存为桌面/报告.md"}, "已生成"), [])
        with open(receipt["saved"], "w", encoding="utf8") as out:
            out.write("员工手稿")
        self.assertFalse(completion._files(self.ctx, start))

    def test_never_overwrites(self):
        self.start()
        with open(os.path.join(self.desktop, "报告.md"), "w", encoding="utf-8") as f:
            f.write("用户自己的")
        with self.assertRaises(ToolError) as cm:
            self.run_tool(path="报告.md", to="桌面")
        self.assertIn("目标已存在", str(cm.exception))
        self.assertEqual(open(os.path.join(self.desktop, "报告.md"), encoding="utf-8").read(), "用户自己的")

    def test_refuses_bad_places_and_types(self):
        self.start()
        for to, want in ((os.path.join(self.fake_home, "AppData", "Roaming", "x") + "/", "程序放设置的地方"),
                         (os.path.join(self.fake_home, ".ssh") + "/", "密码"),
                         (os.path.join(self.e.home, "x") + "/", "本程序自己"),
                         (os.path.join(self.desktop, "开机.bat"), "程序、脚本"),
                         (os.path.join(self.fake_home, "OneDrive") + "/", "网盘"),
                         ("不在的相对路径/../../../x.md", "完整路径")):
            with self.assertRaises(ToolError) as cm:
                self.run_tool(path="报告.md", to=to)
            self.assertIn(want, str(cm.exception), to)
        with self.assertRaises(ToolError):
            self.run_tool(path="没有这个.md", to="桌面")
        with self.assertRaises(ToolError):
            self.run_tool(path="报告.md", to="")

    def test_inside_the_workspace_it_is_an_ordinary_new_file(self):
        self.start()
        self.assertEqual(self.risk(path="报告.md", to="备份/报告.md"), "create")
        r = self.run_tool(path="报告.md", to="备份/报告.md")
        self.assertEqual(r["saved"], "备份/报告.md")
        self.assertEqual(self.e.read("备份/报告.md"), "季度报告")
        os.makedirs(os.path.join(self.e.root, "桌面"))                            # 工作区里正好有个叫"桌面"的文件夹：存在那里
        self.assertEqual(self.risk(path="报告.md", to="桌面/报告.md"), "create")
        self.assertEqual(self.run_tool(path="报告.md", to="桌面/报告.md")["saved"], "桌面/报告.md")

    def test_risk_level(self):
        self.start()
        self.assertEqual(self.risk(path="报告.md", to="桌面"), "write_outside")
        self.assertEqual(self.risk(path="报告.md", to="~/Desktop/a.md"), "write_outside")
        self.assertEqual(self.risk(path="报告.md", to=os.path.join(self.fake_home, "Documents", "a.md")), "write_outside")
        self.assertEqual(REGISTRY["save_copy"].risk.shown, "write_outside")

    def script(self):
        return [tc(("write_file", {"path": "汇报.md", "content": "内容"})), tc(("save_copy", {"path": "汇报.md", "to": "桌面"})),
                {"content": "存到桌面了"}]

    def check_full(self, e):
        sid = e.start("做一份汇报，存到桌面")
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        self.assertTrue(os.path.isfile(os.path.join(self.desktop, "汇报.md")))
        self.assertEqual(e.events(sid, types=("approval_requested",)), [])        # 全放行：一次都没问
        self.assertTrue(e.results(sid)[1]["ok"], e.results(sid)[1])

    def check_auto(self, e):
        sid = e.start("做一份汇报，存到桌面")
        self.assertTrue(e.wait_status(sid, "waiting_approval"), e.status(sid))
        pend = e.rt.store.actions(sid, states=("awaiting",))
        self.assertEqual([(a["tool"], a["risk"]) for a in pend], [("save_copy", "write_outside")])
        self.assertFalse(os.path.exists(os.path.join(self.desktop, "汇报.md")))    # 没同意之前不存
        e.rt.decide(pend[0]["id"], True)
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        self.assertTrue(os.path.isfile(os.path.join(self.desktop, "汇报.md")))

    def test_full_mode_does_it_without_asking(self):
        self.check_full(self.env(self.script(), mode="full"))

    def test_auto_mode_asks_first(self):
        self.check_auto(self.env(self.script(), mode="auto"))

    @NEED_LG
    def test_full_mode_does_it_without_asking_langgraph(self):
        self.check_full(self.lg_env(self.script(), mode="full"))

    @NEED_LG
    def test_auto_mode_asks_first_langgraph(self):
        self.check_auto(self.lg_env(self.script(), mode="auto"))


# ---------------------------------------------------------------- 不预填

class NothingPrefilled(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(config_mod.DEFAULTS["endpoints"], [])
        for sec in ("asr", "embedding", "rerank"):
            self.assertEqual(config_mod.DEFAULTS[sec]["model"], "", sec)
            self.assertEqual(config_mod.DEFAULTS[sec]["base_url"], "", sec)

    def test_no_machine_names_or_models_in_the_program(self):
        """程序自己的文件里（代码、界面、安装脚本、样例配置）没有哪台测试机的名字、模型名。"""
        bad = ("GX10", "Qwen3.8", "FP4-Local", "Flash-Next")
        # 这台电脑自己留下的记录（不进 git、不进安装包）：里面写着这台电脑接的是哪个模型，不算程序的一部分
        local_only = {"site.json", "安装记录.txt", "环境检查结果.txt", "新内核自检.txt", "mirror.env"}
        hits = []

        def scan(path, shown):
            try:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                return
            hits.extend("%s: %s" % (shown, b) for b in bad if b in text)
        for top in ("agent", "ui", "setup"):
            for d, dirs, files in os.walk(os.path.join(APP, top)):
                dirs[:] = [x for x in dirs if x not in ("__pycache__", "vendor", "node_modules", ".tools", "build", "dist")]
                for name in files:
                    if name in local_only or not name.endswith((".py", ".js", ".html", ".css", ".json", ".iss", ".bat", ".sh", ".md", ".txt", ".ps1")):
                        continue
                    scan(os.path.join(d, name), os.path.join(d, name))
        for name in ("site.example.json", "start.sh", "start.bat", "README.md"):
            if os.path.isfile(os.path.join(APP, name)):
                scan(os.path.join(APP, name), name)
        self.assertEqual(hits, [])

    def test_voice_needs_a_model_name(self):
        with self.assertRaises(voice.ASRError) as cm:
            from test_voice import make_wav
            voice.transcribe({"asr": {"engine": "vllm", "base_url": "http://127.0.0.1:9/v1", "model": "", "api_key": "",
                                      "language": "", "sherpa_model_dir": "", "max_seconds": 180}}, make_wav())
        self.assertIn("模型名还没填", str(cm.exception))


class OldSettingsFiles(unittest.TestCase):
    """用过旧版本的电脑：settings.json 里存着当时的默认值。默认值改了，这些抄下来的旧值不能一直盖着新的。"""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ca_old_")
        self._env = mock.patch.dict(os.environ, {"COMPANYAGENT_SITE": ""})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def old_file(self, **over):
        """版本 32 存出来的设置文件大致的样子。"""
        d = {"approval_mode": "full",
             "endpoints": [{"name": "模型服务", "base_url": "http://127.0.0.1:8000/v1", "model": "", "api_key": "", "internal": True}],
             "model": {"context_window": 32768, "context_auto": True, "max_output": 4096, "temperature": 0.3},
             "budgets": {"max_steps": 40, "max_failures": 4, "max_minutes": 30, "tool_result_chars": 6000, "sub_agent_steps": 10},
             "browser": {"enabled": True, "max_actions": 40},
             "asr": {"engine": "off", "base_url": "", "model": "Qwen/Qwen3-ASR-1.7B"},
             "embedding": {"engine": "off", "base_url": "", "model": "Qwen/Qwen3-Embedding-0.6B"},
             "rerank": {"engine": "off", "base_url": "", "model": "Qwen/Qwen3-Reranker-0.6B"}}
        d.update(over)
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        return d

    def test_old_defaults_do_not_shadow_the_new_ones(self):
        self.old_file()
        c = Config(self.home)
        self.assertEqual(c.get("budgets", "max_steps"), 0)               # 版本 33 的"不再做 40 步就停"：老电脑上这才生效
        self.assertEqual(c.get("budgets", "max_minutes"), 0)
        self.assertEqual(c.get("browser", "max_actions"), 0)
        self.assertEqual(c.get("budgets", "tool_result_chars"), 0)       # 跟着模型的大小走
        self.assertEqual(c.get("model", "max_output"), 0)
        self.assertEqual(c.get("endpoints"), [])                         # 那条没人填过的占位没有了
        for sec in ("asr", "embedding", "rerank"):
            self.assertEqual(c.get(sec, "model"), "", sec)
        self.assertEqual(c.get("approval_mode"), "full")                 # 别的照旧
        self.assertEqual(c.get("budgets", "max_failures"), 4)
        self.assertEqual(c.get("settings_version"), config_mod.SETTINGS_VERSION)

    def test_what_the_user_set_is_kept(self):
        real = {"name": "公司模型", "base_url": "http://10.0.0.8:8000/v1", "model": "deepseek-v4.1-flash", "api_key": "", "internal": True}
        old = self.old_file(endpoints=[{"name": "模型服务", "base_url": "http://127.0.0.1:8000/v1", "model": "", "api_key": "", "internal": True}, real],
                            budgets={"max_steps": 100, "max_minutes": 120, "tool_result_chars": 9000},
                            model={"max_output": 2000, "context_window": 65536},
                            asr={"engine": "vllm", "base_url": "http://10.0.0.8:8001/v1", "model": "Qwen/Qwen3-ASR-1.7B"})
        c = Config(self.home)
        self.assertEqual(c.get("endpoints"), [real])                     # 占位的去掉，自己加的留着
        self.assertEqual((c.get("budgets", "max_steps"), c.get("budgets", "max_minutes")), (100, 120))
        self.assertEqual(c.get("budgets", "tool_result_chars"), 9000)
        self.assertEqual((c.get("model", "max_output"), c.get("model", "context_window")), (2000, 65536))
        self.assertEqual(c.get("asr", "model"), "Qwen/Qwen3-ASR-1.7B")   # 在用的语音识别：模型名不动

    def test_only_once(self):
        self.old_file()
        c = Config(self.home)
        c.update({"budgets": {"max_steps": 40}})                         # 之后用户自己又选回 40 步
        c2 = Config(self.home)
        self.assertEqual(c2.get("budgets", "max_steps"), 40)             # 这是他自己选的：不再动
        with open(os.path.join(self.home, "settings.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["settings_version"], config_mod.SETTINGS_VERSION)

    def test_a_file_from_the_previous_version_only_gets_this_versions_changes(self):
        self.old_file(settings_version=33, budgets={"max_steps": 40, "tool_result_chars": 6000})
        c = Config(self.home)
        self.assertEqual(c.get("budgets", "max_steps"), 40)              # 版本 33 以后存的 40：是自己选的
        self.assertEqual(c.get("budgets", "tool_result_chars"), 0)

    def test_placeholder_only_falls_back_to_the_site_file(self):
        self.old_file()
        site = os.path.join(self.home, "site.json")
        with open(site, "w", encoding="utf-8") as f:
            json.dump({"endpoints": [{"name": "公司模型", "base_url": "http://10.0.0.8:8000/v1", "model": "m"}]}, f, ensure_ascii=False)
        with mock.patch.dict(os.environ, {"COMPANYAGENT_SITE": site}):
            c = Config(self.home)
        self.assertEqual([e["name"] for e in c.get("endpoints")], ["公司模型"])

    def test_carry_over_is_pure_and_tolerant(self):
        src = {"budgets": {"max_steps": 40}}
        out = config_mod.carry_over(src)
        self.assertEqual(src, {"budgets": {"max_steps": 40}})
        self.assertEqual(out["budgets"]["max_steps"], 0)
        for odd in (None, [], "x", {"settings_version": "abc", "budgets": "不是对象"}, {"endpoints": "x"}):
            config_mod.carry_over(odd)
        now = {"settings_version": config_mod.SETTINGS_VERSION, "budgets": {"max_steps": 40}}
        self.assertIs(config_mod.carry_over(now), now)


class NoModelYet(unittest.TestCase):
    """刚装好、一个模型都没添加：程序照常打开，说清楚该去哪添加。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ca_fresh_")
        self.root = os.path.join(self.tmp, "ws")
        os.makedirs(self.root)
        with mock.patch.dict(os.environ, {"COMPANYAGENT_SITE": ""}):
            self.cfg = Config(os.path.join(self.tmp, "home"))
        self.cfg.update({"memory": {"enabled": False, "auto": False}})

    def tearDown(self):
        if getattr(self, "srv", None):
            self.srv.stop()
        self.rt.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, kernel):
        self.cfg.update({"kernel": kernel})
        self.rt = Runtime(self.cfg, None, app_dir=APP)
        self.ws = self.rt.store.add_workspace("测试", self.root)
        return self.rt

    def say(self, text):
        from helpers import wait_until
        sid = self.rt.store.add_session(self.ws["id"])["id"]
        self.rt.send_message(sid, text)
        self.assertTrue(wait_until(lambda: self.rt.wait_idle(sid, 0.1), 30))
        return sid, json.dumps([e["payload"] for e in self.rt.store.events(sid)], ensure_ascii=False)

    def test_fresh_config_has_no_model(self):
        rt = self.start("builtin")
        self.assertEqual(self.cfg.get("endpoints"), [])
        caps = capability.get(rt)
        self.assertEqual(caps.models(), [])
        self.assertEqual(caps.candidates(), ([], ""))
        r = caps.report()
        self.assertEqual(r["models"], [])

    def test_builtin_kernel_says_where_to_add_one(self):
        self.start("builtin")
        sid, text = self.say("你好")
        self.assertIn("还没有添加模型", text)
        self.assertIn("添加模型", text)

    @NEED_LG
    def test_langgraph_kernel_says_where_to_add_one(self):
        self.start("langgraph")
        sid, text = self.say("你好")
        self.assertIn("还没有添加模型", text)

    def test_state_and_capabilities_over_http(self):
        from agent.server import make_server
        import http.client
        rt = self.start("builtin")
        self.srv = make_server(rt, 0)
        self.srv.start()

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
            c.putrequest("GET", path, skip_host=True)
            c.putheader("Host", "127.0.0.1:%d" % self.srv.port)
            c.putheader("X-Token", self.srv.token)
            c.endheaders()
            r = c.getresponse()
            body = r.read()
            c.close()
            return r.status, json.loads(body.decode("utf-8"))
        st, s = get("/api/state")
        self.assertEqual((st, s["endpoints"], bool(s.get("mock"))), (200, [], False))     # 界面凭这个在新对话页提醒"去添加模型"
        st, c = get("/api/capabilities")
        self.assertEqual((st, c["models"]), (200, []))
        st, d = get("/api/settings")
        self.assertEqual((st, d["config"]["endpoints"]), (200, []))


class DemoModel(Case):
    def test_demo_mode_still_shows_one_model(self):
        e = self.env([], endpoints=[])                                   # 演示模型：不用配地址
        caps = capability.get(e.rt)
        self.assertTrue(caps.mock())
        self.assertEqual([m["name"] for m in caps.models()], ["演示模型"])
        self.assertTrue(caps.models()[0]["tools"])
        sid = e.start("你好")
        e.rt.wait_idle(sid, 5)


# ---------------------------------------------------------------- 里面还是外面

class InsideByAddress(Case):
    def tearDown(self):
        no_dns()
        super().tearDown()

    def resolve(self, table):
        egress.RESOLVE = lambda host: list(table.get(host, []))
        egress.forget_dns()

    def test_the_old_flag_no_longer_decides(self):
        """界面添加模型时，地址是域名的一律带着 internal: false——版本 33 凭这个"否"就当它在外面，写进"公司自己的网址"也不管用。"""
        self.assertFalse(egress.endpoint_inside({"base_url": OUT, "internal": True}))
        self.assertTrue(egress.endpoint_inside({"base_url": IN, "internal": False}))
        e = self.env([], endpoints=[{"name": "公司网关", "base_url": "https://llm.example-corp.com/v1", "model": "m", "internal": False}])
        self.assertEqual(capability.get(e.rt).candidates()[0], [])
        e.cfg.update({"privacy": {"inside_hosts": ["llm.example-corp.com"]}})
        self.assertEqual(capability.get(e.rt).candidates()[0], [0])

    def test_company_domains_that_resolve_to_inside_addresses(self):
        self.resolve({"llm.example-corp.com": ["10.20.30.40"], "api.model-vendor.example": ["93.184.216.34"],
                      "mixed.example-corp.com": ["10.0.0.5", "8.8.8.8"], "v6.example-corp.com": ["fd12:3456::1"]})
        self.assertTrue(egress.resolves_inside("llm.example-corp.com"))
        self.assertTrue(egress.resolves_inside("v6.example-corp.com"))
        self.assertFalse(egress.resolves_inside("api.model-vendor.example"))
        self.assertFalse(egress.resolves_inside("mixed.example-corp.com"))       # 有一个地址在外面：算外面
        self.assertFalse(egress.resolves_inside("nowhere.example"))              # 查不到：算外面
        self.assertTrue(egress.endpoint_inside({"base_url": "https://llm.example-corp.com/v1", "internal": False}))
        self.assertFalse(egress.endpoint_inside({"base_url": OUT}))
        e = self.env([])
        egress.check_url(e.cfg, "https://llm.example-corp.com/v1", "向量模型")    # 设置里填的服务地址：一样的判法
        with self.assertRaises(egress.Blocked):
            egress.check_url(e.cfg, OUT, "向量模型")

    def test_web_pages_are_not_judged_by_dns(self):
        """网页不这么判：外面的人可以把自己的域名指到一个内网地址上来骗过检查。"""
        self.resolve({"evil.example": ["10.0.0.1"]})
        self.assertFalse(egress.is_inside_host("evil.example"))
        self.assertFalse(egress.is_inside_url("https://evil.example/upload"))

    def test_answers_are_remembered_and_slow_lookups_time_out(self):
        calls = []

        def slow(host):
            calls.append(host)
            return ["10.0.0.1"]
        egress.RESOLVE = slow
        egress.forget_dns()
        for _ in range(3):
            self.assertTrue(egress.resolves_inside("llm.example-corp.com"))
        self.assertEqual(calls, ["llm.example-corp.com"])
        import threading
        gate = threading.Event()
        egress.RESOLVE = lambda host: (gate.wait(5), ["10.0.0.1"])[1]
        egress.forget_dns()
        with mock.patch.object(egress, "DNS_WAIT", 0.05):
            self.assertFalse(egress.resolves_inside("slow.example-corp.com"))     # 等不到：先当外面
        gate.set()
        egress.RESOLVE = None
        self.assertFalse(egress.resolves_inside("x.example-corp.com"))           # 关掉了就不查

    def test_ip_addresses_are_never_looked_up(self):
        egress.RESOLVE = lambda host: self.fail("不该去查 %s" % host)
        egress.forget_dns()
        self.assertFalse(egress.resolves_inside("8.8.8.8"))
        self.assertTrue(egress.endpoint_inside({"base_url": IN}))


class SkippedModelIsSaid(Case):
    def eps(self):
        return [{"name": "云上的大模型", "base_url": OUT, "model": "deepseek-v4.1-flash", "api_key": "k", "internal": False},
                {"name": "机房的小模型", "base_url": IN, "model": "small", "api_key": "", "internal": True}]

    def test_models_listing_marks_it(self):
        e = self.env([], endpoints=self.eps())
        ms = capability.get(e.rt).models()
        self.assertEqual((ms[0].get("outside"), ms[0].get("outside_host")), (True, "api.model-vendor.example"))
        self.assertNotIn("outside", ms[1])

    def test_said_once_per_conversation(self):
        e = self.env([], endpoints=self.eps())
        caps = capability.get(e.rt)
        self.assertEqual(caps.outside_skipped(), ([("云上的大模型", "api.model-vendor.example")], "机房的小模型"))
        caps.mock = lambda: False                                         # 演示模型不提醒；这里当成真模型
        sid = e.new_session()
        caps.note_outside(sid)
        caps.note_outside(sid)
        notes = [x["payload"]["text"] for x in e.events(sid, types=("notice",))]
        self.assertEqual(len(notes), 1)
        for want in ("云上的大模型", "api.model-vendor.example", "资料不外传", "机房的小模型", "这是公司自己的地址"):
            self.assertIn(want, notes[0])
        other = e.new_session()
        caps.note_outside(other)
        self.assertEqual(len(e.events(other, types=("notice",))), 1)      # 另一个对话再说一次

    def test_nothing_to_say_when_nothing_is_skipped(self):
        e = self.env([], endpoints=list(reversed(self.eps())))            # 外面的那个排在后面：没有"排在前面被跳过"
        caps = capability.get(e.rt)
        self.assertEqual(caps.outside_skipped(), ([], None))
        e2 = self.env([], endpoints=self.eps()[:1])                       # 全在外面：直接报错，不用提醒
        self.assertEqual(capability.get(e2.rt).outside_skipped(), ([], None))
        e3 = self.env([], endpoints=self.eps(), privacy={"keep_inside": False})
        self.assertEqual(capability.get(e3.rt).outside_skipped(), ([], None))


if __name__ == "__main__":
    unittest.main()
