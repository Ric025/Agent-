"""Word、Excel 原生工具。只有经过检查的工作副本能进入 Office，成品仍走原审批和版本机制。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from . import A, I, O, S, ToolError, WithData, tool
from . import fs, office_checkpoint
from .browser import agent_screen_tool
from .desktop import _disp, _driver, _enabled, _native
from .. import desktop, policy, readledger, versions
from ..native import office, packages, stopped


def _office_enabled(ctx, app):
    driver = desktop.current()
    return bool(driver and _enabled(ctx) and getattr(driver, "office", False)
                and (not hasattr(driver, "supports_office") or driver.supports_office(app)))


def _risk(ctx, args):
    if args.get("action") != "read" and fs.write_risk(ctx, args) == "original":
        return "original"
    return "exec"


_risk.shown = "exec"


def _display(app, args):
    what = {"read": "读取", "create": "新建", "append": "追加", "replace": "替换", "write": "写入"}
    preview = args.get("text", "")
    if args.get("rows"):
        preview = json.dumps(args["rows"], ensure_ascii=False)[:1800]
    elif args.get("find"):
        preview = "%s → %s" % (args["find"], preview)
    out = _disp("用 %s %s「%s」" % (app, what.get(args.get("action"), "处理"), args.get("path", "")), preview[:1800])
    out["page"] = " ".join(str(args.get(k) or "") for k in ("source", "sheet", "address")).strip()
    return out


def _local(ctx, path, app, *, write):
    suffix = ".docx" if app == "word" else ".xlsx"
    if (not isinstance(path, str) or not path.lower().endswith(suffix) or path.startswith(("/", "\\")) or
            re.search(r'[:*?"<>|\x00-\x1f]', path) or any(
                x in ("", ".", "..") or x.endswith((" ", ".")) or x.lower() == policy.INTERNAL_DIR or
                re.fullmatch(r"(?i)(?:con|aux|prn|nul|com[1-9]|lpt[1-9])(?:\..*)?", x)
                for x in re.split(r"[/\\]", path))):
        raise ToolError("请使用当前工作区内的普通 %s 相对路径。" % suffix)
    try:
        p = policy.resolve(ctx.root, path, write=write)
    except policy.PathError as exc:
        raise ToolError(str(exc)) from exc
    if (not p.lower().endswith(suffix) or policy.is_secret(p) or
            (policy.is_secret(p, (ctx.cfg.home,)) and not policy.is_secret(ctx.root, (ctx.cfg.home,)))):
        raise ToolError("不能操作此路径。")
    if os.path.normcase(os.path.abspath(os.path.join(os.path.realpath(ctx.root), path.replace("\\", "/")))) != os.path.normcase(p):
        raise ToolError("Office 不能通过链接或重定向目录操作文档。")
    return p


def _fingerprint(path):
    try:
        return fs._snapshot(path)[0]
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise ToolError("无法核对原文件，未修改。") from exc


def _summary(reply, rel, action):
    payload = dict(reply, path=rel, action=action)
    if len(json.dumps(payload, ensure_ascii=False)) > 18000:
        if action == "read":
            raise ToolError("所选区域过大，请按行列分块读取。")
        payload.pop("values", None)
        payload.pop("formulas", None)
        payload["note"] = "区域已逐项核对，具体单元格可按较小区域读取。"
    return payload


def _run(ctx, app, action, path, source, plan):
    writing = action != "read"
    if source is not None and action in ("read", "create"):
        raise ToolError("只读和新建不能指定 source。修改时指定 source 并用 path 另存。")
    dst = _local(ctx, path, app, write=writing)
    src = None if action == "create" else _local(ctx, source if source is not None else path, app, write=False)
    rel = policy.relpath(ctx.root, dst)
    def check_location():
        if writing:
            from .. import kb
            violation = kb.write_violation(ctx, "desktop_" + app, {"action": action, "path": rel}, "exec")
            if violation:
                raise ToolError(violation)

    check_location()
    with _driver(ctx).session(ctx) as d:
        if writing:
            office_checkpoint.duplicate(ctx, rel)
        if not writing and not os.path.isfile(dst):
            raise ToolError("找不到指定的工作区文件。")
        source_version = None if writing else readledger.version(dst)
        before = _fingerprint(dst)
        if action == "create" and before:
            raise ToolError("新建目标已经存在，请读取它或改用新文件名。")
        if writing and before:
            fs._check_change(ctx, dst)
        note = "经 %s 保存并重新核实" % app.title()
        job = dict(plan, action=action, app=app)
        original = (before if src == dst else _fingerprint(src)) if src else ""
        if src and not original:
            raise ToolError("找不到指定的工作区文件。")
        if src and os.path.getsize(src) > packages.MAX_FILE:
            raise ToolError("文件超过单次直接操作大小。")
        with office_checkpoint.scratch(ctx.cfg.home) as (tmp, scratch):
            receipt = office_checkpoint.Receipt(ctx, dst, before, src, original, note, scratch)
            suffix = Path(dst).suffix.lower()
            if src:
                job["input"] = os.path.join(tmp, "input" + suffix)
                versions.copy_to_stage(src, job["input"])
                if _fingerprint(job["input"]) != original:
                    raise ToolError("制作副本时原文件已变化。")
                structure = packages.check(job["input"], app, edit=plan if writing else None)
            if writing:
                job["output"] = os.path.join(tmp, "output" + suffix)
            if not callable(getattr(d, "office_call", None)):
                raise ToolError("当前桌面组件没有原生 Office 接口。")
            reply = _native(ctx, d.office_call, job)
            if reply.get("verified") is not True or reply.get("backend") != office.APPS[app]:
                raise ToolError("未获得 Office 的核实回执，未发布成品。")
            if stopped(ctx) or (src and _fingerprint(src) != original) or _fingerprint(dst) != before:
                raise ToolError("任务停止或文件已变化，结果未采用。")
            payload = _summary(reply, rel, action)
            if writing:
                saved = packages.check(job["output"], app, edit=plan if src else None)
                if (reply.get("reopened") is not True or not reply.get("sha256")
                        or _fingerprint(job["output"]) != reply["sha256"]):
                    raise ToolError("无法核实 Office 保存并重开的内容，未发布成品。")
                if src and (lost := structure - saved):
                    kinds = sorted({k[0] if isinstance(k, tuple) else k for k in lost})
                    raise ToolError("Office 另存后结构核对未通过（%s），未发布成品，原件未动。" % "、".join(kinds))

                def save(target):
                    check_location()
                    versions.copy_to_stage(job["output"], target)
                    if (_fingerprint(target) != reply["sha256"] or _fingerprint(dst) != before or
                            stopped(ctx) or (src and _fingerprint(src) != original)):
                        raise ToolError("文件在交付前已变化或任务被停止，未覆盖。")
                    receipt.ready(payload)

                try:
                    version, _ = fs.save_document(ctx, dst, save, note, artifact_id=receipt.artifact_id,
                                                  expected_hash=reply["sha256"])
                except Exception:
                    # 不再次调用 Office 或重写磁盘。仅在回执和实际安装的文件一致时补齐登记。
                    restored = receipt.installed()
                    if not restored:
                        raise
                    payload = restored
                else:
                    payload["version"] = version
            text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            if not writing:
                if readledger.version(dst) != source_version:
                    raise ToolError("读取期间 Office 文件发生变化，本次结果已丢弃。")
                return WithData(text, {"source_version": source_version, "source_local": True})
            return text


@tool("desktop_word", "直接调用本机 Microsoft Word，读写 .docx 正文。新建、追加或唯一替换，写后关闭重开核对。"
      "读完整正文需按 next_offset 连续读到末尾。修改已有文件优先 source 原件、path 新副本。普通读文件用 read_file。", {
          "action": S("读、新建、追加或替换", ["read", "create", "append", "replace"]),
          "path": S("工作区相对路径 .docx，读时是输入，写时是成品"),
          "source": S("追加或替换的来源 .docx，默认同 path"),
          "text": S("正文或新文字，换行表示分段"), "find": S("唯一待替换原文"), "offset": I("接上次 next_offset 读")},
      required=["action", "path"], risk=_risk, enabled=lambda c: _office_enabled(c, "word"),
      display=lambda c, a: _display("Word", a),
      output=O({"path": S(""), "action": S("")}))
@agent_screen_tool(desktop=True)
def desktop_word(ctx, action, path, text=None, find=None, source=None, offset=0):
    return _run(ctx, "word", action, path, source, office.word_plan(action, text, find, offset))


@tool("desktop_excel", "直接调用本机 Microsoft Excel，操作 .xlsx，计算后保存并重开核对。"
      "读取返回 sheet_names 和当前表的 used_range，完整读取请按表和区域分块。"
      "values 保留原值，display 为有差异的数字显示文本，errors 标出错误单元格，不得计为金额或零。"
      "修改原件优先 source 原件、path 新副本。支持本表运算、SUM、COUNT、MIN、MAX、AVERAGE、ROUND。", {
          "action": S("读取、新建或写入", ["read", "create", "write"]),
          "path": S("工作区相对路径 .xlsx，读时是输入，写时是成品"),
          "source": S("write 的来源 .xlsx，默认同 path"),
          "sheet": S("工作表名，默认第一张"), "address": S("起始格 A1 或 A1:C5 区域，读取默认 A1:J20"),
          "rows": A("写入的二维数组，参与计算的数量和金额用数字，编号用字符串，以 = 开头的字符串为公式。每批至多 1000 格",
                    A("", {"type": ["string", "number", "boolean", "null"]}))},
      required=["action", "path"], risk=_risk, enabled=lambda c: _office_enabled(c, "excel"),
      display=lambda c, a: _display("Excel", a),
      output=O({"path": S(""), "action": S("")}))
@agent_screen_tool(desktop=True)
def desktop_excel(ctx, action, path, sheet=None, address=None, rows=None, source=None):
    return _run(ctx, "excel", action, path, source, office.excel_plan(action, sheet, address, rows))
