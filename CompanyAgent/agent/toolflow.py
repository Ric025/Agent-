"""两个内核共享工具参数检查、结果裁剪、插话、回执和审计。"""
from __future__ import annotations

import copy
import json
import os

from . import context, delegation, hooks, policy, reading
from .tools import REGISTRY, ToolError, unknown_args_text, validate

ERROR_CODES = frozenset((
    "tool_not_found", "disabled", "invalid_input", "invalid_output", "committed_unverified", "invalid_program", "incomplete_input",
    "scope_denied", "path_denied", "hook_denied", "approval_rejected", "approval_mismatch", "approval_changed",
    "not_requested",        # 全放行不弹卡：用户没要的删除、改原件、提交，系统不做（版本 39，agent/autonomy.py）
    "cancelled", "stale", "timeout", "unknown_result", "loop_guard", "internal_error", "tool_error",
    "destination_exists", "vision_required", "image_budget", "office_unavailable", "office_source_changed",
    "office_unsupported_format", "office_input_too_large", "office_output_too_large", "office_invalid_output",
    "office_invalid_document", "office_no_formulas", "office_conversion_failed", "office_timeout",
))


class Issue(str):
    """面向员工和模型的兼容文本。错误码单独持久化，不要求调用方解析中文。"""
    def __new__(cls, text, code="invalid_input"):
        value = super().__new__(cls, text)
        value.code = code
        return value


def failure(exc):
    if isinstance(exc, policy.PathError):
        return Issue(str(exc), "path_denied")
    if isinstance(exc, ToolError):
        return Issue(str(exc), exc.code)
    return Issue("工具内部错误：%s: %s" % (type(exc).__name__, exc), "internal_error")


def result_code(ok, content):
    if ok:
        return "ok"
    if isinstance(content, Issue):
        return content.code if content.code in ERROR_CODES else "tool_error"
    # 旧动作及取消、撤销等没有经过 handler 的本机固定回执。
    from . import loop, toolsets
    return {loop.UNKNOWN_TEXT: "unknown_result", loop.VOID_TEXT: "stale", loop.CANCEL_TEXT: "cancelled",
            loop.DISABLED_TEXT: "disabled", loop.DENIED_TEXT: "approval_rejected",
            loop.ORIGINAL_DENIED_TEXT: "approval_rejected", loop.MISMATCH_TEXT: "approval_mismatch",
            loop.DRIFT_TEXT: "approval_changed", toolsets.GUARD_TEXT: "loop_guard"}.get(content, "tool_error")


def retryable(tool, code):
    """仅表示可重新请求这一项，不会自动重试或重复提交写入。"""
    return (code in ("timeout", "office_timeout")
            and tool in ("read_file", "list_dir", "excel_read", "excel_inspect", "document_render"))


def result_details(name, text, truncated, fields):
    """只按模型实际收到的裁剪结果记范围，不重复保存正文。一次返回的区间不代表整份文件已核实。"""
    reads = ("read_file", "list_dir", "excel_read", "excel_inspect", "document_render")
    writes = ("write_file", "edit_file", "write_docx", "write_xlsx", "write_pptx", "xlsx_chart", "pptx_chart",
              "excel_diff", "document_convert", "document_recalculate")
    if name not in reads + writes:
        return fields
    from .readledger import parse
    data = parse(text)[0]
    out = dict(fields or {})
    if name in writes:
        path = data.get("output" if name == "excel_diff" else "path")
        if isinstance(path, str) and path and type(data.get("version")) is int and data["version"] > 0:
            out["delivery"] = {"path": path, "version": data["version"]}
        return out
    next_args = {}
    for key, arg in (("next_start", "start"), ("next_offset", "offset"), ("next_row_offset", "row_offset"),
                     ("next_path", "path"), ("visual_pending", "path"), ("pending_pages", "pages")):
        if data.get(key) is not None:
            next_args[arg] = data[key]
    info = {"partial":bool(truncated or next_args or data.get("truncated") or data.get("unread_pages")
                           or data.get("limited_sheets") or not data), "next":next_args}
    if isinstance(data.get("text"), str) and type(data.get("offset", 0)) is int:
        start = data.get("offset", 0)
        info["characters"] = [start, start + len(data["text"])]
    if name == "excel_read":
        info.update(start=data.get("start"), records=len(data.get("records") or []), total_rows=data.get("total_rows"))
    elif name == "excel_inspect":
        info.update(metadata_only=True)
    elif name == "list_dir":
        info.update(items=len(data.get("items") or []))
    elif name == "document_render":
        info.update(preview_only=True, pages=data.get("pages", []))
    elif data.get("view_pages"):
        info["view_pages"] = data["view_pages"]
    out["progress"] = info
    return out


def restored_text(result):
    text, code = result.get("content", ""), result.get("code")
    return Issue(text, code) if code and code != "ok" else text


def can_reenter(runner, action, call):
    """组合工具本身不提交写入。子动作仍逐个核对，只允许确定无副作用的未决读取重入。"""
    if action["tool"] == "run_code" and not runner.sub:
        return True
    if getattr(runner.ctx, "program_parent", None) and action["tool"] in delegation.READERS:
        return (action["risk"] == "read" and action["args"] == call.get("arguments")
                and not input_issue(runner, call))
    return delegation.can_reenter(runner.ctx, action)


def interrupted_child_read(runner, action, error):
    """暂停或退出时保留未返回的分组只读动作。解析错误、超时、终止和写入不得走此路径。"""
    if (not runner.sub or not isinstance(error, ToolError) or error.code != "cancelled"
            or action["tool"] not in delegation.READERS or action["risk"] != "read"
            or not delegation.can_reenter(runner.ctx, action)):
        return None
    with runner.rt.cv:
        live = runner.live()
        if live.cancel:
            return None
        if runner.rt.closing:
            return "shutdown"  # 与进程突然退出一致，未完成的读取留在 running，重启后重新校验。
        if live.pause:
            runner.store.set_action(action["id"], "approved")
            runner.store.audit(runner.sid, action, "暂停", "读取未提交，继续时重新核对权限")
            return "pause"
    return None


def check_output(tool, result):
    """在裁剪、附加钩子文字和记账之前检查原始返回。图片仍放在独立字段里。"""
    try:
        if getattr(tool, "output_schema", None):
            # 网页和技能正文即使很像 JSON 也是普通文本。Office 等结构化结果可由工具序列化后返回。
            decode = isinstance(result, str) and tool.output_schema.get("type") != "string"
            raw = json.loads(result) if decode else result
            if validate(tool.output_schema, raw, "结果"):
                raise ValueError()
            json.dumps(raw, allow_nan=False)
        extra = getattr(result, "extra", None)
        if extra is not None:
            if not isinstance(extra, dict):
                raise ValueError()
            json.dumps(extra, allow_nan=False)
        images = getattr(result, "images", None)
        if images and (not isinstance(images, (list, tuple)) or any(not isinstance(i, str) for i in images)):
            raise ValueError()
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ToolError("工具 %s 的返回格式异常，结果未采纳。请核实实际状态。" % tool.name,
                        code="invalid_output") from None


_DIRECT_EDITS = ("write_docx", "write_xlsx", "write_pptx", "write_file", "edit_file", "xlsx_chart", "pptx_chart")


def _rejected_original(ctx, path):
    """拒绝改原件后，换工具、换正文或重启不能让模型自己再弹一次同目标的确认框。
    只比较本轮路径，不打开文件，不取代真正执行前的权限与版本核验。
    """
    if not isinstance(path, str) or not path:
        return False
    rows = ctx.store.q(
        "SELECT a.tool,json_extract(a.args,'$.path') AS path FROM events e "
        "JOIN actions a ON a.id=json_extract(e.payload,'$.action_id') AND a.session_id=e.session_id "
        "WHERE e.session_id=? AND e.type='tool_result' AND a.risk='original' AND a.state='denied' "
        "AND json_extract(e.payload,'$.code')='approval_rejected' AND e.seq>COALESCE("
        "(SELECT MAX(seq) FROM events WHERE session_id=? AND type IN ('user_message','steer')),0)",
        (ctx.sid, ctx.sid))
    if not rows:
        return False

    def key(raw):
        return os.path.normcase(os.path.normpath(os.path.join(ctx.root, raw)))

    return any(r["tool"] in _DIRECT_EDITS and isinstance(r["path"], str) and key(path) == key(r["path"])
               for r in rows)


def input_issue(runner, entry):
    name = entry.get("name")
    tool = runner.tools.get(name)
    args = entry.get("arguments")
    if tool is None:
        code = "disabled" if runner.store.tool_setting(name) == "deny" else "tool_not_found"
        return Issue("没有这个工具：%s。可用的工具有：%s" % (name, "、".join(runner.tools)), code)
    if entry.get("error") or not isinstance(args, dict):
        return Issue("参数解析失败：%s。请输出合法的 JSON 对象作为参数。" % (entry.get("error") or "参数必须是对象"))
    if name in REGISTRY:
        extra = [k for k in args if k not in tool.props]
        if extra:
            return Issue(unknown_args_text(tool, extra))
    try:
        err = validate(tool.schema(), args)
    except Exception:
        # 外部连接器可能使用无法在本地检查的 schema。内置工具不能跳过检查。
        err = "工具参数格式无法校验" if name in REGISTRY else None
    if err:
        return Issue("参数有误：%s。请改正后重试。" % err)
    if runner.ctx.read_scope:
        err = delegation.scope_issue(runner.ctx, name, args)
        return Issue(err, "scope_denied") if err else None
    if name in _DIRECT_EDITS and _rejected_original(runner.ctx, args.get("path")):
        return Issue("本轮已拒绝修改这份原件，不要重复申请或换工具覆盖。保留原件，只在已授权的范围内继续。"
                     "无法完成时说明未完成的内容。", "approval_rejected")
    if name in ("write_xlsx", "write_docx"):
        from . import visualnotes
        problem = visualnotes.numbered_column_issue(runner.ctx, args, word=name == "write_docx")
        if problem:
            return Issue(problem, "invalid_input")
    return None


def commit(runner, action, call, decision, ok, full, *, image=None, extra=None):
    """仅在任务所属的调度线程执行。动作结果先提交，事件缺失时可据此恢复。"""
    from .loop import _args_digest, result_fields, write_result

    rt, sid, ctx = runner.rt, runner.sid, copy.copy(runner.ctx)
    name, args, aid, cid = action["tool"], action["args"], action["id"], call["id"]
    ctx.call_id, ctx.action_id = cid, aid  # 分组汇总的上限和归属由父动作确定
    tool = runner.tools[name]
    if ok and image and name != "document_render" and getattr(ctx, "program_parent", None):
        # 模型只见外层程序结果，未展示的图片不能替模型签收。
        ok, full = False, Issue("这份文件需要直接使用 read_file 看图。程序未核实图片内容。", "incomplete_input")
    limit = delegation.result_limit(ctx, name)
    if getattr(tool, "display", None) is not None:
        limit = max(limit, context.DISPLAY_RESULT_CHARS)
    truncated = len(full) > limit
    text = reading.limit_result(ctx, name, full, limit) if truncated else full
    if truncated and not ok:
        text = Issue(text, result_code(ok, full))
    fields = None
    if ok:
        fields = result_details(name, text, truncated, result_fields(extra, image))
        text += hooks.post_tool(ctx, tool, args, text, cid)
    text = rt.mq.record_action_result(ctx, aid, cid, ok, text, truncated, fields)
    write_result(rt, sid, call, ok, text, aid, truncated=truncated, extra=fields)
    runner.guard.record(name, args, ok, text)
    if ok and name == "skill_load":
        runner.toolset.after_skill_load((args or {}).get("name"))
    rt.store.audit(sid, rt.store.action(aid), decision, "成功" if ok else "失败",
                   "%s → %s" % (_args_digest(args), text[:150]))
    pause = None
    # 更新计划并没有完成受阻的操作。与 LangGraph 的 write_todos 保持一致。
    if ok and name == "todo_write":
        return text, None
    if ok or name != "read_file" or not reading.more_reads(rt.store, sid, cid):
        pause = runner.after(ok)
    return text, pause
