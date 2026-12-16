"""在一台真的 Windows 上把安装包走一遍：装、点图标、看界面、聊一句、再点一次图标、升级、卸载（版本 32）。

    python setup\\windows\\verify.py dist\\CompanyAgent-Setup-0.32.0.exe [--name CompanyAgent] [--out build\\win\\verify]

GitHub 的构建机每次做完安装包都跑它；公司 IT 自己做安装包时也可以在一台干净的电脑上跑一遍。
它会真的安装和卸载这个程序，并且用这台电脑默认的数据目录（%LOCALAPPDATA%\\CompanyAgent）——
所以只在没装过、没用过这个程序的电脑上跑：发现已经装过或者已经有数据目录就直接停下，什么都不动。

模型用测试里的假模型服务（tests/fake_openai.py），不连真的模型。
每一步的结果写在 <out>\\verify-report.json，截图在 <out>\\*.png，安装记录在 <out>\\*.log。退出码：0 全部通过，1 有没通过的。
"""
from __future__ import annotations
import argparse, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SILENT = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
REPLY = "安装检查：模型的回答到了"


class Check:
    def __init__(self, out):
        self.out = out
        self.rows = []
        self.t0 = time.time()

    def ok(self, name, cond, detail=""):
        self.rows.append({"name": name, "ok": bool(cond), "detail": str(detail)[:1500], "at": round(time.time() - self.t0, 1)})
        print("%s %s%s" % ("  好 " if cond else " 不行", name, ("：" + str(detail)[:600]) if detail else ""), flush=True)
        return bool(cond)

    def note(self, name, detail):
        self.rows.append({"name": name, "ok": True, "note": True, "detail": str(detail)[:1500], "at": round(time.time() - self.t0, 1)})
        print(" 记录 %s：%s" % (name, str(detail)[:600]), flush=True)

    def failed(self):
        return [r for r in self.rows if not r["ok"]]

    def save(self):
        with open(os.path.join(self.out, "verify-report.json"), "w", encoding="utf-8") as f:
            json.dump({"ok": not self.failed(), "checks": self.rows}, f, ensure_ascii=False, indent=1)


def ps(script, timeout=60):
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; " + script],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                       env={k: v for k, v in os.environ.items() if k.lower() != "psmodulepath"})      # 见 build.py 的 check_signature
    return r.stdout.decode("utf-8", "replace").strip()


def shortcut(path):
    """快捷方式指向哪儿：{target, args, dir, icon}。
    WScript.Shell 读出来的路径是按系统的本地编码给的：英文系统上路径里的中文会变成问号。所以再用 Shell.Application 读一遍
    （它给的是完整的 Unicode），读到了就用它的。"""
    quoted = path.replace("'", "''")
    out = ps("$s = (New-Object -ComObject WScript.Shell).CreateShortcut('%s'); "
             "@{target=$s.TargetPath; args=$s.Arguments; dir=$s.WorkingDirectory; icon=$s.IconLocation} | ConvertTo-Json -Compress" % quoted)
    try:
        got = json.loads(out)
    except ValueError:
        got = {}
    out = ps("$f = Get-Item -LiteralPath '%s'; $l = (New-Object -ComObject Shell.Application).NameSpace($f.DirectoryName).ParseName($f.Name).GetLink; "
             "@{target=$l.Path; args=$l.Arguments; dir=$l.WorkingDirectory} | ConvertTo-Json -Compress" % quoted)
    try:
        better = json.loads(out)
    except ValueError:
        better = {}
    for k in ("target", "args", "dir"):
        if better.get(k):
            got[k] = better[k]
    return got


def same_path(got, want):
    """两个路径是不是同一个。got 里有问号时（见 shortcut 的说明），问号当成"任意一个字"。"""
    got, want = os.path.normcase(got or ""), os.path.normcase(want or "")
    if "?" not in got:
        return got == want
    return re.fullmatch("".join("." if ch == "?" else re.escape(ch) for ch in got), want) is not None


SHOTS = []


def screenshot(out, name):
    try:
        from PIL import ImageGrab
        p = os.path.join(out, name + ".png")
        ImageGrab.grab(all_screens=True).save(p)
        SHOTS.append(p)
        return p
    except Exception as e:
        print(" 截图没成：%s" % e, flush=True)
        return None


def print_screens(width=1200, quality=55):
    """把截图缩小后按 base64 打印到输出里（--embed-screens）。构建机上的截图是作为附件留下的，
    要登录 GitHub 才能下载；打印在日志里，看日志的人（和工具）不用下载附件也能看到。"""
    import base64, io
    from PIL import Image
    for p in SHOTS:
        try:
            im = Image.open(p).convert("RGB")
            if im.width > width:
                im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            b = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as e:
            print(" 截图 %s 打印不了：%s" % (p, e), flush=True)
            continue
        name = os.path.splitext(os.path.basename(p))[0]
        print("::group::截图 %s（%d KB）" % (name, len(buf.getvalue()) // 1024))
        print("@@SCREEN %s" % name)
        for i in range(0, len(b), 3000):
            print(b[i:i + 3000])
        print("@@END")
        print("::endgroup::", flush=True)


def alive(pid):
    import ctypes
    h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(h)
    return bool(ok) and code.value == 259


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def wait(pred, timeout, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


class Api:
    """正在运行的程序的接口（地址和令牌从数据目录里读）。"""

    def __init__(self, home):
        self.home = home

    def base(self):
        inst = read_json(os.path.join(self.home, "instance.json")) or {}
        try:
            with open(os.path.join(self.home, "token"), encoding="utf-8") as f:
                tok = f.read().strip()
        except OSError:
            tok = ""
        return inst.get("pid"), inst.get("port"), tok

    def call(self, method, path, body=None, timeout=15):
        _, port, tok = self.base()
        if not port or not tok:
            return None
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method=method,
                                     headers={"X-Token": tok, "Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8") or "null")
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def state(self):
        return self.call("GET", "/api/state")


def window_processes(home):
    """用着应用窗口那个资料目录的浏览器进程数。"""
    prof = os.path.join(home, "app-window", "profile")
    # 只数浏览器：查的这条 powershell 命令自己的命令行里也有这个路径
    out = ps("(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(msedge|chrome)' -and $_.CommandLine -and "
             "$_.CommandLine.Contains('%s') } | Measure-Object).Count" % prof.replace("'", "''"))
    try:
        return int(out)
    except ValueError:
        return -1


def window_titles(home):
    """应用窗口的标题（看得见的顶层窗口）。"""
    v = read_json(os.path.join(home, "app-window", "window.json")) or {}
    pid = v.get("pid")
    if not pid:
        return []
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    titles = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        n = user32.GetWindowTextLengthW(hwnd)
        if owner.value == pid and user32.IsWindowVisible(hwnd) and n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            titles.append(buf.value)
        return True

    user32.EnumWindows(proto(each), 0)
    return titles


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("installer")
    ap.add_argument("--name", default="CompanyAgent")
    ap.add_argument("--out", default=os.path.join(ROOT, "build", "win", "verify"))
    ap.add_argument("--embed-screens", action="store_true", help="把截图缩小后打印到输出里")
    a = ap.parse_args(argv)
    if os.name != "nt":
        print("这个脚本要在 Windows 上运行。")
        return 1
    installer = os.path.abspath(a.installer)
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    local = os.environ["LOCALAPPDATA"]
    app = os.path.join(local, "Programs", "CompanyAgent")
    home = os.path.join(local, "CompanyAgent")
    if os.path.exists(app) or os.path.exists(home):
        print("这台电脑上已经装过或者用过这个程序（%s 或 %s 存在）。这个脚本会安装、卸载，为了不动你的东西，不在这台电脑上跑。" % (app, home))
        return 1
    c = Check(out)
    api = Api(home)
    pyw = os.path.join(app, "runtime", "pythonw.exe")
    pyw_alt = None                              # 第 7 步：自己选的安装位置
    start_menu = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs", a.name + ".lnk")
    desktop = os.path.join(ps("[Environment]::GetFolderPath('Desktop')") or os.path.join(os.environ["USERPROFILE"], "Desktop"), a.name + ".lnk")

    ps("try { Set-DisplayResolution -Width 1920 -Height 1080 -Force | Out-Null } catch { }")      # 截图大一点；设不了就算了

    # 假模型服务 + 和安装包放在一起的 site.json
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    from fake_openai import FakeOpenAI
    fake = FakeOpenAI("安装检查", model="check-model", reply=REPLY)
    pkg = os.path.join(out, "pkg")
    shutil.rmtree(pkg, ignore_errors=True)
    os.makedirs(pkg)
    setup_exe = os.path.join(pkg, os.path.basename(installer))
    shutil.copy2(installer, setup_exe)
    site = {"endpoints": [fake.endpoint()], "display_name": "安装检查"}
    with open(os.path.join(pkg, "site.json"), "w", encoding="utf-8") as f:
        json.dump(site, f, ensure_ascii=False)

    try:
        # ---- 1. 安装（当前用户，不要管理员） ----
        t = time.time()
        r = subprocess.run([setup_exe] + SILENT + ["/LOG=" + os.path.join(out, "install.log")], timeout=900)
        c.ok("安装包运行成功", r.returncode == 0, "退出码 %s，用了 %.0f 秒" % (r.returncode, time.time() - t))
        c.ok("装到了当前用户名下", os.path.isfile(pyw) and os.path.isfile(os.path.join(app, "app", "agent", "__main__.py")), app)
        c.ok("和安装包放在一起的 site.json 带进去了", read_json(os.path.join(app, "app", "site.json")) == site)
        for label, lnk in (("开始菜单", start_menu), ("桌面", desktop)):
            s = shortcut(lnk) if os.path.isfile(lnk) else {}
            c.ok(label + "有图标，指向自带的 pythonw", os.path.normcase(s.get("target") or "") == os.path.normcase(pyw)
                 and s.get("args") == "-X utf8 -m agent --app" and "app.ico" in (s.get("icon") or ""), s or lnk)
        sig = ps("$s = Get-AuthenticodeSignature -LiteralPath '%s'; $s.Status.ToString() + '|' + $s.SignerCertificate.Subject" % pyw)
        c.ok("pythonw.exe 是 python.org 签过名的原件", sig.startswith("Valid|") and "Python Software Foundation" in sig, sig)
        pyc = os.path.join(app, "app", "agent", "__pycache__", "runtime.cpython-312.pyc")
        pyc_time = os.path.getmtime(pyc) if os.path.isfile(pyc) else None
        c.ok("程序是预先编译好的", pyc_time is not None, pyc)
        n = sum(len(files) for _, _, files in os.walk(app))
        size = sum(os.path.getsize(os.path.join(d, f)) for d, _, files in os.walk(app) for f in files)
        c.note("装好之后的大小", "%d 个文件，%.0f MB；安装包 %.0f MB" % (n, size / 1e6, os.path.getsize(installer) / 1e6))

        # ---- 1b. 文字识别（版本 33）：装好的程序读得出图片和扫描件里的字，而且不联网 ----
        import build as build_mod            # 同一个文件夹里的 build.py：自检用的那段脚本和它一样
        env = dict(os.environ, **build_mod.OFFLINE)
        r = subprocess.run([os.path.join(app, "runtime", "python.exe"), "-X", "utf8", "-c", build_mod.OCR_CHECK],
                           cwd=os.path.join(app, "app"), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        c.ok("图片和扫描件里的字读得出来（本机文字识别，断网也行）", r.returncode == 0, r.stdout.decode("utf-8", "replace").strip()[-400:])

        # ---- 2. 点桌面图标 ----
        t = time.time()
        os.startfile(desktop)
        time.sleep(2.5)
        screenshot(out, "1-刚点图标")
        c.ok("点图标后几秒内出了窗口（启动页）", wait(lambda: window_processes(home) > 0, 20), "浏览器进程数 %s" % window_processes(home))
        st = wait(api.state, 180)
        took = time.time() - t
        c.ok("程序启动起来了", bool(st), "从点图标到能用 %.1f 秒" % took)
        st = st or {}
        c.ok("用的是 LangChain / LangGraph 内核", st.get("kernel") == "langgraph", st.get("kernel_notice") or st.get("kernel"))
        c.ok("读到了 site.json 里的模型地址", [e.get("base_url") for e in st.get("endpoints") or []] == [fake.base_url], st.get("endpoints"))
        pid1 = api.base()[0]
        time.sleep(6)
        screenshot(out, "2-界面")
        titles = window_titles(home)
        c.ok("窗口从启动页进到了界面", any("安装检查" in x for x in titles), titles)
        c.ok("第一次启动没有重新编译", pyc_time is not None and os.path.getmtime(pyc) == pyc_time)

        # ---- 3. 聊一句（假模型） ----
        s = api.call("POST", "/api/sessions", {"workspace_id": st.get("default_workspace_id"), "text": "你好，这是安装检查"}) or {}
        sid = s.get("id")

        def answered():
            d = api.call("GET", "/api/sessions/%s" % sid) or {}
            return [e for e in d.get("events") or [] if e.get("type") == "assistant_message" and REPLY in json.dumps(e.get("payload"), ensure_ascii=False)]
        c.ok("发一句话，收到了模型的回答", bool(sid) and bool(wait(answered, 90)), "对话 %s；假模型收到 %d 个请求" % (sid, len(fake.requests)))
        time.sleep(2)
        screenshot(out, "3-聊了一句")

        # ---- 4. 再点一次图标：不重启，把窗口叫到前面 ----
        n_before = window_processes(home)
        os.startfile(start_menu)
        time.sleep(8)
        c.ok("再点一次图标，程序没有重启", api.base()[0] == pid1 and alive(pid1), "进程 %s → %s" % (pid1, api.base()[0]))
        mine = [x for x in window_titles(home) if "安装检查" in x]            # 只数界面的窗口（浏览器自己弹的小气泡不算）
        c.ok("没有多开一个窗口", len(mine) == 1 and window_processes(home) <= n_before + 1,
             "窗口 %s，浏览器进程 %s → %s" % (window_titles(home), n_before, window_processes(home)))
        c.ok("浏览器没有弹「要不要翻译这个页面」", not [x for x in window_titles(home) if "ranslat" in x or "翻译" in x], window_titles(home))
        screenshot(out, "4-再点一次图标")
        log_text = ""
        try:
            with open(os.path.join(home, "logs", "app.log"), encoding="utf-8", errors="replace") as f:
                log_text = f.read()
        except OSError:
            pass
        c.ok("日志在数据目录里，没有报错，也没有令牌", "已启动" in log_text and "Traceback" not in log_text and api.base()[2] not in log_text,
             log_text[-800:])

        # ---- 5. 升级：程序开着的时候再装一遍（这次安装包旁边没有 site.json） ----
        alone = os.path.join(out, "pkg2")
        shutil.rmtree(alone, ignore_errors=True)
        os.makedirs(alone)
        setup2 = os.path.join(alone, os.path.basename(installer))
        shutil.copy2(installer, setup2)
        r = subprocess.run([setup2] + SILENT + ["/LOG=" + os.path.join(out, "upgrade.log")], timeout=900)
        c.ok("程序开着时再装一遍（升级）成功", r.returncode == 0, "退出码 %s" % r.returncode)
        c.ok("升级前程序被请退出了，窗口也关了", not alive(pid1) and wait(lambda: window_processes(home) == 0, 20), "浏览器进程 %s" % window_processes(home))
        c.ok("升级后 site.json 还在", read_json(os.path.join(app, "app", "site.json")) == site)
        os.startfile(desktop)
        st2 = wait(api.state, 180)
        c.ok("升级后能再打开，聊天记录还在", bool(st2) and bool(api.call("GET", "/api/sessions/%s" % sid)), "")
        time.sleep(5)
        screenshot(out, "5-升级后")
        pid2 = api.base()[0]

        # ---- 5b. 数据目录的路径里有中文和空格（用户名是中文的电脑上就是这样） ----
        cn_home = os.path.join(os.path.dirname(out), "verify-data", "中文 目录", "数据")       # 不放在 out 里：out 要整个上传
        shutil.rmtree(os.path.dirname(os.path.dirname(cn_home)), ignore_errors=True)
        subprocess.Popen([pyw, "-X", "utf8", "-m", "agent", "--app", "--home", cn_home], cwd=os.path.join(app, "app"))
        api_cn = Api(cn_home)
        c.ok("数据目录的路径里有中文和空格：能启动", bool(wait(api_cn.state, 180)), cn_home)
        c.ok("数据目录的路径里有中文和空格：窗口开了、进到了界面",
             wait(lambda: any("安装检查" in x for x in window_titles(cn_home)), 30), window_titles(cn_home))
        screenshot(out, "5b-中文路径")
        r = subprocess.run([pyw, "-X", "utf8", "-m", "agent", "--stop", "--home", cn_home], cwd=os.path.join(app, "app"), timeout=120)
        c.ok("数据目录的路径里有中文和空格：退出时窗口跟着关了", r.returncode == 0 and wait(lambda: window_processes(cn_home) == 0, 30),
             "退出码 %s，浏览器进程 %s" % (r.returncode, window_processes(cn_home)))
        try:
            shutil.copy2(os.path.join(cn_home, "logs", "app.log"), os.path.join(out, "app-cn.log"))
        except OSError:
            pass

        # ---- 6. 卸载 ----
        unins = os.path.join(app, "unins000.exe")
        r = subprocess.run([unins] + SILENT + ["/LOG=" + os.path.join(out, "uninstall.log")], timeout=600)
        gone = wait(lambda: not os.path.exists(os.path.join(app, "runtime")) and not os.path.exists(os.path.join(app, "app")), 60)
        c.ok("卸载成功", r.returncode == 0 and gone, "退出码 %s" % r.returncode)
        c.ok("安装目录整个没了", wait(lambda: not os.path.exists(app), 60), os.listdir(app) if os.path.isdir(app) else "")
        c.ok("卸载前程序被请退出了", not pid2 or not alive(pid2))
        c.ok("图标都没了", not os.path.exists(start_menu) and not os.path.exists(desktop))
        c.ok("聊天记录和设置还在（卸载不动数据目录）", os.path.isfile(os.path.join(home, "ledger.db")), home)
        time.sleep(2)
        screenshot(out, "6-卸载后")

        # ---- 7. 自己选安装位置（版本 33）：路径里有中文和空格；数据不跟着走；升级不用再选 ----
        custom = os.path.join(os.path.dirname(out), "verify-app", "我的 程序", "CompanyAgent")
        shutil.rmtree(os.path.dirname(os.path.dirname(custom)), ignore_errors=True)
        pyw_alt = os.path.join(custom, "runtime", "pythonw.exe")
        r = subprocess.run([setup_exe] + SILENT + ["/DIR=" + custom, "/LOG=" + os.path.join(out, "install-custom.log")], timeout=900)
        c.ok("装到自己选的位置（路径里有中文和空格）", r.returncode == 0 and os.path.isfile(pyw_alt) and not os.path.exists(app), custom)
        s = shortcut(desktop) if os.path.isfile(desktop) else {}
        c.ok("图标指向自己选的位置", same_path(s.get("target"), pyw_alt), s or desktop)
        os.startfile(desktop)
        st3 = wait(api.state, 180)
        c.ok("换了安装位置照样启动，聊天记录还在（数据不跟着安装位置走）",
             bool(st3) and bool(api.call("GET", "/api/sessions/%s" % sid)), "")
        time.sleep(5)
        screenshot(out, "7-自己选的位置")
        pid3 = api.base()[0]
        r = subprocess.run([setup2] + SILENT + ["/LOG=" + os.path.join(out, "upgrade-custom.log")], timeout=900)
        c.ok("升级不用再选位置：装回上次选的地方", r.returncode == 0 and os.path.isfile(pyw_alt) and not os.path.exists(app),
             "退出码 %s" % r.returncode)
        c.ok("升级前程序被请退出了（自己选的位置）", not pid3 or not alive(pid3))
        r = subprocess.run([os.path.join(custom, "unins000.exe")] + SILENT + ["/LOG=" + os.path.join(out, "uninstall-custom.log")], timeout=600)
        c.ok("从自己选的位置卸载干净", r.returncode == 0 and wait(lambda: not os.path.exists(custom), 60),
             os.listdir(custom) if os.path.isdir(custom) else "")
    except Exception as e:
        import traceback
        traceback.print_exc()
        c.ok("检查过程没有出错", False, "%s: %s" % (type(e).__name__, e))
        screenshot(out, "出错时")
    finally:
        # 收拾：不管走到哪一步，别把程序留在这台电脑上跑着
        for exe in (pyw, pyw_alt):
            if exe and os.path.isfile(exe):
                try:
                    subprocess.run([exe, "-X", "utf8", "-m", "agent", "--stop"],
                                   cwd=os.path.join(os.path.dirname(os.path.dirname(exe)), "app"), timeout=120)
                except Exception:
                    pass
        try:
            shutil.copy2(os.path.join(home, "logs", "app.log"), os.path.join(out, "app.log"))
        except OSError:
            pass
        c.save()
    if a.embed_screens:
        print_screens()
    bad = c.failed()
    print("\n%d 项检查，%d 项没通过。" % (len([r for r in c.rows if not r.get("note")]), len(bad)), flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
