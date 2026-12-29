"""在 Windows 上看程序自己的窗口（Edge 应用窗口）启动后往外连了哪些地址：不加开关和加了开关各开 45 秒。

    python probe/edge_net.py

做法：起一个只听本机的网页，按 agent/appwin.py 的参数启动 Edge（--app=），每秒用 Get-NetTCPConnection 记下
这批 Edge 进程（按 --user-data-dir 认）连着的远端地址，去掉本机地址后打印。"""
import json, os, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "CompanyAgent"))
from agent import appwin


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        body = "<title>界面</title><p>本机界面</p>".encode("utf-8")
        self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


def ps(script):
    r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def watch(label, args, profile, seconds=45):
    p = subprocess.Popen(args)
    seen, started = {}, time.time()
    marker = os.path.basename(profile)
    while time.time() - started < seconds:
        out = ps("$ids = Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | Where-Object { $_.CommandLine -like '*%s*' } | "
                 "Select-Object -ExpandProperty ProcessId; if ($ids) { Get-NetTCPConnection -OwningProcess $ids -ErrorAction SilentlyContinue | "
                 "Select-Object RemoteAddress, RemotePort, State | ConvertTo-Json -Compress }" % marker)
        try:
            data = json.loads(out) if out else []
        except ValueError:
            data = []
        for row in (data if isinstance(data, list) else [data]):
            addr = str(row.get("RemoteAddress") or "")
            if addr and not addr.startswith(("127.", "0.0.0.0", "::")) and addr != "::1":
                seen.setdefault("%s:%s" % (addr, row.get("RemotePort")), round(time.time() - started, 1))
        time.sleep(1)
    ps("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | Where-Object { $_.CommandLine -like '*%s*' } | "
       "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" % marker)
    try:
        p.wait(10)
    except Exception:
        pass
    print("%s：%d 秒里连过 %d 个外部地址 %s" % (label, seconds, len(seen), sorted(seen.items(), key=lambda kv: kv[1])[:12]), flush=True)
    return len(seen)


EXTRA = ["--disable-extensions", "--disable-client-side-phishing-detection", "--no-service-autorun", "--disable-breakpad",
         "--disable-component-extensions-with-background-pages", "--disable-search-engine-choice-screen",
         "--disable-features=Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider,GlobalMediaControls,LensOverlay,"
         "msEdgeEnclaveFetch,EdgeDiscoverWidgets,msImplicitSignin,msEdgeUpdateLaunchServicesPreferredVersion,msUndersideButton,"
         "msEdgeShoppingUI,msWebOOUI,msPdfOOUI,msEdgeSidebarV2,msHubApps,msNtpPrerender,msSmartScreenProtection,msEdgeOnRampFRE"]


def names():
    out = ps("Get-DnsClientCache | Select-Object -ExpandProperty Entry -Unique")
    return sorted(set(n.strip().lower() for n in out.splitlines() if n.strip() and "localhost" not in n))


def main():
    from agent.browser import system_browser
    exe = system_browser("msedge")
    print("浏览器：", exe, flush=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/?t=probe" % srv.server_address[1]
    quiet = list(getattr(appwin, "QUIET_ARGS", ()))
    for label, pick in (("不加开关", "old"), ("现在的开关", "new"), ("再加一批", "more"), ("现在的开关（再测一次）", "new")):
        home = tempfile.mkdtemp(prefix="probe_%s_" % pick)
        args = appwin.window_args(exe, url, home)
        if pick == "old":
            args = [a for a in args if a not in quiet]
        if pick == "more":
            args = [a for a in args if not a.startswith("--disable-features=")] + EXTRA
        ps("Clear-DnsClientCache")
        n = watch(label, args, appwin.profile_dir(home))
        print("   这段时间系统解析过的域名：", names()[:40], flush=True)


if __name__ == "__main__":
    main()
