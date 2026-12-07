"""技能：一个文件夹加一份 SKILL.md（公开的 Agent Skills 格式）。

两个来源：程序目录下的 skills/ 是内置的（builtin），数据目录下的 skills/ 是用户的（user）：
用户同意后 Agent 存下的做法，和从外面装进来的技能包（agent/skillhub.py，文件夹里多一份 .install.json 记来源）。
重名时内置的优先：skill_save 不允许和内置技能重名，手工放进数据目录的同名技能也不会盖掉内置的。"""
from __future__ import annotations
import json, os, re, shutil, threading, time

# ---- 版本 27：学习闭环（照 Hermes 的 skill_manage、后台回顾和 curator） ----
USAGE_FILE = ".usage.json"          # 用户技能目录下的一份用量记录：{技能名: {use_count, last_used, patch_count, created, created_by, state, pinned}}
ARCHIVE_DIR = ".archive"            # 很久没用的自己学的技能挪到这里，不删
STALE_DAYS, ARCHIVE_DAYS = 45, 120  # Hermes 是 14 / 30 天；办公的事常常一个月、一个季度才做一次，放宽
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")          # 我们自己存技能时的名字（比规范的 64 个字符更紧）
SPEC_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")         # agentskills.io：小写字母、数字、单个短横线，不在两头
SPEC_FIELDS = ("name", "description", "license", "compatibility", "metadata", "allowed-tools")
DESC_CHARS, BODY_CHARS = 200, 6000


class SkillError(Exception):
    """存技能、改技能时不合规矩。文字是给模型（和用户）看的，写了怎么改正。"""


def _unq(v):
    """去掉 YAML 值两头的引号。双引号里认 \\" \\\\ \\n，单引号里两个单引号是一个。"""
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return v[1:-1].replace('\\"', '"').replace("\\n", " ").replace("\\\\", "\\")
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v.strip('"')


def parse(raw):
    """SKILL.md 的文字 → (元信息 dict, 正文)。元信息的值都是字符串。
    别人写的技能开头什么样的都有，这里认常见的几种 YAML 写法，认不出的不报错：
    - `description: 一句话`、带引号的、冒号后面换行接着写的；
    - `description: >` / `|` 后面缩进的几行（> 接成一行，| 保留换行）；
    - `modes:` 下面一行一个 `- hspace` 的列表（变成 "[hspace, …]"）；
    - `metadata:` 这种嵌套的一段：压成一行留着，不往里解析。"""
    meta, body = {}, raw
    m = re.match(r"^\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?(.*)$", raw, re.S)
    if not m:
        return meta, body
    body = m.group(2)
    lines = m.group(1).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#") or line[:1] in (" ", "\t") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        block = []
        while i < len(lines) and (lines[i][:1] in (" ", "\t") or not lines[i].strip()):
            block.append(lines[i].strip())
            i += 1
        if v[:1] in (">", "|") and len(v) <= 2:
            v = ("\n" if v[0] == "|" else " ").join(x for x in block if x or v[0] == "|").strip()
        elif v == "" and block:
            items = [x for x in block if x]
            if items and all(x.startswith("-") for x in items):
                v = "[" + ", ".join(_unq(x[1:]) for x in items) + "]"
            else:
                v = " ".join(items)
        else:
            if block and v[:1] not in ("[", "{"):
                v = (v + " " + " ".join(x for x in block if x)).strip()
            v = _unq(v)
        meta[k] = v
    return meta, body


def _installed(d):
    """技能文件夹里的 .install.json（从哪儿装的、校验值、什么时候）。没有或读不出来返回 None。"""
    try:
        with open(os.path.join(d, ".install.json"), encoding="utf-8") as f:
            info = json.load(f)
        return info if isinstance(info, dict) else None
    except (OSError, ValueError):
        return None


class Skills:
    def __init__(self, dirs):
        """dirs：目录列表。每项是路径，或 (路径, 来源)。只给路径时，第一个算内置，其余算用户的。"""
        self.dirs = []
        for i, d in enumerate(dirs):
            if isinstance(d, (tuple, list)):
                self.dirs.append((d[0], d[1]))
            else:
                self.dirs.append((d, "builtin" if i == 0 else "user"))
        self.lock = threading.Lock()
        self.items = {}
        self.reload()

    def reload(self):
        """重新读一遍技能目录。新字典建好后一次换上，读的人不会看到读了一半的状态。"""
        items = {}
        for d, source in self.dirs:
            if not os.path.isdir(d):
                continue
            for name in sorted(os.listdir(d)):
                f = os.path.join(d, name, "SKILL.md")
                if not os.path.isfile(f):
                    continue
                try:
                    with open(f, encoding="utf-8") as fh:
                        raw = fh.read()
                except (OSError, UnicodeDecodeError):
                    continue
                meta, body = parse(raw)
                key = meta.get("name") or name
                if key in items and items[key]["source"] == "builtin" and source != "builtin":
                    continue
                from .modes import parse_modes
                from .toolsets import parse_tools_meta
                # tools：技能要用的工具组或工具名（docs/借鉴开源项目.md 3.3 第 4 条），没写就是 None，按 toolsets.SKILL_GROUPS
                items[key] = {"name": key, "description": meta.get("description", ""), "body": body.strip(), "path": f,
                              "source": source, "dir": os.path.dirname(f), "modes": parse_modes(meta.get("modes")),
                              "tools": parse_tools_meta(meta.get("tools")),
                              "license": meta.get("license", ""), "compatibility": meta.get("compatibility", "")}
                # 从外面装进来的（agent/skillhub.py）：文件夹里有一份记来源的 .install.json
                info = _installed(os.path.dirname(f)) if source == "user" else None
                if info:
                    items[key]["installed"] = info
                    items[key]["origin"] = str(info.get("source") or "")
        # 用量和来历（版本 27）：自己学的（后台回顾存的）、用户让存的、用过几次、上次什么时候用
        use = self.usage_all()
        for key, it in items.items():
            u = use.get(key) if it["source"] == "user" else None
            u = u if isinstance(u, dict) else {}
            it["usage"] = u
            it["learned"] = u.get("created_by") == "agent"
            it["editable"] = it["source"] == "user" and not it.get("installed")
        with self.lock:
            self.items = items
        return self

    # ---------------- 用量记录 ----------------
    def _usage_path(self):
        d = self.dir_of("user")
        return os.path.join(d, USAGE_FILE) if d else None

    def usage_all(self):
        p = self._usage_path()
        if not p:
            return {}
        try:
            with open(p, encoding="utf-8") as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _usage_write(self, data):
        p = self._usage_path()
        if not p:
            return
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, p)

    def touch(self, name, kind, by=None, at=None):
        """记一笔：kind = create（by：agent 后台自己学的 / user 用户让存的）| use（skill_load 读了）| patch（改了）。
        只记用户目录里的技能（内置的不记）。"""
        sk = self.items.get(name)
        if kind != "create" and (not sk or sk["source"] != "user"):
            return
        at = float(at if at is not None else time.time())
        with self.lock:
            data = self.usage_all()
            u = data.get(name) if isinstance(data.get(name), dict) else {}
            if kind == "create":
                u.setdefault("created", at)
                if by and not u.get("created_by"):
                    u["created_by"] = by
            elif kind == "use":
                u["use_count"] = int(u.get("use_count") or 0) + 1
                u["last_used"] = at
            elif kind == "patch":
                u["patch_count"] = int(u.get("patch_count") or 0) + 1
                u["last_patched"] = at
            u["state"] = "active"
            data[name] = u
            self._usage_write(data)
        if sk is not None:
            sk["usage"] = u
            sk["learned"] = u.get("created_by") == "agent"

    def set_pinned(self, name, pinned):
        with self.lock:
            data = self.usage_all()
            u = data.get(name) if isinstance(data.get(name), dict) else {}
            u["pinned"] = bool(pinned)
            data[name] = u
            self._usage_write(data)
        if name in self.items:
            self.items[name]["usage"] = u

    def forget(self, name):
        with self.lock:
            data = self.usage_all()
            if data.pop(name, None) is not None:
                self._usage_write(data)

    def archive(self, name):
        """把一个用户目录里的技能挪进 .archive（不删）。返回挪到哪了；挪不了返回 None。"""
        sk = self.items.get(name)
        root = self.dir_of("user")
        if not sk or sk["source"] != "user" or not root or os.path.dirname(os.path.realpath(sk["dir"])) != os.path.realpath(root):
            return None
        dst_root = os.path.join(root, ARCHIVE_DIR)
        os.makedirs(dst_root, exist_ok=True)
        dst = os.path.join(dst_root, "%s-%s" % (name, time.strftime("%Y%m%d-%H%M%S")))
        shutil.move(sk["dir"], dst)
        with self.lock:
            data = self.usage_all()
            u = data.get(name) if isinstance(data.get(name), dict) else {}
            u.update({"state": "archived", "archived": time.time(), "archived_to": os.path.basename(dst)})
            data[name] = u
            self._usage_write(data)
        self.reload()
        return dst

    def curate(self, now=None, stale_days=STALE_DAYS, archive_days=ARCHIVE_DAYS):
        """整理自己学的技能（Hermes curator 里不用模型的那一半）：很久没用的标成 stale，更久的挪进 .archive。
        只动后台自己学的（created_by=agent）、没钉住的；用户让存的、装来的、内置的都不动。从没用过的按创建时间算。
        返回 {"stale": [...], "archived": [...]}。"""
        now = float(now if now is not None else time.time())
        out = {"stale": [], "archived": []}
        data = self.usage_all()
        for name, sk in list(self.items.items()):
            u = data.get(name) if isinstance(data.get(name), dict) else None
            if sk["source"] != "user" or sk.get("installed") or not u or u.get("created_by") != "agent" or u.get("pinned"):
                continue
            last = max(float(u.get("last_used") or 0), float(u.get("last_patched") or 0), float(u.get("created") or 0))
            if not last:
                continue
            idle = (now - last) / 86400.0
            if idle >= archive_days:
                if self.archive(name):
                    out["archived"].append(name)
            elif idle >= stale_days and u.get("state") != "stale":
                with self.lock:
                    d2 = self.usage_all()
                    if isinstance(d2.get(name), dict):
                        d2[name]["state"] = "stale"
                        self._usage_write(d2)
                sk["usage"] = dict(u, state="stale")
                out["stale"].append(name)
        return out

    def dir_of(self, source):
        """某个来源的目录（user：数据目录下的 skills/）。"""
        for d, s in self.dirs:
            if s == source:
                return d
        return None

    def get(self, name):
        return self.items.get(name)

    def names(self):
        return list(self.items)

    def index(self, mode=None):
        """技能清单。给了 mode 就只列这个模式的（元信息里写 modes: [hspace] 之类；不写两边都有）。
        origin：从外面装进来的技能的来源（例如 github.com/obra/superpowers），自己存的和内置的没有。"""
        from .modes import visible
        return [{"name": s["name"], "description": s["description"], "source": s["source"], "modes": list(s.get("modes") or []),
                 "origin": s.get("origin") or "",
                 # 版本 27：learned 后台自己学的；editable 能改（用户目录里、不是装来的）；用过几次、上次什么时候用、是不是很久没用
                 "learned": bool(s.get("learned")), "editable": bool(s.get("editable")),
                 "use_count": int((s.get("usage") or {}).get("use_count") or 0),
                 "last_used": (s.get("usage") or {}).get("last_used"),
                 "patch_count": int((s.get("usage") or {}).get("patch_count") or 0),
                 "stale": (s.get("usage") or {}).get("state") == "stale",
                 "pinned": bool((s.get("usage") or {}).get("pinned"))}
                for s in self.items.values() if mode is None or visible(mode, s.get("modes"))]

    def files(self, name):
        """一个技能文件夹里除了 SKILL.md 以外的文件（相对路径，排好序，最多 60 个）。技能正文里会提到它们。"""
        sk = self.items.get(name)
        if not sk:
            return []
        out = []
        for cur, dirs, names in os.walk(sk["dir"], followlinks=False):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__"))
            for n in sorted(names):
                rel = os.path.relpath(os.path.join(cur, n), sk["dir"]).replace(os.sep, "/")
                if rel == "SKILL.md" or n.startswith(".") or n.endswith((".bak", ".tmp")) or os.path.islink(os.path.join(cur, n)):
                    continue
                out.append(rel)
                if len(out) >= 60:
                    return out
        return out

    def read_file(self, name, rel):
        """读技能文件夹里的一个文件（文字）。只能读这个技能自己文件夹里面的；读不了返回 None。"""
        sk = self.items.get(name)
        if not sk or not rel:
            return None
        root = os.path.realpath(sk["dir"])
        p = os.path.realpath(os.path.join(root, *[x for x in rel.replace("\\", "/").split("/") if x]))
        try:
            if os.path.commonpath([root, p]) != root or not os.path.isfile(p) or os.path.getsize(p) > 2_000_000:
                return None
            with open(p, "rb") as f:
                raw = f.read()
        except (OSError, ValueError):
            return None
        if b"\x00" in raw[:4000]:
            return None
        return raw.decode("utf-8", "replace")


# ---------------- 存技能、改技能（对话里的工具和后台回顾共用） ----------------

def _scan(label, text):
    from . import memory as mem
    try:
        mem.scan(text, injection=False)      # 只查隐藏字符和密码密钥；技能本来就是指令，不查指令话术
    except mem.MemoryError as e:
        raise SkillError("技能的%s不能保存：%s。去掉这部分内容再保存（技能里不要写密码、密钥）。" % (label, e.data.get("reason") or e))


def _write_skill_md(path, name, desc, body):
    if os.path.isfile(path):
        shutil.copyfile(path, path + ".bak")     # 覆盖前留一份旧的
    text = "---\nname: %s\ndescription: %s\n---\n\n%s\n" % (name, desc, body)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def save_skill(skills, home, name, description, body, by="user"):
    """存到 <数据目录>/skills/<name>/SKILL.md（规格见 docs/记忆设计.md 9.1）。by：user（用户同意后存的）| agent（后台回顾自己学的）。
    后台自己学的不能盖掉用户让存的、装来的技能。返回 {"name", "description", "updated"}。"""
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise SkillError("技能名「%s」不合规：只能用小写英文字母、数字和短横线，以字母或数字开头，2 到 40 个字符，"
                         "例如 monthly-reconcile。换一个名字再保存。" % name)
    if not SPEC_NAME.match(name):
        raise SkillError("技能名「%s」不合规：短横线不能连着写，也不能放在末尾。换一个名字再保存。" % name)
    desc = re.sub(r"\s+", " ", description or "").strip()
    body = (body or "").strip()
    if not desc:
        raise SkillError("description 不能为空：用一句话写清这个技能管什么事、用户说什么话时该用。")
    if len(desc) > DESC_CHARS:
        raise SkillError("description 太长了（%d 个字，上限 %d）。压缩成一句话再保存。" % (len(desc), DESC_CHARS))
    if not body:
        raise SkillError("body 不能为空：写上适用场景、步骤、每步要检查什么、成品长什么样。")
    if len(body) > BODY_CHARS:
        raise SkillError("正文太长了（%d 个字，上限 %d）。只留步骤和检查要点，删掉例子和这一次的具体内容再保存。" % (len(body), BODY_CHARS))
    _scan("描述", desc)
    _scan("正文", body)
    cur = skills.get(name)
    if cur is not None and cur.get("source") == "builtin":
        raise SkillError("已经有一个内置技能叫 %s，不能覆盖。换一个名字再保存。" % name)
    if cur is not None and cur.get("installed"):
        raise SkillError("已经有一个从外面装进来的技能叫 %s，不能覆盖。换一个名字再保存。" % name)
    if cur is not None and by == "agent" and not cur.get("learned"):
        raise SkillError("已经有一个用户存的技能叫 %s。要改它里面的一处用 skill_patch；要新建就换一个名字。" % name)
    root = skills.dir_of("user") or os.path.join(home, "skills")
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "SKILL.md")
    updated = os.path.isfile(path)
    _write_skill_md(path, name, desc, body)
    skills.reload()
    skills.touch(name, "patch" if updated else "create", by=by)
    return {"name": name, "description": desc, "updated": updated}


def patch_skill(skills, name, old_text, new_text):
    """改技能正文里的一处：old_text 要在正文里正好出现一次，换成 new_text（空就是删掉这一处）。
    只能改用户目录里、不是装来的技能（自己学的、用户让存的）。改之前留一份 .bak。返回 {"name", "description", "updated": True}。"""
    sk = skills.get((name or "").strip())
    if not sk:
        raise SkillError("没有这个技能：%s。现有的技能：%s" % (name, "、".join(skills.names())))
    if sk["source"] != "user":
        raise SkillError("%s 是内置技能，不能改。要补充做法，用 skill_save 另存一个（换个名字）。" % sk["name"])
    if sk.get("installed"):
        raise SkillError("%s 是从外面装进来的技能，不能改（改了以后和来源对不上）。要补充做法，用 skill_save 另存一个。" % sk["name"])
    old = old_text if isinstance(old_text, str) else ""
    new = new_text if isinstance(new_text, str) else ""
    if not old.strip():
        raise SkillError("old_text 不能为空：写上正文里要改的那一段原文（照抄，包括标点）。")
    body = sk["body"]
    n = body.count(old)
    if n == 0 and body.count(old.strip()):
        old, n = old.strip(), body.count(old.strip())
    if n == 0:
        raise SkillError("正文里没有找到这段原文。先用 skill_load 读一遍 %s，照抄要改的那一段再试。" % sk["name"])
    if n > 1:
        raise SkillError("这段原文在正文里出现了 %d 次，分不清改哪一处。多抄几个字，让它只出现一次。" % n)
    out = body.replace(old, new, 1).strip()
    if not out:
        raise SkillError("改完以后正文是空的。要删掉整个技能请让用户在技能页里删。")
    if len(out) > BODY_CHARS:
        raise SkillError("改完以后正文太长了（%d 个字，上限 %d）。写短一点，或者顺手删掉过时的部分。" % (len(out), BODY_CHARS))
    _scan("正文", new)
    _write_skill_md(sk["path"], sk["name"], sk["description"], out)
    skills.reload()
    skills.touch(sk["name"], "patch")
    return {"name": sk["name"], "description": sk["description"], "updated": True}


def revert_skill(skills, name):
    """把技能改回上一份（SKILL.md.bak）。没有上一份返回 False。"""
    sk = skills.get(name)
    if not sk or sk["source"] != "user" or sk.get("installed"):
        return False
    bak = sk["path"] + ".bak"
    if not os.path.isfile(bak):
        return False
    tmp = sk["path"] + ".swap"
    shutil.copyfile(sk["path"], tmp)
    os.replace(bak, sk["path"])
    os.replace(tmp, bak)            # 现在这份变成"上一份"，还能再改回来
    skills.reload()
    return True


# ---------------- agentskills.io 规范核对 ----------------

def check_spec(dir_path):
    """照 Agent Skills 开放规范（agentskills.io/specification）核对一个技能文件夹。
    返回 {"ok": 合不合规, "problems": [不合规的地方], "extra": [规范以外的字段——我们或别家加的扩展，不算错]}。
    规范：name 必填，1–64 个字符，小写字母、数字、短横线，不以短横线开头结尾、不连写，和文件夹同名；
    description 必填，1–1024 个字符；license、compatibility（最多 500 个字符）、metadata、allowed-tools 可选。"""
    problems, extra = [], []
    f = os.path.join(dir_path, "SKILL.md")
    try:
        with open(f, encoding="utf-8") as fh:
            raw = fh.read()
    except (OSError, UnicodeDecodeError):
        return {"ok": False, "problems": ["没有 SKILL.md，或者它不是 UTF-8 文字"], "extra": []}
    if not re.match(r"^\ufeff?---[ \t]*\r?\n", raw):
        return {"ok": False, "problems": ["SKILL.md 开头没有 --- 包起来的元信息"], "extra": []}
    meta, _ = parse(raw)
    name, desc = meta.get("name", ""), meta.get("description", "")
    folder = os.path.basename(os.path.normpath(dir_path))
    if not name:
        problems.append("缺 name")
    else:
        if len(name) > 64:
            problems.append("name 超过 64 个字符")
        if not SPEC_NAME.match(name):
            problems.append("name 只能用小写字母、数字和短横线，短横线不能在两头、不能连写")
        if name != folder:
            problems.append("name（%s）和文件夹名（%s）不一样" % (name, folder))
    if not desc.strip():
        problems.append("缺 description")
    elif len(desc) > 1024:
        problems.append("description 超过 1024 个字符")
    if len(meta.get("compatibility", "")) > 500:
        problems.append("compatibility 超过 500 个字符")
    extra = [k for k in meta if k not in SPEC_FIELDS]
    return {"ok": not problems, "problems": problems, "extra": extra}

