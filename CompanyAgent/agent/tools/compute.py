"""计算：运行一段 Python 做数据分析。属于"执行"级别，默认要用户批准。

脚本在护栏里跑（agent/scriptguard/run.py，版本 33）：用户原有的文件改不了、删不了；不能启动别的程序、不能操控 Office；
「资料不外传」开着时只能连公司里面的地址；存密码的地方不能读。脚本新建的文件登记成成品，下次还能接着改。"""
from __future__ import annotations
import json, os, subprocess, sys
from . import tool, S, ToolError
from .. import policy

GUARD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scriptguard", "run.py")
EGRESS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "egress.py")
PUBLISH_MAX = 20            # 一次脚本最多登记这么多个新文件


def own_files(ctx):
    """助手自己做出来的文件（成品登记里有的）：脚本可以接着改。"""
    try:
        rows = ctx.store.q("SELECT DISTINCT path FROM artifacts WHERE workspace_id=?", (ctx.ws["id"],))
    except Exception:
        return []
    return [os.path.join(ctx.root, r["path"]) for r in rows]


def guard_rules(ctx, scratch, report):
    from .. import egress
    cfg = ctx.rt.cfg
    return {"root": ctx.root, "scratch": scratch, "own": own_files(ctx), "report": report, "egress": EGRESS,
            "inside_only": egress.keep_inside(cfg), "inside_hosts": egress.inside_hosts(cfg),
            "secret_roots": secret_places(cfg.home), "secret_names": sorted(policy.SECRET_NAMES)}


def secret_places(home):
    """存密码、密钥的地方，加上程序自己的数据目录。两种写法都给：解析过链接和短文件名的、照原样写的——
    护栏里为了快，只把脚本给的路径变成绝对路径来比（引入模块时要打开成百上千个文件）。"""
    out = list(policy.secret_roots((home,)))
    for d in tuple(policy.SECRET_DIRS) + (home,):
        try:
            p = os.path.normcase(os.path.abspath(os.path.expanduser(d)))
        except (OSError, ValueError):
            continue
        if p not in out:
            out.append(p)
    return out


def guard_on(ctx):
    return ctx.rt.cfg.get("tools", "script_guard", default=True) is not False


def register_outputs(ctx, done):
    """脚本新建的、在工作区里的文件登记成成品（界面上看得到，下次脚本也能接着改）。返回这些文件的相对路径。"""
    from .fs import publish
    out = []
    root = os.path.normcase(os.path.realpath(ctx.root))
    for p in done.get("created") or []:
        if len(out) >= PUBLISH_MAX:
            break
        try:
            real = os.path.normcase(os.path.realpath(p))
            if not os.path.isfile(real) or os.path.commonpath([root, real]) != root:
                continue
            rel = os.path.relpath(real, root)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.split(os.sep)):
                continue                    # .agent 里的暂存、隐藏文件不算成品
            publish(ctx, os.path.join(ctx.root, rel), "脚本生成")
            out.append(rel.replace(os.sep, "/"))
        except (OSError, ValueError):
            continue
    return out


@tool("run_python", "运行一段 Python 做计算或数据分析（当前目录是工作区根目录，可用 pandas/openpyxl）。结果用 print 输出",
      {"code": S("Python 代码")}, risk="exec")
def run_python(ctx, code):
    scratch = os.path.join(ctx.root, policy.INTERNAL_DIR, "scratch", ctx.sid)
    os.makedirs(scratch, exist_ok=True)
    n = len([f for f in os.listdir(scratch) if f.endswith(".py")])
    script = os.path.join(scratch, "run_%d.py" % n)
    with open(script, "w", encoding="utf-8") as f:
        f.write(code)
    # MPLBACKEND=Agg：画图只存成文件，plt.show() 不弹窗口
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1", MPLBACKEND="Agg")
    # -X utf8：输出和读写文件默认都按 UTF-8。装成 app 时自带的 Python 不看 PYTHONIOENCODING 这类环境变量（版本 32）
    cmd, report = [sys.executable, "-X", "utf8", script], None
    if guard_on(ctx):
        rules, report = os.path.join(scratch, "run_%d.rules.json" % n), os.path.join(scratch, "run_%d.done.json" % n)
        with open(rules, "w", encoding="utf-8") as f:
            json.dump(guard_rules(ctx, scratch, report), f, ensure_ascii=False)
        cmd = [sys.executable, "-X", "utf8", GUARD, rules, script]
    try:
        p = subprocess.run(cmd, cwd=ctx.root, env=env, capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise ToolError("运行超过 120 秒，已终止")
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    res = {"exit_code": p.returncode, "stdout": out[-4000:], "stderr": err[-1500:]}
    if report and os.path.isfile(report):
        try:
            with open(report, encoding="utf-8") as f:
                done = json.load(f)
        except (OSError, ValueError):
            done = {}
        files = register_outputs(ctx, done)
        if files:
            res["files"] = files
        if done.get("blocked"):
            kinds = {"write": "改用户原有的文件", "delete": "删用户原有的文件", "move": "挪动用户原有的文件", "program": "启动别的程序",
                     "import": "操控窗口程序", "network": "连公司外面的地址", "secret": "读存密码的地方"}
            res["not_done"] = "这几件事没有做：" + "；".join(dict.fromkeys(
                "%s（%s）" % (kinds.get(b.get("what"), b.get("what")), os.path.basename(str(b.get("path"))) or b.get("path"))
                for b in done["blocked"]))
    return res
