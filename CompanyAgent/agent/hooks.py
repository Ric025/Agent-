"""钩子：在几个固定的时机，跑你（或 IT）配置的命令（docs/钩子.md）。

做法参考 Claude Code 的 hooks、Hermes Agent 的 shell hooks、pi 的 tool_call 事件：
- 钩子是配置里的一条命令；到了时机，程序把这次的情况写成 JSON 从标准输入交给它；
- 退出码 2 表示"拦下"，标准错误里的话就是原因；退出码 0 时可以在标准输出里用一行 JSON 说得更细；
- 钩子自己出错（别的退出码、超时、启动不了）不影响 Agent，除非这条钩子标了 required（出错也拦下）。

六个时机，分三类：
  能拦的（同步，Agent 等它跑完）：user_message 发消息之前 · pre_tool 工具执行之前
  能补充的（同步）：post_tool 工具执行之后（user_message 也能补充）
  只通知的（排队在后台跑，不让 Agent 等）：task_end 一轮做完 · needs_you 等你处理 · artifact 产出了文件

钩子只能把事情收紧（拦下、要求先问你），不能放宽：它不能替你点批准，删除、存技能这些"永远要问"的照旧要问。
钩子以你的身份运行，等同于你自己在终端里敲的命令，所以只能写在本机的设置里（数据目录的 settings.json、项目目录的 site.json、
设置页），公司共享目录不能下发，Agent 自己也改不了这两个文件。"""
from __future__ import annotations
import collections, copy, fnmatch, hashlib, json, os, queue, re, shlex, subprocess, sys, threading, time, traceback
from . import cancellation
from secrets import token_hex

# 时机：名字、哪一类、match 匹配的是什么
EVENTS = collections.OrderedDict([
    ("user_message", {"name": "发消息之前", "kind": "gate", "can": "拦下这条消息，或者给模型补充一段话",
                      "match": "", "match_hint": "不用填"}),
    ("pre_tool", {"name": "工具执行之前", "kind": "gate", "can": "拦下这一步，或者要求先问你",
                  "match": "tool", "match_hint": "工具名，例如 run_python 或 write_*|edit_file；空着是全部"}),
    ("post_tool", {"name": "工具执行之后", "kind": "context", "can": "给模型补充一段话（例如检查结果）",
                   "match": "tool", "match_hint": "工具名，例如 write_xlsx；空着是全部"}),
    ("task_end", {"name": "一轮做完", "kind": "notify", "can": "通知、归档（不能拦）",
                  "match": "status", "match_hint": "done、failed、cancelled；空着是全部"}),
    ("needs_you", {"name": "等你处理", "kind": "notify", "can": "通知（不能拦）",
                   "match": "kind", "match_hint": "approval（等批准）、question（等回答）、paused（停下了）；空着是全部"}),
    ("artifact", {"name": "产出了文件", "kind": "notify", "can": "通知、复制到别处（不能拦）",
                  "match": "path", "match_hint": "文件路径，例如 *.xlsx；空着是全部"}),
])
RULE_KEYS = ("id", "name", "event", "match", "command", "timeout", "required", "enabled")
MAX_RULES = 50
MAX_COMMAND = 2000
DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 300
OUT_CHARS = 20000            # 钩子的输出最多留这么多
RESULT_CHARS = 20000         # 交给 post_tool 钩子的工具结果最多这么长
CONTEXT_CHARS = 4000         # 钩子补充给模型的话最多这么长
REASON_CHARS = 500
LOG_FILE = "hooks.log"
LOG_MAX_BYTES = 1024 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}\Z")

DENY_TEXT = "这一步被钩子「%s」拦下了：%s\n（钩子是用户或公司设的检查。按它说的调整；不要换个办法绕过去，拿不准就告诉用户。）"
SUB_ASK_TEXT = "钩子「%s」要求这一步先问用户（%s），派出去的助手不能问用户，所以没有执行。"
CONTEXT_HEAD = "【钩子「%s」补充】"
NO_REASON = "没有说明原因"


class HookDenied(Exception):
    """user_message 钩子拦下了这条消息。"""


# ---------------- 配置 ----------------

def clean(v):
    """校验并整理 hooks 这一项设置。不对就抛 ValueError（一句话说明哪里不对）。"""
    if not isinstance(v, dict):
        raise ValueError("hooks 应该是对象")
    bad = [k for k in v if k not in ("enabled", "rules")]
    if bad:
        raise ValueError("hooks 里只能有 enabled 和 rules：%s" % "、".join(map(str, bad)))
    out = {"enabled": True, "rules": []}
    if "enabled" in v:
        if not isinstance(v["enabled"], bool):
            raise ValueError("hooks.enabled 应该是 true 或 false")
        out["enabled"] = v["enabled"]
    rules = v.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError("hooks.rules 应该是列表")
    if len(rules) > MAX_RULES:
        raise ValueError("钩子最多 %d 条" % MAX_RULES)
    seen = set()
    for i, r in enumerate(rules):
        rule = clean_rule(r, "第 %d 条钩子" % (i + 1))
        if rule["id"] in seen:
            rule["id"] = new_id()
        seen.add(rule["id"])
        out["rules"].append(rule)
    return out


def new_id():
    return "h_" + token_hex(4)


def clean_rule(r, where="钩子"):
    if not isinstance(r, dict):
        raise ValueError("%s应该是对象" % where)
    bad = [k for k in r if k not in RULE_KEYS]
    if bad:
        raise ValueError("%s里不认识的项：%s" % (where, "、".join(map(str, bad))))
    ev = r.get("event")
    if ev not in EVENTS:
        raise ValueError("%s的 event 只能是 %s" % (where, "、".join(EVENTS)))
    cmd = r.get("command")
    if isinstance(cmd, str):
        cmd = cmd.strip()
        if not cmd or len(cmd) > MAX_COMMAND or "\x00" in cmd:
            raise ValueError("%s的 command 不能为空，最长 %d 个字符" % (where, MAX_COMMAND))
    elif isinstance(cmd, list):
        if not cmd or len(cmd) > 40 or not all(isinstance(c, str) and "\x00" not in c for c in cmd) \
                or not cmd[0].strip() or sum(len(c) for c in cmd) > MAX_COMMAND:
            raise ValueError("%s的 command 写成列表时，每一项都要是字符串，第一项是要运行的程序" % where)
        cmd = list(cmd)
    else:
        raise ValueError("%s的 command 应该是一条命令（字符串），或者 [程序, 参数…] 的列表" % where)
    name = r.get("name")
    if name is None or name == "":
        name = EVENTS[ev]["name"]
    if not isinstance(name, str) or len(name.strip()) > 60 or not name.strip() or "\n" in name:
        raise ValueError("%s的 name 应该是一行字，最多 60 个字" % where)
    match = r.get("match") or ""
    if not isinstance(match, str) or len(match) > 200 or "\n" in match:
        raise ValueError("%s的 match 应该是一行字，最多 200 个字符" % where)
    t = r.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not (1 <= t <= MAX_TIMEOUT):
        raise ValueError("%s的 timeout 应该是 1 到 %d 之间的秒数" % (where, MAX_TIMEOUT))
    for k in ("required", "enabled"):
        if k in r and not isinstance(r[k], bool):
            raise ValueError("%s的 %s 应该是 true 或 false" % (where, k))
    rid = r.get("id")
    if not (isinstance(rid, str) and ID_RE.match(rid)):
        # 手写在配置文件里、没给 id 的：按内容算一个，每次读出来都一样（"最近一次的结果"靠 id 对上）
        rid = "h_" + hashlib.sha1(json.dumps([ev, name, match, cmd], ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return {"id": rid, "name": name.strip(), "event": ev, "match": match.strip(), "command": cmd,
            "timeout": int(t) if float(t).is_integer() else float(t),
            "required": bool(r.get("required", False)) and EVENTS[ev]["kind"] == "gate",
            "enabled": bool(r.get("enabled", True))}


def script_paths(cfg, root=None, app_dir=None):
    """钩子命令里提到的、确实存在的文件（多半是脚本）。Agent 的写工具不许改它们（kb.own_violation）：
    一条用来把关的钩子，不能被它把关的对象改掉。相对路径按当前工作文件夹算（钩子就是在那里运行的）。"""
    out = set()
    try:
        rules = cfg.get("hooks", "rules") or []
    except Exception:
        return out
    known = {"CA_PYTHON": sys.executable, "CA_APP_DIR": app_dir or "", "CA_WORKSPACE": root or ""}
    for r in rules if isinstance(rules, list) else []:
        cmd = r.get("command") if isinstance(r, dict) else None
        if isinstance(cmd, str):
            try:
                toks = shlex.split(cmd, posix=os.name != "nt")
            except ValueError:
                toks = cmd.split()
        elif isinstance(cmd, list):
            toks = [c for c in cmd if isinstance(c, str)]
        else:
            continue
        for t in toks[:40]:
            t = t.strip("\"'")
            if not t or len(t) > 1024 or "\x00" in t:
                continue
            for k, v in known.items():
                if v:
                    t = t.replace("${%s}" % k, v).replace("$%s" % k, v).replace("%%%s%%" % k, v)
            p = os.path.expanduser(os.path.expandvars(t))
            if not os.path.isabs(p):
                if not root:
                    continue
                p = os.path.join(root, p)
            try:
                if os.path.isfile(p):
                    out.add(os.path.realpath(p))
            except (OSError, ValueError):
                pass
    out.discard(os.path.realpath(sys.executable))
    return out


def matches(rule, subject):
    """match 是用 | 隔开的几个通配写法（* ? [abc]），有一个对上就算；空着或 * 是全部。"""
    m = str(rule.get("match") or "").strip()
    if not m or m == "*":
        return True
    s = str(subject or "")
    return any(fnmatch.fnmatchcase(s, p.strip()) for p in m.split("|") if p.strip())


# ---------------- 跑一条命令 ----------------

def _text(b):
    return (b or b"").decode("utf-8", "replace")[:OUT_CHARS]


def run_command(rule, payload, env=None, cwd=None, should_stop=None):
    """跑一条钩子命令。返回 {"code", "stdout", "stderr", "ms", "error"}；error 非空表示没跑成（超时、启动不了）。
    命令是字符串时交给系统的 shell；是列表时直接执行（不经过 shell）。这次的情况只从标准输入给，
    绝不拼进命令里（里面有模型写的内容，拼进去就成了命令注入）。"""
    cmd = rule.get("command")
    shell = isinstance(cmd, str)
    if not shell:
        cmd = [os.path.expanduser(cmd[0])] + list(cmd[1:])
    timeout = rule.get("timeout") or DEFAULT_TIMEOUT
    full_env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for k, v in (env or {}).items():
        if v is not None:
            full_env[k] = str(v)
    data = json.dumps(payload, ensure_ascii=True, default=str).encode("ascii")
    kw = cancellation.child_options()
    if not (cwd and os.path.isdir(cwd)):
        cwd = os.path.expanduser("~")
    t0 = time.time()
    res = {"code": None, "stdout": "", "stderr": "", "ms": 0, "error": ""}
    if should_stop is not None and should_stop():
        return dict(res, error="操作已中断，未启动钩子。", cancelled=True)
    try:
        p = subprocess.Popen(cmd, shell=shell, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             cwd=cwd, env=full_env, **kw)
    except (OSError, ValueError) as e:
        res["error"] = "启动不了：%s" % e
        return res
    try:
        out, err = cancellation.communicate(p, data, timeout, should_stop)
        res.update(code=p.returncode, stdout=_text(out), stderr=_text(err))
    except (subprocess.TimeoutExpired, cancellation.Cancelled) as exc:
        cancellation.kill_child(p)
        try:
            out, err = p.communicate(timeout=3)
        except Exception:
            out, err = b"", b""
        res.update(stdout=_text(out), stderr=_text(err), error="超过 %s 秒没有跑完，已经停掉" % ("%g" % timeout))
        if isinstance(exc, cancellation.Cancelled):
            res.update(cancelled=True, error="钩子运行已中断。")
    except Exception as e:
        cancellation.kill_child(p)
        res["error"] = "运行出错：%s" % e
    res["ms"] = int((time.time() - t0) * 1000)
    return res


def interpret(rule, res):
    """把命令的结果翻成 {"decision": None | "deny" | "ask", "reason", "context", "error"}。
    也认 Claude Code（hookSpecificOutput.permissionDecision / additionalContext）和 Hermes（action: block, message）的写法。
    "allow"、"approve" 不认：钩子只能收紧。"""
    out = {"decision": None, "reason": "", "context": "", "error": ""}
    if res.get("error"):
        out["error"] = res["error"]
    elif res.get("code") == 2:
        out["decision"] = "deny"
        out["reason"] = (res.get("stderr") or res.get("stdout") or "").strip()[:REASON_CHARS]
    elif res.get("code") != 0:
        out["error"] = "退出码 %s%s" % (res.get("code"), ("：" + res["stderr"].strip()[:200]) if (res.get("stderr") or "").strip() else "")
    else:
        s = (res.get("stdout") or "").strip()
        d = None
        if s.startswith("{"):
            try:
                d = json.loads(s)
            except ValueError:
                d = None
        if isinstance(d, dict):
            hso = d.get("hookSpecificOutput") if isinstance(d.get("hookSpecificOutput"), dict) else {}
            dec = d.get("decision") or d.get("action") or hso.get("permissionDecision")
            dec = str(dec).lower() if isinstance(dec, str) else ""
            if dec in ("deny", "block"):
                out["decision"] = "deny"
            elif dec == "ask":
                out["decision"] = "ask"
            reason = d.get("reason") or d.get("message") or hso.get("permissionDecisionReason") or ""
            ctx = d.get("context") or d.get("additionalContext") or hso.get("additionalContext") or ""
            out["reason"] = str(reason).strip()[:REASON_CHARS] if isinstance(reason, (str, int, float)) else ""
            out["context"] = str(ctx).strip()[:CONTEXT_CHARS] if isinstance(ctx, (str, int, float)) else ""
    if out["error"] and rule.get("required") and EVENTS.get(rule.get("event"), {}).get("kind") == "gate":
        out["decision"] = "deny"
        out["reason"] = "这条钩子没有正常运行（%s），按设置这种情况也拦下" % out["error"]
    return out


def outcome_word(o):
    if o.get("decision") == "deny":
        return "deny"
    if o.get("error"):
        return "error"
    if o.get("decision") == "ask":
        return "ask"
    return "context" if o.get("context") else "ok"


SAMPLES = {
    "user_message": {"text": "帮我把这个月的报销汇总一下", "files": [], "images": 0},
    "pre_tool": {"tool": "run_python", "args": {"code": "print(1 + 1)"}, "risk": "exec", "sub_agent": False, "call_id": "call_test"},
    "post_tool": {"tool": "write_xlsx", "args": {"path": "汇总.xlsx", "sheets": []}, "risk": "create", "sub_agent": False,
                  "call_id": "call_test", "ok": True, "result": "已生成 汇总.xlsx", "result_truncated": False},
    "task_end": {"status": "done", "reason": "", "final": "汇总好了，在 汇总.xlsx。", "artifacts": ["汇总.xlsx"]},
    "needs_you": {"kind": "approval", "reason": "", "pending": [{"tool": "write_file", "risk": "overwrite"}]},
    "artifact": {"path": "汇总.xlsx", "abs_path": "", "version": 1},
}


# 设置页"从例子开始"里列的几条（脚本在程序文件夹的 examples/hooks/，每个脚本开头写着用法）
EXAMPLES = (
    {"file": "notify.py", "name": "做完了通知我", "event": "task_end", "match": "",
     "about": "一轮做完时，在电脑上弹一条通知（只有对话标题和一句状态）。"},
    {"file": "notify.py", "name": "等我处理时通知我", "event": "needs_you", "match": "",
     "about": "有一步等你批准、有问题等你回答时，弹一条通知。"},
    {"file": "guard_paths.py", "name": "锁住重要文件", "event": "pre_tool", "match": "write_*|edit_file|move_file|delete_file", "required": True,
     "about": "名单里的文件一律不许改，Office 文件每次都先问。名单写在脚本开头：先把脚本复制到别处、改成你的名单，再把命令里的位置换掉。"},
    {"file": "check_xlsx.py", "name": "检查生成的 Excel", "event": "post_tool", "match": "write_xlsx",
     "about": "每生成一个 Excel 就自动检查一遍（空表、公式引用错、错误值），有问题让 Agent 当场改。"},
    {"file": "archive.py", "name": "产出的文件存一份", "event": "artifact", "match": "",
     "about": "每产出一个文件，往「文档/Agent产出/日期」里存一份。"},
)


def examples(app_dir):
    """这台电脑上能直接用的例子：脚本在才列出来，命令按系统写好。"""
    d = os.path.join(app_dir or "", "examples", "hooks")
    fmt = '"%%CA_PYTHON%%" "%%CA_APP_DIR%%\\examples\\hooks\\%s"' if os.name == "nt" else '"$CA_PYTHON" "$CA_APP_DIR/examples/hooks/%s"'
    out = []
    for e in EXAMPLES:
        if os.path.isfile(os.path.join(d, e["file"])):
            out.append({"name": e["name"], "event": e["event"], "match": e["match"], "command": fmt % e["file"],
                        "required": bool(e.get("required")), "about": e["about"]})
    return out


# ---------------- 管理 ----------------

class Hooks:
    def __init__(self, rt):
        self.rt = rt
        self.lock = threading.Lock()
        self.log = collections.deque(maxlen=200)
        self.last = {}                              # 钩子 id → 最近一次的记录
        self.cache = collections.OrderedDict()      # (对话, 调用 id, 内容) → pre_tool 的结果（同一个调用只跑一次）
        self.q = None
        self.thread = None
        self.pending = 0
        self.idle = threading.Condition()

    # ---- 取规则 ----
    def conf(self):
        c = self.rt.cfg.get("hooks") if getattr(self.rt, "cfg", None) is not None else None
        return c if isinstance(c, dict) else {}

    def load(self):
        """(开没开, 整理过的规则, 写得不对的)。配置文件可以手改，所以每次用的时候都重新校验：
        写得不对的那一条不生效，并在设置页里指出来（不能让一条"出错也拦下"的钩子因为写错了字悄悄失效）。"""
        c = self.conf()
        rules, problems = [], []
        raw = c.get("rules")
        if raw is not None and not isinstance(raw, list):
            problems.append("hooks.rules 应该是列表")
            raw = []
        for i, r in enumerate(raw or []):
            try:
                rules.append(clean_rule(r, "第 %d 条钩子" % (i + 1)))
            except ValueError as e:
                problems.append(str(e))
        return bool(c.get("enabled", True)), rules, problems

    def rules(self, event, subject=None):
        on, rules, _ = self.load()
        if not on:
            return []
        return [r for r in rules if r["event"] == event and r["enabled"] and (subject is None or matches(r, subject))]

    # ---- 交给钩子的情况 ----
    def base(self, sid, event):
        p = {"event": event, "session_id": sid, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        try:
            s = self.rt.store.session(sid) if sid else None
            if s:
                ws = self.rt.store.workspace(s["workspace_id"])
                p.update(session_title=s.get("title") or "", mode=s.get("mode") or "cariai",
                         workspace=(ws or {}).get("path") or "", workspace_name=(ws or {}).get("name") or "")
        except Exception:
            pass
        try:
            p["approval_mode"] = self.rt.cfg.get("approval_mode") or "auto"
        except Exception:
            pass
        return p

    def env(self, rule, payload, test=False):
        """给钩子的环境变量。只放不含模型写的内容的几项（路径、名字、状态）；别的都在标准输入的 JSON 里。
        CA_PYTHON 是程序自己用的 Python（装着 openpyxl 这些库），CA_APP_DIR 是程序所在的文件夹（examples/hooks 在里面）。"""
        return {"CA_HOOK_EVENT": payload.get("event"), "CA_HOOK_NAME": rule.get("name"),
                "CA_SESSION_ID": payload.get("session_id"), "CA_WORKSPACE": payload.get("workspace"),
                "CA_TOOL": payload.get("tool"), "CA_ARTIFACT": payload.get("abs_path"), "CA_STATUS": payload.get("status"),
                "CA_PYTHON": sys.executable, "CA_APP_DIR": getattr(self.rt, "app_dir", None),
                "CA_HOOK_TEST": "1" if test else None}

    def run(self, rule, payload, subject="", ctx=None):
        """跑一条、记一笔。返回 interpret 的结果。"""
        payload = dict(payload, hook=rule.get("name") or "")
        stop = (lambda: cancellation.stopped(ctx)) if ctx is not None else None
        res = run_command(rule, payload, self.env(rule, payload), payload.get("workspace"), stop)
        o = interpret(rule, res)
        if res.get("cancelled"):
            o.update(decision="deny", reason=res["error"], cancelled=True)
        self.record(rule, payload.get("event"), subject, res, o)
        return o

    def record(self, rule, event, subject, res, o):
        e = {"ts": time.time(), "id": rule.get("id"), "name": rule.get("name"), "event": event, "subject": str(subject or "")[:120],
             "code": res.get("code"), "ms": res.get("ms"), "outcome": outcome_word(o),
             "detail": (o.get("error") or o.get("reason") or "")[:300]}
        with self.lock:
            self.log.append(e)
            if rule.get("id"):
                self.last[rule["id"]] = e
            try:
                path = os.path.join(self.rt.cfg.home, LOG_FILE)
                if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
                    os.replace(path, path + ".1")
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            except Exception:
                pass
        return e

    # ---- 能拦的 ----
    def pre_tool(self, ctx, tool, args, risk, call_id=None):
        """工具执行之前（批准之前）。返回 None，或 {"decision": "deny" | "ask", "hook": 名字, "reason": 原因, "text": 给模型的话}。"""
        name = getattr(tool, "name", "") or ""
        rules = self.rules("pre_tool", name)
        if not rules:
            return None
        key = None
        if call_id:
            # 有些模型（和演示模型）给的调用 id 很短，不同对话里会重复：连对话、工具名、参数一起当钥匙
            try:
                digest = hashlib.sha1(json.dumps([name, args], sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
            except Exception:
                digest = ""
            key = (getattr(ctx, "sid", None), call_id, digest)
            with self.lock:
                if key in self.cache:
                    return self.cache[key]
        sub = bool(getattr(ctx, "is_sub", False))
        payload = self.base(getattr(ctx, "sid", None), "pre_tool")
        payload.update(tool=name, args=args if isinstance(args, dict) else {}, risk=risk, sub_agent=sub, call_id=call_id)
        got = None
        for r in rules:
            o = self.run(r, payload, name, ctx)
            reason = o["reason"] or NO_REASON
            if o["decision"] == "deny":
                got = {"decision": "deny", "hook": r["name"], "reason": reason, "text": DENY_TEXT % (r["name"], reason)}
                break
            if o["decision"] == "ask" and got is None:
                if sub:
                    got = {"decision": "deny", "hook": r["name"], "reason": reason, "text": SUB_ASK_TEXT % (r["name"], reason)}
                    break
                got = {"decision": "ask", "hook": r["name"], "reason": reason, "text": ""}
        if key:
            with self.lock:
                self.cache[key] = got
                while len(self.cache) > 300:
                    self.cache.popitem(last=False)
        return got

    def user_message(self, sid, text, files=None, images=None):
        """发消息之前。拦下就抛 HookDenied；否则返回要补充给模型的话（没有就是空字符串）。"""
        rules = self.rules("user_message")
        if not rules:
            return ""
        payload = self.base(sid, "user_message")
        payload.update(text=text or "", files=list(files or []), images=len(images or []))
        parts = []
        for r in rules:
            o = self.run(r, payload)
            if o["decision"] == "deny":
                raise HookDenied("消息没有发出去。钩子「%s」拦下了它：%s" % (r["name"], o["reason"] or NO_REASON))
            if o["context"]:
                parts.append(CONTEXT_HEAD % r["name"] + "\n" + o["context"])
        return "\n".join(parts)

    # ---- 能补充的 ----
    def post_tool(self, ctx, tool, args, text, call_id=None):
        """工具成功执行之后。返回要接在结果后面给模型看的话（没有就是空字符串）。"""
        name = getattr(tool, "name", "") or ""
        rules = self.rules("post_tool", name)
        if not rules:
            return ""
        text = text if isinstance(text, str) else str(text)
        payload = self.base(getattr(ctx, "sid", None), "post_tool")
        payload.update(tool=name, args=args if isinstance(args, dict) else {}, sub_agent=bool(getattr(ctx, "is_sub", False)),
                       call_id=call_id, ok=True, result=text[:RESULT_CHARS], result_truncated=len(text) > RESULT_CHARS)
        parts = []
        for r in rules:
            o = self.run(r, payload, name, ctx)
            if o.get("cancelled"):
                break
            extra = o["context"] or (o["reason"] if o["decision"] == "deny" else "")      # 退出码 2：标准错误里的话给模型看
            if extra:
                parts.append(CONTEXT_HEAD % r["name"] + "\n" + extra[:CONTEXT_CHARS])
        return ("\n" + "\n".join(parts)) if parts else ""

    # ---- 只通知的 ----
    def on_event(self, ev):
        """rt.emit 每写一条 status / artifact 事件就调一次。只判断要不要跑、排个队，不在这里跑。"""
        t, p = ev.get("type"), ev.get("payload") or {}
        if t == "artifact":
            event, subject = "artifact", p.get("path") or ""
        elif t == "status":
            st = p.get("status")
            if st in ("done", "failed", "cancelled"):
                event, subject = "task_end", st
            elif st in ("waiting_approval", "waiting_input", "paused"):
                if st == "paused" and p.get("reason") == "用户暂停":
                    return
                event, subject = "needs_you", {"waiting_approval": "approval", "waiting_input": "question", "paused": "paused"}[st]
            else:
                return
        else:
            return
        rules = self.rules(event, subject)
        if not rules:
            return
        with self.idle:
            self.pending += 1
            if self.thread is None or not self.thread.is_alive():
                self.q = queue.Queue()
                self.thread = threading.Thread(target=self._loop, args=(self.q,), name="hooks", daemon=True)
                self.thread.start()
            self.q.put((event, subject, rules, ev))

    def _loop(self, q):
        while True:
            item = q.get()
            if item is None:
                return
            try:
                self._notify(*item)
            except Exception:
                traceback.print_exc()
            finally:
                with self.idle:
                    self.pending -= 1
                    self.idle.notify_all()

    def _notify(self, event, subject, rules, ev):
        if getattr(self.rt, "closing", False):
            return
        sid, p = ev.get("session_id"), ev.get("payload") or {}
        store = self.rt.store
        s = store.session(sid) if sid else None
        if not s or s.get("parent_id"):
            return                           # 派出去的助手的状态变化不通知
        payload = self.base(sid, event)
        if event == "artifact":
            root = payload.get("workspace") or ""
            payload.update(path=p.get("path") or "", version=p.get("version"),
                           abs_path=os.path.join(root, p.get("path") or "") if root else "")
        elif event == "task_end":
            final = ""
            for e in reversed(store.events(sid, types=("assistant_message",))):
                c = (e.get("payload") or {}).get("content")
                if isinstance(c, str) and c.strip() and not (e["payload"].get("tool_calls")):
                    final = c.strip()[:4000]
                    break
            arts = [r["path"] for r in store.q("SELECT DISTINCT path FROM artifacts WHERE session_id=? ORDER BY path", (sid,))]
            payload.update(status=subject, reason=p.get("reason") or "", final=final, artifacts=arts)
        else:
            pend = [{"tool": a["tool"], "risk": a["risk"]} for a in store.actions(sid, states=("awaiting",))]
            payload.update(kind=subject, reason=p.get("reason") or "", pending=pend)
        for r in rules:
            if getattr(self.rt, "closing", False):
                return
            self.run(r, payload, subject)

    def drain(self, timeout=10.0):
        """等后台排队的通知钩子都跑完（测试用）。"""
        end = time.time() + timeout
        with self.idle:
            while self.pending > 0:
                left = end - time.time()
                if left <= 0:
                    return False
                self.idle.wait(left)
        return True

    def stop(self):
        q = self.q
        if q is not None:
            q.put(None)

    # ---- 给界面 ----
    def public(self):
        on, rules, problems = self.load()
        with self.lock:
            last = dict(self.last)
            log = list(self.log)[-30:]
        return {"enabled": on, "rules": [dict(r, last=last.get(r["id"])) for r in rules], "problems": problems,
                "events": [dict(v, id=k) for k, v in EVENTS.items()], "log": log[::-1],
                "log_file": os.path.join(self.rt.cfg.home, LOG_FILE), "examples": examples(getattr(self.rt, "app_dir", None))}

    def sample(self, rule):
        """试一下用的样例情况。尽量挑一个对得上这条钩子 match 的（填了 write_* 就拿 write_file 来试），
        一个都对不上时照旧用默认的样例，并告诉界面（多半是名字写错了）。返回 (样例, 对不对得上)。"""
        ev = rule["event"]
        p = copy.deepcopy(SAMPLES[ev])
        key = EVENTS[ev]["match"]
        if not key or matches(rule, p.get(key)):
            return p, True
        alts = [a.strip() for a in rule["match"].split("|") if a.strip()]
        cand = None
        if key == "tool":
            try:
                from .tools import REGISTRY
                t = next((REGISTRY[n] for n in REGISTRY if matches(rule, n)), None)
            except Exception:
                t = None
            if t is not None:
                p.update(tool=t.name, risk=getattr(t, "risk", "") or "", args={})
                return p, True
        elif key == "status":
            cand = next((x for x in ("done", "failed", "cancelled") if matches(rule, x)), None)
        elif key == "kind":
            cand = next((x for x in ("approval", "question", "paused") if matches(rule, x)), None)
        elif key == "path":
            for a in alts:
                tail = a[1:] if a.startswith("*.") else a
                if not re.search(r"[*?\[]", tail):
                    cand = ("汇总" + tail) if a.startswith("*.") else a
                    break
        if cand is None:
            return p, False
        p[key] = cand
        if ev == "task_end":
            p["artifacts"] = p["artifacts"] if cand == "done" else []
            p["reason"] = "" if cand == "done" else ("模型服务连不上" if cand == "failed" else "用户取消")
        return p, True

    def test(self, rule):
        """用一份样例情况跑一次（设置页的"试一下"）。不记进最近一次的结果。"""
        rule = clean_rule(rule)
        sample, matched = self.sample(rule)
        payload = self.base(None, rule["event"])
        payload.update(sample, session_id="s_test", session_title="试运行", hook=rule["name"], test=True)
        ws = None
        try:
            wss = self.rt.store.workspaces()
            ws = wss[0] if wss else None
        except Exception:
            pass
        if ws:
            payload.update(workspace=ws["path"], workspace_name=ws.get("name") or "")
            if rule["event"] == "artifact":
                payload["abs_path"] = os.path.join(ws["path"], payload["path"])
        res = run_command(rule, payload, self.env(rule, payload, test=True), payload.get("workspace"))
        o = interpret(rule, res)
        return {"code": res["code"], "ms": res["ms"], "stdout": res["stdout"][:4000], "stderr": res["stderr"][:4000],
                "error": o["error"], "outcome": outcome_word(o), "decision": o["decision"], "reason": o["reason"],
                "context": o["context"], "payload": payload, "matched": matched}


def get(rt):
    """运行时上的那一份；测试里自己拼的运行时没有时现建一个。"""
    m = getattr(rt, "hooks", None)
    if m is None:
        m = Hooks(rt)
        try:
            rt.hooks = m
        except Exception:
            pass
    return m


# ---- 两个内核调用的入口：钩子这一层出任何意外都不许影响内核，所以这里把异常全吞掉 ----

def pre_tool(ctx, tool, args, risk, call_id=None):
    rt = getattr(ctx, "rt", None)
    if rt is None:
        return None
    try:
        return get(rt).pre_tool(ctx, tool, args, risk, call_id)
    except Exception:
        traceback.print_exc()
        return None


def post_tool(ctx, tool, args, text, call_id=None):
    """执行成功后，读取用户配置的钩子补充的信息。插话在动作结果提交时处理。"""
    rt = getattr(ctx, "rt", None)
    if rt is not None:
        try:
            return get(rt).post_tool(ctx, tool, args, text, call_id) or ""
        except Exception:
            traceback.print_exc()
    return ""
