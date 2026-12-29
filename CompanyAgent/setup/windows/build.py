"""做 Windows 安装包（版本 32，docs/安装到公司电脑.md）。

在一台 64 位 Windows 电脑上运行（GitHub 的构建机，或者公司 IT 的电脑）。要有：Python 3.12、Inno Setup 6。

    python setup\\windows\\build.py                     做出 dist\\CompanyAgent-Setup-<版本>.exe
    python setup\\windows\\build.py --name 办公助手      图标和开始菜单里显示的名字（默认 CompanyAgent）
    python setup\\windows\\build.py --stage-only         只把要装的文件夹准备好（build\\win\\stage），不做安装包
    python setup\\windows\\build.py --wheels 文件夹       不连外网：依赖从这个文件夹里的安装包装（pip download 得到的）
    python setup\\windows\\build.py --python-zip 文件     不连外网：Python 运行环境用这个 zip（python.org 的 Windows embeddable package）

做的事：
  1. 准备 Python 运行环境：python.org 的"可嵌入版"（和运行这个脚本的 Python 同一个版本），核对数字签名；
  2. 把依赖装进去（setup/requirements-core.txt 和 requirements-extra.txt，装到 runtime\\Lib\\site-packages）；
  3. 把程序拷进去（agent、ui、skills、docs、chrome-extension、examples），预先编译，第一次启动才快；
  4. 用装好的这一套启动一次（假模型）自检：能起来、用的是 LangChain / LangGraph 内核、各个依赖都导得进来；
  5. 调用 Inno Setup 做成一个安装包。

装好之后的样子（安装包把 stage 里的东西原样放到用户电脑上）：
    runtime\\     Python 和依赖。python312._pth 写明只从这几个地方找模块，不看电脑上别的 Python、不看环境变量
    app\\         程序。公司的 site.json 在安装时放到这里
    app.ico      图标

本单位的模型地址（site.json）不进安装包：把它和安装包放在同一个文件夹里，安装时自动带进去。
"""
from __future__ import annotations
import argparse, hashlib, json, os, re, shutil, subprocess, sys, time, urllib.request, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
APP_PARTS = ("agent", "ui", "skills", "docs", "chrome-extension", "examples")      # 程序目录里要带上的文件夹
APP_FILES = ("site.example.json", "windows-acceptance.bat")
SKIP_DIRS = {"__pycache__", ".git", ".venv", ".tools", "node_modules", "results", "wheels"}
SKIP_FILES = {"site.json", "settings.json", "token", ".DS_Store", "mirror.env"}      # 这台电脑自己的东西，不能进安装包
SKIP_EXT = (".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".log")
PY_MINOR = (3, 12)
EMBED_URL = "https://www.python.org/ftp/python/{v}/python-{v}-embed-amd64.zip"
SIGNER = "Python Software Foundation"
# 自检时逐个导入：缺了哪个，对应的功能在用户电脑上就用不了
MODULES = ("langchain", "langchain_core", "langgraph", "langgraph.checkpoint.sqlite", "langchain_openai", "langchain_mcp_adapters",
           "httpx", "openpyxl", "docx", "pptx", "pypdf", "cryptography", "cryptography.hazmat.primitives.ciphers",
           "numpy", "playwright.sync_api", "chromadb", "langchain_chroma",
           "langchain_classic", "websockets", "pandas", "rapidocr_onnxruntime", "onnxruntime", "cv2", "pypdfium2", "xlrd",
           "sqlite3", "ssl", "ctypes", "win32gui", "win32com.client", "pythoncom", "comtypes",
           "win32api", "win32process", "win32job",
           "uiautomation", "PIL", "PIL.Image")
LAUNCH = ["-X", "utf8", "-m", "agent"]       # 快捷方式里的启动参数（后面再加 --app）。-X utf8：读写文件默认按 UTF-8


def say(text):
    print(text, flush=True)


def fail(text):
    say("构建失败：" + text)
    sys.exit(1)


# ---------------- 不用 Windows 也能算的部分（tests/test_packaging.py 测这些） ----------------

def read_version(root=ROOT):
    with open(os.path.join(root, "agent", "__init__.py"), encoding="utf-8") as f:
        m = re.search(r'^__version__\s*=\s*"([^"]+)"', f.read(), re.M)
    if not m:
        raise ValueError("agent/__init__.py 里没有 __version__")
    return m.group(1)


def version_ok(v):
    """安装包的版本号：1 到 4 段数字（Windows 的文件版本只认这个）。"""
    return bool(re.match(r"^\d+(\.\d+){0,3}\Z", v or ""))


def name_ok(name):
    """显示的名字要能当文件名和快捷方式名。"""
    return bool(name) and len(name) <= 40 and not re.search(r'[\\/:*?"<>|\x00-\x1f]', name) and name.strip(" .") == name


def pth_lines(minor=PY_MINOR):
    """runtime\\python312._pth：Python 只从这几个地方找模块。有这个文件时它不看环境变量、不看注册表、不看用户自己装的包。"""
    return ["python%d%d.zip" % minor, ".", "Lib\\site-packages", "..\\app", "import site"]


def app_files(root=ROOT):
    """要拷进安装包的程序文件：[(相对路径, 完整路径)]。"""
    out = []
    for part in APP_PARTS:
        top = os.path.join(root, part)
        for d, dirs, files in os.walk(top):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            for f in sorted(files):
                if f in SKIP_FILES or f.lower().endswith(SKIP_EXT):
                    continue
                p = os.path.join(d, f)
                out.append((os.path.relpath(p, root), p))
    for f in APP_FILES:
        p = os.path.join(root, f)
        if os.path.isfile(p):
            out.append((f, p))
    return out


def requirement_files(root=ROOT):
    return [os.path.join(root, "setup", "requirements-core.txt"), os.path.join(root, "setup", "requirements-extra.txt")]


def pip_command(python, site, reqs, wheels=None):
    cmd = [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-compile", "--no-warn-script-location", "--target", site]
    if wheels:
        cmd += ["--no-index", "--find-links", wheels]
    for r in reqs:
        cmd += ["-r", r]
    return cmd


def iscc_command(iscc, script, name, version, stage, out_dir, out_name):
    return [iscc, "/Qp", "/DAppName=" + name, "/DAppVersion=" + version, "/DStageDir=" + stage, "/DOutDir=" + out_dir,
            "/DOutName=" + out_name, script]


def output_name(version):
    return "CompanyAgent-Setup-" + version


def build_info(version, name, commit=""):
    return {"version": version, "name": name, "built": time.strftime("%Y-%m-%d %H:%M:%S"),
            "python": "%d.%d.%d" % sys.version_info[:3], "commit": commit or ""}


# ---------------- 只在 Windows 上做的部分 ----------------

def run(cmd, **kw):
    say("> " + " ".join('"%s"' % c if " " in c else c for c in cmd))
    return subprocess.run(cmd, **kw)


def find_iscc():
    p = shutil.which("ISCC") or shutil.which("iscc")
    if p:
        return p
    for k in ("ProgramFiles(x86)", "ProgramFiles"):
        c = os.path.join(os.environ.get(k, ""), "Inno Setup 6", "ISCC.exe")
        if os.path.isfile(c):
            return c
    return None


def get_python_zip(dest, given=None):
    """可嵌入版 Python 的 zip。given：已经下载好的文件。"""
    if given:
        if not os.path.isfile(given):
            fail("没有这个文件：%s" % given)
        return given
    v = "%d.%d.%d" % sys.version_info[:3]
    url = EMBED_URL.format(v=v)
    out = os.path.join(dest, "python-%s-embed-amd64.zip" % v)
    if os.path.isfile(out) and os.path.getsize(out) > 5 * 1024 * 1024:
        return out
    say("下载 Python 运行环境：" + url)
    try:
        with urllib.request.urlopen(url, timeout=120) as r, open(out + ".part", "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:
        fail("下载不了 %s（%s）。可以先在能上网的电脑上下载好，再用 --python-zip 指定。" % (url, e))
    os.replace(out + ".part", out)
    return out


def check_signature(path):
    """核对数字签名：必须有效，而且是 Python 软件基金会签的。"""
    ps = ("$s = Get-AuthenticodeSignature -LiteralPath '%s'; "
          "Write-Output ($s.Status.ToString() + '|' + $s.SignerCertificate.Subject)") % path.replace("'", "''")
    # 去掉 PSModulePath：从 PowerShell 7 里运行这个脚本时，自带的 powershell 5.1 拿着 7 的模块目录加载不了这个命令
    env = {k: v for k, v in os.environ.items() if k.lower() != "psmodulepath"}
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    out = r.stdout.decode("utf-8", "replace").strip()
    status, _, subject = out.partition("|")
    if status != "Valid" or SIGNER not in subject:
        fail("%s 的数字签名不对（%s）。这个 Python 运行环境不是 python.org 发布的原件，不能用。" % (os.path.basename(path), out or r.stderr.decode("utf-8", "replace").strip()))
    return subject


def make_runtime(stage, zip_path):
    rt = os.path.join(stage, "runtime")
    os.makedirs(rt)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(rt)
    for exe in ("python.exe", "pythonw.exe", "python%d%d.dll" % PY_MINOR):
        if not os.path.isfile(os.path.join(rt, exe)):
            fail("Python 运行环境里没有 %s：%s 不是 Python %d.%d 的可嵌入版。" % ((exe, zip_path) + PY_MINOR))
        check_signature(os.path.join(rt, exe))
    with open(os.path.join(rt, "python%d%d._pth" % PY_MINOR), "w", encoding="ascii", newline="\r\n") as f:
        f.write("\n".join(pth_lines()) + "\n")
    os.makedirs(os.path.join(rt, "Lib", "site-packages"))
    return rt


def install_deps(rt, wheels=None):
    site = os.path.join(rt, "Lib", "site-packages")
    r = run(pip_command(sys.executable, site, requirement_files(), wheels))
    if r.returncode != 0:
        fail("依赖没装上（上面是 pip 的输出）。")
    # pip --target 会留下一个 bin 文件夹，里面的小程序写死了这台构建机上 Python 的位置，到用户电脑上用不了
    shutil.rmtree(os.path.join(site, "bin"), ignore_errors=True)
    for d, dirs, _ in os.walk(site):
        for x in [x for x in dirs if x == "__pycache__"]:
            shutil.rmtree(os.path.join(d, x), ignore_errors=True)
            dirs.remove(x)
    return site


def copy_app(stage, version, name):
    app = os.path.join(stage, "app")
    for rel, src in app_files():
        dst = os.path.join(app, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    with open(os.path.join(app, "build.json"), "w", encoding="utf-8") as f:
        json.dump(build_info(version, name, os.environ.get("GITHUB_SHA", "")), f, ensure_ascii=False, indent=1)
    shutil.copy2(os.path.join(HERE, "app.ico"), os.path.join(stage, "app.ico"))
    return app


def precompile(rt, stage):
    """预先编译成 .pyc。用装好的那个 Python 编，版本才对得上。"""
    py = os.path.join(rt, "python.exe")
    r = run([py, "-X", "utf8", "-m", "compileall", "-q", "-j", "0", os.path.join(rt, "Lib", "site-packages"), os.path.join(stage, "app")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    tail = r.stdout.decode("utf-8", "replace").strip().splitlines()[-15:]
    if r.returncode != 0:
        # 依赖里偶尔有只给别的 Python 版本用的文件，编不过不影响使用；我们自己的程序必须编得过
        say("有文件没编译过（多半是依赖里给别的版本用的）：\n  " + "\n  ".join(tail))
        r2 = run([py, "-X", "utf8", "-m", "compileall", "-q", os.path.join(stage, "app")])
        if r2.returncode != 0:
            fail("程序自己的代码编译不过。")


# 文字识别的自检（版本 33）：画一张带字的图，存成图片和只有图的 PDF（就是扫描件），用程序自己的读文件那一套读出来。
# 跑的时候把代理指到一个连不上的地址：证明识别是离线的，模型在安装包里，不用联网下载。
OCR_CHECK = r"""
import os, sys, tempfile
from PIL import Image, ImageDraw, ImageFont
from agent import doctext, ocr
font, cjk = None, False
for f in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simsun.ttc", r"C:\Windows\Fonts\arial.ttf"):
    if os.path.isfile(f):
        font, cjk = ImageFont.truetype(f, 44), "arial" not in f
        break
text = "合同编号 HT-2024-0815 金额 120 万元" if cjk else "Contract No. HT-2024-0815 Amount 120"
im = Image.new("RGB", (1100, 200), "white")
ImageDraw.Draw(im).text((40, 60), text, fill="black", font=font)
d = tempfile.mkdtemp()
png, pdf = os.path.join(d, "scan.png"), os.path.join(d, "scan.pdf")
im.save(png)
im.save(pdf)
if not ocr.available():
    print("没有文字识别：" + ocr.why_not())
    sys.exit(2)
a, b = doctext.read(png).text, doctext.read(pdf).text
print("图片里认出来的：" + a.strip())
print("扫描件里认出来的：" + b.strip())
ok = all("2024" in t and "0815" in t for t in (a, b)) and (not cjk or all("合同" in t for t in (a, b)))
sys.exit(0 if ok else 3)
"""
OFFLINE = {"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}


def ocr_self_test(py, stage):
    """装好的环境里，文字识别真的认得出字，而且不联网。"""
    env = dict(os.environ, **OFFLINE)
    env.update({k.lower(): v for k, v in OFFLINE.items()})
    say("> 文字识别自检（代理指到连不上的地址）")
    r = subprocess.run([py, "-X", "utf8", "-c", OCR_CHECK], cwd=os.path.join(stage, "app"), env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    out = r.stdout.decode("utf-8", "replace")
    if r.returncode != 0:
        fail("装好的环境里文字识别用不了（退出码 %s）：\n%s" % (r.returncode, out[-3000:]))
    say("文字识别自检（离线）：\n  " + "\n  ".join(out.strip().splitlines()[-2:]))


def self_test(rt, stage, version):
    """用装好的这一套启动一次。"""
    py = os.path.join(rt, "python.exe")
    code = "import importlib, sys\nbad = []\nfor m in %r:\n    try:\n        importlib.import_module(m)\n    except Exception as e:\n        bad.append('%%s: %%s: %%s' %% (m, type(e).__name__, e))\nprint('\\n'.join(bad))\nsys.exit(1 if bad else 0)\n" % (MODULES,)
    r = run([py, "-X", "utf8", "-c", code], cwd=os.path.join(stage, "app"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode != 0:
        fail("装好的环境里有模块导不进来：\n" + r.stdout.decode("utf-8", "replace"))
    ocr_self_test(py, stage)
    home = os.path.join(os.path.dirname(stage), "selftest-home")
    shutil.rmtree(home, ignore_errors=True)
    log_path = os.path.join(os.path.dirname(stage), "selftest.log")
    env = dict(os.environ, COMPANYAGENT_SITE="")
    env.pop("COMPANYAGENT_HOME", None)
    with open(log_path, "w", encoding="utf-8") as log:
        p = subprocess.Popen([py] + LAUNCH + ["--mock", "--no-open", "--home", home, "--port", "18765"], cwd=os.path.join(stage, "app"),
                             env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        url, end = None, time.time() + 180
        while time.time() < end and p.poll() is None and not url:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                m = re.search(r"在浏览器打开：(http://127\.0\.0\.1:\d+/\?t=\S+)", f.read())
            url = m.group(1) if m else None
            time.sleep(0.5)
        if not url:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                fail("装好的程序没有启动起来：\n" + f.read()[-3000:])
        base, tok = url.split("/?t=")
        req = urllib.request.Request(base + "/api/state", headers={"X-Token": tok})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as resp:
            state = json.loads(resp.read().decode("utf-8"))
        if state.get("kernel") != "langgraph":
            fail("装好的程序没有用上 LangChain / LangGraph 内核：%s" % (state.get("kernel_notice") or state.get("kernel")))
        if state.get("version") != version:
            fail("版本号对不上：程序说是 %s，安装包要标 %s" % (state.get("version"), version))
        say("自检通过：内核 %s，版本 %s" % (state["kernel"], state["version"]))
    finally:
        subprocess.run([py] + LAUNCH + ["--stop", "--home", home], cwd=os.path.join(stage, "app"), env=env, timeout=120)
        try:
            p.wait(30)
        except subprocess.TimeoutExpired:
            p.kill()
        shutil.rmtree(home, ignore_errors=True)


def biggest(site, top=15):
    """依赖里最占地方的几个：[(MB, 名字)]。安装包大了的时候看是谁。"""
    rows = []
    for name in os.listdir(site):
        p = os.path.join(site, name)
        rows.append((tree_size(p)[1] if os.path.isdir(p) else os.path.getsize(p), name))
    return [(round(b / 1024 / 1024), n) for b, n in sorted(rows, reverse=True)[:top]]


def tree_size(path):
    n = b = 0
    for d, _, files in os.walk(path):
        for f in files:
            n += 1
            b += os.path.getsize(os.path.join(d, f))
    return n, b


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser(description="做 Windows 安装包")
    ap.add_argument("--name", default="CompanyAgent", help="图标和开始菜单里显示的名字")
    ap.add_argument("--version", default=None, help="版本号，默认用 agent/__init__.py 里的")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"), help="安装包放哪儿")
    ap.add_argument("--work", default=os.path.join(ROOT, "build", "win"), help="中间文件放哪儿")
    ap.add_argument("--wheels", default=None, help="不连外网：依赖从这个文件夹装")
    ap.add_argument("--python-zip", default=None, help="不连外网：已经下载好的可嵌入版 Python")
    ap.add_argument("--stage-only", action="store_true", help="只准备文件夹，不做安装包")
    ap.add_argument("--no-self-test", action="store_true", help="跳过启动自检")
    a = ap.parse_args(argv)

    version = a.version or read_version()
    if not version_ok(version):
        fail("版本号 %r 不行：要 1 到 4 段数字，比如 0.32.0" % version)
    if not name_ok(a.name):
        fail("名字 %r 不行：不能有 \\ / : * ? \" < > | 这些字符，也不要太长" % a.name)
    if os.name != "nt":
        fail("这个脚本要在 Windows 上运行。")
    if sys.version_info[:2] != PY_MINOR or sys.maxsize < 2 ** 32:
        fail("要用 64 位的 Python %d.%d 运行（现在是 %s）：装进安装包的依赖是按运行这个脚本的 Python 选的。" % (PY_MINOR + (sys.version.split()[0],)))
    iscc = None if a.stage_only else find_iscc()
    if not a.stage_only and not iscc:
        fail("没有找到 Inno Setup 6（ISCC.exe）。从 https://jrsoftware.org/isdl.php 安装，或者加 --stage-only 只准备文件夹。")

    work, stage = os.path.abspath(a.work), os.path.join(os.path.abspath(a.work), "stage")
    os.makedirs(work, exist_ok=True)
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage)

    say("== 1/5 Python 运行环境")
    rt = make_runtime(stage, get_python_zip(work, a.python_zip))
    say("== 2/5 依赖")
    install_deps(rt, a.wheels)
    say("== 3/5 程序")
    copy_app(stage, version, a.name)
    precompile(rt, stage)
    n, b = tree_size(stage)
    say("要装的文件：%d 个，%.0f MB" % (n, b / 1024 / 1024))
    say("最占地方的依赖（MB）：" + "，".join("%s %d" % (name, mb) for mb, name in biggest(os.path.join(rt, "Lib", "site-packages"))))
    if not a.no_self_test:
        say("== 4/5 自检")
        self_test(rt, stage, version)
    if a.stage_only:
        say("准备好了：" + stage)
        return 0
    say("== 5/5 安装包")
    out_dir = os.path.abspath(a.out)
    os.makedirs(out_dir, exist_ok=True)
    r = run(iscc_command(iscc, os.path.join(HERE, "installer.iss"), a.name, version, stage, out_dir, output_name(version)))
    exe = os.path.join(out_dir, output_name(version) + ".exe")
    if r.returncode != 0 or not os.path.isfile(exe):
        fail("Inno Setup 没有做出安装包。")
    digest = sha256(exe)
    with open(os.path.join(out_dir, "SHA256.txt"), "w", encoding="utf-8") as f:
        f.write("%s  %s\n" % (digest, os.path.basename(exe)))
    say("做好了：%s（%.0f MB）\nSHA256：%s" % (exe, os.path.getsize(exe) / 1024 / 1024, digest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
