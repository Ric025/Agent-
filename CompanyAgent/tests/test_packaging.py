"""Windows 安装包（版本 32，setup/windows/，docs/安装到公司电脑.md）。

安装包本身要在 Windows 上做、在 Windows 上验（setup/windows/verify.py，GitHub 的构建机每次都跑）。
这里测的是哪个系统都能测的部分：往安装包里放什么、不放什么；几个文件里写的启动参数对不对得上；安装脚本里那些不能少的设置。"""
from __future__ import annotations
import importlib.util, json, os, re, shutil, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WIN = os.path.join(ROOT, "setup", "windows")


def load(name):
    spec = importlib.util.spec_from_file_location("ca_" + name, os.path.join(WIN, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read(*parts, binary=False):
    with open(os.path.join(ROOT, *parts), "rb") as f:
        b = f.read()
    return b if binary else b.decode("utf-8-sig")


build = load("build")


class Version(unittest.TestCase):
    def test_version_matches_program(self):
        from agent import __version__
        self.assertEqual(build.read_version(), __version__)
        self.assertTrue(build.version_ok(__version__), "安装包的版本号只能是 1 到 4 段数字：%r" % __version__)

    def test_version_ok(self):
        for v in ("0.32.0", "1", "1.2.3.4"):
            self.assertTrue(build.version_ok(v), v)
        for v in ("", "v1.0", "1.0-beta", "1.2.3.4.5", "1..2", "1.0\n", None):
            self.assertFalse(build.version_ok(v), repr(v))

    def test_name_ok(self):
        for n in ("CompanyAgent", "办公助手", "Hspace 助手"):
            self.assertTrue(build.name_ok(n), n)
        for n in ("", "a/b", "a\\b", "x:y", 'a"b', "a|b", "结尾有点.", " 前面有空格", "长" * 41, "a\nb"):
            self.assertFalse(build.name_ok(n), repr(n))

    def test_output_name(self):
        self.assertEqual(build.output_name("0.32.0"), "CompanyAgent-Setup-0.32.0")


class Contents(unittest.TestCase):
    """往安装包里放什么。"""

    def test_program_parts(self):
        rels = [r.replace(os.sep, "/") for r, _ in build.app_files()]
        for path in ("agent/native/worker.py", "agent/native/acceptance.py", "agent/native/office.py",
                     "agent/native/controls.py", "agent/native/win32.py", "agent/native/fixture_window.py",
                     "windows-acceptance.bat"):
            self.assertIn(path, rels)
        for must in ("agent/scriptguard/run.py", "agent/egress.py", "agent/ocr.py", "agent/doctext.py", "agent/oldformats.py"):   # 版本 33
            self.assertIn(must, rels)
        for must in ("agent/__main__.py", "agent/appwin.py", "agent/templates.json", "ui/index.html", "ui/app.js", "ui/starting.html",
                     "chrome-extension/manifest.json", "docs/安装到公司电脑.md", "site.example.json"):
            self.assertIn(must, rels)
        self.assertTrue(any(r.startswith("skills/") and r.endswith("SKILL.md") for r in rels))
        # 不带：测试、安装脚本、开发时用的启动脚本
        for r in rels:
            self.assertFalse(r.startswith(("tests/", "setup/", ".github/")), r)
            self.assertNotIn("__pycache__", r)
            self.assertFalse(r.endswith((".pyc", ".db", ".log")), r)
        self.assertNotIn("start.sh", rels)
        self.assertEqual(len(rels), len(set(rels)))

    def test_local_things_never_go_in(self):
        """这台电脑自己的东西（模型地址、令牌、账本、虚拟环境）不管放在哪儿都不进安装包。"""
        d = tempfile.mkdtemp(prefix="ca-pkg-")
        self.addCleanup(shutil.rmtree, d, True)
        for rel in ("agent/__init__.py", "agent/x.py", "agent/site.json", "agent/__pycache__/x.cpython-312.pyc", "agent/token",
                    "ui/index.html", "ui/settings.json", "skills/a/SKILL.md", "skills/a/.venv/lib/x.py", "docs/a.md", "docs/ledger.db",
                    "docs/ledger.db-wal", "chrome-extension/manifest.json", "examples/hooks/a.py", "examples/.DS_Store",
                    "site.json", "site.example.json", "setup/mirror.env", "tests/results/x.json", "agent/.tools/setup-state.json",
                    "agent/logs/app.log"):
            p = os.path.join(d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("x")
        rels = sorted(r.replace(os.sep, "/") for r, _ in build.app_files(d))
        self.assertEqual(rels, ["agent/__init__.py", "agent/x.py", "chrome-extension/manifest.json", "docs/a.md", "examples/hooks/a.py",
                                "site.example.json", "skills/a/SKILL.md", "ui/index.html"])

    def test_requirements(self):
        files = build.requirement_files()
        self.assertEqual([os.path.basename(f) for f in files], ["requirements-core.txt", "requirements-extra.txt"])
        for f in files:
            self.assertTrue(os.path.isfile(f))
        text = "".join(read("setup", os.path.basename(f)) for f in files)
        for pkg in ("langchain", "langgraph", "playwright", "openpyxl", "python-docx", "python-pptx", "pypdf", "websockets", "pandas",
                    "rapidocr-onnxruntime", "pypdfium2", "xlrd"):
            self.assertRegex(text, r"(?m)^%s\b" % re.escape(pkg))

    def test_self_test_imports_cover_requirements(self):
        """自检时要导入的模块：清单里每个依赖至少有一个对应的（漏了的话，安装包里缺了它也发现不了）。"""
        want = {"langchain": "langchain", "langchain-core": "langchain_core", "langgraph": "langgraph",
                "pywin32": "win32gui", "uiautomation": "uiautomation", "pillow": "PIL",
                "langgraph-checkpoint-sqlite": "langgraph.checkpoint.sqlite", "langchain-openai": "langchain_openai",
                "langchain-mcp-adapters": "langchain_mcp_adapters", "httpx": "httpx", "openpyxl": "openpyxl", "python-docx": "docx",
                "python-pptx": "pptx", "pypdf": "pypdf", "cryptography": "cryptography", "numpy": "numpy", "playwright": "playwright.sync_api",
                "chromadb": "chromadb",
                "langchain-chroma": "langchain_chroma", "langchain-classic": "langchain_classic", "websockets": "websockets",
                "pandas": "pandas", "rapidocr-onnxruntime": "rapidocr_onnxruntime", "pypdfium2": "pypdfium2", "xlrd": "xlrd"}
        names = []
        for f in build.requirement_files():
            for line in read("setup", os.path.basename(f)).splitlines():
                m = re.match(r"^([A-Za-z0-9_.-]+)", line.strip())
                if m and not line.lstrip().startswith("#"):
                    names.append(m.group(1).lower())
        self.assertEqual(sorted(names), sorted(want), "requirements 变了：把新的依赖也加到 build.py 的 MODULES 和这里")
        for pkg, mod in want.items():
            self.assertIn(mod, build.MODULES, pkg)

    def test_pip_command(self):
        cmd = build.pip_command("py.exe", "S", ["a.txt", "b.txt"])
        self.assertEqual(cmd[:4], ["py.exe", "-m", "pip", "install"])
        self.assertEqual(cmd[cmd.index("--target") + 1], "S")
        self.assertEqual([cmd[i + 1] for i, x in enumerate(cmd) if x == "-r"], ["a.txt", "b.txt"])
        self.assertIn("--no-compile", cmd)
        self.assertNotIn("--no-index", cmd)
        off = build.pip_command("py.exe", "S", ["a.txt"], wheels="W")       # 不连外网
        self.assertEqual(off[off.index("--find-links") + 1], "W")
        self.assertIn("--no-index", off)
        for c in (cmd, off):                                                # 不关证书校验，不加别的软件源
            self.assertFalse([x for x in c if "trusted-host" in x or "index-url" in x or "cert" in x])


class Runtime(unittest.TestCase):
    """自带的 Python 只从安装目录里找模块。"""

    def test_pth(self):
        lines = build.pth_lines()
        self.assertEqual(lines[0], "python312.zip")
        self.assertIn("Lib\\site-packages", lines)
        self.assertIn("..\\app", lines)                                      # 程序在 runtime 旁边的 app 文件夹
        self.assertEqual(lines[-1], "import site")                          # 依赖里有靠 .pth 文件生效的
        for l in lines[:-1]:
            self.assertFalse(os.path.isabs(l) or ":" in l or l.startswith("\\"), l)      # 都是相对位置：装到哪儿都能用

    def test_python_source_is_python_org(self):
        self.assertTrue(build.EMBED_URL.startswith("https://www.python.org/ftp/python/"))
        self.assertEqual(build.SIGNER, "Python Software Foundation")
        src = read("setup", "windows", "build.py")
        self.assertIn("check_signature(os.path.join(rt, exe))", src)        # 解压出来先核对数字签名
        self.assertNotIn("verify=False", src)
        self.assertNotIn("_create_unverified_context", src)


class Launch(unittest.TestCase):
    """快捷方式、安装脚本、检查脚本里写的启动参数是同一个。"""

    def test_same_everywhere(self):
        launch = " ".join(build.LAUNCH + ["--app"])
        self.assertEqual(launch, "-X utf8 -m agent --app")
        iss = read("setup", "windows", "installer.iss")
        self.assertIn('#define Launch "%s"' % launch, iss)
        self.assertEqual(iss.count('Parameters: "{#Launch}"'), 3)           # 开始菜单、桌面、装完后"现在打开"
        self.assertIn("'-X utf8 -m agent --stop'", iss)
        self.assertIn('s.get("args") == "%s"' % launch, read("setup", "windows", "verify.py"))

    def test_program_accepts_them(self):
        from agent import __main__ as m
        src = read("agent", "__main__.py")
        for flag in ("--app", "--stop", "--no-open", "--mock", "--home", "--port"):
            self.assertIn('"%s"' % flag, src)
        self.assertTrue(callable(m.stop_running))

    def test_instance_recognises_installed_command(self):
        from agent import instance
        self.assertTrue(instance.is_agent(r'"C:\Users\x\AppData\Local\Programs\CompanyAgent\runtime\pythonw.exe" -X utf8 -m agent --app'))


class Installer(unittest.TestCase):
    """安装脚本（Inno Setup）里不能少、不能改的设置。"""

    def setUp(self):
        self.raw = read("setup", "windows", "installer.iss", binary=True)
        self.iss = self.raw.decode("utf-8-sig").replace("\r\n", "\n")

    def section(self, name):
        """安装脚本里的一段（[Files]、[Code]……）。"""
        part = self.iss.split("\n[%s]\n" % name)[1]
        m = re.search(r"\n\[\w+\]\n", part)
        return part[:m.start()] if m else part

    def setting(self, key):
        m = re.search(r"(?m)^%s=(.*)$" % re.escape(key), self.iss)
        return m.group(1).strip() if m else None

    def test_encoding(self):
        self.assertTrue(self.raw.startswith(b"\xef\xbb\xbf"), "installer.iss 要存成带 BOM 的 UTF-8，否则中文会乱")
        self.assertTrue(read("setup", "windows", "ChineseSimplified.isl", binary=True).startswith(b"\xef\xbb\xbf"))

    def test_per_user_no_admin(self):
        self.assertEqual(self.setting("PrivilegesRequired"), "lowest")
        self.assertEqual(self.setting("DefaultDirName"), r"{localappdata}\Programs\CompanyAgent")
        self.assertNotIn("PrivilegesRequiredOverridesAllowed", self.iss)
        self.assertNotIn("{commonpf", self.iss.lower())
        self.assertNotIn("HKLM", self.iss)
        self.assertNotIn("[Registry]", self.iss)

    def test_install_location_can_be_chosen(self):
        """版本 33：用户说"安装路径不可以选择，变成安装路径可以选择"。第一次安装出选位置那一页，升级装回原处。"""
        self.assertEqual(self.setting("DisableDirPage"), "auto")
        self.assertEqual(self.setting("UsePreviousAppDir"), "yes")
        self.assertEqual(self.setting("AppendDefaultDirName"), "yes")
        code = self.iss[self.iss.index("[Code]"):]
        for want in ("function NextButtonClick(CurPageID: Integer): Boolean;", "wpSelectDir", "WizardSilent()", "function CanWriteTo(",
                     "function FolderIsEmpty(", "function IsOurFolder(", "这个位置写不进去", "已经有别的东西了"):
            self.assertIn(want, code)
        # 升级时要清掉的子文件夹都在 {app} 下面：换了位置也跟着走，不会写死默认路径
        for m in re.findall(r'(?m)^Type: filesandordirs; Name: "([^"]+)"', self.iss):
            self.assertTrue(m.startswith("{app}\\"), m)
        v = read("setup", "windows", "verify.py")
        self.assertIn('"/DIR=" + custom', v)
        self.assertIn("我的 程序", v)                                         # 路径里有中文和空格

    def test_ocr_is_checked_offline(self):
        """版本 33：安装包里的文字识别在构建时、装好以后各验一次，而且把代理指到连不上的地址（证明不联网）。"""
        compile(build.OCR_CHECK, "ocr_check", "exec")
        self.assertEqual(set(build.OFFLINE), {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})
        self.assertIn("ocr_self_test(py, stage)", read("setup", "windows", "build.py"))
        self.assertIn("build_mod.OCR_CHECK", read("setup", "windows", "verify.py"))
        for mod in ("rapidocr_onnxruntime", "onnxruntime", "cv2", "pypdfium2", "xlrd"):
            self.assertIn(mod, build.MODULES)

    def test_app_id_is_fixed(self):
        # 改了它，新版本就装成另一个程序，旧的不会被替换
        self.assertEqual(self.setting("AppId"), "{{5046CA9A-7E43-4C18-B778-486D2661D71A}")

    def test_timestamps_kept(self):
        self.assertEqual(self.setting("TimeStampsInUTC"), "yes")
        self.assertEqual(self.setting("TimeStampRounding"), "0")

    def test_chinese_only(self):
        self.assertEqual(re.findall(r'(?m)^Name: "(\w+)"; MessagesFile: "([^"]+)"', self.iss), [("zh", "ChineseSimplified.isl")])
        isl = read("setup", "windows", "ChineseSimplified.isl")
        self.assertIn("LanguageName=简体中文", isl)
        self.assertIn("Inno Setup", isl.splitlines()[0])                    # 原文件开头的出处说明留着

    def test_site_json_comes_from_beside_installer(self):
        m = re.search(r'(?m)^Source: "\{src\}\\site\.json"; DestDir: "\{app\}\\app"; Flags: (.*)$', self.iss)
        self.assertIsNotNone(m)
        self.assertIn("external", m.group(1))
        self.assertIn("skipifsourcedoesntexist", m.group(1))

    def test_upgrade_and_uninstall_keep_data(self):
        deletes = re.findall(r'(?m)^Type: \w+; Name: "([^"]+)"', self.iss)
        self.assertTrue(deletes)
        for d in deletes:
            self.assertTrue(d == "{app}" or d.startswith("{app}\\"), d)     # 只删安装目录里的
        install = [l for l in self.section("InstallDelete").splitlines() if l.startswith("Type:")]
        self.assertEqual(len(install), 7)
        for l in install:                                                   # 升级时不整个删 app：site.json 在里面
            self.assertNotIn('"{app}\\app"', l)
            self.assertNotIn("site.json", l)
        self.assertNotIn("{localappdata}\\CompanyAgent", self.iss)          # 数据目录从头到尾不出现
        self.assertNotIn("{userappdata}", self.iss)

    def test_stops_running_program_first(self):
        code = self.section("Code")
        self.assertIn("function PrepareToInstall", code)
        self.assertIn("function InitializeUninstall", code)
        self.assertEqual(code.count("StopRunning();"), 3)                   # 定义一次，升级前、卸载前各调用一次
        self.assertEqual(self.setting("CloseApplications"), "no")

    def test_shortcuts_point_at_signed_python(self):
        icons = self.section("Icons")
        rows = [l for l in icons.splitlines() if l.startswith("Name:")]
        self.assertEqual(len(rows), 2)
        for l in rows:
            self.assertIn(r'Filename: "{app}\runtime\pythonw.exe"', l)
            self.assertIn(r'WorkingDir: "{app}\app"', l)
            self.assertIn(r'IconFilename: "{app}\app.ico"', l)
        self.assertIn("{autoprograms}", rows[0])
        self.assertIn("{autodesktop}", rows[1])

    def test_iscc_command(self):
        cmd = build.iscc_command("ISCC.exe", "x.iss", "办公助手", "0.32.0", "C:\\s", "C:\\o", "N")
        self.assertEqual(cmd[0], "ISCC.exe")
        self.assertEqual(cmd[-1], "x.iss")
        for k in ("AppName=办公助手", "AppVersion=0.32.0", "StageDir=C:\\s", "OutDir=C:\\o", "OutName=N"):
            self.assertIn("/D" + k, cmd)
            self.assertIn("#ifndef " + k.split("=")[0], self.iss)           # 安装脚本里认这个名字


class Icon(unittest.TestCase):
    def test_icon_file(self):
        b = read("setup", "windows", "app.ico", binary=True)
        self.assertEqual(b[:4], b"\x00\x00\x01\x00")                        # ICO 文件头
        n = int.from_bytes(b[4:6], "little")
        sizes = {b[6 + i * 16] or 256 for i in range(n)}
        self.assertTrue({16, 32, 48, 256} <= sizes, sizes)                  # 小到任务栏、大到桌面大图标都有

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "没有装 Pillow")
    def test_generator_draws_the_page_icon(self):
        mk = load("make_icon")
        img = mk.draw(64)
        self.assertEqual(img.size, (64, 64))
        self.assertEqual(img.getpixel((0, 0))[3], 0)                        # 圆角：四个角是透明的
        self.assertEqual(img.getpixel((32, 4))[:3], mk.BG[:3])              # 深色底
        self.assertGreater(img.getpixel((32, 20))[0], 200)                  # A 的顶上是白的
        # 和界面的页面图标是同一个图形
        self.assertIn("M9 21.5 16 9l7 12.5M11.6 17h8.8", read("ui", "index.html"))
        self.assertEqual(mk.LINES, (((9, 21.5), (16, 9), (23, 21.5)), ((11.6, 17), (20.4, 17))))


TOP = os.path.dirname(ROOT)       # 仓库的最上层：CompanyAgent 文件夹的上一级，构建流程和 .gitattributes 放在那里


@unittest.skipUnless(os.path.isfile(os.path.join(TOP, ".github", "workflows", "windows.yml")), "只拷了 CompanyAgent 文件夹，没有上一级的 .github")
class Workflow(unittest.TestCase):
    """GitHub 上的构建流程（在 CompanyAgent 的上一级：.github/workflows/windows.yml）。"""

    def setUp(self):
        self.y = read("..", ".github", "workflows", "windows.yml")

    def test_jobs(self):
        for job in ("package:", "tests:", "release:"):
            self.assertIn("\n  " + job, self.y)
        self.assertIn("python setup\\windows\\build.py", self.y)
        self.assertIn("python setup\\windows\\verify.py", self.y)
        self.assertIn("python tests\\run_all.py", self.y)
        self.assertEqual(self.y.count("working-directory: CompanyAgent"), 2)   # 做安装包、跑测试都在 CompanyAgent 里；发布那一步不在

    def test_least_privilege(self):
        self.assertIn("\npermissions:\n  contents: read\n", self.y)         # 默认只读
        self.assertEqual(self.y.count("contents: write"), 1)                # 只有发布那一步能写
        release = self.y.split("\n  release:")[1]
        self.assertIn("contents: write", release)
        self.assertIn("if: github.ref == 'refs/heads/main' && github.event_name == 'push'", release)   # 只有推到 main 才发布
        self.assertIn('gh release view "$TAG"', release)                    # 这个版本号发布过就不再发
        self.assertIn("TAG: v${{ needs.package.outputs.version }}", release)
        self.assertIn("needs: [package, tests]", release)                     # 测试没过不发布
        self.assertNotIn("tags:", self.y)
        self.assertNotIn("secrets.", self.y.replace("secrets.GITHUB_TOKEN", ""))
        self.assertNotIn("pull_request", self.y)                            # 别人提的改动不触发构建

    def test_inputs_not_pasted_into_scripts(self):
        # 手工触发时填的名字只经过环境变量进脚本，不直接拼进命令
        for line in self.y.splitlines():
            if "${{ inputs." in line:
                self.assertRegex(line, r"^\s+APP_NAME: \$\{\{ inputs\.app_name \|\| 'CompanyAgent' \}\}$")

    def test_line_endings_untouched(self):
        self.assertIn("* -text", read("..", ".gitattributes"))


class Docs(unittest.TestCase):
    def test_guide_exists_and_says_the_important_things(self):
        t = read("docs", "安装到公司电脑.md")
        for must in ("site.json", "CompanyAgent-Setup", "不用管理员", "卸载", "升级", "已保护你的电脑", "数字签名",
                     r"%LOCALAPPDATA%\CompanyAgent", "app.log", "setup\\windows\\build.py"):
            self.assertIn(must, t)

    def test_scripts_compile(self):
        """这几个脚本只在 Windows 上运行，平时的测试跑不到它们：至少保证语法没错。"""
        for name in ("build.py", "verify.py", "make_icon.py"):
            compile(read("setup", "windows", name), name, "exec")
        compile(read("tests", "run_all.py"), "run_all.py", "exec")

    def test_verify_refuses_used_machine(self):
        src = read("setup", "windows", "verify.py")
        self.assertIn("os.path.exists(app) or os.path.exists(home)", src)   # 装过、用过的电脑上不跑：它会真的卸载
        self.assertLess(src.index("os.path.exists(app) or os.path.exists(home)"), src.index("subprocess.run([setup_exe]"))


if __name__ == "__main__":
    unittest.main()
