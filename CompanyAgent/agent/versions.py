"""文件的旧版本：列出来、恢复（版本 21）。

每次覆盖或删除文件之前，写文件的工具都会把旧的那份留在工作文件夹的 .agent/versions/（覆盖）或 .agent/trash/（删除）里，
名字是"相对路径（/ 换成 __）.年月日-时分秒"（agent/tools/fs.py 的 backup、delete_file）。以前只留不能恢复，这里补上：
- 列出一个文件留下的旧版本，或者列出哪些文件留有旧版本；
- 恢复成某一份。恢复之前把现在这份也留一份，所以恢复本身也能再撤回。

别家的做法：Hermes 的 checkpoints（影子 git 仓库，/rollback）、Goose 的文件改动回退、Claude Code 的 /rewind。
我们已经在逐个文件地留旧版本，就在这上面做，不引入 git。"""
from __future__ import annotations
import os, re, shutil, time

from . import policy

STAMP = re.compile(r"^(?P<name>.+)\.(?P<stamp>\d{8}-\d{6})$")
KINDS = (("versions", "version"), ("trash", "deleted"))      # 目录 → 这一份是怎么来的
MAX_LIST = 200


def _dir(root, sub):
    return os.path.join(root, policy.INTERNAL_DIR, sub)


def _key(rel):
    return rel.replace("\\", "/").strip("/").replace("/", "__")


def _when(stamp):
    try:
        return time.mktime(time.strptime(stamp, "%Y%m%d-%H%M%S"))
    except ValueError:
        return 0.0


def slot(root, sub, rel):
    """给 rel 的一份旧版本找个空位：<root>/.agent/<sub>/<路径>.<年月日-时分秒>。
    名字只精确到秒。同一秒里连着留几份时，后一份的时间往后挪一秒：这样不会互相盖掉，按名字排也还是先后顺序。"""
    d = _dir(root, sub)
    os.makedirs(d, exist_ok=True)
    key = _key(rel)
    last = max([x["at"] for x in _scan(root) if x["key"] == key] or [0.0])
    t = max(time.time(), last + 1)
    for _ in range(600):
        p = os.path.join(d, "%s.%s" % (key, time.strftime("%Y%m%d-%H%M%S", time.localtime(t))))
        if not os.path.lexists(p):
            return p
        t += 1
    raise OSError("留旧版本的位置都占满了：%s" % rel)


def _scan(root):
    """全部留下来的旧版本：[{id, key, kind, at, size}]，新的在前。"""
    out = []
    for sub, kind in KINDS:
        d = _dir(root, sub)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            m = STAMP.match(n)
            p = os.path.join(d, n)
            if not m or os.path.islink(p) or not os.path.isfile(p):
                continue
            out.append({"id": sub + "/" + n, "key": m.group("name"), "kind": kind, "at": _when(m.group("stamp")),
                        "size": os.path.getsize(p)})
    out.sort(key=lambda x: (-x["at"], x["id"]))
    return out


def list_versions(root, rel):
    """一个文件留下的旧版本，新的在前。"""
    key = _key(rel)
    return [{k: v for k, v in x.items() if k != "key"} for x in _scan(root) if x["key"] == key][:MAX_LIST]


def list_files(root):
    """哪些文件留有旧版本：[{path, count, last, exists}]，最近动过的在前。
    路径是从保存时的名字还原的（__ 换回 /）；文件名里本来就有 __ 的认不准，那种文件按名字找不到时标成不在。"""
    by = {}
    for x in _scan(root):
        e = by.setdefault(x["key"], {"path": x["key"].replace("__", "/"), "count": 0, "last": x["at"]})
        e["count"] += 1
    out = []
    for key, e in by.items():
        path = e["path"]
        if not os.path.isfile(os.path.join(root, path)) and os.path.isfile(os.path.join(root, key)):
            path = e["path"] = key                 # 名字里带 __ 的文件（在根目录下）
        e["exists"] = os.path.isfile(os.path.join(root, path))
        out.append(e)
    out.sort(key=lambda e: -e["last"])
    return out[:MAX_LIST]


class NoVersion(Exception):
    pass


def restore(root, rel, vid=None, backup=None):
    """把 rel 恢复成 vid 那一份（不填是最近的一份）。现在这份先用 backup(path) 留一份。
    返回 {"path", "from", "kind", "at", "saved"}；saved 是现在这份留到哪儿了（没有现在这份时是 None）。"""
    target = policy.resolve(root, rel, write=True)
    rel = policy.relpath(root, target)
    have = list_versions(root, rel)
    if not have:
        raise NoVersion("%s 没有留下旧版本（只有被覆盖或删除过的文件才有）。" % rel)
    pick = have[0]
    if vid:
        hit = [x for x in have if x["id"] == vid or x["id"].endswith("." + str(vid)) or x["id"].split("/", 1)[-1] == vid]
        if not hit:
            raise NoVersion("%s 没有这一份旧版本：%s。有的是：%s" % (rel, vid, "、".join(x["id"].rsplit(".", 1)[-1] for x in have[:8])))
        pick = hit[0]
    sub, name = pick["id"].split("/", 1)
    src = os.path.join(_dir(root, sub), name)
    base = os.path.realpath(_dir(root, sub))
    if os.path.dirname(os.path.realpath(src)) != base or not os.path.isfile(src):
        raise NoVersion("这一份旧版本不在了：%s" % pick["id"])
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".restore-tmp"
    shutil.copy2(src, tmp)                      # 先把要恢复的那份拿到手，再去留现在这份
    try:
        saved = backup(target) if (backup and os.path.isfile(target)) else None
        os.replace(tmp, target)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return {"path": rel, "from": pick["id"], "kind": pick["kind"], "at": pick["at"], "saved": saved}
