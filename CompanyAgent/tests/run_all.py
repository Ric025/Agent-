"""把后端测试全部跑一遍（哪个系统都能用；GitHub 的 Windows 构建机用的就是它）。

    python tests/run_all.py                    全部
    python tests/run_all.py --jobs 4           同时跑几个（默认按 CPU 核数，最多 4）
    python tests/run_all.py --only lg_,appwin  只跑名字里带这些字的
    python tests/run_all.py --skip panel_drag  不跑名字里带这些字的
    python tests/run_all.py --timeout 900      一个文件最长跑多久（秒）
    python tests/run_all.py --case-details     汇总中列出单项名称、结果和耗时

一个测试文件一个进程：哪个卡住了只算它自己超时，不连累别的。每个文件的输出在 tests/results/run/<名字>.log，
汇总在 tests/results/run/summary.json。退出码：0 全部通过，1 有没通过或超时的。
"""
from __future__ import annotations
import argparse, json, os, re, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
OUT = os.path.join(HERE, "results", "run")


def modules(only=(), skip=()):
    names = sorted(f[:-3] for f in os.listdir(HERE) if f.startswith("test_") and f.endswith(".py"))
    if only:
        names = [n for n in names if any(k in n for k in only)]
    return [n for n in names if not any(k in n for k in skip)]


def parse(text):
    """从 unittest 的输出里取：跑了几个、通过没有、哪些没通过。"""
    ran = re.findall(r"^Ran (\d+) tests? in", text, re.M)
    tail = re.findall(r"^(OK|FAILED)(?: \(([^)]*)\))?\s*$", text, re.M)
    bad = re.findall(r"^(?:FAIL|ERROR): (\S+) \(([^)]*)\)", text, re.M)
    skipped = 0
    if tail and tail[-1][1]:
        m = re.search(r"skipped=(\d+)", tail[-1][1])
        skipped = int(m.group(1)) if m else 0
    return {"ran": int(ran[-1]) if ran else 0, "ok": bool(tail) and tail[-1][0] == "OK", "skipped": skipped,
            "bad": ["%s (%s)" % b for b in bad]}


def case_runner(**options):
    """逐项状态直接取自 unittest。汇总不存异常栈、子用例参数和跳过原因。"""
    import unittest

    class Cases(unittest.TextTestResult):
        def startTestRun(self):
            super().startTestRun()
            self.cases = []

        def startTest(self, test):
            super().startTest(test)
            self.started = time.perf_counter()

        def stopTest(self, test):
            ms = round((time.perf_counter() - self.started) * 1000, 2)
            status = "passed"
            for kind, events in (("error", self.errors), ("failed", self.failures),
                                 ("expected_failure", self.expectedFailures), ("skipped", self.skipped)):
                if any(getattr(t, "test_case", t) is test for t, _ in events):
                    status = kind
                    break
            if test in self.unexpectedSuccesses:
                status = "unexpected_success"
            self.cases.append({"id": test.id(), "status": status, "ms": ms})
            super().stopTest(test)

    return unittest.TextTestRunner(resultclass=Cases, **options)


def case_main(name, path):
    import unittest
    program = unittest.main(module=None, argv=["unittest", name], testRunner=case_runner(), exit=False)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(program.result.cases, f, ensure_ascii=False)
    return 0 if program.result.wasSuccessful() else 1


def run_one(name, timeout, env, case_details=False):
    log = os.path.join(OUT, name + ".log")
    command = [sys.executable, "-m", "unittest", name]
    if case_details:
        details = os.path.abspath(os.path.join(OUT, name + ".cases.json"))
        if os.path.exists(details):
            os.remove(details)
        command = [sys.executable, "-c", "import run_all,sys;sys.exit(run_all.case_main(*sys.argv[1:]))", name, details]
    t = time.time()
    with open(log, "w", encoding="utf-8", errors="replace") as f:
        p = subprocess.Popen(command, cwd=HERE, env=env, stdout=f, stderr=subprocess.STDOUT)
        try:
            code = p.wait(timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name == "nt":         # 连它起的子进程一起结束
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                p.kill()
            code = p.wait()
    with open(log, encoding="utf-8", errors="replace") as f:
        r = parse(f.read())
    r.update(name=name, seconds=round(time.time() - t, 1), exit=code, timeout=timed_out)
    r["ok"] = r["ok"] and code == 0 and not timed_out
    if case_details:
        try:
            with open(details, encoding="utf-8") as f:
                r["cases"] = json.load(f)
            r["ok"] = r["ok"] and len(r["cases"]) == r["ran"]
        except (OSError, ValueError):
            r.update(ok=False, cases=[])
    return r


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=max(1, min(4, os.cpu_count() or 2)))
    ap.add_argument("--only", default="")
    ap.add_argument("--case-details", action="store_true")
    ap.add_argument("--skip", default="")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--details", type=int, default=0, help="最后把没通过的测试的出错信息打印出来，每个文件最多这么多行（0 不打印）")
    a = ap.parse_args(argv)
    names = modules([k for k in a.only.split(",") if k], [k for k in a.skip.split(",") if k])
    os.makedirs(OUT, exist_ok=True)
    # 和 start.sh / start.bat 一样：输出和读写文件默认按 UTF-8（Windows 的命令行窗口默认不是，一打印中文就出错）
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1", COMPANYAGENT_SITE="")
    env["PYTHONPATH"] = os.pathsep.join([APP] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])    # 测试里 import agent
    env.pop("COMPANYAGENT_HOME", None)
    # 临时目录用规整后的写法（原因见 tests/helpers.py）：测试自己、它启动的程序和子进程都用同一种
    import tempfile
    real_tmp = os.path.realpath(tempfile.gettempdir())
    for key in ("TMPDIR", "TEMP", "TMP"):
        env[key] = real_tmp
    todo, results, lock = list(names), [], threading.Lock()

    def worker():
        while True:
            with lock:
                if not todo:
                    return
                name = todo.pop(0)
            r = run_one(name, a.timeout, env, a.case_details)
            with lock:
                results.append(r)
                mark = "通过" if r["ok"] else ("超时" if r["timeout"] else "没过")
                print("[%d/%d] %s %s：%d 个，%.0f 秒%s" % (len(results), len(names), mark, name, r["ran"], r["seconds"],
                                                         "" if r["ok"] else "，没通过 %d 个" % len(r["bad"])), flush=True)

    t0 = time.time()
    threads = [threading.Thread(target=worker) for _ in range(a.jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    results.sort(key=lambda r: r["name"])
    total = sum(r["ran"] for r in results)
    bad = [r for r in results if not r["ok"]]
    summary = {"files": len(results), "tests": total, "skipped": sum(r["skipped"] for r in results),
               "failed_files": len(bad), "failed_tests": sum(len(r["bad"]) for r in bad), "seconds": round(time.time() - t0),
               "python": sys.version.split()[0], "platform": sys.platform, "results": results}
    with open(os.path.join(OUT, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print("\n%d 个文件，%d 个测试（跳过 %d 个），用了 %d 秒。" % (len(results), total, summary["skipped"], summary["seconds"]))
    if not bad:
        print("全部通过。")
        return 0
    print("没通过的文件 %d 个，测试 %d 个：" % (len(bad), summary["failed_tests"]))
    for r in bad:
        print("  %s%s%s" % (r["name"], "（超时）" if r["timeout"] else "", "" if r["bad"] or r["timeout"] else "（退出码 %s，没有跑完）" % r["exit"]))
        for b in r["bad"][:40]:
            print("      " + b)
    if a.details > 0:
        for r in bad:
            with open(os.path.join(OUT, r["name"] + ".log"), encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
            first = next((i for i, l in enumerate(lines) if l.startswith("=" * 30)), max(0, len(lines) - a.details))
            part = lines[first:first + a.details]
            print("\n######## %s%s" % (r["name"], "（只显示前 %d 行）" % a.details if len(lines) - first > a.details else ""))
            print("\n".join(part), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
