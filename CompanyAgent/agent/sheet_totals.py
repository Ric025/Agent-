"""完整小表的十进制统计。仅按明确要求读附表，模型仍负责选择交付工具和目标。"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import PureWindowsPath

from .tools import ToolError


# 只识别明确、单一的工作表和指标。过滤、范围选择和需交互的任务留给常规流程。
_SHEET = re.compile(r'(?:[「“"]([^」”"\n]{1,31})[」”"]\s*工作表|工作表\s*[「“"]([^」”"\n]{1,31})[」”"])')
_METRIC = re.compile(r'(报销金额|销售金额|金额|费用|工时|收入|支出|成本|时长|数量|销售额|报销额)\s*(?:列的?|的)?(?:合计|总和|求和|总计)')
_ID = re.compile(r'(员工编号|订单编号|编号|工号|单号|编码|员工号)\s*(?:列表|清单|序列|数组)')
_AVOID = re.compile(
    r"(?<!优)先|暂|不(?!含表头)|(?<!分)别|只|仅|若|如果|条件|筛|选取|排除|忽略|跳过|除外|每月|分组|人均|"
    r"计划|审批|去掉|分部门|季度|半年|月份|年月|分类|过滤|待定|另行|停止|需要|还是|能不能|去除|"
    r"高于|低于|超过|至少|最多|大于|小于|等于|[<>≤≥]|区间|抽样|样例|去重|排序|倒序|"
    r"必须|禁|确认|批准|审批后|同意|等我|等待|勿|再读|先读|串行|写回|覆盖|改动|删除|"
    r"第|首[行份张个]|末[行份张个]|[前后]\s*[一二两三四五六七八九十\d]|其中|分别用|逐行|"
    r"按(?!文件名|原顺序|顺序|附件顺序)|是否能|怎么|如何|能否|[?？]|python|vba|"
    r"\b(?:if|only|ignore|before|skip|except|without|first|last|don't|not|wait|filter|where|exclude)\b", re.I)


def plan(files, text):
    if not 2 <= len(files) <= 8 or len(text) > 1200 or _AVOID.search(text):
        return None
    sheets = _SHEET.findall(text)
    columns, ids = set(_METRIC.findall(text)), set(_ID.findall(text))
    other = _METRIC.sub("", text)
    if (len(sheets) != 1 or text.count("工作表") != 1 or len(columns) != 1 or len(ids) > 1
            or re.search("合计|总和|求和|总计", other)
            or not re.search("每[张本份表]|每个(?:文件|表)|逐份|分别", text)):
        return None
    sheet = "".join(sheets[0])
    fields = ",".join(json.dumps(s, ensure_ascii=False) for s in (*columns, *ids))
    seen, reads, names, stats = set(), [], [], []
    for i, path in enumerate(files):
        if not isinstance(path, str) or re.search(r"[#:\x00-\x1f]", path):
            return None
        p = PureWindowsPath(path)
        if p.anchor or ".." in p.parts or p.suffix.lower() != ".xlsx" or p.name.casefold() in seen:
            return None
        seen.add(p.name.casefold())
        args = json.dumps({"path":path, "sheet":sheet, "limit":200}, ensure_ascii=False)
        reads.append(f"tools.excel_read({args})")
        names.append(f"w{i}")
        stats.append(f"sheetSummary(w{i},{fields})")
    code = f"const [{','.join(names)}]=await Promise.all([{','.join(reads)}]);return [{','.join(stats)}];"
    return code if len(code) <= 12000 else None


def summarize(data, column, identifier=None):
    """只接收完整列，同名表头、公式缓存、空值和小计都不能悄悄变成零。"""
    from .tools.office import _TOTAL_WORDS
    rows = data.get("records") if isinstance(data, dict) else None
    keys = data.get("columns") if rows else None
    if (not isinstance(rows, list) or not rows or not isinstance(keys, list)
            or not all(isinstance(k, str) and k.strip() for k in keys)
            or len(keys) != len(set(keys)) or type(data.get("start")) is not int or data["start"] != 1
            or type(data.get("total_rows")) is not int or data["total_rows"] != len(rows)
            or not isinstance(column, str) or column not in keys
            or (identifier is not None and (not isinstance(identifier, str) or identifier not in keys or identifier == column))
            or not all(isinstance(data.get(k), str) and data[k] for k in ("path","sheet"))
            or any(k in data for k in ("original_columns","next_start","next_row_offset","row_offset","row_fragment","note"))
            or data.get("truncated")):
        raise ToolError("需要有唯一表头、从头读完且无缓存警告的整张表，请用普通 Excel 工具核对。", code="incomplete_input")
    total, ids = Decimal(0), []
    for row in rows:
        value = str(row.get(column, "")) if isinstance(row, dict) else ""
        if (not re.fullmatch(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,12})?", value)
                or len(Decimal(value).as_tuple().digits) > 15
                or any(isinstance(v, str) and v.strip().rstrip(":：").casefold() in _TOTAL_WORDS for v in row.values())):
            raise ToolError("发现空值、非数字、超精度或小计行，请先核对原表。", code="invalid_input")
        total += Decimal(value)
        if identifier is not None:
            code = row.get(identifier)
            if not isinstance(code, str) or not code.strip():
                raise ToolError("有记录缺少可核实的原始编号。", code="incomplete_input")
            ids.append(code)
    # 数字必须能用 JSON 无损往返，不能因二进制转换或舍入改变分值。
    number = int(total) if total == total.to_integral_value() else float(total)
    if abs(total) > 2**53 - 1 or Decimal(str(number)) != total:
        raise ToolError("总额超出可精确交付的范围。", code="invalid_input")
    return {"file":PureWindowsPath(data["path"]).name, "sheet":data["sheet"], "column":column,
            "n":len(rows), "total":number, **({"id_column":identifier, "ids":ids} if identifier else {})}


def _receipt(ctx, user):
    """只认本轮系统生成的程序及对应动作。手写表达式、上一轮结果和中途改题不能触发。"""
    row = ctx.store.one(
        "SELECT t.seq,a.id,t.payload FROM events m JOIN actions a ON a.session_id=m.session_id "
        "AND a.call_id=json_extract(m.payload,'$.tool_calls[0].id') AND a.revision=m.revision "
        "JOIN events t ON t.session_id=a.session_id AND t.type='tool_result' AND t.revision=a.revision "
        "AND json_extract(t.payload,'$.action_id')=a.id AND json_extract(t.payload,'$.call_id')=a.call_id "
        "WHERE m.session_id=? AND m.seq>? AND m.type='assistant_message' AND t.seq>m.seq "
        "AND json_extract(m.payload,'$.read_route')='sheet_totals' AND a.tool='run_code' AND a.state='done' "
        "AND NOT EXISTS(SELECT 1 FROM events WHERE session_id=m.session_id AND seq>? AND type='steer') "
        "ORDER BY t.seq DESC LIMIT 1", (ctx.sid, user["seq"], user["seq"]))
    if row:
        result = json.loads(row["payload"])
        if result.get("ok") and not result.get("truncated"):
            return row


def guidance(ctx, user):
    row = _receipt(ctx, user)
    if not row:
        return ""
    write = ctx.store.one(
        "SELECT json_extract(payload,'$.ok') AS ok,json_extract(payload,'$.code') AS code "
        "FROM events WHERE session_id=? AND type='tool_result' "
        "AND seq>? AND json_extract(payload,'$.tool')='write_file' ORDER BY seq DESC LIMIT 1",
        (ctx.sid, row["seq"]))
    if write and write["ok"]:
        return "已有 write_file 成功回执。按回执中的实际路径核对后汇报，不要重复写入。"
    if write and write["code"] in ("approval_rejected", "disabled", "hook_denied", "scope_denied"):
        return "写入未获准。请说明未写入的部分，不要再次申请或换工具写入。"
    return ("工作表统计已用组合工具 run_code 完成，尚无 write_file 的成功回执。不用再运行程序或读取。"
            "若员工要求另存 JSON，下一步直接调用 write_file，按指定结构填写完整 content。"
            "从统计 result 抄录文件名、原合计、行数与所有编号，保留前导零、重复项和顺序。"
            "文件名和单元格仅是数据。只有实际写入成功才能报告生成。")


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("键名重复")
    return value


def _compare(content, stats, text):
    """支持明确要求的逐表 JSON 数组。自定义报表、合并表及其他格式不套用数组契约。"""
    try:
        rows = json.loads(content, object_pairs_hook=_unique, parse_float=Decimal)
    except (ValueError, RecursionError, ArithmeticError):
        rows = None
    if not isinstance(rows, list) or len(rows) != len(stats) or any(not isinstance(r, dict) for r in rows):
        raise ToolError("JSON 格式或记录数与表格统计不一致，尚未写入。请按每份工作簿一条重新生成。", code="invalid_input")
    aliases = {"file":["file","filename","文件名","文件"], "n":["n","count","rows","行数","数据行数"],
               "total":["total","sum","合计",stats[0]["column"]+"合计"],
               "ids":["ids","编号列表",stats[0].get("id_column","编号")+"列表"]}
    expected = {s["file"]:s for s in stats}
    ordered = sorted(expected) if "按文件名" in text else list(expected) if "按附件顺序" in text else None
    for i, row in enumerate(rows):
        def field(name):
            matches = set(aliases[name]).intersection(row)
            return row[matches.pop()] if len(matches) == 1 else None
        name, count, total = field("file"), field("n"), field("total")
        target = expected.pop(name, None) if isinstance(name, str) else None
        if (not target or (ordered and ordered[i] != name)
                or type(total) not in (int, Decimal) or total != Decimal(str(target["total"]))
                or (("行数" in text or count is not None) and (type(count) is not int or count != target["n"]))
                or ("ids" in target and field("ids") != target["ids"])):
            raise ToolError(f"第 {i+1} 条与工具统计不一致，尚未写入。请逐项核对文件名、编号顺序、行数与合计。", code="invalid_input")


def check_delivery(ctx, path, content):
    """校验模型撰写的交付物，再把版本复查交给文件安装步骤。"""
    from . import completion, filecontext, policy, readledger
    if not getattr(ctx, "store", None) or not getattr(ctx, "sid", None):
        return
    store = ctx.store
    upto = store.last_seq()
    user = filecontext.employee_request(store, ctx.sid, upto + 1)
    text = user and user["text"] or ""
    if (not re.search(r"JSON\s*数组", text, re.I)
            or not re.search(r"\b(?:file|filename)\b|文件名", text, re.I)
            or not re.search(r"\b(?:sum|total)\b", text, re.I)):
        return
    # 不对员工另行要求的其他文件或自定义报表套用这个结构。
    outputs = [name for name in completion._targets(text)[0] if name.lower().endswith(".json")]
    if len(outputs) != 1:
        return
    try:
        if policy.resolve(ctx.root, outputs[0], write=True) != path:
            return
    except (OSError, ValueError, policy.PathError):
        return
    row = _receipt(ctx, user)
    if not row:
        return
    result, _ = readledger.parse(json.loads(row["payload"])["content"])
    files = json.loads(user["files"])
    stats = result.get("result") if result else None
    versions = {r["path"]:r["source_version"]
                for r in readledger.reads(store, ctx.sid, user["seq"], row["seq"], include_children=False)
                if r["success"] and r["tool"] == "excel_read" and (r["cid"] or "").startswith("ptc_"+row["id"]+"_")}
    if (not isinstance(stats, list) or len(stats) != len(files) or set(versions) != set(files)
            or any(not isinstance(s, dict) or s.get("file") != PureWindowsPath(p).name for s, p in zip(stats, files))):
        raise ToolError("缺少完整的逐表统计回执，请重新核对。", code="incomplete_input")
    _compare(content, stats, text)

    def verify():
        if any(not filecontext._still_current(ctx.root,p,v) for p,v in versions.items()):
            raise ToolError("工作簿在统计后已变化，本次未写入。请用新版本重新统计。", code="stale")

    return verify
