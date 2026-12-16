"""计算：运行一段 Python 做数据分析。属于"执行"级别，默认要用户批准。

脚本在护栏里跑（agent/scriptguard/run.py，版本 33）：用户原有的文件改不了、删不了；不能启动别的程序、不能操控 Office；
「资料不外传」开着时只能连公司里面的地址；存密码的地方不能读。脚本新建的文件登记成成品，下次还能接着改。"""
from __future__ import annotations
import json, os, subprocess, sys
from . import tool, S, I, O, ToolError
from .. import policy

GUARD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scriptguard", "run.py")
EGRESS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "egress.py")
PUBLISH_MAX = 20            # 一次脚本最多登记这么多个新文件


def own_files(ctx):
    """只把核验过的最新成品交给护栏。脚本动手时还要按摘要复核一次。"""
    from .fs import verified_hash
    try:
        rows = ctx.store.q("SELECT path,version,hash,size FROM artifacts WHERE workspace_id=? "
                           "ORDER BY version DESC, created DESC, rowid DESC", (ctx.ws["id"],))
    except Exception:
        return {}
    own, seen = {}, set()
    for row in rows:
        rel = row["path"]
        if rel in seen:
            continue
        seen.add(rel)        # 这一版核验失败也不能退回去认更老的同名成品
        try:
            path = policy.resolve(ctx.root, rel, write=True)
            if policy.relpath(ctx.root, path) != rel:
                continue     # 原路径后来变成了指向别的文件的链接
            digest = verified_hash(path, row)
            if digest:
                own[path] = digest
        except Exception:
            continue
    return own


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
    """只登记护栏实际观察到写入且摘要仍相符的文件。不能扫描整个目录来推测哪些改动来自脚本。"""
    from .fs import publish
    out = []
    root = os.path.normcase(os.path.realpath(ctx.root))
    for p, digest in (done.get("written") or {}).items():
        if len(out) >= PUBLISH_MAX:
            break
        try:
            real = os.path.normcase(os.path.realpath(p))
            if real != p or not digest or os.path.commonpath([root, real]) != root:
                continue
            rel = os.path.relpath(real, root)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.split(os.sep)):
                continue                    # .agent 里的暂存、隐藏文件不算成品
            publish(ctx, os.path.join(ctx.root, rel), "脚本生成", expected_hash=digest)
            out.append(rel.replace(os.sep, "/"))
        except (OSError, ValueError, ToolError):
            continue
    return out


@tool("run_python", "运行一段 Python 做计算或数据分析（当前目录是工作区根目录，可用 pandas/openpyxl）。结果用 print 输出",
      {"code": S("Python 代码")}, risk="exec",
      output=O({"exit_code": I(""), "stdout": S(""), "stderr": S("")}))
def run_python(ctx, code):
    from .. import cancellation
    if cancellation.stopped(ctx):
        raise ToolError("计算已中断，未启动脚本。")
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
    if cancellation.stopped(ctx):
        raise ToolError("计算已中断，未启动脚本。")
    p = subprocess.Popen(cmd, cwd=ctx.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, **cancellation.child_options())
    try:
        output, errors = cancellation.communicate(p, None, 120, lambda: cancellation.stopped(ctx))
    except (cancellation.Cancelled, subprocess.TimeoutExpired) as exc:
        cancellation.kill_child(p)
        try:
            p.communicate(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
        why = "计算已中断" if isinstance(exc, cancellation.Cancelled) else "运行超过 120 秒"
        raise ToolError(why + "，已停止本次脚本。已写入的文件可能不完整，请核对后再决定是否重做。") from None
    finally:
        if p.poll() is None:
            cancellation.kill_child(p)
    out = output.decode("utf-8", "replace")
    err = errors.decode("utf-8", "replace")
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
