"""从已落账的同一轮事件生成只读轨迹。只返回计数、文件名和状态，不复制消息或工具正文。"""
from __future__ import annotations

import json
import ntpath
import re

from . import filecontext, policy
from .toolflow import ERROR_CODES


def _n(value):
    return value if type(value) is int and 0 <= value < 2**53 else 0


def _name(value):
    if not isinstance(value, str) or "://" in value:
        return ""
    return " ".join(ntpath.basename(value).split())[:200]


def _names(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return [name for x in raw if (name := _name(x))]


def _evidence(db, sid, turn, end):
    """沿用交付核验的分段、页码、工作表和子任务归属规则。没有缺口不代表识读准确。"""
    from .doctext import split_view
    ranges = {}
    state = filecontext._files(db, sid, end, turn, current_only=True, live=False, read_ranges=ranges)
    attached = json.loads(turn["files"] or "[]")
    pieces = {}
    for path in state:
        base = split_view(path, full_span=True)[0]
        # 页图和嵌图归在对应文件下，不能把扫描件的 128 页数成 128 份附件。
        key = base if base in state and path not in attached else path
        pieces.setdefault(key, []).append(path)
    out = []
    for path in dict.fromkeys([p for p in attached if isinstance(p, str) and p] + list(pieces)):
        status, issue, _ = state.get(path, ("", "未见读取记录", False))
        spans = [c["span"] for c in ranges.get(path, ()) if "span" in c]
        chars = pos = segments = pages = 0
        for start, stop, _ in sorted(spans, key=lambda x:x[0]):
            chars += max(0, stop-max(start,pos))
            pos = max(pos, stop)
        unknown_end = spans and chars == pos and not any(type(n) is int and n >= 0 for _, _, n in spans)
        seen = set()
        for part in pieces.get(path, ()):
            selected = split_view(part, full_span=True)[2]
            for chunk in ranges.get(part, ()):
                segments += 1
                total = _n(chunk.get("pages"))
                pages = max(pages, total)
                if total and not chunk.get("unavailable"):
                    seen.update(p for p in chunk.get("view_pages", []) if 0 < _n(p) <= total and (not selected or p in selected))
        # 只取程序产生的进度。省略包含正文、路径或工作表名的任意文字。
        cursor = re.search(r"(?<!\w)offset=(\d{1,15})", issue)
        page = re.search(r"第 (\d{1,9}) 页", issue)
        if not issue:
            detail = "已收到读取记录"
            if status in ("已返回全部正文", "已返回工作表行") or re.fullmatch(r"已返回全部 \d+ 页", status):
                detail = status
        elif cursor and unknown_end:
            detail = "总长度未知，已连续收到 %s 个字符" % cursor[1]
        elif cursor:
            detail = "从第 %d 个字符起缺少记录" % (int(cursor[1])+1)
        elif page:
            detail = "第 %s 页起需核对" % page[1]
        elif issue in ("未见读取记录", "读取失败", "未见读取内容", "未取得工作表明细", "正文只返回了一部分",
                       "本批未带原图", "还有后续页或嵌图", "部分页或图片未能读取"):
            detail = issue
        else:
            detail = "工作表未读全" if "工作表" in issue else "仍有部分内容需要核对"
        out.append({"name": _name(path), "attached": path in attached, "gap": bool(issue),
                    "detail": detail, "cursor": int(cursor[1]) if cursor else None,
                    "chars": chars, "pages": pages, "viewed": len(seen), "segments": segments})
    return out


# 查询只提取必要字段。图片、原文和调用参数不会随轨迹响应发送。
_EVENTS = """
SELECT e.seq,e.ts,e.type,e.revision,a.id AS aid,a.state AS action_state,a.tool,a.risk,
       json_extract(a.args,'$.path') AS target,
       json_extract(e.payload,'$.tool') AS event_tool,json_extract(e.payload,'$.call_id') AS cid,
       json_extract(e.payload,'$.status') AS status,
       json_extract(e.payload,'$.allow') AS allowed,
       json_extract(e.payload,'$.ok') AS ok,
       json_type(e.payload,'$.batch_id')='text' AS batch,
       json_type(e.payload,'$.parent_action_id')='text' AS nested,
       json_extract(e.payload,'$.code') AS result_code,
       json_extract(e.payload,'$.http_status') AS http,
       json_extract(e.payload,'$.usage.prompt_tokens') AS prompt,
       json_extract(e.payload,'$.usage.completion_tokens') AS completion,
       json_extract(e.payload,'$.local_reply') AS local_reply,
       json_extract(e.payload,'$.inherited') AS inherited,
       json_extract(e.payload,'$.auto_read') OR json_extract(e.payload,'$.auto_overview') AS automatic,
       json_array_length(e.payload,'$.auto_groups') AS groups_count,
       json_extract(e.payload,'$.auto_parallel') AS parallel,
       json_extract(e.payload,'$.automatic') AS auto_summary,
       json_extract(e.payload,'$.file_coverage') AS file_gap,
       json_extract(e.payload,'$.goal_incomplete') AS goal_gap,
       json_extract(e.payload,'$.verification_gap') AS verification_gap,
       CASE WHEN e.type='artifact' THEN json_extract(e.payload,'$.path') END AS artifact,
       CASE WHEN e.type='artifact' THEN json_extract(e.payload,'$.version') END AS version
FROM events e LEFT JOIN actions a ON a.id=json_extract(e.payload,'$.action_id')
  AND a.session_id=e.session_id AND a.revision=e.revision
WHERE e.session_id=? AND e.seq BETWEEN ? AND ? AND json_valid(e.payload)
  AND e.type IN ('user_message','assistant_message','model_retry','image_observation','error',
   'summary','summary_skipped','approval_requested','approval_decided','artifact','tool_started',
   'tool_result','loop_guard','notice','question','answer','status','steer','run_continued')
ORDER BY e.seq
"""
_STATES = {"running", "waiting_approval", "waiting_input", "paused", "idle", "done", "failed", "cancelled"}
_WARN = {"unknown", "failed", "denied", "voided", "cancelled", "paused", "skipped", "missing"}


def _events(db, sid, start, end, group, running):
    """同一个动作只显示一次。恢复后调用编号可以复用，不能靠编号将两次写入合成一次。"""
    result, active, spawns = [], {}, []
    planned = parallel = 0
    for row in db.q(_EVENTS, (sid, start, end)):
        kind, aid = row["type"], row["aid"]
        item = dict(seq=row["seq"], ts=row["ts"], kind=kind, group=group, state="", attention=False)
        if kind in ("tool_started", "tool_result", "approval_requested", "approval_decided"):
            tool = row["tool"] or row["event_tool"]
            item.update(tool=tool if isinstance(tool, str) and re.fullmatch(r"[\w.-]{1,80}", tool) else "",
                        risk=row["risk"] if row["risk"] in policy.RISK_LABEL else "", name=_name(row["target"]))
            # 旧版及本地计划工具没有动作编号。只认同一轮、同一工具的未完成调用。
            marker = aid
            if row["nested"]:
                item["nested"] = True
            if row["batch"]:
                item["batch"] = True
            if not marker and isinstance(row["cid"], str) and row["cid"] and item["tool"]:
                marker = (row["revision"], item["tool"], row["cid"])
            if kind == "approval_requested":
                item["kind"] = "approval"
                item["state"] = "awaiting" if row["action_state"] == "awaiting" else "requested"
                item["attention"] = item["state"] == "awaiting"
            elif kind == "approval_decided":
                item.update(kind="decision", state="approved" if row["allowed"] else "denied")
            elif kind == "tool_started":
                state = "running" if running else "missing"
                if row["action_state"] in ("done", "failed"):
                    state = "recorded"
                elif row["action_state"] == "unknown" or (not running and row["action_state"] == "running"):
                    state = "unknown"
                item.update(kind="tool", state=state)
                if marker:
                    active[marker] = item
                if aid and tool == "spawn_agent":
                    spawns.append(aid)
            else:
                state = row["action_state"]
                if row["ok"] != 1 and row["result_code"] in ("committed_unverified", "unknown_result"):
                    state = "unknown"
                if state not in ("unknown", "failed", "denied", "voided"):
                    state = "done" if row["ok"] == 1 else "failed"
                old = active.pop(marker, None)
                if row["result_code"] in ERROR_CODES:
                    (old if old is not None else item)["code"] = row["result_code"]
                if old is not None:
                    old.update(state=state, attention=state in _WARN, end_seq=row["seq"],
                               elapsed_ms=max(0, round((row["ts"] - old["ts"]) * 1000)))
                    continue
                item.update(kind="tool", state=state)
        elif kind == "assistant_message":
            if row["groups_count"]:
                planned += _n(row["groups_count"])
                parallel = max(parallel, _n(row["parallel"]))
                item.update(kind="split", count=_n(row["groups_count"]), parallel=_n(row["parallel"]))
            elif row["automatic"] or row["local_reply"]:
                item["kind"] = "local"
            else:
                item["kind"] = "model"
        elif kind == "status":
            if row["status"] not in _STATES:
                continue
            item.update(state=row["status"], attention=bool(row["verification_gap"]))
        elif kind == "artifact":
            item.update(name=_name(row["artifact"]), version=_n(row["version"]))
        elif kind == "notice":
            if not (row["file_gap"] or row["goal_gap"]):
                continue
            item.update(kind="coverage" if row["file_gap"] else "incomplete", attention=True)
        elif kind == "model_retry":
            item.update(kind="retry", attention=True, http=_n(row["http"]))
        elif kind in ("summary", "summary_skipped"):
            item.update(kind="summary", state="skipped" if kind=="summary_skipped" else "done",
                        automatic=bool(row["auto_summary"]))
        elif kind in ("error", "loop_guard"):
            item["attention"] = True
        if row["inherited"]:
            item["inherited"] = True
        elif item["kind"] in ("model", "summary", "retry", "image_observation"):
            item.update(prompt=_n(row["prompt"]), completion=_n(row["completion"]))
        item["attention"] = item["attention"] or item["state"] in _WARN
        result.append(item)
    return result, spawns, planned, parallel


def _groups(db, session, start, end, aids):
    groups, events = [], []
    if not aids:
        return groups, events
    rows = db.q(
        "SELECT c.id,c.status,json_extract(c.meta,'$.parent_action_id') AS aid,"
        "json_extract(c.meta,'$.child_index') AS idx,json_extract(c.meta,'$.auto_files') AS files,"
        "json_array_length(c.meta,'$.auto_items') AS item_count FROM sessions c "
        "JOIN actions a ON a.id=json_extract(c.meta,'$.parent_action_id') AND a.session_id=c.parent_id "
        "AND a.tool='spawn_agent' AND c.created>=a.created "
        "WHERE c.kind='sub' AND c.parent_id=? AND c.workspace_id=? AND json_valid(c.meta) "
        "ORDER BY a.created,idx,c.created,c.id", (session["id"], session["workspace_id"]))
    owned = set(aids)
    for row in rows:
        if row["aid"] not in owned:
            continue
        number = len(groups) + 1
        status = row["status"] if row["status"] in _STATES else "unknown"
        child, _, _, _ = _events(db, row["id"], start, end, number, status == "running")
        if not child:
            continue
        events.extend(child)
        groups.append({"number": number, "files": _names(row["files"]), "items": _n(row["item_count"]),
                       "status": status, "tools": sum(r["kind"] == "tool" for r in child),
                       "alerts": sum(r["attention"] for r in child)})
    return groups, events


def _turn_view(db, sid, selected):
    session = db.one("SELECT id,status,workspace_id FROM sessions WHERE id=? AND kind='task'", (sid,))
    if not session:
        raise LookupError("没有这个任务")
    turns = db.q("SELECT seq,ts,coalesce(json_array_length(payload,'$.files'),0) AS attachments FROM events "
                 "WHERE session_id=? AND type='user_message' ORDER BY seq", (sid,))
    index = len(turns)-1 if selected is None else next((i for i,t in enumerate(turns) if t["seq"]==selected),-1)
    if selected is not None and index < 0:
        raise LookupError("这轮记录不属于当前任务")
    start = turns[index]["seq"] if turns else 0
    current = index == len(turns)-1
    end = (db.one("SELECT coalesce(max(seq),0) AS n FROM events")["n"] if current else turns[index+1]["seq"] - 1)
    status = session["status"]
    pending = db.one("SELECT count(*) AS n FROM actions WHERE session_id=? AND state='awaiting'", (sid,))["n"]
    queue = db.one("SELECT count(*) AS n FROM message_queue WHERE session_id=?", (sid,))["n"]
    events, aids, planned, parallel = _events(db, sid, start, end, 0, current and status=="running")
    groups, sub = _groups(db, session, start, end, aids)
    if sub:
        events = sorted(events+sub, key=lambda e:e["seq"])
    if not current:
        status = next((e["state"] for e in reversed(events) if not e["group"] and e["kind"]=="status"),"")
    turn = db.one("SELECT seq,json_extract(payload,'$.files') AS files FROM events WHERE seq=? AND session_id=?", (start,sid))
    files = _evidence(db, sid, turn, end) if turn else []
    return dict(turns=turns, turn=start, current=current, status=status, events=events, groups=groups,
                planned_groups=planned, parallel=parallel, files=files, pending=pending if current else 0,
                queue=queue if current else 0, usage={k:sum(x.get(k,0) for x in events) for k in ("prompt","completion")})


def project(store, sid, turn=None):
    """按用户消息序号选择轮次，不接收外部指定的子会话或文件路径。"""
    with store.read_snapshot() as reader:
        return _turn_view(reader, sid, turn)
