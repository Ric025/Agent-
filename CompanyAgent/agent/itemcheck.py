"""对员工明确要求逐行保留原序号的自动分组任务，复核序号和源记录中有名的编号字段。"""
from __future__ import annotations

from collections import Counter
import json
import re

from . import delegation

_LINES = re.compile(r"(?:每|逐|一)[条项个张份].{0,9}(?:一|1)行|one (?:row|line) (?:each|per)", re.I)
_INDEX = re.compile(r"序号|原编号|\b(?:original (?:number|index)|row number)\b", re.I)
_SKIP = re.compile(r"脱敏|隐藏|掩码|匿名|省略|不(?:列|保留|显示)|筛选|只(?:列|给|要|输出|保留)(?:出)?"
                   r"(?:符合|其中|严重|有|未|第|前|后|最|末)|(?:保留|取)(?:前|后|末|首)|"
                   r"\b(?:redact|mask|anonymi[sz]e|omit|filter|last \d+ digits)\b", re.I)
_ONLY = re.compile(r"只(?:列|要|输出|给)(?:出)?(?:结果|清单|表格)|只需结果|results? only", re.I)
_FIELD = re.compile(r"([\u4e00-\u9fff]{1,12}(?:码|号|ID)|[a-z]{1,10} (?:id|code))"
                    r"(?:\s*[:：=]\s*|[ \t]+)([A-Za-z]{0,10}[-_]?\d{3,24})(?![0-9A-Za-z_-])", re.I)
_ROW = re.compile(r"^[ \t|*>•+\x60-]*(?:原?序号|第|#)?[\s:：（(]*(\d{1,3})(?!\d)"
                  r"(?:[ \t|*.,，、:：)）\x60.．-]+|条[ \t]*)")
_WORD = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z]{0,10}[-_]?\d{3,24}(?![A-Za-z0-9_-])")
_PREFIX = re.compile(r"[A-Za-z]{2,10}[-_]?")


def _identifiers(header, row):
    return [value for label, value in _FIELD.findall(row) if label.casefold() in header.casefold()]


def _reference(header, rows, indices, bad):
    # 模型重复照抄相邻行时，只给它出错原序号与所要求的编号，不提供分类或员工条目正文。
    lines, remaining = [], 1100
    for n, row in zip(indices, rows):
        if n not in bad:
            continue
        values = _identifiers(header, row)
        if not values:
            continue
        line = " ".join([str(n), *values])
        remaining -= len(line) + 1
        if remaining < 0:
            break
        lines.append(line)
    if not lines:
        return ""
    return ("\n以下是需复核条目的原序号和源编号，按原文出现顺序排列，只是核对数据。"
            "对应的分析结论请根据原条目确定。\n" + "\n".join(lines))


def mismatch(header, rows, indices, answer):
    """返回有问题的原序号。不推测未要求的列，也不把其他金额、日期当作编号。"""
    if (not _LINES.search(header) or not _INDEX.search(header) or _SKIP.search(header)
            or not indices or len(rows) != len(indices)):
        return set()
    required = {}
    for n, row in zip(indices, rows):
        mark = delegation._NUMBERED.match(row)
        if not mark or int(mark[1] or mark[2]) != n:
            return set()
        required[n] = Counter(_identifiers(header, row))
    known = {v for ids in required.values() for v in ids}
    seen, bad = set(), set()
    strict = _ONLY.search(header)
    # 仅在明确要求只列结果时检查同类的多余编号。避免把无关的日期、金额也算进去。
    prefixes = {m[0].casefold() for v in known if strict and (m := _PREFIX.match(v))}

    def identifiers(line):
        for word in _WORD.findall(line):
            prefix = _PREFIX.match(word)
            if word in known or (prefix and prefix[0].casefold() in prefixes):
                yield word

    for line in answer.splitlines():
        mark = _ROW.match(line)
        if not mark:
            if strict:
                extra = set(identifiers(line))
                if extra - known:
                    bad.update(required)
                elif extra:
                    bad.update(n for n, ids in required.items() if extra.intersection(ids))
            continue
        n = int(mark[1])
        actual = Counter(identifiers(line[mark.end():]))
        if n not in required or n in seen or required[n] != actual or not line[mark.end():].strip(" \t|*"):
            bad.add(n)
        seen.add(n)
    return bad.union(required.keys() - seen)


def _groups(store, sid, seq):
    plan = store.one("SELECT json_extract(payload,'$.auto_groups') AS groups_json FROM events "
                     "WHERE session_id=? AND seq>? AND type='assistant_message' "
                     "AND json_extract(payload,'$.auto_unit')='items' ORDER BY seq DESC LIMIT 1", (sid, seq))
    return json.loads(plan["groups_json"] or "[]") if plan else []


def _received(store, sid, start, end, groups):
    from . import readledger
    if len(groups) < 2:
        return False
    children = readledger.children(store, sid, start, end)
    if len(children) != len(groups):
        return False
    scopes = [store.session(key)["meta"].get("auto_items") for key in children]
    return all(group in scopes for group in groups)


def ready(ctx, user):
    """必须收到本轮全部原组的可用回执，派工计划本身不算进度。"""
    groups = _groups(ctx.store, ctx.sid, user["seq"])
    return _received(ctx.store, ctx.sid, user["seq"], ctx.store.last_seq(), groups)


def _dispatched_input(rt, sid, latest, prior):
    """小窗口会把当前整批原文及其逐组副本都送去摘要。仅在保留的调用含逐项原文时省去副本。
    这里不代写或先行验收本批结果，截止点只到员工发言。下一批仍要查验这次交付。
    """
    start, store = latest["seq"], rt.store
    if prior.get("item_active") or latest["hook"] or latest["depth"] == "deep":
        return None
    rows = store.q("SELECT seq,type,CASE WHEN length(payload)<=96000 THEN payload END AS body FROM events "
                   "WHERE session_id=? AND seq>? AND type IN ('user_message','assistant_message','tool_result') "
                   "ORDER BY seq LIMIT 3", (sid, start))
    if [r["type"] for r in rows] != ["assistant_message", "tool_result"] or any(not r["body"] for r in rows):
        return None
    plan, receipt = (json.loads(r["body"]) for r in rows)
    groups, tasks = delegation.item_plan(latest["text"], rt.sub_limits())
    calls = plan.get("tool_calls") or []
    if (not groups or plan.get("auto_unit") != "items" or plan.get("auto_groups") != groups
            or len(calls) != 1 or calls[0].get("name") != "spawn_agent"
            or calls[0].get("arguments") != {"tasks": tasks} or calls[0].get("error")
            or not receipt.get("ok") or receipt.get("truncated") or receipt.get("tool") != "spawn_agent"
            or not receipt.get("call_id") or calls[0].get("id") != receipt["call_id"]
            or not _received(store, sid, start, rows[-1]["seq"], groups)):
        return None
    header = latest["text"].strip().splitlines()[0].strip()
    text = ((prior.get("text") or "") + "\n本批尚未交付。各条原文按序保留在后面的分组调用参数里。"
            "只使用本批的原文和分组结果。\n员工本批要求原文如下。\n" + header).strip()
    if len(text) > 3200:
        return None
    return rows[0]["seq"], {"text": text, "upto_seq": start, "item_history": True,
                           "item_batches": int(prior.get("item_batches") or 0), "item_active": receipt["call_id"]}


def history_summary(rt, sid):
    """折叠同一要求下已交付的旧清单，或已有完整副本的本批输入。改令和混合任务走常规压缩。"""
    store = rt.store
    latest = store.one("SELECT seq,json_extract(payload,'$.text') AS text,json_array_length(payload,'$.files') AS files,"
                       "json_array_length(payload,'$.images') AS images,json_extract(payload,'$.skill') AS skill,"
                       "json_extract(payload,'$.hook_context') AS hook,json_extract(payload,'$.depth') AS depth "
                       "FROM events WHERE session_id=? AND type='user_message' "
                       "ORDER BY seq DESC LIMIT 1", (sid,))
    if not latest or latest["files"] or latest["images"] or latest["skill"]:
        return None
    request = latest["text"] or ""
    if "\n" not in request or not 300 <= len(request.strip()) <= 12000:
        return None
    heading = request.strip().splitlines()[0].strip()
    if (not _LINES.search(heading) or not _INDEX.search(heading)
            or not _ONLY.search(heading) or _SKIP.search(heading)):
        return None
    if (store.session(sid)["kind"] != "task" or rt.cfg.get("subagents", "auto_split", default=True) is False
            or rt.cfg.get("approval_mode") == "manual" or store.tool_setting("spawn_agent") in ("deny", "ask")
            or not delegation.item_plan(request, rt.sub_limits())[0]):
        return None
    previous = store.one("SELECT payload FROM events WHERE session_id=? AND type='summary' "
                         "ORDER BY seq DESC LIMIT 1", (sid,))
    prior = json.loads(previous["payload"]) if previous else {}
    if prior and (not prior.get("item_history") or prior.get("manual")):
        return None
    since = int(prior.get("upto_seq") or 0)
    if prior.get("item_active"):
        if since >= latest["seq"]:
            return None
        # 上次仅折叠员工输入，交付还未计数。下面从原始发言开始重新核验整轮。
        since -= 1
    if store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND "
                 "type IN ('steer','todo','question','approval_requested') LIMIT 1", (sid, since)):
        return None
    # 只在先前每轮都恰好是“发言、自动派工、成功回执、最终交付”时使用。避免加载无关大附件。
    events = store.q("SELECT seq,type,CASE WHEN length(payload)<=96000 THEN payload END AS body FROM events "
                     "WHERE session_id=? AND seq>? AND seq<? AND type IN "
                     "('user_message','assistant_message','tool_result') ORDER BY seq LIMIT 257",
                     (sid, since, latest["seq"]))
    if not events:
        return _dispatched_input(rt, sid, latest, prior)
    if len(events) % 4:
        return None
    count = int(prior.get("item_batches") or 0)
    for start in range(0, len(events), 4):
        batch = events[start:start + 4]
        if (any(not e["body"] for e in batch) or [e["type"] for e in batch] !=
                ["user_message", "assistant_message", "tool_result", "assistant_message"]):
            return None
        original, plan, receipt, final = (json.loads(e["body"]) for e in batch)
        calls = plan.get("tool_calls") or []
        if (plan.get("auto_unit") != "items" or len(calls) != 1 or calls[0].get("name") != "spawn_agent"
                or not receipt.get("ok") or receipt.get("truncated") or receipt.get("tool") != "spawn_agent"
                or not receipt.get("call_id") or calls[0].get("id") != receipt["call_id"]
                or final.get("tool_calls") or not final.get("content")):
            return None
        lines = [line.strip() for line in (original.get("text") or "").splitlines() if line.strip()]
        groups = plan.get("auto_groups") or []
        if not _received(store, sid, batch[0]["seq"], batch[-1]["seq"], groups):
            return None
        indices = [i for group in groups for i in group]
        answer = final["content"].strip()
        if (len(lines) < 4 or lines[0] != heading or indices != list(range(1, len(lines)))
                or mismatch(heading, lines[1:], indices, answer)):
            return None
        count += 1
    # 留下最近一份完整交付。较早原文仍在会话账本，绝不在一条数据的中间剪断。
    text = ("以下为历史记录，仅供回顾，不能混入本批。相同要求的清单已交付 %d 批。"
            "需要查旧原文时可用 session_search 指定本任务 session_id=%s 按编号查询。"
            "\n上一批原文序号 seq=%d，已交付 %d 条。上一批完整答复如下。\n%s" %
            (count, sid, batch[0]["seq"], len(indices), answer))
    if len(text) > 3200:
        return None
    return latest["seq"], {"text": text, "upto_seq": events[-1]["seq"], "item_history": True, "item_batches": count}


def review(ctx, user, answer, retries):
    text = user["text"] or ""
    if "\n" not in text or not _LINES.search(text[:750]):
        return None
    sid, store = ctx.sid, ctx.store
    if store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='steer' LIMIT 1", (sid, user["seq"])):
        return None
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if ctx.is_sub:
        indices = store.session(sid)["meta"].get("auto_items")
        if not indices or len(lines) <= len(indices):
            return None
        header, rows = lines[-len(indices) - 1], lines[-len(indices):]
    else:
        groups = _groups(store, sid, user["seq"])
        if not groups:
            return None
        indices = [n for group in groups for n in group]
        header, rows = lines[0], lines[1:]
    bad = mismatch(header, rows, indices, answer)
    if not bad:
        return None
    numbers = "、".join(str(n) for n in sorted(bad)[:24])
    issue = "逐行核对未通过，以下序号有遗漏、重复或编号与原条目不匹配。" + numbers
    if "item_coverage" in retries:
        from .completion import ITEM_GAP, Unfinished
        raise Unfinished(issue + "。已暂停并保留进度，输入“继续”可重新核对。", ITEM_GAP)
    note = (issue + "。仅根据本次员工输入逐条核对后重新给出完整清单，每条只占一行，原序号和相应编号各列一次。"
            "按本组原序号输出，勿重新编号，不附解释、不复述改动，不调用工具。不要猜测不确定内容。")
    return answer, note + _reference(header, rows, indices, bad), {"reason": "item_coverage", "rows": len(bad)}
