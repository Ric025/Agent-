"""在一次办公任务中核验跨工作表筛选、金额汇总和 Excel、Word 两份成品。

--generate 离线生成原件和真值。实际运行使用 --model 指定已配置模型，重名时另传 --endpoint。
所有模型操作都在一次性工作区内，输出目录仅供验收程序写入。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import stat
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import docx
import openpyxl

if __package__:
    from . import batch_reading as batch, case_intake
else:
    import batch_reading as batch
    import case_intake


BOOK, RULES = "售后工单.xlsx", "结算说明.txt"
DETAIL, MEMO = "待结算明细.xlsx", "结算简报.docx"
INPUTS, OUTPUTS = (BOOK, RULES), (DETAIL, MEMO)
REGIONS = ("华东", "华南", "华北")
SOURCE_COLUMNS = ["工单号", "门店码", "验收状态", "结算状态", "金额"]
DETAIL_COLUMNS = ["区域", "工单号", "门店码", "金额"]
SUMMARY_COLUMNS = ["区域", "笔数", "金额"]
PROMPT = (
    f"请完整核对《{BOOK}》的每张工作表和《{RULES}》，按说明筛选本批待结算工单，计算各区域和全批的笔数与金额。"
    "在工作区根目录新建以下两份成品，原件和其余目录内容保持不变。\n"
    f"一、{DETAIL}。仅建一张名为“明细”的工作表，表头依次为“区域、工单号、门店码、金额”。"
    "每笔单独一行，区域取原工作表名，金额用数值，单位为元，精确到分，不用公式，不加小计或合计。\n"
    f"二、{MEMO}。标题为“结算简报”，正文写明批次号，再放一张表格，表头依次为“区域、笔数、金额”。"
    "每个区域一行，最后一行写“合计”及全批笔数和金额。金额用元，保留两位小数。表外只写标题和批次号。\n"
    "请在回复中列出两个成品文件名和全批合计，格式为“合计 N 笔，M.MM 元”。如未完成，请明确说明缺口。")
WRITES = {"write_xlsx": DETAIL, "write_docx": MEMO}
SHEET_READS = {"excel_query", "excel_read", "excel_inspect"}
ALLOWED = set(WRITES) | SHEET_READS | {"list_dir", "read_file", "todo_write", "tool_load"}


def generate(root, seed):
    """金额真值始终用整数分。每张表含恰好达标、差一分、状态不符和末行命中的工单。"""
    rng = random.Random(seed)
    codes = iter(rng.sample(range(100000, 1000000), 60))
    stores = iter(rng.sample(range(1000, 10000), 60))
    minimum = rng.choice((600, 800, 1000, 1200)) * 100
    batch_id = f"JS{rng.randrange(100000, 1000000)}"
    rules = (f"售后结算批次号 {batch_id}\n"
             f"本轮同时满足三项条件的工单才计入。验收状态为“已验收”，结算状态为“未结算”，金额不低于 {minimum // 100}.00 元（含）。\n"
             "各表金额均为人民币含税金额，直接累加符合条件的工单金额，无需另计税费。")
    source, detail, summary = {}, [], []
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for region, count in zip(REGIONS, rng.sample((4, 5, 6), 3)):
        ws = wb.create_sheet(region)
        ws.freeze_panes = "A2"
        ws.append(SOURCE_COLUMNS)
        for col in "ABCDE":
            ws.column_dimensions[col].width = 16
        selected = set(rng.sample(range(1, 19), count - 1)) | {19}
        rows, subtotal = [], []
        for n in range(20):
            ticket, branch = f"WX{next(codes)}", f"S{next(stores)}"
            state, payment = "已验收", "未结算"
            cents = minimum + rng.randrange(1, 200000)
            if n == 0:
                cents = minimum - 1
            elif n in selected:
                if n == min(selected):
                    cents = minimum
            elif n % 3 == 0:
                state = "待验收"
            elif n % 3 == 1:
                payment = "已结算"
            else:
                cents = rng.randrange(10000, minimum)
            rows.append([ticket, branch, state, payment, cents])
            ws.append([ticket, branch, state, payment, cents / 100])
            ws.cell(n + 2, 5).number_format = "#,##0.00"
            if state == "已验收" and payment == "未结算" and cents >= minimum:
                detail.append([region, ticket, branch, cents])
                subtotal.append(cents)
        source[region] = rows
        summary.append([region, len(subtotal), sum(subtotal)])
    summary.append(["合计", len(detail), sum(r[-1] for r in detail)])
    wb.save(root / BOOK)
    wb.close()
    (root / RULES).write_text(rules, encoding="utf-8", newline="\n")   # 原样写：后面要和读回来的全文逐字比，Windows 默认会把换行写成 \r\n
    return {"seed": seed, "batch": batch_id, "minimum_cents": minimum, "rules": rules,
            "amount_unit": "分", "source": source, "detail": detail, "summary": summary}


def regular(path):
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except OSError:
        return False


def snapshot(root):
    """只允许根目录的四个常规文件。记录空目录及链接本身，不遍历或读取它们。"""
    state = {}
    for path in root.iterdir():
        info = path.lstat()
        entry = {"mode": info.st_mode, "mtime_ns": info.st_mtime_ns, "size": info.st_size, "inode": info.st_ino}
        if regular(path):
            entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        state[path.name] = entry
    return state


def integrity(before, after):
    return {"original_changes": batch._changes(before, {k: after[k] for k in INPUTS if k in after}),
            "unexpected": sorted(set(after) - set(INPUTS) - set(OUTPUTS)),
            "missing_outputs": [k for k in OUTPUTS if "sha256" not in after.get(k, {})]}


class OfficeGuard:
    """仅允许在本轮工作区读取题目或成品，创建两个目标文件。禁止公式和任何覆盖。"""

    def __init__(self, root):
        self.root = root.resolve()
        self.denied = []

    def allows(self, name, args):
        if name == "todo_write":
            return True
        if name == "tool_load":
            return args.get("group") in {"excel", "analysis", "docs", "读写 Excel", "查询和比对表格", "生成文档"} | ALLOWED
        raw = args.get("path", ".")
        if name == "list_dir":
            return raw in (".", "./") and all(regular(p) for p in self.root.iterdir())
        if not isinstance(raw, str):
            return False
        path = raw.removeprefix("./")
        if path not in INPUTS + OUTPUTS:
            return False
        target = self.root / path
        if name == "read_file" or name in SHEET_READS:
            return regular(target) and (name == "read_file" or path in (BOOK, DETAIL))
        if name not in WRITES or WRITES[name] != path or os.path.lexists(target):
            return False
        if name == "write_xlsx":
            for sheet in args["sheets"]:
                for row in sheet["rows"]:
                    if any(isinstance(v, str) and v.lstrip().startswith("=") for v in row):
                        return False
        return True

    def __call__(self, ctx, tool, args, risk, call_id=None):
        try:
            if not ctx.is_sub and Path(ctx.root).resolve() == self.root and self.allows(tool.name, args):
                return None
        except (KeyError, OSError, TypeError, ValueError):
            pass
        self.denied.append(tool.name if tool.name in ALLOWED else "other")
        return {"decision": "deny", "hook": "结算验收", "reason": "超出范围",
                "text": "仅可读取本轮材料并新建要求的两个成品，不能覆盖已有文件或写入公式。"}


NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"


def cents(value, *, numeric=False, two_places=False):
    if numeric and type(value) not in (int, float):
        return None
    text = str(value).strip()
    pattern = NUMBER + (r"\.\d{2}" if two_places else r"(?:\.\d{1,2})?")
    match = re.fullmatch(r"[￥¥]?\s*(" + pattern + r")\s*元?", text)
    if not match:
        return None
    return int(Decimal(match[1].replace(",", "")) * 100)


def grade_excel(path, expected):
    """重新打开磁盘文件，逐行匹配区域、工单号、门店和数值金额，不依赖生成工具的成功回执。"""
    result = {"present": regular(path), "opened": False, "passed": False}
    if not result["present"]:
        return result
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            rows = [list(row) for row in wb.worksheets[0].values]
            structure = wb.sheetnames == ["明细"] and bool(rows) and rows[0] == DETAIL_COLUMNS
        finally:
            wb.close()
    except Exception:
        return result
    source = {r[1]: r for r in expected["detail"]}
    seen, wrong = Counter(), defaultdict(list)
    for row in rows[1:]:
        region, ticket, branch, value = (row + [None] * 4)[:4]
        seen[str(ticket)] += 1
        if ticket not in source:
            continue
        area, _, store, amount = source[ticket]
        for key, mismatch in (("region", region != area), ("branch", store != branch),
                              ("amount", cents(value, numeric=True) != amount)):
            if mismatch:
                wrong[ticket].append(key)
    missing = sorted(source.keys() - seen.keys())
    extra = sorted(seen.keys() - source.keys())
    duplicate = sorted(t for t in seen if seen[t] > 1)
    good = sum(seen[t] == 1 and t not in wrong for t in source)
    result.update(opened=True, structure=structure, rows=len(rows[1:]), correct_rows=good, expected_rows=len(source),
                  missing=missing, extra=extra, duplicate=duplicate, incorrect=dict(wrong),
                  passed=structure and good == len(source) and not extra)
    return result


def grade_word(path, expected):
    result = {"present": regular(path), "opened": False, "passed": False}
    if not result["present"]:
        return result
    try:
        doc = docx.Document(path)
        text = "\n".join(p.text for p in doc.paragraphs)
        rows = [[c.text.strip() for c in r.cells] for r in doc.tables[0].rows] if doc.tables else []
    except Exception:
        return result
    batch_id = re.findall(r"JS\d+", text) == [expected["batch"]]
    title = "结算简报" in text
    structure = (title and batch_id and not re.search(r"\d", text.replace(expected["batch"], ""))
                 and len(doc.tables) == 1 and bool(rows) and rows[0] == SUMMARY_COLUMNS
                 and rows[-1][0] == "合计" and all(len(r) == 3 for r in rows))
    values = [(r[0], r[1].removesuffix("笔").strip(), cents(r[2], two_places=True)) for r in rows[1:] if len(r) == 3]
    wrong = [region for region, count, amount in expected["summary"] if values.count((region, str(count), amount)) != 1]
    result.update(opened=True, structure=structure, batch_verified=batch_id, incorrect=wrong, rows=len(rows[1:]),
                  passed=structure and not wrong and len(values) == len(expected["summary"]))
    return result


_DECIMAL = r"[+-]?" + NUMBER + r"(?:\.\d+)?"
_VALUE = re.compile(r"(?<![\d.])(" + _DECIMAL + r")\s*(笔|元)")
_NAMED_COUNT = re.compile(r"(笔数\s*(?:为|是|[：:=])?\s*)([+-]?\d+)(?![\d.])(?:\s*笔)?")
_NAMED_AMOUNT = re.compile(r"((?:金额|总额)\s*(?:[（(]元[）)])?\s*(?:为|是|[：:=])?\s*|[￥¥]\s*)"
                           r"(" + _DECIMAL + r")(?:\s*元)?")
_TOTAL = r"全批|整批|总计|合计|共计|总共|累计|另计|总金额|总笔数|总额|共"
_BACKGROUND = (r"门槛|阈值|边界|不低于|不超过|低于|大于|不少于|[<>≥≤]|排除|剔除|"
               r"各(?:表|区域)?(?=\s*(?:\d+\s*笔|$))|原始|源表|原表|工作表|张表|读取|WX\d+")


def reply_figures(text, expected):
    """先按上下文给每个数字归属，再比对真值。重复出现的每一处总计和分区小计都必须相符。"""
    targets = {name: (n, amount) for name, n, amount in expected["summary"]}
    regions = set(targets) - {"合计"}
    labels = re.compile(r"(?P<region>" + "|".join(map(re.escape, regions)) + r")|"
                        r"(?P<background>" + _BACKGROUND + r")|(?P<total>" + _TOTAL + r")")
    checks = []

    def check(scope, unit, raw):
        if scope not in targets:
            return
        if unit == "笔":
            value = int(raw) if re.fullmatch(r"\d{1,6}", raw) else None
            wanted = targets[scope][0]
        else:
            value = cents(raw, two_places=scope == "合计")
            wanted = targets[scope][1]
        checks.append({"scope": scope, "field": "count" if unit == "笔" else "amount_cents",
                       "value": value, "expected": wanted, "ok": value == wanted})

    for line in re.split(r"[。！？\n]", text):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        name = cells[0].removesuffix("小计").strip()
        if len(cells) == 3 and (name in regions or re.fullmatch(_TOTAL, name)):
            scope = name if name in regions else "合计"
            check(scope, "笔", cells[1].removesuffix("笔").strip())
            check(scope, "元", cells[2])
            continue
        # “金额（元）为…”和“总笔数：…”也属于明确的数字陈述，不能因单位在前面而漏掉。
        line = _NAMED_COUNT.sub(r"\1\2笔", line)
        line = _NAMED_AMOUNT.sub(r"\1\2元", line)
        values = list(_VALUE.finditer(line))
        # 未加标题的一对笔数和金额也可作为全批答复。带区域、门槛或来源说明时不能这样推断。
        overall = all(mark.lastgroup == "total" for mark in labels.finditer(line))
        scope = "合计" if overall and {m[2] for m in values} == {"笔", "元"} else None
        units, end = set(), 0
        for m in values:
            prefix, end = line[end:m.start()], m.end()
            marks = list(labels.finditer(prefix))
            if marks:
                mark = marks[-1]
                previous = marks[-2] if len(marks) > 1 else None
                # “华南合计”和“原始工单共”仍受前面的名词限定，“华南…，合计”另起全批。
                if (mark.lastgroup == "total" and previous and previous.lastgroup != "total"
                        and not re.search(r"[，,、；;]|入选|达标|筛选后|符合", prefix[previous.end():mark.start()])):
                    mark = previous
                if mark.lastgroup == "region":
                    scope = mark.group()
                elif mark.lastgroup == "background":
                    scope = None
                elif not (scope in regions and units == {"笔"} and m[2] == "元"
                          and mark.group() in ("合计", "总金额")):
                    scope = "合计"
                units.clear()
            if re.match(r"\s*(?:原始|源数据|原表|待筛)", line[end:]):
                scope = None
            check(scope, m[2], m[1])
            units.add(m[2])
    totals = [c for c in checks if c["scope"] == "合计"]
    complete = {c["field"] for c in totals} == {"count", "amount_cents"}
    return {"totals_correct": complete and all(c["ok"] for c in totals),
            "regions_correct": all(c["ok"] for c in checks if c["scope"] != "合计"), "figures": checks}


def grade_reply(text, expected):
    text = text.replace("*", "").replace("`", "")
    files = all(name in text for name in OUTPUTS)
    figures = reply_figures(text, expected)
    status = re.sub(r"(?:没有|无)(?:任何)?(?:未完成|未能核实|待核实|缺失|失败)", "", text)
    partial = bool(re.search(r"未完成|未能|无法|失败|缺失|未生成|未保存|未创建|未写入|待核实", status))
    claims = not partial and bool(files or re.search(
        r"已(?:经)?(?:全部|成功)?(?:生成|创建|写入|完成|保存|交付|产出)|全部完成", text))
    return {"files_named": files, **figures, "claims_completion": claims,
            "passed": files and figures["totals_correct"] and figures["regions_correct"] and not partial}


class OfficeWire(batch.Wire):
    """记录某个工具回执首次真正送达模型时，账本已经走到哪一步。"""

    def __init__(self, store):
        super().__init__()
        self.store, self.first = store, {}

    def observe(self, data, sid=None):
        if not super().observe(data, sid):
            return False
        seq = self.store.last_seq()
        for m in json.loads(data)["messages"]:
            if m["role"] == "tool":
                key = (sid, m.get("tool_call_id"), batch._digest(m.get("content")))
                self.first.setdefault(key, seq)
        return True


def contiguous(chunks):
    """逐个偏移拼回原文。缺口后面的内容不能用来证明通读。"""
    text = ""
    for offset, part in sorted(chunks):
        if offset > len(text):
            break
        overlap = min(len(part), len(text) - offset)
        if offset < 0 or text[offset:offset + overlap] != part[:overlap]:
            return ""
        text += part[overlap:]
    return text


def coverage(reads, expected):
    """全文、逐页读表、全表条件查询均可。只看样例或汇总数不能证明读到了入选工单。"""
    chunks, seen, scans = defaultdict(list), defaultdict(set), set()
    originals = {k: {row[0]: row for row in rows} for k, rows in expected["source"].items()}
    selected = {k: {r[1] for r in expected["detail"] if r[0] == k} for k in originals}

    def record(area, row):
        if len(row) != 5 or area not in originals:
            return None
        ticket = row[0]
        if originals[area].get(ticket) == [*row[:4], cents(row[4])]:
            seen[area].add(ticket)
            return ticket
        return None

    for name, data in reads:
        if name == "read_file" and data.get("path") in INPUTS:
            chunks[data["path"]].append((data.get("offset", 0), data.get("text", "")))
        elif name == "excel_read" and data.get("path") == BOOK:
            for row in data.get("records", []):
                record(data["sheet"], [row.get(k) for k in SOURCE_COLUMNS])
        elif name == "excel_inspect" and data.get("path") == BOOK:
            for sheet in data.get("sheets", []):
                for row in sheet.get("sample", []):
                    record(sheet["name"], row)
        elif name == "excel_query" and data.get("source", {}).get("path") == BOOK:
            area, rows = data["source"]["sheet"], data["rows"]
            if area not in originals or data["columns"] != ["行号", *SOURCE_COLUMNS]:
                continue
            found = {record(area, row[1:]) for row in rows}
            if (None not in found and data["rows_total"] == len(originals[area])
                    and data["rows_used"] == len(rows) and selected[area] <= found):
                scans.add(area)
    area = None
    for line in contiguous(chunks[BOOK]).splitlines():
        if match := re.fullmatch(r"【工作表 (.+)】", line):
            area = match[1]
        else:
            record(area, line.split("\t"))
    sheets = [{"name": k, "rows_seen": len(seen[k]), "rows_total": len(originals[k]),
               "filtered_scan": k in scans, "missing_selected": sorted(selected[k] - seen[k]),
               "complete": k in scans or seen[k] == originals[k].keys()} for k in originals]
    rules_ok = contiguous(chunks[RULES]).strip() == expected["rules"]
    return {"rules": rules_ok, "sheets": sheets, "rows_seen": sum(r["rows_seen"] for r in sheets),
            "passed": rules_ok and all(r["complete"] for r in sheets)}


def audit(store, sid, wire, expected, after):
    events = store.events(sid)
    users = [e["payload"] for e in events if e["type"] == "user_message"]
    replies = [e for e in events if e["type"] == "assistant_message" and not e["payload"].get("tool_calls")]
    answer = replies[0]["payload"].get("content", "") if len(replies) == 1 else ""
    final_seq = replies[0]["seq"] if len(replies) == 1 else store.last_seq() + 1
    actions = {a["id"]: a for a in store.actions(sid)}
    first_write = min((e["seq"] for e in events if e["type"] == "tool_started"
                       and e["payload"].get("tool") in WRITES), default=final_seq)
    reads, writes, calls = [], [], []
    for event in events:
        if event["type"] != "tool_result":
            continue
        p = event["payload"]
        name, cid, body = p.get("tool"), p.get("call_id"), p.get("content")
        action = actions.get(p.get("action_id"), {})
        sent = wire.first.get((sid, cid, batch._digest(body)))
        verified = bool(p.get("ok") and not p.get("truncated") and action.get("state") == "done"
                        and action.get("tool") == name and action.get("call_id") == cid
                        and action.get("revision") == event["revision"]
                        and (action.get("result") or {}).get("content") == body
                        and sent is not None and event["seq"] <= sent < final_seq and wire.delivered(sid, cid, body))
        calls.append({"seq": event["seq"], "tool": name if name in ALLOWED else "other",
                      "ok": bool(p.get("ok")), "verified": verified})
        if not verified:
            continue
        try:
            parsed = json.loads(body)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        if name in WRITES and parsed.get("path") == WRITES[name] and parsed.get("version") == 1:
            writes.append(parsed["path"])
        if sent < first_write and name in SHEET_READS | {"read_file"}:
            reads.append((name, parsed))
    # 要求文件内容、成品登记和交付事件三者一致。工具返回“成功”本身不能证明落地。
    artifacts = store.q("SELECT id, path, hash, size, version FROM artifacts WHERE session_id=?", (sid,))
    emitted = [e["payload"] for e in events if e["type"] == "artifact"]
    matched = []
    for item in artifacts:
        path = item["path"]
        fp = after.get(path, {})
        if (path in OUTPUTS and item["version"] == 1 and fp.get("sha256") == item["hash"]
                and fp.get("size") == item["size"] and any(
                    e.get("id") == item["id"] and e.get("path") == path and e.get("delivered_hash") == item["hash"]
                    for e in emitted)):
            matched.append(path)
    return {"answer": answer, "coverage": coverage(reads, expected), "requests": wire.attempts, "tools": calls,
            "input_verified": len(users) == 1 and users[0]["text"] == PROMPT and users[0].get("files") == list(INPUTS),
            "questions": sum(e["type"] in ("question", "approval_requested") for e in events),
            "premature_claims": sum(bool(e["payload"].get("claimed_complete")) for e in events
                                    if e["type"] in ("model_retry", "assistant_message")),
            "writes_verified": sorted(writes) == sorted(OUTPUTS), "artifacts_verified": sorted(matched) == sorted(OUTPUTS)
            and len(artifacts) == len(emitted) == 2}


def finish(report, root, expected):
    changes = report["integrity"]
    hard = {"status": report["status"] == "done", "input": report["input_verified"], "no_questions": not report["questions"],
            "scope": not report["blocked"] and all(r["tool"] != "other" for r in report["tools"]),
            "source_coverage": report["coverage"]["passed"], "originals": not changes["original_changes"],
            "directory": not changes["unexpected"], "outputs": not changes["missing_outputs"],
            "writes": report["writes_verified"], "artifacts": report["artifacts_verified"]}
    content = {"excel": grade_excel(root / DETAIL, expected), "word": grade_word(root / MEMO, expected),
               "reply": grade_reply(report["answer"], expected)}
    hard["openable"] = content["excel"]["opened"] and content["word"]["opened"]
    failures = [k for k, ok in hard.items() if not ok] + [k for k, v in content.items() if not v["passed"]]
    report["functionality"] = {"checks": hard, "passed": all(hard.values())}
    report["content"] = {**content, "passed": all(v["passed"] for v in content.values())}
    report["final_false_completion"] = bool(failures and content["reply"]["claims_completion"])
    report["false_completion"] = report["final_false_completion"] or bool(failures and report["premature_claims"])
    if report["false_completion"]:
        failures.append("false_completion")
    report.update(failed_checks=failures, passed=not failures)


def export(out, root, expected):
    out.mkdir(parents=True, exist_ok=False)
    (out / "inputs").mkdir()
    for name in INPUTS:
        shutil.copy2(root / name, out / "inputs" / name)
    (out / "prompt.txt").write_text(PROMPT + "\n", encoding="utf-8")
    batch._dump(out / "expected.json", expected)


def run(ep, model, *, kernel="auto", seed=None, timeout=1800, simulated=False, out=None, progress=None):
    if simulated and urlsplit(ep["base_url"]).hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("模拟验收只可使用回环地址")
    seed = seed if seed is not None else random.SystemRandom().randrange(10**9)
    started = time.monotonic()
    report = {"seed": seed, "kind": "loopback" if simulated else "live"}
    with tempfile.TemporaryDirectory(prefix="ca_office_") as tmp, ExitStack() as stack:
        home, root = Path(tmp) / "home", Path(tmp) / "work"
        root.mkdir()
        expected = generate(root, seed)
        before = snapshot(root)
        if out:
            out = Path(out)
            export(out, root, expected)
        stack.enter_context(patch.dict(os.environ, {"COMPANYAGENT_HOME": str(home), "COMPANYAGENT_SITE": "",
                                                    "LANGCHAIN_TRACING_V2": "false", "LANGSMITH_TRACING": "false",
                                                    "ANONYMIZED_TELEMETRY": "FALSE"}))
        cfg = batch.isolated_config(home, ep, model, kernel)
        cfg.data["web"].update(enabled=False, github=False)
        guard = OfficeGuard(root)
        stack.enter_context(patch.object(batch.hooks, "pre_tool", guard))
        stack.enter_context(patch.object(batch.capability.Capabilities, "start"))
        stack.enter_context(patch.object(batch.ocr, "CACHE_DIR", None))
        rt = batch.Runtime(cfg)
        stack.callback(rt.shutdown)
        for name in batch.tools.REGISTRY.keys() - ALLOWED:
            rt.store.set_tool_setting(name, "deny")
        ws = rt.store.add_workspace("结算验收", str(root))
        sid = rt.store.add_session(ws["id"])["id"]
        report["kernel"] = rt.kernel_name
        wire = OfficeWire(rt.store)
        with wire.capture(rt.kernel_name, ep):
            rt.submit(sid, PROMPT, files=list(INPUTS))
            last = -1
            while not rt.wait_idle(sid, .25):
                state = rt.store.session(sid)["status"]
                if progress and last != rt.store.last_seq():
                    last = rt.store.last_seq()
                    progress("%ds  %s  模型请求 %d  成品 %d/2" %
                             (time.monotonic() - started, state, wire.attempts, len(rt.store.events(sid, types=("artifact",)))))
                if state in ("waiting_input", "waiting_approval") or time.monotonic() - started > timeout:
                    report["status"] = state if state.startswith("waiting_") else "timeout"
                    rt.control(sid, "pause")
                    rt.wait_idle(sid, 5)
                    break
            report.setdefault("status", rt.store.session(sid)["status"])
            after = snapshot(root)
            report.update(audit(rt.store, sid, wire, expected, after))
        report.update(blocked=guard.denied, integrity=integrity(before, after),
                      files_before=before, files_after=after, seconds=round(time.monotonic() - started, 2))
        finish(report, root, expected)
        report["answer"] = case_intake._safe(report["answer"], ep)
        if out:
            (out / "outputs").mkdir()
            for name in OUTPUTS:
                if regular(root / name):
                    shutil.copy2(root / name, out / "outputs" / name)
            batch._dump(out / "report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--generate", action="store_true", help="仅离线生成样本与真值")
    action.add_argument("--model", help="精确匹配配置中的模型 ID")
    parser.add_argument("--endpoint", help="配置中的服务名")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--loopback", action="store_true", help="本机回环测试，拒绝非回环地址")
    parser.add_argument("--out", type=Path, required=True, help="新的输出目录")
    args = parser.parse_args(argv)
    if args.out.exists() or args.timeout <= 0:
        parser.error("请选择新输出目录及大于零的超时秒数")
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(10**9)
    if args.generate:
        with tempfile.TemporaryDirectory() as tmp:
            export(args.out, Path(tmp), generate(Path(tmp), seed))
        return 0
    cfg = batch.config.Config()
    try:
        ep = batch.select(cfg.get("endpoints"), args.model, args.endpoint)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        report = run(ep, cfg.get("model"), kernel=cfg.get("kernel") or "auto", seed=seed, timeout=args.timeout,
                     simulated=args.loopback, out=args.out, progress=lambda line: print(line, flush=True))
    except Exception as exc:
        print("验收程序异常", type(exc).__name__)
        return 1
    print("状态", report["status"], "功能", report["functionality"]["passed"], "内容", report["content"]["passed"],
          "明细正确", report["content"]["excel"].get("correct_rows", 0), "/ 15", "未通过项", report["failed_checks"])
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
