"""Office 文档工具。数字由程序算，模型只负责说要比什么、要写什么。"""
from __future__ import annotations
import json, math, os, re
from collections import Counter
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
from . import tool, S, I, A, O, ToolError
from .. import cancellation, policy
from ..doctext import ExcelValues, UnverifiedCell
from .fs import save_document, write_risk, read_risk, checked_read, local_read_key


def _need(mod, pip):
    try:
        return __import__(mod)
    except ImportError:
        raise ToolError("缺少组件 %s，请先安装：pip install %s" % (mod, pip))


def _read_path(ctx, path):
    """读文件的路径：当前文件夹里的，或资料库里的（资料库名/相对路径）。资料库的解析由 agent.kb 负责。"""
    try:
        from ..kb import resolve_read
    except ImportError:
        return policy.resolve(ctx.root, path)
    return resolve_read(ctx, path)


def _shown(ctx, p, given):
    """给模型看的路径：在当前文件夹里就写相对路径，否则照用户给的写法（资料库路径）。"""
    return policy.workspace_relpath(ctx.root, p) or given


def _workbook_path(ctx, path):
    _need("openpyxl", "openpyxl")
    p = _read_path(ctx, path)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    return p


def _sheet(wb, name, path):
    if name in wb.sheetnames:
        return wb[name]
    raise ToolError("%s 里没有工作表「%s」，可用的有：%s" % (path, name, "、".join(wb.sheetnames)))


def _table_window(source, start=1, limit=None):
    """首个非空行是表头。单次遍历统计数据行总数，只保留请求中的行。"""
    header, rows, count = None, [], 0
    for n, row in enumerate(source, 1):
        cancellation.checkpoint()
        if not any(c is not None and str(c).strip() for c in row):
            continue
        if header is None:
            header = [("" if c is None else str(c).strip()) for c in row]
            continue
        # 首行可能比后面某行短。空表头列仍需可寻址，分页时也要保持相同列名。
        if len(row) > len(header):
            width = len(row)
            while width > len(header) and row[width - 1] is None:
                width -= 1
            header.extend([""] * (width - len(header)))
        count += 1
        if count >= start and (limit is None or len(rows) < limit):
            rows.append((n, list(row[:len(header)])))
    for _, cells in rows:
        cells.extend([None] * (len(header) - len(cells)))
    return header or [], rows, count


def _table(reader, ws):
    header, rows, _ = _table_window(reader.rows(ws))
    return _column_info(header)["columns"], rows


def _column_info(header):
    """JSON 键不能重复。原列名保留，冲突或空白时用列号消歧。"""
    used, reserved, keys = set(), Counter(map(_norm, header)), []
    for pos, name in enumerate(header, 1):
        key = name
        if not key or reserved[_norm(key)] > 1:
            key = (name + "（第%d列）" % pos) if name else "第%d列" % pos
            while _norm(key) in reserved or _norm(key) in used:
                key += "_"
        used.add(_norm(key))
        keys.append(key)
    return {"columns": keys, **({"original_columns": header} if keys != header else {})}


def _key(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _padded(v):
    # 员工号、单号以文本保留的前导零属于原值。普通数字与金额仍允许按数值比较。
    return isinstance(v, str) and re.fullmatch(r"0[0-9]+", v.strip()) is not None


def _verified(value, sheet, n, col):
    if isinstance(value, UnverifiedCell):
        from openpyxl.utils import get_column_letter
        raise ToolError("工作表「%s」的 %s%d 存在未计算公式或错误值。请先核实该格，不能按空白或零处理。"
                        % (sheet, get_column_letter(col + 1), n))
    return value


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return Decimal(repr(v)) if isinstance(v, float) else Decimal(v)
    s = str(v).strip().replace(",", "").replace("，", "").replace("¥", "").replace("￥", "")
    if not s or not re.fullmatch(r"[-+]?\d+(\.\d+)?", s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _show(v):
    if v is None:
        return ""
    if isinstance(v, float):
        from ..docparse import _cell
        return _cell(v)
    return str(v)


@tool("excel_inspect", "读表前先查工作表名、列名、行数和样例", {"path": S("xlsx 路径")}, risk=read_risk("path"),
      sub_ok=True, parallel_key=local_read_key, timeout=180,
      output=O({"path": S(""), "sheets": A("", {"type": "object"})}))
def excel_inspect(ctx, path):
    return checked_read(ctx, _read_path(ctx, path), _inspect, ctx, path)


def _inspect(p, ctx, path):
    _need("openpyxl", "openpyxl")
    sheets = []
    with ExcelValues(p) as reader:
        for ws in reader.book.worksheets:
            header, rows, total = _table_window(reader.rows(ws), limit=3)
            sheets.append({"name": ws.title, "rows": total, **_column_info(header),
                           "sample": [[_show(c) for c in r[:len(header)]] for _, r in rows],
                           **({"next_start": len(rows) + 1} if total > len(rows) else {})})
    return {"path": _shown(ctx, p, path), "sheets": sheets,
            **({"note": reader.CACHE_NOTE} if reader.cached else {})}


@tool("excel_read", "按工作表名分页读 xlsx，返回带列名的记录",
      {"path": S(""), "sheet": S(""), "start": I("起始数据行，默认1"), "limit": I("默认30，最多200"),
       "row_offset": I("仅填 next_row_offset，不递增")},
      required=["path", "sheet"], risk=read_risk("path"), sub_ok=True, parallel_key=local_read_key, timeout=180,
      output=O({"path": S(""), "sheet": S(""), "records": A("", {"type": "object"}), "total_rows": I("")}))
def excel_read(ctx, path, sheet, start=1, limit=30, row_offset=0):
    return checked_read(ctx, _read_path(ctx, path), _rows_window, ctx, path, sheet, start, limit, row_offset)


def _rows_window(p, ctx, path, sheet, start, limit, row_offset=0):
    from .. import context
    from . import to_text
    _need("openpyxl", "openpyxl")
    if type(row_offset) is not int or row_offset < 0:
        raise ToolError("行内续读位置 row_offset 应为非负整数。")
    limit = 1 if row_offset else max(1, min(int(limit or 30), 200))
    start = max(1, int(start or 1))
    with ExcelValues(p) as reader:
        sheets = [ws.title for ws in reader.book.worksheets]
        ws = _sheet(reader.book, sheet, path)
        header, part, total = _table_window(reader.rows(ws), start, limit)
    columns = _column_info(header)
    out = {"path": _shown(ctx, p, path), "sheet": sheet, "sheet_names": sheets,
           **columns, "total_rows": total, "start": start,
           **({"next_start": start + len(part)} if start + len(part) <= total else {}),
           "records": [dict(zip(columns["columns"], map(_show, r))) for _, r in part]}
    if reader.cached:
        out["note"] = reader.CACHE_NOTE
    if not part:
        if row_offset:
            raise ToolError("要续读的数据行不存在，请重新确认工作表和 start。")
        return out
    budget = context.result_chars(ctx.cfg, ctx.rt)
    first = dict(out, records=out["records"][:1], next_start=start + 1)
    if to_text(first, budget)[1]:
        return _row_fragment(out, row_offset, budget)
    if row_offset:
        # 普通行或重启后预算已变大。返回当前完整的一行，绝不把随意指定的尾段当作一行。
        # 仅当纠正提示也放得下才附加，避免把本来完整的单行截断。
        corrected = dict(out, row_offset_ignored=True, notice=(
            "本行已完整返回。换行用 next_start，只有返回 next_row_offset 时才填 row_offset，不要递增。"))
        if not to_text(corrected, budget)[1]:
            return corrected
    return out


def _row_fragment(out, offset, budget):
    """单行装不下时分段返回，保留列名与原值。进度只认实际返回的字符区间。"""
    from . import to_text
    raw = json.dumps(out["records"][0], ensure_ascii=False, separators=(",", ":"))
    if offset >= len(raw):
        raise ToolError("行内位置已超出本条记录，请从 row_offset=0 重新核对。")
    page = {k: out[k] for k in ("path", "sheet", "sheet_names", "start", "total_rows")}
    # 只给完整记录分配行数。需要按序拼接片段，不能把中间一段当作新的一行。
    page.update(records=[], row_offset=offset, row_chars=len(raw), next_start=out["start"],
                next_row_offset=len(raw), notice="本行 JSON 分段返回。沿用原表和 start，用 next_row_offset 作为 row_offset 续读。")
    # 外层 JSON 还会转义换行、引号等字符，按真正交付的长度计算。
    lo, hi = 0, min(len(raw) - offset, budget)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        page["row_fragment"] = raw[offset:offset + mid]
        if to_text(page, budget)[1]:
            hi = mid - 1
        else:
            lo = mid
    if not lo:
        raise ToolError("当前返回上限连工作表信息和一个字符都放不下。请调大工具返回上限，尚未读完。")
    page["row_fragment"] = raw[offset:offset + lo]
    if offset + lo == len(raw):
        page.pop("next_row_offset")
        page["notice"] = "这是本行的末段，请核对前面各段。"
        if out["start"] < out["total_rows"]:
            page["next_start"] = out["start"] + 1
        else:
            page.pop("next_start")
    else:
        page["next_row_offset"] = offset + lo
    return page


_STR = {"type": "string"}


@tool("excel_diff", "比两张表（A 旧 B 新），出差异工作簿 output_path(.xlsx)。mode=key：按 key_a/key_b 主键逐行对账，compare 默认同名列；"
      "cells：逐格比值和公式，不给 sheet 就比全部同名表。不给 mode：有 key_a 用 key，否则 cells",
      {"path_a": _STR, "path_b": _STR, "output_path": _STR, "mode": {"type": "string", "enum": ["key", "cells"]},
       "sheet_a": _STR, "sheet_b": _STR, "key_a": {"type": "array", "items": _STR}, "key_b": {"type": "array", "items": _STR},
       "compare": {"type": "array", "items": {"type": "object", "properties": {"a": _STR, "b": _STR}}}},
      required=["path_a", "path_b", "output_path"],
      risk=read_risk("path_a", "path_b", base=lambda ctx, a: write_risk(ctx, {"path": a.get("output_path", "")})),
      output=O({"output": S(""), "version": I("")}))
def excel_diff(ctx, path_a, path_b, output_path, mode=None, sheet_a=None, sheet_b=None, key_a=None, key_b=None, compare=None):
    _need("openpyxl", "openpyxl")
    if mode not in (None, "", "key", "cells"):
        raise ToolError("mode 只能是 key 或 cells")
    mode = mode or ("key" if (key_a or key_b) else "cells")
    out = policy.resolve(ctx.root, output_path, write=True)
    if not out.lower().endswith(".xlsx"):
        raise ToolError("output_path 必须以 .xlsx 结尾")
    if mode == "cells":
        return _diff_cells(ctx, path_a, path_b, out, sheet_a, sheet_b)
    return _diff_keys(ctx, path_a, sheet_a, path_b, sheet_b, key_a or [], key_b or [], compare, out)


def _save_diff(ctx, wb, out, note, warnings):
    from openpyxl.styles import Font
    for text in warnings:
        wb["汇总"].append(["注意", text])
    for sh in wb.worksheets:
        # 源表的单元格是对照证据，不能在差异表里变成可执行公式。
        for row in sh:
            for cell in row:
                if cell.data_type in ("f", "e"):
                    cell.data_type = "s"
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.freeze_panes = "A2"
    return save_document(ctx, out, _checked_xlsx_save(wb), note)


def _diff_warnings(unverified):
    return (["有 %d 个未计算公式或错误值，只能对照现有文字，不能据此确认计算结果一致。" % unverified]
            if unverified else [])


def _diff_keys(ctx, path_a, sheet_a, path_b, sheet_b, key_a, key_b, compare, out):
    openpyxl = _need("openpyxl", "openpyxl")
    if len(key_a) != len(key_b) or not key_a:
        raise ToolError("key_a 和 key_b 必须一一对应且不能为空")
    if compare is not None and not all(isinstance(c, dict) and "a" in c and "b" in c for c in compare):
        raise ToolError('compare 的每一项要写成 {"a": 表A列名, "b": 表B列名}')
    sides, cached = [], 0
    for path, sheet in ((path_a, sheet_a), (path_b, sheet_b)):
        with ExcelValues(_workbook_path(ctx, path)) as reader:
            ws = _sheet(reader.book, sheet, path) if sheet else reader.book.worksheets[0]
            header, rows = _table(reader, ws)
            cached += reader.cached
        sides.append((path, ws.title, header, rows))
    if compare is None:     # 没给要比的列：比两边同名的列（主键除外）
        compare = [{"a": c, "b": c} for c in sides[0][2] if c and c in sides[1][2] and c not in key_a and c not in key_b]
    built = []
    for (path, sheet, header, rows), keys, cols in ((sides[0], key_a, [c["a"] for c in compare]), (sides[1], key_b, [c["b"] for c in compare])):
        missing = [c for c in keys + cols if c not in header]
        if missing:
            raise ToolError("%s 的「%s」里没有这些列：%s。实际列名：%s" % (path, sheet, "、".join(missing), "、".join(header)))
        index, dups = {}, {}
        indices = [header.index(c) for c in keys]
        for n, r in rows:
            k = tuple(_key(_verified(r[i], sheet, n, i)) for i in indices)
            if k in index:
                dups.setdefault(k, [index[k][0]]).append(n)
            else:
                index[k] = (n, r)
        built.append({"header": header, "rows": rows, "index": index, "dups": dups})
    a, b = built
    tol = Decimal("0.005")
    mismatches, sums = [], []
    unverified = 0
    for c in compare:
        ia, ib = a["header"].index(c["a"]), b["header"].index(c["b"])
        issues = sum(isinstance(r[i], UnverifiedCell) for side, i in ((a, ia), (b, ib))
                     for _, r in side["rows"])
        unverified += issues
        sa = sb = Decimal(0)
        numeric = False
        for k, (na, ra) in a["index"].items():
            va = ra[ia]
            x = _num(va)
            if x is not None:
                sa += x
                numeric = True
            if k not in b["index"]:
                continue
            nb, rb = b["index"][k]
            vb = rb[ib]
            y = _num(vb)
            if x is not None and y is not None and not (_padded(va) or _padded(vb)):
                if abs(x - y) > tol:
                    mismatches.append((k, c["a"], _show(va), _show(vb), str(x - y), na, nb))
            elif _key(va) != _key(vb):
                mismatches.append((k, c["a"], _show(va), _show(vb), "", na, nb))
        for k, (nb, rb) in b["index"].items():
            y = _num(rb[ib])
            if y is not None:
                sb += y
        if numeric and not issues:
            sums.append({"column": c["a"], "sum_a": str(sa), "sum_b": str(sb), "diff": str(sa - sb)})
    only_a = [(k, a["index"][k][0]) for k in a["index"] if k not in b["index"]]
    only_b = [(k, b["index"][k][0]) for k in b["index"] if k not in a["index"]]
    matched = len(a["index"]) - len(only_a)
    bad_keys = {m[0] for m in mismatches}
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "汇总"
    for row in [["项目", "数值"], ["表A数据行", len(a["rows"])], ["表B数据行", len(b["rows"])], ["两边都有的主键", matched],
                ["其中有差异的主键", len(bad_keys)], ["差异单元格", len(mismatches)], ["仅表A有", len(only_a)], ["仅表B有", len(only_b)],
                ["表A重复主键", len(a["dups"])], ["表B重复主键", len(b["dups"])]]:
        ws.append(row)
    ws.append([])
    ws.append(["比较列", "表A合计", "表B合计", "差额(A-B)"])
    for s in sums:
        ws.append([s["column"], float(s["sum_a"]), float(s["sum_b"]), float(s["diff"])])
    ws2 = wb.create_sheet("不一致")
    ws2.append(list(key_a) + ["列", "表A值", "表B值", "差额(A-B)", "表A行号", "表B行号"])
    for m in mismatches:
        ws2.append(list(m[0]) + [m[1], m[2], m[3], m[4], m[5], m[6]])
    for title, items, hdr, src in (("仅表A有", only_a, a["header"], a), ("仅表B有", only_b, b["header"], b)):
        w = wb.create_sheet(title)
        w.append(["行号"] + hdr)
        for k, n in items:
            w.append([n] + [_show(c) for c in src["index"][k][1][:len(hdr)]])
    w = wb.create_sheet("重复键")
    w.append(["来源", "主键", "出现的行号"])
    for name, side in (("表A", a), ("表B", b)):
        for k, ns in side["dups"].items():
            w.append([name, " / ".join(k), "、".join(map(str, ns))])
    warnings = _diff_warnings(unverified)
    if cached:
        warnings.append("按主键对比的是值。" + ExcelValues.CACHE_NOTE + "核对公式本身请用 cells 模式。")
    if unverified:
        warnings.append("含这些值的比较列未给合计。")
    if a["dups"] or b["dups"]:
        warnings.append("有重复主键，对账和合计只计每个主键的第一行，详情见重复键。")
    ver, old = _save_diff(ctx, wb, out, "对账差异表", warnings)
    return {"output": policy.relpath(ctx.root, out), "version": ver, "rows_a": len(a["rows"]), "rows_b": len(b["rows"]),
            "matched_keys": matched, "keys_with_diff": len(bad_keys), "diff_cells": len(mismatches),
            "only_in_a": len(only_a), "only_in_b": len(only_b), "duplicate_keys_a": len(a["dups"]), "duplicate_keys_b": len(b["dups"]),
            "sums": sums, "samples": [{"key": " / ".join(m[0]), "column": m[1], "a": m[2], "b": m[3], "diff": m[4]} for m in mismatches[:10]],
            "unverified_cells": unverified, "note": "".join(warnings) or "以上数字由程序计算。向用户汇报时请原样引用，不要改动。",
            "previous_saved_as": old}


_CELL_LIST = 20          # 返回值里最多列多少个变了的格子
_CELL_SHEET_MAX = 100000  # 差异工作簿里最多写多少行


def _grid(reader, ws):
    """整张表按位置读成二维列表，去掉末尾的空行空列。"""
    formulas = {}
    rows = list(reader.rows(ws, formulas_by_cell=formulas))
    blank = lambda v: v is None or (isinstance(v, str) and not v.strip())
    while rows and all(blank(v) for v in rows[-1]):
        rows.pop()
    ncol = 0
    for r in rows:
        for i in range(len(r) - 1, -1, -1):
            if not blank(r[i]):
                ncol = max(ncol, i + 1)
                break
    return rows, ncol, formulas


def _cell_evidence(value, formula):
    text = _show(value)
    if not formula or text == "〔未计算公式〕" + formula:
        return text
    return "〔公式〕%s（缓存 %s）" % (formula, text)


def _same(x, y):
    if (x is None or x == "") and (y is None or y == ""):
        return True, ""
    nx, ny = _num(x), _num(y)
    if nx is not None and ny is not None and not (_padded(x) or _padded(y)):
        return nx == ny, str(ny - nx)
    return _key(x) == _key(y), ""


def _diff_cells(ctx, path_a, path_b, out, sheet_a, sheet_b):
    openpyxl = _need("openpyxl", "openpyxl")
    from openpyxl.utils import get_column_letter
    pa, pb = _workbook_path(ctx, path_a), _workbook_path(ctx, path_b)
    unverified = 0
    with ExcelValues(pa) as left, ExcelValues(pb) as right:
        wa, wbb = left.book, right.book
        if sheet_a or sheet_b:
            na, nb = sheet_a or sheet_b, sheet_b or sheet_a
            pairs = [(_sheet(wa, na, path_a), _sheet(wbb, nb, path_b))]
            only_a, only_b = [], []
        else:
            pairs = [(wa[n], wbb[n]) for n in wa.sheetnames if n in wbb.sheetnames]
            only_a = [n for n in wa.sheetnames if n not in wbb.sheetnames]
            only_b = [n for n in wbb.sheetnames if n not in wa.sheetnames]
        sheets, changes, total = [], [], 0
        for sa, sb in pairs:
            ga, ca, fa = _grid(left, sa)
            gb, cb, fb = _grid(right, sb)
            name = sa.title if sa.title == sb.title else "%s / %s" % (sa.title, sb.title)
            n = 0
            for r in range(max(len(ga), len(gb))):
                cancellation.checkpoint()
                ra = ga[r] if r < len(ga) else []
                rb = gb[r] if r < len(gb) else []
                for c in range(min(max(ca, cb), max(len(ra), len(rb)))):
                    x = ra[c] if c < len(ra) else None
                    y = rb[c] if c < len(rb) else None
                    unverified += isinstance(x, UnverifiedCell) + isinstance(y, UnverifiedCell)
                    eq, d = _same(x, y)
                    fx, fy = fa.get((r, c)), fb.get((r, c))
                    if not eq or fx != fy or isinstance(x, UnverifiedCell) != isinstance(y, UnverifiedCell):
                        n += 1
                        if len(changes) < _CELL_SHEET_MAX:
                            changes.append((name, "%s%d" % (get_column_letter(c + 1), r + 1),
                                            _cell_evidence(x, fx), _cell_evidence(y, fy), d if not eq else ""))
            total += n
            info = {"name": name, "rows": [len(ga), len(gb)], "cols": [ca, cb], "changed_cells": n}
            if len(ga) != len(gb) and n > max(ca, cb) * 3 and n * 2 > max(ca, cb) * max(1, min(len(ga), len(gb))):
                info["hint"] = "行数变了且很多格子不同，可能是中间插入或删除了行，按主键比更准"
            sheets.append(info)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "汇总"
    ws.append(["工作表", "表A行数", "表A列数", "表B行数", "表B列数", "变了的格子"])
    for s in sheets:
        ws.append([s["name"], s["rows"][0], s["cols"][0], s["rows"][1], s["cols"][1], s["changed_cells"]])
    for n in only_a:
        ws.append([n, "仅表A有"])
    for n in only_b:
        ws.append([n, "仅表B有"])
    w = wb.create_sheet("逐格差异")
    w.append(["工作表", "位置", "旧值(A)", "新值(B)", "差(B-A)"])
    for ch in changes:
        w.append([ch[0], ch[1], ch[2], ch[3], float(ch[4]) if ch[4] else ""])
    if total > _CELL_SHEET_MAX:
        w.append(["（另有 %d 处没写入）" % (total - _CELL_SHEET_MAX)])
    warnings = _diff_warnings(unverified)
    if left.cached or right.cached:
        warnings.append("逐格核对包含公式变更。" + ExcelValues.CACHE_NOTE)
    if total > _CELL_SHEET_MAX:
        warnings.append("差异工作簿仅列出前 %d 处，另有 %d 处没写入。" % (_CELL_SHEET_MAX, total - _CELL_SHEET_MAX))
    ver, old = _save_diff(ctx, wb, out, "逐格差异表", warnings)
    res = {"mode": "cells", "output": policy.relpath(ctx.root, out), "version": ver, "a": _shown(ctx, pa, path_a), "b": _shown(ctx, pb, path_b),
           "sheets_only_in_a": only_a, "sheets_only_in_b": only_b, "sheets": sheets, "changed_cells": total,
           "changes": [{"sheet": c[0], "cell": c[1], "old": c[2], "new": c[3], "diff": c[4]} for c in changes[:_CELL_LIST]]}
    if total > _CELL_LIST:
        res["more"] = "另有 %d 处没列出，见差异工作簿的「逐格差异」" % (total - _CELL_LIST)
    if not pairs:
        res["more"] = "两个文件没有同名的工作表，请用 sheet_a、sheet_b 指定要比的表"
    res["unverified_cells"] = unverified
    res["note"] = "".join(warnings) or "以上数字由程序计算，diff 是新值减旧值。向用户汇报时请原样引用。"
    res["previous_saved_as"] = old
    return res


def _checked_xlsx_save(wb):
    """只核对写入的值和公式文本，不把文件库当成公式计算引擎。"""
    from openpyxl import load_workbook

    def values(sheet):
        for n, row in enumerate(sheet.rows, 1):
            cancellation.checkpoint()
            for j, cell in enumerate(row, 1):
                value = cell.value
                if value is None or value == "":
                    continue
                if cell.data_type == "n" and isinstance(value, (int, float)):
                    value = format(value, ".15g")
                yield n, j, cell.data_type, value

    def save(target):
        wb.save(target)
        other = load_workbook(target, read_only=True, data_only=False)
        try:
            if (other.sheetnames != wb.sheetnames or
                    any(a != b for ws in wb for a, b in zip_longest(values(ws), values(other[ws.title])))):
                raise ToolError("Excel 保存后重新核对发现数据或公式不同，未交付。")
        finally:
            other.close()
    return save


def _xlsx_row(sheet, n, row):
    from openpyxl.utils import get_column_letter
    if n > 1048576 or len(row) > 16384:
        raise ToolError("工作表「%s」超出 Excel 行列范围，请拆成多张表。" % sheet)
    out = []
    for j, v in enumerate(row, 1):
        if isinstance(v, (int, float)):
            if not (-10**15 < v < 10**15) or not math.isfinite(v):
                raise ToolError("「%s」%s%d 的数字无法保证精度。长编号请按字符串传入，数值须为有限数。"
                                % (sheet, get_column_letter(j), n))
        elif v is not None:
            v = str(v)
            if len(v) > 32767 or (v.startswith("=") and len(v) > 8192):
                raise ToolError("「%s」%s%d 的内容超过 Excel 上限，请拆分后重试。未截断写入。"
                                % (sheet, get_column_letter(j), n))
        out.append(v)
    return out


@tool("write_xlsx", "生成 Excel。长编号用字符串，= 开头是公式",
      {"path": S(".xlsx 文件名按原要求，勿加 Excel 前缀"), "sheets": A("工作表", O({"name": S("表名"), "rows": A("首行表头，原值不加标签", {"type": "array", "items": {}})}))},
      risk=write_risk, output=O({"path":S(""), "version":I(""), "sheets":I(""), "cells":I("")}))
def write_xlsx(ctx, path, sheets):
    openpyxl = _need("openpyxl", "openpyxl")
    from openpyxl.styles import Font
    p = policy.resolve(ctx.root, path, write=True)
    if not p.lower().endswith(".xlsx"):
        raise ToolError("path 必须以 .xlsx 结尾")
    if not sheets:
        raise ToolError("至少要有一个工作表")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    cells = 0
    names = set()
    for sh in sheets:
        name = str(sh["name"]) or "Sheet"
        if (not name.strip() or len(name) > 31 or re.search(r"[\\/*?:\[\]]", name)
                or name.casefold() in names or name.startswith("'") or name.endswith("'")):
            raise ToolError("工作表名「%s」无效或重复。请使用不重复的有效表名，最长 31 个字符。" % name)
        names.add(name.casefold())
        ws = wb.create_sheet(name)
        widths = {}
        for n, row in enumerate(sh["rows"], 1):
            cancellation.checkpoint()
            ws.append(_xlsx_row(name, n, row))
            cells += len(row)
            for i, c in enumerate(row):
                w = sum(2 if ord(ch) > 255 else 1 for ch in str(c if c is not None else ""))
                widths[i] = min(60, max(widths.get(i, 6), w + 2))
        for c in ws[1]:
            c.font = Font(bold=True)
        ws.freeze_panes = "A2"
        for i, w in widths.items():
            ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    ver, old = save_document(ctx, p, _checked_xlsx_save(wb), "工作簿")
    return {"path": policy.relpath(ctx.root, p), "sheets": len(sheets), "cells": cells, "version": ver, "previous_saved_as": old}


# 斜体：前一个星号的前面要是开头、空白或标点，后一个星号的后面不能是英文字母、数字。
# 版本 38 以前后面连汉字也不行——中文里强调的词后面多半紧跟着汉字（"*10 月底前*给出回款计划"），结果星号原样留在 Word 里。
# 前面仍然不能是汉字、字母或数字：算式（数量*单价*折扣、A*B*C）里的星号是乘号，不能当成斜体吃掉。
_INLINE = re.compile(
    r"\*\*(?P<bold>[^*]+)\*\*"
    r"|(?<![\w*\\])\*(?![\s./\\])(?P<italic>[^*]+)(?<!\s)\*(?![A-Za-z0-9_*])")


def _check_report(ctx, text):
    from .. import grounding
    issues = grounding.report_issues(ctx.store, ctx.sid, text)
    if issues:
        raise ToolError("未写入。请核对“%s”的依据。只有本期比率就写本期数值，不推断升降。"
                        "材料未说明影响的持续时间时，不给它定性。修正后重新生成。" % "、".join(issues))


_NUMERIC = re.compile(r"^[+\-−–]?[¥￥$€]?\d[\d,]*(?:\.\d+)?\s?(?:%|％|‰)?$")


def _shown_width(text):
    """一格文字大概占多宽：汉字算 2，其余算 1；不算加粗、斜体的星号。"""
    plain = re.sub(r"\*+", "", str(text or "")).strip()
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in plain)


def _fit_table(document, table, rows, ncol):
    """版本 38：Word 表格的列宽按内容分，数字列靠右。
    以前每列一样宽：备注那一列挤成三行，旁边的数字列却空着大半；数字靠左，位数对不齐。
    宽度按每列最长的那一格定，总宽等于版心；放不下时短的列不折行，折行留给长文字的列。整列都是数字、百分比、金额的靠右。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    section = document.sections[-1]
    total = int(section.page_width - section.left_margin - section.right_margin)
    weights, numeric = [], []
    for ci in range(ncol):
        cells = [r[ci] if ci < len(r) else "" for r in rows]
        weights.append(min(48, max(4, max(_shown_width(c) for c in cells))))
        body = [re.sub(r"\*+", "", str(c)).strip() for c in cells[1:]]
        body = [c for c in body if c and c not in ("-", "—", "–", "/")]
        numeric.append(len(body) > 0 and all(_NUMERIC.match(c) for c in body))
    # 每列要多宽才不折行：字数乘单字宽度，加上格子两边的留白（11 磅的字，半角字符约 0.08 英寸）。
    unit, pad = 73152, 201168
    need = [w * unit + pad for w in weights]
    if sum(need) <= total:
        widths = [int(n * total / sum(need)) for n in need]             # 放得下：多出来的宽度按比例分给各列
    else:
        # 放不下：短的列（数字、状态这类）先按不折行的宽度给，长文字的列分剩下的，折行只发生在长文字里
        short = [i for i, w in enumerate(weights) if w <= 10]
        kept = sum(need[i] for i in short)
        if len(short) == ncol or kept > total * 0.6:
            widths = [int(n * total / sum(need)) for n in need]
        else:
            rest, long_weight = total - kept, sum(weights[i] for i in range(ncol) if i not in short)
            widths = [need[i] if i in short else int(rest * weights[i] / long_weight) for i in range(ncol)]
    table.autofit = False
    for ci, column in enumerate(table.columns):
        column.width = widths[ci]
    for row in table.rows:
        cancellation.checkpoint()
        for ci, cell in enumerate(row.cells):
            cell.width = widths[ci]
            if numeric[ci]:
                cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT


def _runs(par, text):
    start = 0
    for match in _INLINE.finditer(text):
        if match.start() > start:
            par.add_run(text[start:match.start()])
        if match["bold"] is not None:
            par.add_run(match["bold"]).bold = True
        else:
            par.add_run(match["italic"]).italic = True
        start = match.end()
    if start < len(text):
        par.add_run(text[start:])


def _new_list(document, start):
    """复用模板内置的十进制样式，每段有序列表用独立实例，避免跨章节续号。"""
    numbering = document.part.numbering_part.element
    style_id = document.styles["List Number"].element.pPr.numPr.numId.val
    definition = numbering.num_having_numId(style_id).abstractNumId.val
    num = numbering.add_num(definition)
    num.add_lvlOverride(ilvl=0).add_startOverride(start)
    return num.numId


def _word_cells(line):
    # 每侧只去掉一个边界符，空白的首尾列和单元格内的转义竖线要保留。
    parts = re.split(r"(?<!\\)\|", line.strip()[1:])
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    return [s.strip().replace(r"\|", "|") for s in parts]


@tool("write_docx", "Markdown 生成 Word。支持标题#、段落、列表-/1.、表格|、粗体**、斜体*。汇报区分事实和建议，单页控制篇幅",
      {"path": S(".docx 文件名按原要求，勿加 Word 前缀"), "markdown": S("正文 Markdown")}, risk=write_risk,
      output=O({"path":S(""), "version":I(""), "blocks":I("")}))
def write_docx(ctx, path, markdown):
    docx = _need("docx", "python-docx")
    from docx.oxml.ns import qn
    p = policy.resolve(ctx.root, path, write=True)
    if not p.lower().endswith(".docx"):
        raise ToolError("path 必须以 .docx 结尾")
    _check_report(ctx, markdown)
    d = docx.Document()
    for name in ("Normal", "Heading 1", "Heading 2", "Heading 3", "List Bullet", "List Number"):
        try:
            st = d.styles[name]
            st.font.name = "Microsoft YaHei"
            st.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
        except Exception:
            pass
    lines = markdown.replace("\r\n", "\n").split("\n")
    i, blocks = 0, 0
    list_id = None
    while i < len(lines):
        ln = lines[i].rstrip()
        if not ln.strip():
            i += 1
            continue
        item = re.match(r"^\s*(\d{1,9})[.)]\s+", ln)
        if not item:
            list_id = None
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            d.add_heading(m.group(2).strip(), level=min(len(m.group(1)), 3))
        elif ln.lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:\-|]+\|?\s*$", lines[i + 1]) and "-" in lines[i + 1]:
            rows = [_word_cells(ln)]
            i += 2  # 只跳过紧跟表头的分隔行，数据行全是短横线也要保留。
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_word_cells(lines[i]))
                i += 1
            ncol = max(len(r) for r in rows)
            t = d.add_table(rows=len(rows), cols=ncol)
            t.style = "Table Grid"
            for ri, (row, r) in enumerate(zip(t.rows, rows)):
                cancellation.checkpoint()
                for ci, cell in enumerate(row.cells):
                    _runs(cell.paragraphs[0], r[ci] if ci < len(r) else "")
                    if ri == 0:
                        for run in cell.paragraphs[0].runs:
                            run.bold = True
            _fit_table(d, t, rows, ncol)
            blocks += 1
            continue
        elif re.match(r"^\s*[-*]\s+", ln):
            _runs(d.add_paragraph(style="List Bullet"), re.sub(r"^\s*[-*]\s+", "", ln))
        elif item:
            if list_id is None:
                list_id = _new_list(d, int(item[1]))
            par = d.add_paragraph(style="List Number")
            props = par._p.get_or_add_pPr().get_or_add_numPr()
            props.get_or_add_ilvl().val = 0
            props.get_or_add_numId().val = list_id
            _runs(par, ln[item.end():])
        else:
            _runs(d.add_paragraph(), ln.strip())
        blocks += 1
        i += 1
    def save(target):
        d.save(target)
        if docx.Document(target).element.body.xml != d.element.body.xml:
            raise ToolError("Word 保存后重新核对发现正文或表格不同，未交付。")

    ver, old = save_document(ctx, p, save, "Word 文档")
    return {"path": policy.relpath(ctx.root, p), "blocks": blocks, "version": ver, "previous_saved_as": old}


# ---------------- PPT ----------------

_PH_NAMES = {1: "title", 3: "center_title", 4: "subtitle", 2: "body", 7: "object", 18: "picture", 8: "chart", 12: "table",
             9: "bitmap", 10: "media", 11: "org_chart", 14: "header", 5: "vertical_title", 6: "vertical_body", 17: "vertical_object"}
_LATENT = (13, 15, 16)    # 页码、页脚、日期：新建页时不会带上，也不算版式的内容


def _ph_type(ph):
    try:
        return int(ph.placeholder_format.type)
    except Exception:
        return None


def _vertical(ph):
    try:
        return (ph._element.txBody.bodyPr.get("vert") or "horz") not in ("horz", "")
    except Exception:
        return False


def _area(ph):
    try:
        return (ph.width or 0) * (ph.height or 0)
    except Exception:
        return 0


def _pick_layouts(prs):
    """按占位符的类型认版式（不看名字）。返回 (标题版式, 内容版式, 空白版式)，没有的是 None。"""
    title_l = content_l = None
    best_t = best_c = None
    blank_l, blank_n = None, None
    for master in prs.slide_masters:
        for lay in master.slide_layouts:
            phs = [ph for ph in lay.placeholders if _ph_type(ph) not in _LATENT]
            types = [_ph_type(ph) for ph in phs]
            if blank_n is None or len(phs) < blank_n:
                blank_l, blank_n = lay, len(phs)
            has_title = 1 in types or 3 in types
            if has_title and 4 in types:
                score = (3 in types, -len(phs))
                if best_t is None or score > best_t:
                    title_l, best_t = lay, score
            bodies = [ph for ph in phs if _ph_type(ph) in (2, 7) and not _vertical(ph)]
            others = [ph for ph in phs if _ph_type(ph) not in (1, 3, 2, 7)]
            if 1 in types and bodies and not any(_vertical(ph) for ph in phs if _ph_type(ph) in (1, 3)):
                score = (len(bodies) == 1 and not others, max(_area(ph) for ph in bodies))
                if best_c is None or score > best_c:
                    content_l, best_c = lay, score
    return title_l, content_l, blank_l


def _layout_use(prs):
    t, c, _ = _pick_layouts(prs)
    return {id(t): "标题页", id(c): "内容页"} if t is not c else {id(c): "标题页、内容页"}


def _open_pptx(p):
    """打开 .pptx；.potx（模板格式）在内存里改一下内容类型再打开，原文件不动。"""
    pptx = _need("pptx", "python-pptx")
    if not p.lower().endswith(".potx"):
        return pptx.Presentation(p)
    import io, zipfile
    src, buf = zipfile.ZipFile(p), io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(b"presentationml.template.main+xml", b"presentationml.presentation.main+xml")
            dst.writestr(item, data)
    src.close()
    buf.seek(0)
    return pptx.Presentation(buf)


def _clear_slides(prs):
    """去掉全部页：从页列表里删掉，再去掉到页的关系，保存时这些页就不会写进文件。
    节（section）和自定义放映也引用页，一并去掉，免得 PowerPoint 打开时要"修复"。"""
    pres = prs.part._element
    for el in list(pres):
        if el.tag.endswith("}custShowLst"):
            pres.remove(el)
    ext_lst = [el for el in pres if el.tag.endswith("}extLst")]
    for lst in ext_lst:
        for ext in list(lst):
            if any(ch.tag.endswith("}sectionLst") for ch in ext):
                lst.remove(ext)
    sld_lst = prs.slides._sldIdLst
    for sld in list(sld_lst):
        rid = sld.rId
        sld_lst.remove(sld)
        prs.part.drop_rel(rid)


_BULLETS_MAX = 12      # 一页最多放这么多条要点（版本 38 以前是 8）；再多的不放，并在结果里说明


def _level(b):
    s = str(b)
    n = len(s) - len(s.lstrip(" "))
    return min(n // 2, 4), s.strip()


def _scale(prs):
    from pptx.util import Inches
    return prs.slide_width / Inches(13.333), prs.slide_height / Inches(7.5)


def _draw(prs, slide, kind, title, body, n=None):
    """自己画的版式（没有模板，或模板里没有合适的版式时）。按页面尺寸缩放。"""
    from pptx.util import Pt, Emu, Inches
    from pptx.dml.color import RGBColor
    sx, sy = _scale(prs)
    ink, grey, accent = RGBColor(0x1A, 0x1A, 0x1A), RGBColor(0x66, 0x66, 0x66), RGBColor(0xB4, 0x23, 0x18)

    def at(x, y, w, h):
        return Emu(int(Inches(x) * sx)), Emu(int(Inches(y) * sy)), Emu(int(Inches(w) * sx)), Emu(int(Inches(h) * sy))

    def box(x, y, w, h, text, size, bold=False, color=ink):
        tb = slide.shapes.add_textbox(*at(x, y, w, h))
        tf = tb.text_frame
        tf.word_wrap = True
        tf.paragraphs[0].text = text
        for r in tf.paragraphs[0].runs:
            r.font.size, r.font.bold, r.font.color.rgb, r.font.name = Pt(size), bold, color, "Microsoft YaHei"
        return tf

    def rule(y):
        ln = slide.shapes.add_shape(1, *at(0.7, y, 0.9, 0.06))
        ln.fill.solid()
        ln.fill.fore_color.rgb = accent
        ln.line.fill.background()

    if kind == "title":
        rule(2.6)
        box(0.7, 2.8, 11.9, 1.6, title, 40, True)
        if body:
            box(0.7, 4.4, 11.9, 0.8, body, 20, False, grey)
        return
    rule(0.65)
    box(0.7, 0.8, 11.9, 1.0, title, 28, True)
    if n is not None:
        box(12.0, 6.9, 1.0, 0.4, str(n), 11, False, grey)
    if kind == "chart":
        # 版本 38：图表页和内容页用同一套标题、红线、页码；正文的位置留给图表（pptx_chart）
        return at(0.7, 1.9, 11.9, 4.9)
    tf = box(0.7, 2.0, 11.9, 4.8, "", 20)
    size, gap, fits = _bullet_size(body, 11.9, 4.8 * 72)
    hang = size * 0.017
    for i, b in enumerate(body):
        lv, text = _level(b)
        par = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        # 版本 38：悬挂缩进。以前下一级只比上一级多 4 个空格，在页面上几乎看不出层级；一条要点折行时第二行也顶到圆点下面。
        # 现在圆点后面是制表符，正文从左边距起（每深一级右移 0.45 英寸），折行的文字和上一行的文字对齐。
        par.text = ("•" if lv == 0 else "–") + "\t" + text
        par.space_after = Pt(gap)
        props = par._p.get_or_add_pPr()
        props.set("marL", str(int(Inches(hang + 0.45 * lv) * sx)))
        props.set("indent", str(-int(Inches(hang) * sx)))
        for r in par.runs:
            r.font.size, r.font.color.rgb, r.font.name = Pt(size), ink, "Microsoft YaHei"
    return fits


def _bullet_size(body, width, height):
    """自己画的内容页用多大的字：(字号, 段后距, 放不放得下)。width 是正文框的宽（英寸），height 是高（磅）。
    版本 38 以前只有两档（5 条以内 20 号，多了 17 号）：8 条各两行的要点会写出页面底部，压住页码。
    现在按每条折几行估高度，从大到小挑第一个放得下的；12 号还放不下就用 12 号，并告诉模型这一页该拆。"""
    for size in ((20, 17, 16, 14, 12) if len(body) <= 5 else (17, 16, 14, 12)):
        gap = 10 if size >= 17 else 7 if size >= 14 else 5
        lines = 0
        for b in body:
            lv, text = _level(b)
            per = max(8, int((width - size * 0.017 - 0.45 * lv) * 144 / size * 0.96))     # 一行放得下多少个半角字符（留 4% 余量）
            lines += max(1, -(-_shown_width(text) // per))
        if lines * size * 1.2 + len(body) * gap <= height:
            if size < 17 and body:
                # 字缩小以后页面下半截常常空着：把段后距放宽一些，最多 12 磅
                gap = int(min(12, max(gap, (height - lines * size * 1.2) / len(body))))
            return size, gap, True
    return 12, 5, False


def _fill_body(ph, bullets):
    """往模板的正文占位符里填要点：只写字和层级，字体、颜色、项目符号都用模板的。要点多时让文字缩小以适应框。"""
    from pptx.enum.text import MSO_AUTO_SIZE
    tf = ph.text_frame
    for i, b in enumerate(bullets):
        lv, text = _level(b)
        par = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        par.text = text
        par.level = lv
    weight = max(len(bullets), sum(len(_level(b)[1]) for b in bullets) / 40.0)
    if weight > 6:
        tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
        fit = tf._txBody.bodyPr.find("{http://schemas.openxmlformats.org/drawingml/2006/main}normAutofit")
        if fit is not None:
            fit.set("fontScale", str(max(55000, int(100000 * 6 / weight) // 2500 * 2500)))
            fit.set("lnSpcReduction", "10000")


def _drop(shape):
    el = shape._element
    el.getparent().remove(el)


def _from_layout(prs, layout, title, body, kind):
    """用模板的版式建一页，填标题和正文；没用上的占位符去掉（免得放映前显示"单击此处添加文本"）。"""
    s = prs.slides.add_slide(layout)
    used = set()
    tph = next((ph for ph in s.placeholders if _ph_type(ph) in (1, 3)), None)
    if tph is not None:
        tph.text_frame.text = title
        used.add(tph.placeholder_format.idx)
    if kind == "title":
        sub = next((ph for ph in s.placeholders if _ph_type(ph) == 4), None)
        if sub is not None and body:
            sub.text_frame.text = body
            used.add(sub.placeholder_format.idx)
    else:
        bodies = [ph for ph in s.placeholders if _ph_type(ph) in (2, 7) and not _vertical(ph)]
        if bodies:
            ph = max(bodies, key=_area)
            _fill_body(ph, body)
            used.add(ph.placeholder_format.idx)
    for ph in list(s.placeholders):
        if ph.placeholder_format.idx not in used:
            _drop(ph)
    return s


def _self_drawn(prs):
    """这份 PPT 是不是 write_pptx 不带模板时自己画的：至少有一页，而且每一页都没有标题占位符。"""
    slides = list(prs.slides)
    return bool(slides) and not any(_ph_type(ph) in (1, 3) for s in slides for ph in s.placeholders)


def _chart_look(chart, kind, series):
    """自己画的 PPT 里的图表：字体、字号、颜色和内容页一致。只有一组数时不要图表自己的标题（页标题已经说了）。"""
    from pptx.util import Pt
    from pptx.dml.color import RGBColor
    chart.font.name, chart.font.size = "Microsoft YaHei", Pt(14)
    chart.font.color.rgb = RGBColor(0x33, 0x33, 0x33)
    if series == 1 and kind != "pie":
        chart.has_title = False
        fill = chart.plots[0].series[0].format
        if kind == "bar":
            fill.fill.solid()
            fill.fill.fore_color.rgb = RGBColor(0xB4, 0x23, 0x18)        # 和页面上那条红线同色
        else:
            fill.line.color.rgb = RGBColor(0xB4, 0x23, 0x18)
    if kind != "pie":
        chart.value_axis.has_major_gridlines = True
        chart.value_axis.major_gridlines.format.line.color.rgb = RGBColor(0xDD, 0xDD, 0xDD)
        chart.value_axis.format.line.fill.background()
        chart.value_axis.tick_labels.number_format = "#,##0"
        chart.value_axis.tick_labels.number_format_is_linked = False


def _blank_slide(prs, layout):
    s = prs.slides.add_slide(layout)
    for ph in list(s.placeholders):
        _drop(ph)
    return s


def _check_slide_count(ctx, total):
    from .. import completion
    user = ctx.store.one("SELECT seq,json_extract(payload,'$.text') AS text FROM events "
                         "WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (ctx.sid,))
    limit = completion.slide_limit(user["text"]) if user else None
    if limit and total > limit and not ctx.store.one(
            "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='steer' LIMIT 1", (ctx.sid, user["seq"])):
        raise ToolError("含封面将有 %d 页，超过用户要求的 %d 页，未写入。write_pptx 自动加 1 页封面，"
                        "请合并内容，正文与图表合计最多 %d 页。" % (total, limit, limit - 1))


@tool("write_pptx", "根据大纲生成 PPT。自动加 1 页封面，总页数为 slides 长度加 1。每页一个标题和几条短要点，前面空两格是下一级。"
      "template：公司已有的 .pptx，用它的母版和版式（先用 pptx_outline 看）",
      {"path": S("输出路径，.pptx"), "title": S("整份的标题"), "subtitle": _STR, "template": _STR,
       "slides": A("", O({"title": _STR, "bullets": {"type": "array", "items": _STR}, "notes": S("备注")}, ["title", "bullets"]))},
      required=["path", "title", "slides"], risk=read_risk("template", base=write_risk),
      output=O({"path": S(""), "version": I(""), "slides": I("")}))
def write_pptx(ctx, path, title, slides, subtitle="", template=None):
    pptx = _need("pptx", "python-pptx")
    from pptx.util import Inches
    p = policy.resolve(ctx.root, path, write=True)
    if not p.lower().endswith(".pptx"):
        raise ToolError("path 必须以 .pptx 结尾")
    _check_slide_count(ctx, len(slides) + 1)
    _check_report(ctx, "\n".join([title, subtitle] + [
        text for slide in slides for text in
        (slide.get("title"), slide.get("notes"), *(slide.get("bullets") or [])) if text]))
    info, notes = {}, []
    if template:
        tp = _read_path(ctx, template)
        if not os.path.isfile(tp):
            raise ToolError("找不到模板：%s" % template)
        if not tp.lower().endswith((".pptx", ".potx")):
            raise ToolError("template 要是 .pptx 或 .potx 文件")
        if os.path.realpath(tp) == os.path.realpath(p):
            raise ToolError("path 不能和 template 是同一个文件，换个文件名")
        try:
            prs = _open_pptx(tp)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError("模板打不开：%s（%s）" % (template, e))
        _clear_slides(prs)
        title_l, content_l, blank_l = _pick_layouts(prs)
        if blank_l is None:
            raise ToolError("模板里一个版式都没有：%s" % template)
        info = {"template": _shown(ctx, tp, template),
                "layouts": {"title": title_l.name if title_l else None, "content": content_l.name if content_l else None}}
    else:
        prs = pptx.Presentation()
        prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
        title_l = content_l = None
        blank_l = prs.slide_layouts[6]
    if title_l is not None:
        _from_layout(prs, title_l, title, subtitle, "title")
    else:
        _draw(prs, _blank_slide(prs, blank_l), "title", title, subtitle)
        if template:
            notes.append("模板里没有标题版式，标题页用了默认画法")
    crowded = []
    for n, sl in enumerate(slides, 2):
        given = [b for b in sl.get("bullets", []) if str(b).strip()]
        bullets = given[:_BULLETS_MAX]
        if len(given) > len(bullets):
            # 版本 38：以前超过 8 条的直接丢掉，结果里一个字不提——模型以为都写进去了
            crowded.append("第 %d 页给了 %d 条要点，只放了前 %d 条" % (n, len(given), len(bullets)))
        if content_l is not None:
            s = _from_layout(prs, content_l, sl["title"], bullets, "content")
        else:
            s = _blank_slide(prs, blank_l)
            if not _draw(prs, s, "content", sl["title"], bullets, n) and len(given) <= len(bullets):
                crowded.append("第 %d 页的要点太长，用最小的字也放不下" % n)
        if sl.get("notes"):
            s.notes_slide.notes_text_frame.text = sl["notes"]
    if template and content_l is None:
        notes.append("模板里没有带正文的版式，内容页用了默认画法")
    if crowded:
        notes.append("；".join(crowded[:6]) + "。把这些页拆成两页或者把要点写短，再重新生成")
    ver, old = save_document(ctx, p, prs.save, "演示文稿")
    res = {"path": policy.relpath(ctx.root, p), "slides": len(slides) + 1, "version": ver, "previous_saved_as": old}
    res.update(info)
    if notes:
        res["note"] = "；".join(notes)
    return res


_OUTLINE_MAX = 6000


def _cut(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[:n] + "…"


def _shape_items(shapes, acc):
    for sh in shapes:
        if sh.shape_type == 6:      # 组合：往里找
            _shape_items(sh.shapes, acc)
            continue
        if getattr(sh, "has_chart", False) and sh.has_chart:
            acc["has"]["chart"] = acc["has"].get("chart", 0) + 1
        elif getattr(sh, "has_table", False) and sh.has_table:
            acc["has"]["table"] = acc["has"].get("table", 0) + 1
            rows = [" | ".join(c.text.strip() for c in r.cells) for r in sh.table.rows]
            acc["tables"].append(" / ".join(rows))
        elif sh.shape_type == 13 or (sh.is_placeholder and hasattr(sh, "image")):
            acc["has"]["picture"] = acc["has"].get("picture", 0) + 1
        if sh.is_placeholder and _ph_type(sh) in (1, 3) and not acc["title"]:
            acc["title"] = sh.text_frame.text if sh.has_text_frame else ""
            continue
        if getattr(sh, "has_text_frame", False) and sh.has_text_frame:
            for par in sh.text_frame.paragraphs:
                t = "".join(r.text for r in par.runs) or par.text
                if t.strip():
                    acc["bullets"].append((par.level, t))


@tool("pptx_outline", "看一份 PPT 的结构：每页的版式、标题、要点（前面空两格是下一级）、表格、图表图片、备注，和可用的版式",
      {"path": _STR}, risk=read_risk("path"), sub_ok=True,
      output=O({"path": S(""), "slides_total": I(""), "slides": A("", {"type": "object"})}))
def pptx_outline(ctx, path):
    _need("pptx", "python-pptx")
    p = _read_path(ctx, path)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    if not p.lower().endswith((".pptx", ".potx")):
        raise ToolError("只能看 .pptx 或 .potx 文件")
    try:
        prs = _open_pptx(p)
    except ToolError:
        raise
    except Exception as e:
        raise ToolError("文件打不开：%s（%s）" % (path, e))
    w, h = prs.slide_width or 0, prs.slide_height or 0
    ratio = "16:9" if h and abs(w / h - 16 / 9) < 0.02 else "4:3" if h and abs(w / h - 4 / 3) < 0.02 else "%.2f:1" % (w / h if h else 0)
    use = _layout_use(prs)
    layouts = []
    for master in prs.slide_masters:
        for lay in master.slide_layouts:
            item = {"name": lay.name, "placeholders": [_PH_NAMES.get(_ph_type(ph), "other") for ph in lay.placeholders
                                                         if _ph_type(ph) not in _LATENT]}
            if id(lay) in use:
                item["write_pptx_uses_for"] = use[id(lay)]
            layouts.append(item)
    total = len(prs.slides)
    tight = total > 15
    lim = {"title": 60, "bullet": 50 if tight else 100, "bullets": 6 if tight else 12, "table": 80 if tight else 200, "notes": 60 if tight else 200}
    res = {"path": _shown(ctx, p, path), "slides_total": total,
           "size": "%.1f×%.1f cm（%s）" % (w / 360000.0, h / 360000.0, ratio),
           "layouts": layouts[:20], "slides": []}
    if len(layouts) > 20:
        res["layouts_more"] = len(layouts) - 20
    import json
    used = len(json.dumps(res, ensure_ascii=False))
    for n, s in enumerate(prs.slides, 1):
        acc = {"title": "", "bullets": [], "tables": [], "has": {}}
        _shape_items(s.shapes, acc)
        item = {"n": n, "layout": s.slide_layout.name, "title": _cut(acc["title"], lim["title"])}
        bl = acc["bullets"]
        if bl:
            item["bullets"] = ["  " * min(lv, 4) + _cut(t, lim["bullet"]) for lv, t in bl[:lim["bullets"]]]
            if len(bl) > lim["bullets"]:
                item["bullets"].append("（还有 %d 条）" % (len(bl) - lim["bullets"]))
        if acc["tables"]:
            item["tables"] = [_cut(t, lim["table"]) for t in acc["tables"][:2]]
        if acc["has"]:
            item["has"] = acc["has"]
        try:
            nt = s.notes_slide.notes_text_frame.text if s.has_notes_slide else ""
        except Exception:
            nt = ""
        if nt and nt.strip():
            item["notes"] = _cut(nt, lim["notes"])
        size = len(json.dumps(item, ensure_ascii=False)) + 1
        if used + size > _OUTLINE_MAX - 60:
            res["more"] = "还有 %d 页没列出（第 %d 页起）" % (total - n + 1, n)
            break
        res["slides"].append(item)
        used += size
    return res


# ---------------- excel_query：不写代码查表里的数 ----------------

_OPS = ("=", "!=", ">", ">=", "<", "<=", "contains", "in")
_AGG = {"sum": "合计", "avg": "平均", "count": "计数", "min": "最小", "max": "最大"}
_TOTAL_WORDS = ("合计", "总计", "小计", "总和", "total", "subtotal", "grand total")


def _norm(s):
    import unicodedata
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(s if s is not None else ""))).casefold()


def _qnum(v):
    """数字或能看成数字的文字（千分位、货币符号、"元"、全角、百分号）。不是数字返回 None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)):
        return Decimal(repr(v)) if isinstance(v, float) else Decimal(v)
    if not isinstance(v, str):
        return None
    import unicodedata
    s = unicodedata.normalize("NFKC", v).strip().replace(" ", "")
    pct = s.endswith("%")
    s = re.sub(r"^[¥$€£]|[¥$€£]$", "", s.rstrip("%"))
    s = re.sub(r"(元|人民币|rmb|cny)$", "", s, flags=re.I).replace(",", "")
    if not re.fullmatch(r"[-+]?(\d+(\.\d*)?|\.\d+)", s):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d / 100 if pct else d


def _qdate(v):
    import datetime as dt
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    if isinstance(v, str):
        import unicodedata
        s = unicodedata.normalize("NFKC", v).strip()
        m = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", s)
        if m:
            try:
                return dt.datetime(*[int(x) for x in m.groups() if x is not None])
            except ValueError:
                return None
        m = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})月?", s)
        if m:
            try:
                return dt.datetime(int(m.group(1)), int(m.group(2)), 1)
            except ValueError:
                return None
    return None


def _cmp_pair(x, y):
    """把单元格值 x 和条件值 y 变成可比较的一对：都是日期、都是数字，或都是规整后的文字。"""
    dx = _qdate(x)
    if dx is not None:
        dy = _qdate(y)
        if dy is not None:
            return dx, dy
    nx, ny = _qnum(x), _qnum(y)
    if nx is not None and ny is not None:
        return nx, ny
    return _norm(x), _norm(y)


def _match(x, op, y):
    if op == "in":
        vals = y if isinstance(y, list) else [y]
        return any(_match(x, "=", v) for v in vals)
    if op == "contains":
        return _norm(y) in _norm(x)
    if x is None or (isinstance(x, str) and not x.strip()):
        return op == "!=" if y not in (None, "") else op == "="
    if op in ("=", "!=") and (_padded(x) or _padded(y)):
        return (_norm(x) == _norm(y)) == (op == "=")
    a, b = _cmp_pair(x, y)
    if op == "=":
        return a == b
    if op == "!=":
        return a != b
    if type(a) is str and _qnum(y) is not None:      # 文字和数字比大小：不算符合
        return False
    try:
        return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[op]
    except TypeError:
        return False


def _col(header, name, what="列"):
    norm = [_norm(h) for h in header]
    n = _norm(name)
    if n in norm:
        return norm.index(n)
    import difflib
    close = difflib.get_close_matches(n, [x for x in norm if x], n=3, cutoff=0.4)
    close += [h for h in norm if h and (n in h or h in n) and h not in close]
    hint = "，最接近的是：%s" % "、".join(header[norm.index(c)] for c in close[:3]) if close else ""
    raise ToolError("没有%s「%s」%s。全部列名：%s" % (what, name, hint, "、".join(h for h in header if h)))


def _out(v):
    if isinstance(v, Decimal):
        if v == v.to_integral_value():
            return int(v)
        return float(round(v, 6))
    if hasattr(v, "isoformat"):
        s = v.isoformat()
        return s[:10] if s.endswith("T00:00:00") else s
    return v if isinstance(v, (int, float)) or v is None else _show(v)


@tool("excel_query", "不写代码查表里的数：筛选、分组、汇总、排序，程序计算。"
      "where 每条 {col, op, value}，op 为 = != > >= < <= contains in（in 的 value 是列表）；"
      "agg 如 {\"销售额\": \"sum\"}，可用 sum avg count min max；sort 如 {\"col\": \"销售额\", \"desc\": true}。"
      "都不给就列出符合条件的行。结果里有出处，回答时引用",
      {"path": _STR, "sheet": _STR, "where": {"type": "array", "items": {"type": "object"}},
       "group_by": {"type": "array", "items": _STR}, "agg": {"type": "object"}, "sort": {"type": "object"},
       "limit": {"type": "integer"}},
      required=["path"], risk=read_risk("path"), sub_ok=True,
      output=O({"source": O({"path": S(""), "sheet": S("")}), "columns": A("", S("")),
                "rows": A("", {"type": "array"}), "rows_total": I(""), "rows_used": I("")}))
def excel_query(ctx, path, sheet=None, where=None, group_by=None, agg=None, sort=None, limit=50):
    return checked_read(ctx, _workbook_path(ctx, path), _query, ctx, path, sheet, where, group_by, agg, sort, limit)


def _query(p, ctx, path, sheet, where, group_by, agg, sort, limit):
    with ExcelValues(p) as reader:
        ws = _sheet(reader.book, sheet, path) if sheet else reader.book.worksheets[0]
        header, rows = _table(reader, ws)
    if not header:
        raise ToolError("「%s」是空的" % ws.title)
    limit = max(1, min(int(limit or 50), 200))
    conds = []
    for c in where or []:
        if not isinstance(c, dict) or "col" not in c:
            raise ToolError('where 的每一条要写成 {"col": 列名, "op": "=", "value": 值}')
        op = str(c.get("op") or "=").strip()
        op = {"==": "=", "<>": "!=", "≠": "!=", "≥": ">=", "≤": "<=", "包含": "contains"}.get(op, op)
        if op not in _OPS:
            raise ToolError("op 只能是：%s" % " ".join(_OPS))
        conds.append((_col(header, c["col"]), op, c.get("value")))
    # 合计、小计行不算数据，免得重复计算
    totals, data = [], []
    for n, r in rows:
        first = next((v for v in r if v is not None and str(v).strip()), None)
        if isinstance(first, str) and _norm(first) in [_norm(w) for w in _TOTAL_WORDS]:
            totals.append(n)
        else:
            data.append((n, r))
    hit = []
    for n, r in data:
        # 先排除有明确依据的不符合行，不让条件的先后顺序影响公式缺口判定。
        if any(not _match(r[i], op, v) for i, op, v in conds if not isinstance(r[i], UnverifiedCell)):
            continue
        for i, _, _ in conds:
            _verified(r[i], ws.title, n, i)
        hit.append((n, r))
    gcols = [_col(header, g) for g in (group_by or [])]
    aggs = []
    for k, fn in (agg or {}).items():
        fn = str(fn).strip().lower()
        fn = {"mean": "avg", "average": "avg", "求和": "sum", "平均": "avg", "计数": "count", "最小": "min", "最大": "max"}.get(fn, fn)
        if fn not in _AGG:
            raise ToolError("agg 的算法只能是：sum avg count min max")
        idx = None if k in ("*", "行数") else _col(header, k)
        aggs.append((k, idx, fn))
    bad = {}
    if gcols or aggs:
        if not aggs:
            aggs = [("*", None, "count")]
        groups, shown = {}, {}
        required = set(gcols) | {idx for _, idx, _ in aggs if idx is not None}
        for n, r in hit:
            for i in required:
                _verified(r[i], ws.title, n, i)
            key = tuple(_norm(_key(r[i])) for i in gcols)     # 空格、全半角不同算同一组
            groups.setdefault(key, []).append(r)
            shown.setdefault(key, [_key(r[i]) for i in gcols])
        columns = [header[i] for i in gcols] + [("行数" if idx is None else header[idx]) + " " + _AGG[fn] for _, idx, fn in aggs]
        table = []
        for key, rs in groups.items():
            line = list(shown[key])
            for k, idx, fn in aggs:
                if idx is None:
                    line.append(len(rs))
                    continue
                vals = [r[idx] for r in rs if r[idx] is not None and str(r[idx]).strip() != ""]
                if fn == "count":
                    line.append(len(vals))
                    continue
                nums = []
                for v in vals:
                    d = _qdate(v) if fn in ("min", "max") and _qnum(v) is None else None
                    x = d if d is not None else _qnum(v)
                    if x is None:
                        bad[header[idx]] = bad.get(header[idx], 0) + 1
                    else:
                        nums.append(x)
                if not nums:
                    line.append(None)
                elif fn == "sum":
                    line.append(sum(nums, Decimal(0)))
                elif fn == "avg":
                    line.append(sum(nums, Decimal(0)) / len(nums))
                else:
                    try:
                        line.append(min(nums) if fn == "min" else max(nums))
                    except TypeError:
                        line.append(None)
            table.append(line)
        if not gcols and not table:
            table = [[0 if fn == "count" or idx is None else None for _, idx, fn in aggs]]
    else:
        columns = ["行号"] + header
        table = [[n] + r for n, r in hit]
    if sort:
        if not isinstance(sort, dict) or "col" not in sort:
            raise ToolError('sort 要写成 {"col": 列名, "desc": true}')
        norm_cols = [_norm(c) for c in columns]
        s = _norm(sort["col"])
        if s in norm_cols:
            si = norm_cols.index(s)
        else:
            cand = [i for i, c in enumerate(norm_cols) if c.startswith(s)]
            if not cand:
                raise ToolError("sort 的列「%s」不在结果里。结果的列：%s" % (sort["col"], "、".join(columns)))
            if len(cand) > 1:
                raise ToolError("排序列不明确，请指定列名：%s" % "、".join(columns[i] for i in cand))
            si = cand[0]
        if not (gcols or aggs) and si:
            for n, r in hit:
                _verified(r[si - 1], ws.title, n, si - 1)

        def sk(line):
            v = line[si]
            if v is None or v == "":
                return (2, 0)
            d = _qdate(v) if not isinstance(v, (int, float, Decimal)) else None
            if d is not None:
                return (0, d.timestamp())
            x = _qnum(v)
            return (0, x) if x is not None else (1, _norm(v))
        filled = [l for l in table if sk(l)[0] < 2]
        empty = [l for l in table if sk(l)[0] == 2]
        try:
            filled.sort(key=sk, reverse=bool(sort.get("desc")))
        except TypeError:
            filled.sort(key=lambda l: _norm(l[si]), reverse=bool(sort.get("desc")))
        table = filled + empty
    res = {"source": {"path": _shown(ctx, p, path), "sheet": ws.title}, "rows_total": len(data), "rows_used": len(hit),
           "columns": columns, "rows": [[_out(v) for v in line] for line in table[:limit]]}
    nums = [n for n, _ in hit]
    if nums:
        res["source"]["rows"] = ("第 %s 行" % "、".join(map(str, nums))) if len(nums) <= 20 else \
            "第 %d–%d 行中符合条件的 %d 行" % (nums[0], nums[-1], len(nums))
    if len(table) > limit:
        res["more"] = "共 %d 行，只列了前 %d 行" % (len(table), limit)
    if totals:
        res["excluded_total_rows"] = totals
    if bad:
        res["non_numeric_skipped"] = bad
    if not hit and rows:
        res["note"] = "没有符合条件的行。检查条件的写法，或先用 excel_read 看看这一列的值长什么样"
    elif not (gcols or aggs) and any(isinstance(v, UnverifiedCell) for _, r in hit for v in r):
        res["note"] = "有未计算公式或错误值，保留了原文，请核实后再用于计算。"
    else:
        res["note"] = "数字由程序计算。回答时原样引用，并写明出处（文件、工作表）"
    if reader.cached:
        res["note"] += " " + reader.CACHE_NOTE
    return res


# ---------------- 图表（版本 21）----------------
# 成品里带图表：给已有的 Excel 加一张图（数据取自表里的一块区域），给已有的 PPT 加一页图表（数据直接给）。
# 两个都是程序画的原生图表（Excel、PowerPoint 里能点开改），不是图片。

CHART_TYPES = ["bar", "line", "pie"]
CHART_WORDS = {"bar": "柱状图", "line": "折线图", "pie": "饼图"}


def _chart_kind(kind):
    k = str(kind or "").strip().lower()
    k = {"column": "bar", "柱状图": "bar", "柱形图": "bar", "条形图": "bar", "折线图": "line", "曲线图": "line", "饼图": "pie"}.get(k, k)
    if k not in CHART_TYPES:
        raise ToolError("type 只能是 bar（柱状图）、line（折线图）或 pie（饼图）")
    return k


@tool("xlsx_chart", "给一份已有的 Excel 加图表。数据取自工作表里的一块区域：第一行是表头，第一列是类别，后面每列是一组数",
      {"path": S("Excel 文件，.xlsx"), "range": S("数据区域，如 A1:C13"), "type": S("bar 柱状图、line 折线图、pie 饼图"),
       "sheet": S("数据在哪张表；不填是第一张"), "title": S("图表标题")},
      required=["path", "range", "type"], risk=write_risk,
      output=O({"path": S(""), "version": I(""), "sheet": S(""), "chart": S(""),
                "series": I(""), "points": I("")}))
def xlsx_chart(ctx, path, range, type, sheet=None, title=""):
    openpyxl = _need("openpyxl", "openpyxl")
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.utils import get_column_letter, range_boundaries
    import zipfile
    kind = _chart_kind(type)
    p = policy.resolve(ctx.root, path, write=True)
    if not p.lower().endswith(".xlsx") or not os.path.isfile(p):
        raise ToolError("找不到这份 Excel（要 .xlsx）：%s。先用 write_xlsx 把数据写成表，再加图表。" % path)
    try:
        c1, r1, c2, r2 = range_boundaries(str(range).replace("$", "").strip())
    except Exception:
        raise ToolError("range 要写成 A1:C13 这样的区域")
    if None in (c1, r1, c2, r2) or c2 - c1 < 1 or r2 - r1 < 1:
        raise ToolError("数据区域至少要两列两行：第一行表头，第一列类别，后面是数")
    try:
        with zipfile.ZipFile(p) as z:
            had = any(n.startswith(("xl/charts/", "xl/media/", "xl/pivotTables/")) for n in z.namelist())
        wb = openpyxl.load_workbook(p)
    except Exception as e:
        raise ToolError("这份 Excel 打不开：%s" % e)
    if sheet and sheet not in wb.sheetnames:
        raise ToolError("没有叫「%s」的工作表。有的是：%s" % (sheet, "、".join(wb.sheetnames[:20])))
    ws = wb[sheet] if sheet else wb[wb.sheetnames[0]]
    r2, c2 = min(r2, ws.max_row), min(c2, ws.max_column)
    if c2 - c1 < 1 or r2 - r1 < 1:
        raise ToolError("这块区域里没有足够的数据（表里只有 %d 行 %d 列）" % (ws.max_row, ws.max_column))
    if kind == "pie":
        c2 = c1 + 1                                   # 饼图只画一组数
    chart = {"bar": BarChart, "line": LineChart, "pie": PieChart}[kind]()
    chart.add_data(Reference(ws, min_col=c1 + 1, min_row=r1, max_col=c2, max_row=r2), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=c1, min_row=r1 + 1, max_row=r2))
    chart.title = str(title or "")[:80] or None
    chart.width, chart.height = 18, 10
    anchor = "%s%d" % (get_column_letter(max(c2, ws.max_column) + 2), r1)
    ws.add_chart(chart, anchor)
    ver, old = save_document(ctx, p, wb.save, "加了%s" % CHART_WORDS[kind])
    out = {"path": policy.relpath(ctx.root, p), "sheet": ws.title, "chart": CHART_WORDS[kind], "series": c2 - c1, "points": r2 - r1,
           "at": anchor, "version": ver, "previous_saved_as": old}
    if had:
        out["note"] = "原文件里已有的图表、图片或透视表可能没有保留下来（旧的那份已经留着，需要时用 restore_file 恢复）。"
    return out


@tool("pptx_chart", "给一份已有的 PPT 加一页图表，数据直接给",
      {"path": S("PPT 文件，.pptx"), "title": S("这一页的标题"), "type": S("bar 柱状图、line 折线图、pie 饼图"),
       "categories": A("类别（横轴上的名字）", _STR),
       "series": A("数据系列", O({"name": S("系列名"), "values": A("和类别一一对应的数", {"type": "number"})}))},
      required=["path", "title", "type", "categories", "series"], risk=write_risk,
      output=O({"path": S(""), "version": I(""), "slide": I(""), "chart": S(""),
                "series": I(""), "points": I("")}))
def pptx_chart(ctx, path, title, type, categories, series):
    _need("pptx", "python-pptx")
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    from pptx.util import Emu, Pt
    kind = _chart_kind(type)
    p = policy.resolve(ctx.root, path, write=True)
    if not p.lower().endswith(".pptx") or not os.path.isfile(p):
        raise ToolError("找不到这份 PPT（要 .pptx）：%s。先用 write_pptx 生成，再加图表页。" % path)
    cats = [str(c) for c in (categories or [])]
    if not 1 <= len(cats) <= 40:
        raise ToolError("categories 要有 1 到 40 个")
    rows = []
    for sr in (series or [])[:8]:
        vals = sr.get("values") if isinstance(sr, dict) else None
        if not isinstance(vals, list) or len(vals) != len(cats) or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
            raise ToolError("每个系列的 values 要是 %d 个数，和 categories 一一对应" % len(cats))
        rows.append((str(sr.get("name") or "数据")[:60], vals))
    if not rows:
        raise ToolError("series 至少要有一个")
    if kind == "pie":
        rows = rows[:1]
    try:
        prs = _open_pptx(p)
    except ToolError:
        raise
    except Exception as e:
        raise ToolError("这份 PPT 打不开：%s" % e)
    _check_slide_count(ctx, len(prs.slides) + 1)
    _, content_l, blank_l = _pick_layouts(prs)
    layout = content_l or blank_l
    if layout is None:
        raise ToolError("这份 PPT 里一个版式都没有，加不了页")
    W, H = prs.slide_width, prs.slide_height
    data = CategoryChartData()
    data.categories = cats
    for name, vals in rows:
        data.add_series(name, vals)
    xl = {"bar": XL_CHART_TYPE.COLUMN_CLUSTERED, "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE}[kind]
    drawn = blank_l is not None and _self_drawn(prs)
    if drawn:
        # 版本 38：这份 PPT 是 write_pptx 不带模板时自己画的（每页都没有标题占位符）——图表页照同一套画，
        # 以前这一页用的是默认版式的标题：字体、位置都和前面几页不一样，也没有红线和页码
        slide = _blank_slide(prs, blank_l)
        area = _draw(prs, slide, "chart", str(title)[:120], None, len(prs.slides))
        frame = slide.shapes.add_chart(xl, *area, data)
    else:
        slide = prs.slides.add_slide(layout)
        top = int(H * 0.22)
        placed = False
        for ph in list(slide.placeholders):
            t = _ph_type(ph)
            if t in (1, 3) and not placed:
                ph.text_frame.text = str(title)[:120]
                top = max(top, ph.top + ph.height + int(H * 0.02)) if ph.height else top
                placed = True
            else:
                ph._element.getparent().remove(ph._element)      # 正文占位符不要，位置留给图表
        if not placed:
            box = slide.shapes.add_textbox(int(W * 0.06), int(H * 0.06), int(W * 0.88), int(H * 0.12))
            box.text_frame.text = str(title)[:120]
            box.text_frame.paragraphs[0].runs[0].font.size = Pt(28)
        top = min(top, int(H * 0.4))
        frame = slide.shapes.add_chart(xl, Emu(int(W * 0.07)), Emu(top), Emu(int(W * 0.86)), Emu(int(H * 0.94) - top), data)
    ch = frame.chart
    if drawn:
        _chart_look(ch, kind, len(rows))
    ch.has_legend = kind == "pie" or len(rows) > 1
    if ch.has_legend:
        ch.legend.position = XL_LEGEND_POSITION.BOTTOM
        ch.legend.include_in_layout = False
    if kind == "pie":
        ch.plots[0].has_data_labels = True
        ch.plots[0].data_labels.show_percentage = True
    ver, old = save_document(ctx, p, prs.save, "加了一页%s" % CHART_WORDS[kind])
    return {"path": policy.relpath(ctx.root, p), "slide": len(prs.slides), "chart": CHART_WORDS[kind], "series": len(rows),
            "points": len(cats), "version": ver, "previous_saved_as": old}
