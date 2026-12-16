"""PTC 与普通工具并存。调度限定在当前工作区，嵌套调用使用相同的权限、动作账本和恢复路径。"""
from __future__ import annotations

import hashlib
import json
import os

from .. import policy, program, readledger, toolflow
from ..store import digest_of
from . import REGISTRY, I, O, S, ToolError, WithImage, tool

READ = {"read_file", "excel_inspect", "excel_read"}
EXPORT = {"document_convert", "document_recalculate"}
WRITE = {"write_file", "write_docx", "write_xlsx"} | EXPORT
DESCRIPTION = (
    '受限表达式，禁循环。逐项授权，限20次，路径仅工作区字面量。可用 const 暂存计算值。'
    'const t=await tools.excel_read({path:"a.xlsx",sheet:"表"});return sheetSummary(t,"金额","编号"); '
    '并行 const [a,b]=await Promise.all([tools.read_file({path:"a"}),tools.read_file({path:"b"})]);'
    'return [a.text,b.text]; JSON、字段、length、+、pluck、join、stringify、sum(t.records,"列")。返回数据不写文件。'
    'excel_inspect 仅表头。分段和扫描件用普通工具。预览仅 return await tools.document_render(...)。'
    '末步限写一次 write_file(txt/md/json)、write_docx、write_xlsx(无公式)、document_convert 或 document_recalculate。'
)


def _path(ctx, step, key="path"):
    raw = step.arguments.get(key)
    if not isinstance(raw, str) or not raw.strip() or os.path.isabs(raw) or "\0" in raw:
        program.invalid("路径必须直接填写工作区相对路径。")
    from .. import doctext
    if doctext.split_raw(raw)[1] or doctext.split_view(raw)[1]:
        program.invalid("请使用普通读取工具处理分段视图。")
    resolved = policy.resolve(ctx.root, raw, write=True)
    if step.tool == "write_file" and os.path.splitext(resolved)[1].lower() not in (".txt", ".md", ".json"):
        program.invalid("组合中的 write_file 只写 txt、md、json。")
    return resolved


def _bindings(ctx, plan):
    signatures, sources = {}, set()
    for group in plan.groups:
        for step in group:
            name = step.tool
            if name == "document_render" and step.variable != "$result":
                program.invalid("仅允许在 return await 中直接返回预览图片。")
            if name not in READ | WRITE | {"document_render"}:
                program.invalid("只能调用已绑定的本地文档工具。")
            spec = ctx.runner.tools.get(name)
            if ctx.store.tool_setting(name) == "deny":
                raise ToolError("程序所需的工具已禁用。", code="disabled")
            if not spec or spec is not REGISTRY.get(name):
                raise ToolError("当前任务没有该工具。", code="tool_not_found")
            path = _path(ctx, step)
            if name in EXPORT:
                sources.add(os.path.normcase(path))
                path = _path(ctx, step, "output_path")
            if name in WRITE:
                if group is not plan.groups[-1] or len(group) != 1 or plan.locals.get(len(plan.groups)):
                    program.invalid("只允许最后一步单独写入一次。")
                if os.path.normcase(path) in sources:
                    program.invalid("不得将结果写回本程序的输入文件，请另选路径。")
            else:
                sources.add(os.path.normcase(path))
            signatures[name] = spec.schema()
    # 进程重启若绑定的参数契约有变化，不解释旧程序为另一个操作。
    fingerprint = hashlib.sha256(json.dumps([1, signatures], sort_keys=True).encode()).hexdigest()
    a = ctx.store.action(ctx.action_id)
    marker = {"ptc_bindings": fingerprint}
    if a.get("result") and a["result"] != marker:
        raise ToolError("组合工具定义有变，后续操作已停止。请核实此前的动作。", code="stale")
    if a["state"] != "running":
        raise ToolError("组合任务已失效。", code="stale")
    ctx.store.set_action(a["id"], "running", marker)
    return signatures, a["revision"]


def _active(ctx, revision):
    from ..loop import Interrupt, Shutdown
    if ctx.rt.closing:
        raise Shutdown()
    outer = ctx.runner
    if hasattr(outer, "check_flags"):
        outer.check_flags()               # LangGraph 交给图恢复
    else:
        flag = outer._check_flags()
        if flag:
            raise Interrupt(flag)
    if ctx.store.session(ctx.sid)["revision"] != revision:
        raise ToolError("员工要求有变，未继续组合调用。", code="stale")
    if ctx.store.tool_setting("run_code") == "deny":
        raise ToolError("组合工具已禁用，后续步骤已取消。", code="disabled")


def _recheck(ctx, sources):
    for path, version in sources.items():
        try:
            if readledger.version(policy.resolve(ctx.root, path)) == version:
                continue
        except (OSError, policy.PathError):
            pass
        raise ToolError("输入文件已变化，组合结果未核实。请重新读取。", code="stale")


def close_pending(rt, sid, aid):
    """父程序在恢复时已不再有效，收回还没执行的原卡，不能留下能点击的旧批准。"""
    with rt.cv:
        events = []
        with rt.store.tx():
            for a in rt.store.actions(sid, ("proposed", "awaiting", "approved")):
                if not (a.get("call_id") or "").startswith("ptc_" + aid + "_"):
                    continue
                rt.store.set_action(a["id"], "voided")
                rt.store.audit(sid, a, "组合已停止", "未执行")
                events.append(rt.store.add_event(sid, "approval_decided",
                              {"action_id": a["id"], "allow": False, "always": False, "by": "stale"}))
        for event in events:
            rt._publish_stored(event)
        if events:
            rt.cv.notify_all()


def _receipt(ctx, call, revision):
    row = ctx.store.one("SELECT payload FROM events WHERE session_id=? AND type='tool_result' "
                        "AND json_extract(payload,'$.call_id')=? ORDER BY seq LIMIT 1", (ctx.sid, call["id"]))
    if not row:
        return None
    p = json.loads(row["payload"])
    if p.get("parent_action_id") != ctx.action_id or p.get("tool") != call["name"]:
        raise ToolError("程序步骤回执归属不符。", code="approval_mismatch")
    if not p.get("ok"):
        raise ToolError("%s 未完成，已停止后续步骤。%s" % (call["name"], p.get("content", "")[:400]),
                        code=p.get("code") or "tool_error")
    a = ctx.store.action(p["action_id"])
    if (not a or a["session_id"] != ctx.sid or a["state"] != "done" or a["call_id"] != call["id"]
            or a["revision"] != revision or a["tool"] != call["name"] or a["args"] != call["arguments"]
            or a["digest"] != digest_of(call["name"], call["arguments"], revision)):
        raise ToolError("已保存的步骤与本次参数不一致。", code="approval_mismatch")
    try:
        value = json.loads(p["content"])
    except (TypeError, ValueError):
        raise ToolError("子调用结果包含附加说明或不完整，已停止组合。请直接核实该项。", code="incomplete_input") from None
    if p.get("truncated") or not isinstance(value, dict) or any(value.get(k) for k in (
            "truncated", "next_offset", "next_start", "next_row_offset", "next_path", "visual_pending",
            "unread_pages", "limited_sheets")):
        raise ToolError("上一步尚需翻页、续读或查看图片，已停止组合。请用普通工具补齐。", code="incomplete_input")
    if call["name"] == "excel_inspect":
        # 薄表和大表的表头查询语义一致。提取字段或统计须改用 excel_read。
        for sheet in value["sheets"]:
            sheet.pop("sample", None)
    return program.limited(value), p.get("source_version"), p.get("images") or p.get("image")


def _validate_return(plan, step, args, values):
    """在不可撤回的操作前，先用已知的写入回执结构检查最后的字段引用、类型和组合大小。"""
    if step.variable == "$result":
        return
    dst = args["output_path"] if step.tool in EXPORT else args["path"]
    receipt = {"path": dst, "version": 1}
    if step.tool in EXPORT:
        fmt = os.path.splitext(dst)[1].lower()[1:]
        receipt.update(source=args["path"], format=fmt, engine="LibreOffice")
        if fmt in ("csv", "xlsx"):
            receipt.update(formulas=0)
        if fmt == "csv":
            receipt.update(rows=0, sheet=args.get("sheet", ""))
        if fmt == "pdf":
            receipt.update(pages=1)
    else:
        receipt.update(previous_saved_as=None)
        if step.tool == "write_file":
            receipt.update(chars=len(args["content"]))
        elif step.tool == "write_xlsx":
            receipt.update(sheets=len(args["sheets"]), cells=0)
        else:
            receipt.update(blocks=0)
    program.resolve(plan.result, {**values, step.variable:receipt})


def _no_formula(value):
    if isinstance(value, list):
        for v in value:
            _no_formula(v)
    elif isinstance(value, dict):
        for v in value.values():
            _no_formula(v)
    elif isinstance(value, str) and value.lstrip().startswith("="):
        program.invalid("组合生成的工作簿禁止写入公式。")


@tool("run_code", DESCRIPTION, {"code": S("双引号字符串")}, risk="none",
      output=O({"calls": I(""), "result": {}, "notice": S("")}, required=["calls", "result"]))
def run_code(ctx, code):
    from ..loop import Runner
    plan = program.Program(code)
    bindings, revision = _bindings(ctx, plan)
    values, computed, sources, n = {}, {}, {}, 0
    if not plan.groups:
        _active(ctx, revision)
        plan.bind_local(0, values, computed)
        return {"calls": 0, "result": program.resolve(plan.result, values),
                "notice": "仅格式化了数据，未写入任何文件。若员工要求另存 JSON，请直接调用 write_file，给出路径和完整内容。"}
    inner = Runner(ctx.rt, ctx.sid, None, ctl=ctx.runner.ctl, program=(ctx, bindings))

    def verify_inputs():
        # 审批卡可能停留很久。备份和最终安装前都要检查输入与当前权限。
        if ctx.store.session(ctx.sid)["revision"] != revision:
            raise ToolError("员工要求有变，组合停止。", code="stale")
        if any(ctx.store.tool_setting(k) == "deny" for k in ("run_code", *bindings)):
            raise ToolError("程序使用的工具已禁用。", code="disabled")
        _recheck(ctx, sources)

    inner.ctx.verify_inputs = verify_inputs
    inner.ctx.program_call_id = ctx.call_id
    images = None
    try:
        for index, group in enumerate(plan.groups):
            _active(ctx, revision)
            plan.bind_local(index, values, computed)
            calls = []
            for step in group:
                args = program.resolve(step.arguments, values)
                if step.tool == "write_xlsx":
                    _no_formula(args)
                n += 1
                call = {"id": "ptc_%s_%d" % (ctx.action_id, n), "name": step.tool, "arguments": args,
                        "parent_action_id": ctx.action_id}
                issue = toolflow.input_issue(inner, call)
                if issue:
                    raise ToolError(str(issue), code=issue.code)
                if step.tool in READ and (args.get("offset", 0) or args.get("row_offset", 0)
                                          or args.get("start", 1) != 1):
                    raise ToolError("组合内不能跳过开头，请用普通工具分段核对。", code="incomplete_input")
                if step.tool in WRITE:
                    _validate_return(plan, step, args, values)
                calls.append(call)
            for i, call in enumerate(calls):
                _active(ctx, revision)
                result = _receipt(ctx, call, revision)
                if result is None:
                    verify_inputs()
                    if call["name"] in ("write_docx", "write_xlsx"):
                        # 组合开始时尚无本组回执。交付前按实际返回的文件、工作表和页段再核对；
                        # 已有回执的写入仅恢复结果，不二次提交。
                        from .. import completion
                        try:
                            pending = completion.before_delivery(ctx, [call], "arguments", ())
                        except completion.Unfinished as exc:
                            raise ToolError(str(exc), code="incomplete_input") from None
                        if pending:
                            raise ToolError(pending[0], code="incomplete_input")
                    # 独立读可批量。该组没有写入，下一组只有在本组回执全部核实后才开始。
                    inner.handle_call(ctx.store.session(ctx.sid), {"revision": revision}, calls[i:])
                    _active(ctx, revision)
                    result = _receipt(ctx, call, revision)
                    if result is None:
                        raise ToolError("没有可核实的工具回执。请检查现场，不要重复提交。", code="unknown_result")
                value, version, images = result
                if call["name"] in READ:
                    if not version:
                        raise ToolError("缺少输入文件版本。", code="incomplete_input")
                    sources[call["arguments"]["path"]] = version
                values[group[i].variable] = value
        plan.bind_local(len(plan.groups), values, computed)
        _recheck(ctx, sources)
        reply = {"calls": n, "result": program.resolve(plan.result, values)}
        if images:
            return WithImage(json.dumps(reply, ensure_ascii=False, separators=(",", ":")), images)
        return reply
    except ToolError as exc:
        # 工具可能已提交，但回执受钩子、恢复期间输入改变或临界大小影响而不再能用于计算。
        # 不把这种情况报告成“没有写出”，也不指示模型重复执行写入。
        if n and any(step.tool in WRITE for step in plan.groups[-1]):
            written = ctx.store.one(
                "SELECT tool FROM actions WHERE session_id=? AND call_id=? AND state='done'",
                (ctx.sid, "ptc_%s_%d" % (ctx.action_id, n)))
            if written and written["tool"] in WRITE:
                raise ToolError("文件已经写出，组合返回结果未核实。请先查看成品，不要重复写入。"
                                + str(exc), code="committed_unverified") from None
        raise
    finally:
        ctx.runner.counters.waited += inner.counters.waited
