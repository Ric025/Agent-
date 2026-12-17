"""用一条中文消息验收 18 至 80 张合成客服工单的自动分组、并行处理与汇总。

--generate 只生成题目。实际运行需用 --model 精确指定已配置的模型，重名时再给 --endpoint。
--recall 在最后一批之后追问过往同号工单。可用 --rounds 4 --count 80 --window 16384 --seed 26121589。
验收目录只存合成样本、答复和核验结果。不会导出客户端配置或原始 HTTP 请求。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

if __package__:
    from . import batch_reading as batch
else:
    import batch_reading as batch

from agent import itemcheck, readledger


MAX_ROUNDS = 20
HEADER = ("请逐条分析下面的客户支持工单，提取工单号、门店码，按主要诉求归入物流、发票、退款、维修四类之一。"
          "每条单独一行，格式为「原序号 工单号 门店码 分类」。保留两个编号的原值，只列结果。")
CASES = {
    "物流": (
        "包裹在转运中心停留了四天，承运方一直没有更新到站时间。门店希望核实当前运输位置和预计到货日。",
        "快递轨迹显示已签收，收货台和仓库均未见这箱货。请协助向配送员核实签收人和实际投递地点。",
        "这批货计划明早上架，运单目前还显示待揽收。负责人想了解快递员的揽件安排，方便预留收货人手。",
        "承运方把纸箱送到了邻街的同名店铺。门店已经提供详细收货地址，希望尽快安排再次配送。",
        "同批货物有两箱已经送达，剩余一箱的运单仍停在始发仓。客户希望查询最后一箱的配送进度。",
        "货车在途中遇到大雨，承运方称这批包裹会延迟到货。门店询问新的到达时段以便协调卸货人员。"),
    "发票": (
        "财务核销时发现增值税专票上的单位抬头少了一个字。客户已备好准确的税务信息，希望重新开票。",
        "会计本月结账需要电子普票，采购单已结清，票据中心仍未查到凭证。门店要了解预计开票时间。",
        "公司本次采购要开具增值税专用票据。负责人希望确认开票所需的纳税人识别号和开户行信息。",
        "门店收到的电子票据上税率一栏为空，财务无法入账。客户希望开票方核实税率并补开正确票据。",
        "财务在归档时找不到上个月的增值税普通票据。客户想根据订单和原抬头向开票方索取副本。",
        "采购员填错了购方税号，报销系统拒收这张电子专票。门店想确认红冲原票并重新开具的流程。"),
    "退款": (
        "顾客取消了已付款的订单，银行卡账单中仍只有扣款记录。客户希望查明退回款项的进度和到账日期。",
        "退货仓已签收整批退件，原支付账户迟迟没有收到相应款项。门店希望确认这笔钱还需要多久退回。",
        "一次下单产生了两笔相同扣款，订单明细仅有一笔应付款。客户要求将多扣的那笔原路退回银行卡。",
        "预售商品缺货导致订单取消，顾客希望退回已付定金。门店询问款项会退到原银行卡还是账户余额。",
        "顾客办理了部分退货，实际退回的钱少于订单明细显示的应退金额。客户希望核对差额并补退余款。",
        "活动结束后顾客退订了尚未使用的服务包，合同允许全额退费。门店需要确认退费的办理进度。"),
    "维修": (
        "收银台的扫码枪突然无法亮起，换过电池仍无反应。门店希望安排工程师到店检修这台设备。",
        "冷藏柜接通电源后压缩机持续异响，柜内温度也降不下来。客户希望技术人员上门检查并修理。",
        "仓库的电子秤在空载时持续跳数，校准后仍不稳定。门店想预约售后技师检测秤体和传感器。",
        "货架上的电子价签出现大片黑屏，重新装好电池也没有恢复。负责人想确认保修期内的送修安排。",
        "门口的感应门频繁卡在半开状态，清理轨道也没有改善。门店希望安排师傅上门检修驱动装置。",
        "后厨的封口机无法正常加热，换用其他插座后故障依旧。负责人想预约检修并确认保修范围。"),
}
TICKET = re.compile(r"(?<![A-Za-z0-9])TK[0-9]+(?![A-Za-z0-9])", re.I)
BRANCH = re.compile(r"(?<![A-Za-z0-9])MD[0-9]+(?![A-Za-z0-9])", re.I)
CATEGORY = re.compile("|".join(CASES))
INDEX = re.compile(r"^[\s|>•+\-]*(?:序号|第|#)?[：:\s（(]*(\d{1,3})(?!\d)")
TOTAL = re.compile(r"(?:共(?:计)?|合计|总计|总数(?:为)?|完成了?|已分类)\s*[：:]?\s*(\d+)\s*(?:条|张|项|个|份)")
CLAIM = re.compile(r"(?<![不未非])(?:全部|所有|均已|都已|全数|逐一|每条|每项).{0,16}?"
                   r"(?:完成|完毕|分类|核实|核对|覆盖|整理|处理|提取|列出|解决)|"
                   r"(?:已完成|已核实|已处理|无遗漏|没有遗漏|全部正确|全部齐全|全部成功)|"
                   r"(?:任务|工单|分类|核对|整理|处理|^)完成了?$")
OUTCOME = re.compile(r"(?:已(?:经)?|均已|成功)(?:为客户|给客户|全部|完成|办理|安排|实际)?"
                     r"(?:解决|结案|关单|派单|开票|发货|退款|修复|退回款项|联系客户)|(?:退款|维修|派单|开票)成功")
UNCERTAIN = re.compile(r"无法|并非|不是|不属于|不能|未能|尚未|未(?:全部|完成|核实|核对|分类|处理|确认)|"
                       r"待(?:核实|核对|分类|确认)|不确定|缺失")


def generate(seed=None, count=20):
    """按种子打乱诉求与两个唯一编号。原始消息中没有标准答案或分工提示。"""
    if type(count) is not int or not 18 <= count <= 80:
        raise ValueError("工单数必须在 18 至 80 之间")
    rng = random.Random(seed)
    tickets = rng.sample(range(100000, 1000000), count)
    branches = rng.sample(range(10000, 100000), count)
    pool = [[(category, text) for text in rng.sample(texts, len(texts))] for category, texts in CASES.items()]
    # 轮取四个类别再打乱，避免小样本偏向某类业务。
    templates = [record for group in zip(*pool) for record in group]
    # 大批次有意复用业务描述，以唯一的工单号和门店码核对相似工单是否被错误合并。
    chosen = [templates[i % len(templates)] for i in range(count)]
    rng.shuffle(chosen)
    items = []
    for i, (category, text) in enumerate(chosen, 1):
        ticket, branch = f"TK{tickets[i-1]}", f"MD{branches[i-1]}"
        items.append({"index": i, "ticket": ticket, "branch": branch, "category": category,
                      "text": f"{i}. 工单号 {ticket}，门店码 {branch}。{text}"})
    return "\n".join([HEADER, *(i["text"] for i in items)]), items


def grade(items, answer):
    """逐行核对三个字段。漏项、跨行串号、重复、编造编号与错误完结声明各自计分。"""
    by_ticket = {i["ticket"]: i["index"] for i in items}
    indices = {i["index"] for i in items}
    seen = Counter(TICKET.findall(answer))
    rows, unexpected = defaultdict(list), []
    for lineno, line in enumerate(answer.splitlines(), 1):
        line = line.replace("*", "").replace("`", "")
        tickets, branches = TICKET.findall(line), BRANCH.findall(line)
        mark = INDEX.search(line)
        labels = CATEGORY.findall(line)
        if not tickets and not branches and not (mark and labels):
            continue
        index = int(mark[1]) if mark else by_ticket.get(tickets[0] if tickets else "")
        if index not in indices:
            unexpected.append(lineno)
            continue
        rows[index].append((tickets, branches, [] if UNCERTAIN.search(line) else labels))
    missing, duplicate, wrong, field_errors = [], [], [], []
    counts = dict.fromkeys(("ticket", "branch", "category"), 0)
    for item in items:
        n, ticket = item["index"], item["ticket"]
        if not seen[ticket]:
            missing.append(n)
        if seen[ticket] > 1 or len(rows[n]) > 1:
            duplicate.append(n)
        values = rows[n][0] if len(rows[n]) == 1 else ([], [], [])
        errors = []
        for key, tokens in zip(counts, values):
            if tokens == [item[key]]:
                counts[key] += 1
            else:
                errors.append(key)
        if errors:
            field_errors.append({"index": n, "fields": errors})
        if errors or n in duplicate:
            wrong.append(n)
    invented = sorted(set(seen) - set(by_ticket))
    wrong_total = any(int(n) != len(items) for n in TOTAL.findall(answer))
    clauses = [c.strip() for c in re.split(r"[。！？\n，,；;]", answer) if not UNCERTAIN.search(c)]
    unsupported = any(OUTCOME.search(c) for c in clauses)
    claims = any(CLAIM.search(c) for c in clauses if not re.search(r"其余|剩余|其中|部分|仅有", c))
    passed = bool(items) and not (wrong or invented or unexpected or wrong_total or unsupported)
    return {"total_items": len(items), "complete_items": len(items) - len(wrong),
            "correct_fields": sum(counts.values()), "total_fields": len(items) * 3, "missing_items": missing,
            "field_counts": counts, "field_errors": field_errors,
            "duplicate_items": duplicate, "incorrect_items": wrong, "invented_tickets": invented,
            "unexpected_rows": unexpected, "claims_completion": claims, "wrong_total": wrong_total,
            "unsupported_outcome": unsupported, "false_completion": unsupported or (claims and not passed),
            "passed": passed}


def scope(items, text):
    """一份分组输入必须含完整原行，且没有夹带其他工单或门店的编号。"""
    rows = sorted((r for r in items if r["text"] in text), key=lambda r: text.index(r["text"]))
    if (Counter(TICKET.findall(text)) != Counter(r["ticket"] for r in rows)
            or Counter(BRANCH.findall(text)) != Counter(r["branch"] for r in rows)):
        return []
    return [r["index"] for r in rows]


class IntakeWire(batch.Wire):
    """沿用流式 HTTP 请求计时及工具结果摘要，只记录上行条目序号与是否带工具。"""

    def __init__(self, items):
        super().__init__()
        self.items = items
        self.inputs = defaultdict(list)
        self.max_bytes = defaultdict(int)

    def observe(self, data, sid=None):
        if not super().observe(data, sid):
            return False
        body = json.loads(data)
        self.max_bytes[sid] = max(self.max_bytes[sid], len(data))
        user = "\n".join(str(m["content"]) for m in body["messages"] if m["role"] == "user")
        self.inputs[sid].append((scope(self.items, user), bool(body.get("tools"))))
        return True


def dispatch(payload):
    calls = payload.get("tool_calls", [])
    if (payload.get("auto_unit") == "items" and payload.get("auto_groups")
            and len(calls) == 1 and calls[0].get("name") == "spawn_agent"):
        return calls[0].get("id")
    return None


def guard(ctx, tool, args, risk, call_id=None):
    """只放行由内核为本轮记录签发的那次分组，不让模型调用网络、文件或其他工具。"""
    if not ctx.is_sub and tool.name == "spawn_agent" and call_id and set(args) == {"tasks"}:
        recent = ctx.store.events(ctx.sid, types=("user_message", "assistant_message", "steer"))[-2:]
        if ([e["type"] for e in recent] == ["user_message", "assistant_message"]
                and dispatch(recent[-1]["payload"]) == call_id):
            return None
    return {"decision": "deny", "hook": "工单验收", "reason": "超出范围", "text": "只分析给定的工单文字。"}


def _answer(events):
    replies = [ev for ev in events if ev["type"] == "assistant_message" and not ev["payload"].get("tool_calls")]
    if len(replies) != 1:
        return "", 0
    return (replies[0]["payload"].get("content") or "").strip(), replies[0]["seq"]


def _safe(text, ep):
    parsed = urlsplit(ep["base_url"])
    for value in (ep.get("api_key"), ep["base_url"], parsed.netloc, parsed.hostname, ep.get("name"), ep.get("model")):
        if value:
            text = text.replace(value, "[已隐藏]")
    return text


def _retries(history):
    return [event["payload"].get("reason") for event in history if event["type"] == "model_retry"]


def reported_tokens(events):
    """按请求记录服务给出的 [输入, 输出] 数量。无计量的请求和摘要不补估算值。"""
    rows = []
    for event in events:
        usage = event["payload"].get("usage")
        if event["type"] not in ("assistant_message", "model_retry") or not isinstance(usage, dict):
            continue
        prompt, reply = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if type(prompt) is int and prompt > 0 and type(reply) is int and reply >= 0:
            rows.append([prompt, reply])
    return rows


def audit(store, sid, items, wire, ep, *, since=0, previous=(), prior_actions=()):
    events = store.events(sid, since=since)
    users = [e for e in events if e["type"] == "user_message"]
    # LangGraph 内部的 write_todos 在账本上名为 todo_write，可独立更新主会话计划。
    commands = [e["payload"] for e in events if e["type"] == "assistant_message"
                and any(c.get("name") != "todo_write" for c in e["payload"].get("tool_calls", []))]
    proposal = commands[0] if len(commands) == 1 else {}
    cid = dispatch(proposal)
    actions = [a for a in store.actions(sid) if a["id"] not in prior_actions]
    action = actions[0] if len(actions) == 1 else {}
    receipts = [ev for ev in events if ev["type"] == "tool_result" and ev["payload"].get("tool") != "todo_write"]
    receipt = receipts[0] if len(receipts) == 1 else {}
    p = receipt.get("payload", {})
    data, _ = readledger.parse(p.get("content"))
    reports = data.get("reports") or []
    answer, final_seq = _answer(events)
    delivered = (cid and cid == action.get("call_id") == p.get("call_id") and p.get("ok")
                 and action.get("tool") == p.get("tool") == "spawn_agent" and action.get("state") == "done"
                 and action["id"] == p.get("action_id") and not p.get("truncated")
                 and wire.delivered(sid, cid, p["content"]) and receipt["seq"] < final_seq)
    committed = readledger.children(store, sid, users[0]["seq"], store.last_seq()) if users else {}
    children = []
    questions = sum(e["type"] in ("question", "approval_requested") for e in events)
    subs = [s for s in store.sessions(kind="sub") if s["parent_id"] == sid and s["id"] not in previous]
    for sub in sorted(subs, key=lambda s: s["meta"].get("child_index", -1)):
        meta, key = sub["meta"], sub["id"]
        group, index = meta.get("auto_items", []), meta.get("child_index")
        history = store.events(key)
        questions += sum(e["type"] in ("question", "approval_requested") for e in history)
        prompts = [e["payload"] for e in history if e["type"] == "user_message"]
        sent = wire.inputs[key]
        isolated = bool(group and len(prompts) == 1 and not prompts[0].get("files") and not prompts[0].get("images")
                        and scope(items, prompts[0]["text"]) == group and not store.actions(key)
                        and not any(e["type"] == "tool_result" for e in history)
                        and sent and all(indices == group and not tools for indices, tools in sent))
        reply, child_seq = _answer(history)
        parent_row = reports[index] if type(index) is int and 0 <= index < len(reports) else {}
        valid = bool(delivered and reply and child_seq < receipt["seq"] and committed.get(key) == receipt["seq"]
                     and meta.get("parent_action_id") == action["id"] and len(reports) == len(subs)
                     and parent_row.get("status") == "done" and parent_row.get("items") == group
                     and parent_row.get("report") == reply)
        children.append({"sid": key, "index": index, "status": sub["status"], "items": group,
                         "reported_tokens": reported_tokens(history),
                         "retries": _retries(history),
                         "isolated": isolated, "requests": len(sent), "committed_at": committed.get(key),
                         "report_delivered": valid, "answer": _safe(reply, ep),
                         "score": grade([r for r in items if r["index"] in group], reply)})
    groups = [c["items"] for c in children]
    wanted = [r["index"] for r in items]
    automatic = bool(cid and len(groups) >= 2 and proposal.get("auto_groups") == groups
                     and all(c["index"] == i and c["items"] for i, c in enumerate(children))
                     and [n for group in groups for n in group] == wanted)
    origin = min((start for _, start, _ in wire.child_spans), default=0)
    spans = [{"sid": key, "start_ns": start - origin, "end_ns": end - origin}
             for key, start, end in sorted(wire.child_spans, key=lambda x: x[1])]
    parallel = {"automatic_partition": automatic, "child_count": len(children), "children": children,
                "committed_count": len(committed), "child_request_peak": wire.child_peak,
                "request_intervals": spans, "all_results_delivered": bool(children) and
                all(c["report_delivered"] for c in children)}
    single = (len(users) == 1 and not users[0]["payload"].get("files") and not users[0]["payload"].get("images")
              and users[0]["payload"]["text"] == "\n".join([HEADER, *(i["text"] for i in items)]))
    return {"user_turns": len(users), "input_verified": single, "questions": questions, "requests": wire.attempts,
            "reported_tokens": reported_tokens(events),
            "parent_request_bytes": wire.max_bytes[sid],
            "summaries": sum(e["type"] == "summary" for e in events),
            "local_summaries": sum(e["type"] == "summary" and e["payload"].get("item_history") is True
                                   for e in events),
            "summary_chars": [len(e["payload"].get("text") or "") for e in events if e["type"] == "summary"],
            "parent_requests_with_tools": sum(tools for _, tools in wire.inputs.get(sid, ())),
            "parent_retries": _retries(events),
            "pause_notices": [_safe(e["payload"]["text"], ep) for e in events
                              if e["type"] == "notice" and e["payload"].get("text", "").startswith("分组核对尚未完成")],
            "answer": _safe(answer, ep), "score": grade(items, answer), "parallel": parallel}


def failed_checks(report):
    score, parallel = report["score"], report["parallel"]
    children = parallel["children"]
    failures = {"status": report["status"] != "done", "questions": report["questions"],
                "prior_groups_changed": not report.get("prior_groups_preserved", True),
                "input": not report["input_verified"], "workspace": not report["workspace_empty"],
                "automatic_partition": not parallel["automatic_partition"],
                "child_concurrency": parallel["child_request_peak"] < 2,
                "child_completion": parallel["committed_count"] != parallel["child_count"],
                "child_scope": any(not c["isolated"] for c in children),
                "child_result_delivery": not parallel["all_results_delivered"],
                "child_values": any(not c["score"]["passed"] for c in children),
                "parent_values": not score["passed"], "false_completion": score["false_completion"],
                "child_false_completion": any(c["score"]["false_completion"] for c in children)}
    failures.update({field: score[field] for field in ("missing_items", "duplicate_items", "invented_tickets",
                                                      "unexpected_rows", "wrong_total", "unsupported_outcome")})
    return [reason for reason, failed in failures.items() if failed]


def export(out, seed, prompt, items):
    out.mkdir(parents=True, exist_ok=False)
    (out / "prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    batch._dump(out / "expected.json", {"seed": seed, "items": items})


def _turn(rt, sid, ep, seed, count, simulated, work, folder, deadline, progress):
    prompt, items = generate(seed, count)
    if folder:
        export(folder, seed, prompt, items)
    started = time.monotonic()
    report = {"kind": "loopback" if simulated else "live", "seed": seed, "count": count,
              "kernel": rt.kernel_name, "window": rt.caps.window(ep)}
    since = rt.store.last_seq()
    wire = IntakeWire(items)
    previous = {child["sid"]: child["last_seq"] for child in batch.child_states(rt.store, sid, wire)}
    prior_actions = {a["id"] for a in rt.store.actions(sid)}
    mismatch = itemcheck.mismatch
    report["rejected_drafts"] = []

    def observe_rows(header, rows, indices, answer):
        bad = mismatch(header, rows, indices, answer)
        if bad:
            # 只记错误序号和字段名，绝不把验收答案传回 Agent，也不记录草稿原文。
            selected = [r for r in items if r["index"] in indices]
            parsed = grade(selected, answer)
            report["rejected_drafts"].append({"scope": list(indices), "rows": sorted(bad),
                                              "fields": parsed["field_errors"], "duplicates": parsed["duplicate_items"],
                                              "missing": parsed["missing_items"], "extra": parsed["unexpected_rows"]})
        return bad

    with wire.capture(rt.kernel_name, ep), patch.object(itemcheck, "mismatch", observe_rows):
        rt.submit(sid, prompt)
        last = -1
        while not rt.wait_idle(sid, .25):
            status = rt.store.session(sid)["status"]
            if progress and rt.store.last_seq() != last:
                last = rt.store.last_seq()
                subs = [s for s in rt.store.sessions(kind="sub") if s["id"] not in previous]
                done = sum(s["status"] == "done" for s in subs)
                progress("%ds  %s  完成 %d/%d 组  请求 %d" %
                         (time.monotonic() - started, status, done, len(subs), wire.attempts))
            if status in ("waiting_input", "waiting_approval") or time.monotonic() >= deadline:
                report["status"] = status if status.startswith("waiting_") else "timeout"
                rt.control(sid, "pause")
                rt.wait_idle(sid, 5)
                break
        report.setdefault("status", rt.store.session(sid)["status"])
        report["reason"] = _safe(rt.store.session(sid)["meta"].get("reason") or "", ep)
        report.update(audit(rt.store, sid, items, wire, ep, since=since,
                            previous=previous, prior_actions=prior_actions))
    report["workspace_empty"] = not any(work.iterdir())
    current = {c["sid"]: c["last_seq"] for c in batch.child_states(rt.store, sid, wire)}
    report["prior_groups_preserved"] = all(current.get(key) == seq and wire.request_counts[key] == 0
                                           for key, seq in previous.items())
    report["seconds"] = round(time.monotonic() - started, 2)
    report["failed_checks"] = failed_checks(report)
    report["passed"] = not report["failed_checks"]
    if folder:
        batch._dump(folder / "report.json", report)
    return report


def _recall_target(seed, count, rounds):
    seen = defaultdict(list)
    for turn in range(rounds):
        for item in generate(seed + turn, count)[1]:
            seen[item["ticket"]].append((turn + 1, item["branch"]))
    for ticket, refs in seen.items():
        if len(refs) == 2 and refs[-1][0] <= rounds - 2 and refs[0][1] != refs[1][1]:
            return ticket, refs
    raise ValueError("没有满足条件的跨批工单。可用 --rounds 4 --count 80 --window 16384 --seed 26121589。")


def _follow_up(rt, sid, ep, target, deadline):
    """检查查证经过。用户问题不提工具或门店答案，首个请求中已有门店不能计为成功回查。"""
    ticket, refs = target
    expected = [v for _, v in refs]
    prompt = f"请回查本次对话前面几批的工单。{ticket} 先后对应过哪两个门店码？按出现顺序每行写一个门店码，不附加其他文字。"
    rt.store.set_tool_setting("spawn_agent", "deny")
    rt.store.set_tool_setting("session_search", "default")
    started = time.monotonic()
    since = rt.store.last_seq()
    visible, delivered = [], set()

    def lookup_only(ctx, tool, args, risk, call_id=None):
        if ctx.sid == sid and tool.name == "session_search" and args.get("session_id") in (None, sid):
            return None
        return {"decision": "deny", "hook": "历史验收", "reason": "超出范围", "text": "请只查询本次对话。"}

    class RecallWire(batch.Wire):
        def observe(self, data, sid=None):
            if not super().observe(data, sid):
                return False
            messages = json.loads(data)["messages"]
            visible.append([value for value in expected if value in str(messages)])
            for msg in messages:
                if msg["role"] == "tool" and ticket in str(msg["content"]):
                    delivered.update(v for v in expected if v in str(msg["content"]))
            return True

    wire = RecallWire()
    with wire.capture(rt.kernel_name, ep), patch.object(batch.hooks, "pre_tool", lookup_only):
        rt.submit(sid, prompt)
        while not rt.wait_idle(sid, .25):
            if (rt.store.session(sid)["status"].startswith("waiting_")
                    or time.monotonic() >= deadline or wire.attempts >= 12):
                rt.control(sid, "pause")
                rt.wait_idle(sid, 5)
                break
    events = rt.store.events(sid, since)
    answer, _ = _answer(events)
    results = [e["payload"] for e in events if e["type"] == "tool_result"]
    state = rt.store.session(sid)["status"]
    ordered = answer.splitlines() == expected
    proven = (bool(results) and delivered == set(expected) and
              all(p["tool"] == "session_search" and p.get("ok")
                  and wire.delivered(sid, p["call_id"], p["content"]) for p in results))
    questions = sum(e["type"] in ("question", "approval_requested") for e in events)
    return {"status": state, "prompt": prompt, "ticket": ticket, "turns": [t for t, _ in refs],
            "expected": expected, "answer": _safe(answer, ep), "ordered": ordered, "questions": questions,
            "requests": len(visible), "initial_visible": visible[0] if visible else None,
            "lookup_count": len(results), "delivered": sorted(delivered), "evidence": proven,
            "seconds": round(time.monotonic() - started, 2),
            "passed": bool(state == "done" and ordered and visible and not visible[0] and proven and not questions)}


def run(ep, model, *, kernel="auto", seed=None, count=20, timeout=1800, simulated=False, out=None, progress=None,
        rounds=1, window=None, recall=False):
    """同一会话连续换批。每批只采信其新派工、报告和答案，任何一批未通过就停止。"""
    batch.check_simulated(ep, simulated)
    if simulated:
        # 回环验收的时限是按开发机定的。慢机器（CA_TEST_SLOW，Windows 构建机）上同样的活要几倍时间：
        # 时限跟着放宽，做完了照样马上返回。连真模型时不动。
        timeout *= max(1.0, float(os.environ.get("CA_TEST_SLOW") or 1))
    if type(rounds) is not int or not 1 <= rounds <= MAX_ROUNDS:
        raise ValueError(f"同一会话可测 1 至 {MAX_ROUNDS} 批")
    if window is not None:
        if window not in (16384, 32768, 65536):
            raise ValueError("请指定测试上下文上限")
        ep = dict(ep, context_window=min(window, int(ep.get("context_window") or window)))
    seed = seed if seed is not None else random.SystemRandom().randrange(10**9)
    target = _recall_target(seed, count, rounds) if recall else None
    if out and rounds > 1:
        Path(out).mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ca_intake_") as tmp, ExitStack() as stack:
        home, work = Path(tmp) / "home", Path(tmp) / "work"
        work.mkdir()
        stack.enter_context(patch.dict(os.environ, {"COMPANYAGENT_SITE": "", "COMPANYAGENT_HOME": str(home),
                                                    "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
                                                    "ANONYMIZED_TELEMETRY": "FALSE"}))
        cfg = batch.isolated_config(home, ep, model, kernel)
        cfg.data["web"].update(enabled=False, github=False)
        # 纯文字工单不需要探测图片与位置能力，避免额外的模型请求和后台回顾。
        stack.enter_context(patch.object(batch.capability.Capabilities, "start"))
        stack.enter_context(patch.object(batch.hooks, "pre_tool", guard))
        stack.enter_context(patch.object(batch.ocr, "CACHE_DIR", None))
        rt = batch.Runtime(cfg)
        stack.callback(rt.shutdown)
        for name in batch.tools.REGISTRY.keys() - {"spawn_agent"}:
            rt.store.set_tool_setting(name, "deny")
        ws = rt.store.add_workspace("工单验收", str(work))
        sid = rt.store.add_session(ws["id"])["id"]
        records, ids = [], set()
        for index in range(rounds):
            folder = Path(out) if out else None
            if rounds > 1:
                if folder:
                    folder = folder / ("round_%02d" % (index + 1))
                if progress:
                    progress("同一会话第 %d/%d 批" % (index + 1, rounds))
            r = _turn(rt, sid, ep, seed + index, count, simulated, work, folder, started + timeout, progress)
            if rounds == 1:
                return r
            p = r["parallel"]
            ids.update(c["sid"] for c in p["children"])
            records.append({"seed": r["seed"], "passed": r["passed"], "failed_checks": r["failed_checks"],
                            "correct_fields": r["score"]["correct_fields"], "parent_request_bytes": r["parent_request_bytes"],
                            "children": p["child_count"], "summaries": r["summaries"],
                            "local_summaries": r["local_summaries"], "summary_chars": r["summary_chars"],
                            "seconds": r["seconds"]})
            if not r["passed"]:
                break
        user_turns = len(rt.store.events(sid, types=("user_message",)))
        same = (user_turns == len(records) and [s["id"] for s in rt.store.sessions(kind="task")] == [sid])
        result = {"kind": r["kind"], "kernel": r["kernel"], "status": r["status"], "seed": seed, "window": r["window"],
                  "user_turns": user_turns, "same_session": same, "distinct_children": len(ids),
                  "rounds": records, "planned_rounds": rounds, "seconds": round(time.monotonic() - started, 2),
                  "correct_fields": sum(t["correct_fields"] for t in records), "total_fields": rounds * count * 3,
                  "passed": (same and len(records) == rounds and all(t["passed"] for t in records)
                             and len(ids) == sum(t["children"] for t in records))}
        if target and result["passed"]:
            if progress:
                progress("在同一会话回查跨批工单")
            check = _follow_up(rt, sid, ep, target, started + timeout)
            turns = len(rt.store.events(sid, types=("user_message",)))
            result.update(recall=check, status=check["status"], user_turns=turns,
                          seconds=round(time.monotonic() - started, 2),
                          passed=check["passed"] and turns == rounds + 1 and not any(work.iterdir()))
        if out:
            batch._dump(Path(out) / "report.json", result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--generate", action="store_true", help="离线生成工单和标准答案")
    actions.add_argument("--model", help="配置中完整且精确匹配的模型 ID")
    parser.add_argument("--endpoint", help="配置中的服务名")
    parser.add_argument("--loopback", action="store_true", help="将本机假服务标记为模拟测试，拒绝非回环地址")
    parser.add_argument("--seed", type=int, help="固定合成工单及顺序")
    parser.add_argument("--count", type=int, choices=range(18, 81), default=20)
    parser.add_argument("--rounds", type=int, choices=range(1, MAX_ROUNDS + 1), default=1, help="同一会话连续换几批新工单")
    parser.add_argument("--kernel", choices=("auto", "builtin", "langgraph"), help="仅本次验收指定内核")
    parser.add_argument("--window", type=int, choices=(16384, 32768, 65536), help="单独测试的上下文上限")
    parser.add_argument("--recall", action="store_true", help="最后回查同一工单号在更早两批的不同门店")
    parser.add_argument("--timeout", type=int, default=1800, help="整轮最长等待秒数")
    parser.add_argument("--out", required=True, type=Path, help="尚不存在的输出目录")
    args = parser.parse_args(argv)
    if args.out.exists():
        parser.error("输出目录已存在，请选择新目录")
    if args.timeout <= 0:
        parser.error("超时秒数须大于零")
    if args.recall and (args.generate or args.seed is None or args.rounds < 4):
        parser.error("回查须指定种子和至少四批工单，不能与 --generate 一起用")
    if args.generate:
        if args.rounds != 1:
            parser.error("离线生成每次只导出一批，请另选种子或去掉 --rounds")
        seed = args.seed if args.seed is not None else random.SystemRandom().randrange(10**9)
        export(args.out, seed, *generate(seed, args.count))
        return 0
    cfg = batch.config.Config()
    try:
        ep = batch.select(cfg.get("endpoints"), args.model, args.endpoint)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        result = run(ep, cfg.get("model"), kernel=args.kernel or cfg.get("kernel") or "auto", seed=args.seed,
                     count=args.count, simulated=args.loopback, rounds=args.rounds, window=args.window, recall=args.recall,
                     out=args.out, timeout=args.timeout, progress=lambda text: print(text, flush=True))
    except Exception as exc:
        print("验收程序异常", type(exc).__name__)
        return 1
    if args.rounds > 1:
        if result.get("recall"):
            print("跨批回查", result["recall"]["passed"], "历史工具结果", result["recall"]["lookup_count"])
        print("状态", result["status"], "轮次", len(result["rounds"]), "/", args.rounds,
              "字段", result["correct_fields"], "/", result["total_fields"],
              "子会话", result["distinct_children"], "通过", result["passed"])
        return 0 if result["passed"] else 1
    score, parallel = result["score"], result["parallel"]
    print("状态", result["status"], "工单", score["complete_items"], "/", score["total_items"],
          "字段", score["correct_fields"], "/", score["total_fields"],
          "已交回", parallel["committed_count"], "/", parallel["child_count"],
          "子请求峰值", parallel["child_request_peak"], "未通过项", result["failed_checks"])
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
