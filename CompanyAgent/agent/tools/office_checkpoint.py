"""独立 Office 副本的两阶段回执。窗口操作绝不进入该恢复路径。"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import stat
import tempfile

from . import ToolError, fs
from .. import policy, versions
from ..native import office, stopped
from ..store import digest_of

TOOLS = ("desktop_word", "desktop_excel")


def _turn(ctx):
    row = ctx.store.one("SELECT MAX(seq) AS n FROM events WHERE session_id=? AND type='user_message'", (ctx.sid,))
    return row["n"] or 0


def _version(ctx, rel):
    return (fs._latest(ctx, rel) or {}).get("version", 0)


def _stamp(path):
    try:
        return list(versions.stamp(os.stat(path, follow_symlinks=False)))
    except FileNotFoundError:
        return None


def _tag(action):
    return "f_office_" + action["id"]


def _private_root(home):
    return os.path.join(os.path.realpath(home), "office-work")


def _remove_private(home, info):
    """只清理本应用创建的这一个随机目录中的已知副本。绝不遍历、递归删除或跟随重定向。"""
    try:
        name, dev, inode = info
        if not re.fullmatch(r"op-[a-z0-9_]{8,32}", name):
            return
        folder = os.path.join(_private_root(home), name)
        if os.path.normcase(os.path.realpath(folder)) != os.path.normcase(folder):
            return
        st = os.stat(folder, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (dev, inode):
            return
        for file in ("input.docx", "input.xlsx", "output.docx", "output.xlsx"):
            path = os.path.join(folder, file)
            try:
                st = os.stat(path, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    os.unlink(path)
            except OSError:
                pass
        os.rmdir(folder)
    except (OSError, TypeError, ValueError):
        pass  # 仍有句柄、其他文件或记录不完整时保持原状


@contextmanager
def scratch(home):
    base = _private_root(home)
    os.makedirs(base, mode=0o700, exist_ok=True)
    if os.path.normcase(os.path.realpath(base)) != os.path.normcase(base):
        raise ToolError("无法确认 Office 工作副本目录，未操作。")
    tmp = tempfile.mkdtemp(prefix="op-", dir=base)
    st = os.stat(tmp, follow_symlinks=False)
    info = [os.path.basename(tmp), st.st_dev, st.st_ino]
    try:
        yield tmp, info
    finally:
        _remove_private(home, info)


def cleanup_interrupted(rt):
    """启动恢复只清理曾落盘的隔离副本，不读取工作区，也不启动应用。"""
    for row in rt.store.q("SELECT id,session_id FROM actions WHERE state='running' "
                          "AND tool IN ('desktop_word','desktop_excel') AND result IS NOT NULL"):
        if row["session_id"] in rt.lives:
            continue
        action = rt.store.action(row["id"])
        rec = (action.get("result") or {}).get("office") or {}
        if rec.get("action") == action["id"] and rec.get("digest") == action["digest"] and rec.get("scratch"):
            _remove_private(rt.cfg.home, rec["scratch"])


def _same_edit(previous, action):
    """参数写法可变。只比较同一成品同一动作，不把改数值、改类型、换工作表当作重发。"""
    def path(value):
        return os.path.normcase(value.replace("\\", "/"))

    def paragraphs(value):
        return (value or "").replace("\r\n", "\n").replace("\r", "\n")

    def same_cell(x, y):
        # 此处比较用户要求的写入值，不能使用 COM 读回浮点数时的容差，也不能把 True 当成 1。
        return x == y and (type(x) is type(y) or (type(x) in (float, int) and type(y) in (float, int)))

    a, b = previous["args"], action["args"]
    if a["action"] != b["action"] or path(a["path"]) != path(b["path"]):
        return False
    # 另存副本后又原地追加也会重复。切换到第三份来源不认为等价。
    if path(b.get("source") or b["path"]) not in (path(a.get("source") or a["path"]), path(a["path"])):
        return False
    if action["tool"] == "desktop_word":
        return all(paragraphs(a.get(k)) == paragraphs(b.get(k)) for k in ("text", "find"))
    reply = (previous.get("result") or {}).get("content") or "{}"
    try:
        receipt = json.loads(reply)
    except (ValueError, TypeError):
        receipt = {}
    if not isinstance(receipt, dict):
        receipt = {}
    if a.get("sheet") != b.get("sheet") and not (
            receipt.get("first_sheet") is True and {a.get("sheet"), b.get("sheet")} == {None, receipt.get("sheet")}):
        return False

    def plan(args):
        return office.excel_plan(args["action"], args.get("sheet"), args.get("address"), args["rows"])

    left, right = plan(a), plan(b)
    if left["bounds"] != right["bounds"]:
        return False
    # excel_plan 已核实每行等宽、实际行列数与区域一致。按位置比对整块，不能只比较共同前缀。
    return all(same_cell(value, right["rows"][i][j])
               for i, row in enumerate(left["rows"]) for j, value in enumerate(row))


def duplicate(ctx, rel):
    """同一轮丢失答复后，有的模型会换调用号重发整个写入。保留第一份成品，不静默追加两次。"""
    action = ctx.store.action(ctx.action_id) if ctx.action_id else None
    if not action:
        return
    rows = ctx.store.q(
        "SELECT a.id,a.state,a.digest FROM actions a JOIN events e ON e.session_id=a.session_id "
        "AND e.type='tool_started' AND json_extract(e.payload,'$.action_id')=a.id "
        "WHERE a.session_id=? AND a.tool=? AND a.id!=? AND e.seq>? AND (a.state IN ('done','unknown') "
        "OR (a.state='failed' AND EXISTS (SELECT 1 FROM artifacts f WHERE f.id='f_office_'||a.id "
        "AND f.session_id=a.session_id))) "
        "AND (a.digest=? OR a.state='unknown' OR 'f_office_'||a.id=(SELECT id FROM artifacts "
        "WHERE workspace_id=? AND path=? ORDER BY version DESC,created DESC,rowid DESC LIMIT 1)) "
        "ORDER BY e.seq DESC", (ctx.sid, action["tool"], action["id"], _turn(ctx),
                                action["digest"], ctx.ws["id"], rel))
    for old in rows:
        if old["digest"] != action["digest"] and not _same_edit(ctx.store.action(old["id"]), action):
            continue
        why = {"done": "已有成功回执", "failed": "已有成品登记"}.get(old["state"], "上次结果未知")
        raise ToolError("本轮相同写入%s，已阻止重复操作。请读取目标核实，需要再次写入时请员工另行发起。" % why)


class Receipt:
    def __init__(self, ctx, dst, before, src, original, note, scratch):
        self.ctx = ctx
        self.action = ctx.store.action(ctx.action_id) if ctx.action_id else None
        self.artifact_id = _tag(self.action) if self.action else None
        if not self.action:
            return
        rel = policy.relpath(ctx.root, dst)
        self.data = {"action": self.action["id"], "digest": self.action["digest"], "workspace": ctx.ws["id"],
                     "turn": _turn(ctx), "path": rel, "before": before, "stamp": _stamp(dst),
                     "version": _version(ctx, rel), "note": note, "scratch": scratch,
                     "source": policy.relpath(ctx.root, src) if src else None, "source_hash": original}
        self._mark("private")

    def _mark(self, phase):
        if self.action:
            self.ctx.store.set_action(self.action["id"], "running", {"office": dict(self.data, phase=phase)})

    def ready(self, payload):
        if self.action:
            json.dumps(payload, allow_nan=False)  # 交付前拒绝不合法的回执
            self.data["reply"] = payload
            self._mark("verified")

    def installed(self):
        """处理文件已安装但登记出错的情况。由原调用提交工具结果及排队插话。"""
        if not self.action or "reply" not in self.data:
            return None
        action = self.ctx.store.action(self.action["id"])
        call = {"id": self.action["call_id"], "name": self.action["tool"], "arguments": self.action["args"]}
        return _recover(self.ctx, action, call, reenter=False)


def reconcile(ctx, action, call, *, reenter=True):
    """只在原任务继续时核验。无可信回执、员工改动或正在接管时沿用结果未知。"""
    if not action or action["state"] != "running" or action["tool"] not in TOOLS:
        return action
    reply = _recover(ctx, action, call, reenter=reenter)
    if reply:
        text = json.dumps(reply, ensure_ascii=False, allow_nan=False)
        ctx.rt.mq.record_action_result(ctx, action["id"], action["call_id"], True, text, False, None)
        ctx.store.audit(ctx.sid, action, "恢复", "已核对 Office 回执和成品哈希，未重复写入")
    return ctx.store.action(action["id"])


def _recover(ctx, action, call, *, reenter):
    """核验相同动作、路径和内容版本。只有已安装的成品才能返回回执。"""
    if not action or action["state"] != "running" or action["tool"] not in TOOLS:
        return None
    from .desktop_office import _local, _fingerprint
    from .. import browser
    try:
        rec = (action["result"] or {}).get("office") or {}
        args = action["args"]
        app = action["tool"].removeprefix("desktop_")
        if (rec.get("phase") not in ("private", "verified") or action["session_id"] != ctx.sid or
                action["revision"] != ctx.store.session(ctx.sid)["revision"] or rec["turn"] != _turn(ctx) or
                rec["workspace"] != ctx.ws["id"] or rec["action"] != action["id"] or
                action["call_id"] != call.get("id") or action["tool"] != call.get("name") or
                args != call.get("arguments", call.get("args")) or rec["digest"] != action["digest"] or
                action["digest"] != digest_of(action["tool"], args, action["revision"]) or stopped(ctx)):
            return None
        browser.get(ctx.rt).agent_epoch(None)
        dst = _local(ctx, args["path"], app, write=args["action"] != "read")
        if policy.relpath(ctx.root, dst) != rec["path"]:
            return None
        current = _fingerprint(dst)
        src = None if args["action"] == "create" else _local(ctx, args.get("source") or args["path"], app, write=False)
        if (policy.relpath(ctx.root, src) if src else None) != rec["source"]:
            return None
        if src and os.path.normcase(dst) != os.path.normcase(src) and _fingerprint(src) != rec["source_hash"]:
            return None
        tag = _tag(action)
        row = ctx.store.one("SELECT * FROM artifacts WHERE id=?", (tag,))
        latest = _version(ctx, rec["path"])
        if (reenter and not row and latest == rec["version"] and current == rec["before"]
                and _stamp(dst) == rec["stamp"]):
            # 唯一可重入的区间是未发布、原件身份和内容都没变的隔离步骤。仍走内核的批准与风险复核。
            ctx.store.set_action(action["id"], "approved")
            ctx.store.audit(ctx.sid, action, "恢复", "原文件未变，重新处理隔离副本")
            return None
        reply = rec.get("reply") or {}
        if (rec["phase"] != "verified" or not current or not reply.get("reopened") or not reply.get("verified")
                or current != reply["sha256"] or reply["backend"] != office.APPS[app] or
                reply["action"] != args["action"] or reply["path"] != rec["path"]):
            return None
        protected = action["risk"] == "original"
        if not row:
            if latest != rec["version"] or current == rec["before"]:
                return None
            version = fs.publish(ctx, dst, rec["note"], expected_hash=current, protected=protected, artifact_id=tag)
        else:
            if (row["session_id"] != ctx.sid or row["workspace_id"] != ctx.ws["id"] or row["path"] != rec["path"]
                    or row["version"] != latest or latest != rec["version"] + 1
                    or row["hash"] != (None if protected else current) or row["size"] != os.stat(dst).st_size):
                return None
            version = row["version"]
            if not ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND type='artifact' "
                                 "AND json_extract(payload,'$.id')=?", (ctx.sid, tag)):
                ctx.emit("artifact", {"id": tag, "path": rec["path"], "version": version, "note": rec["note"],
                                      "delivered_hash": current})
        return dict(reply, version=version, recovered=True)
    except (OSError, ToolError, browser.EmployeeControl, KeyError, TypeError, ValueError):
        return None
