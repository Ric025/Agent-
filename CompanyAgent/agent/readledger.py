"""按本轮账本取读件证据。只在内存保留小批正文，图片只取有无，不反序列化。"""
from __future__ import annotations

import hashlib
import heapq
import json
import os
from itertools import islice

_BATCH = 16


def reject_read(store, sid, revision, call, error):
    """在调用工具前就被拒绝的读件也有稳定的编号。没有 tool_started，永远不计入成功覆盖。"""
    name, cid = call.get("name"), call.get("id")
    if name not in ("read_file", "excel_inspect", "excel_read") or not cid:
        return None
    args = call.get("arguments")
    if not isinstance(args, dict):
        args = {}
    with store.tx():
        prior = store.one("SELECT id FROM actions WHERE session_id=? AND call_id=? AND revision=?",
                          (sid, cid, revision))
        if prior:
            action = store.action(prior["id"])
            if action["state"] != "proposed":
                return action
        else:
            action = store.add_action(sid, revision, cid, name, args, "read", state="failed")
        from .toolflow import result_code
        result = {"ok": False, "executed": False, "content": error, "code": result_code(False, error),
                  "retryable": False}
        store.set_action(action["id"], "failed", result)
        store.audit(sid, action, "读件校验未通过", "未执行")
        return store.action(action["id"])


def version(path):
    """同名替换、写入和截短都需要重新核对。不为每个分段重新散列整份长文。"""
    from .versions import stamp
    return hashlib.sha256(repr(stamp(os.stat(path))).encode("ascii")).hexdigest()


def parse(body):
    """工具 JSON 后面可能还有钩子说明或用户插话，原样保留，不能当成读件。"""
    try:
        data, end = json.JSONDecoder().raw_decode(body)
        if isinstance(data, dict):
            return data, body[end:]
    except (TypeError, ValueError):
        pass
    return {}, body


def _turn(store, sid, start, upto):
    """核验期间也可能有新消息。固定切点，不把后一轮的结果算进来。"""
    if not start:
        return None, upto
    turn = store.one(
        "SELECT u.seq,u.ts,u.revision,(SELECT MIN(e.seq) FROM events e WHERE e.session_id=u.session_id "
        "AND e.type='user_message' AND e.seq>u.seq AND e.seq<=?) AS following "
        "FROM events u WHERE u.seq=? AND u.session_id=? AND u.type='user_message'", (upto, start, sid))
    if not turn:
        return None, start
    return turn, turn["following"] - 1 if turn["following"] else upto


def children(store, sid, start, upto):
    """返回可核验的子会话和对应父动作结果的 seq。仅接纳本轮已经提交的派工。"""
    turn, upto = _turn(store, sid, start, upto)
    return _children(store, sid, turn, upto)


def _children(store, sid, turn, upto, scopes=None):
    if not turn:
        return {}
    candidates = store.q(
        "SELECT c.id,a.id AS aid,a.call_id,a.created,"
        "CASE WHEN json_type(CASE WHEN json_valid(c.meta) THEN c.meta END,'$.auto_files')='array' "
        "THEN json_extract(c.meta,'$.auto_files') END AS files FROM sessions c "
        "JOIN sessions p ON p.id=c.parent_id AND p.kind='task' AND p.workspace_id=c.workspace_id "
        "JOIN actions a ON a.id=json_extract(CASE WHEN json_valid(c.meta) THEN c.meta END,'$.parent_action_id') "
        "AND a.session_id=p.id AND a.tool='spawn_agent' AND a.state='done' "
        "WHERE c.parent_id=? AND c.kind='sub' AND c.status='done' AND c.created>=a.created "
        "AND a.created>=? AND a.revision=? "
        "AND (a.result IS NULL OR json_extract(CASE WHEN json_valid(a.result) THEN a.result END,'$.ok')=1)",
        (sid, turn["ts"], turn["revision"]))
    if not candidates:
        return {}
    # 插话可能夹在派工和结果之间。只认未跨过改令的派工，重放结果以首次提交为准。
    committed, steer = {}, 0
    for row in store.q(
        "SELECT seq,ts,type,json_extract(payload,'$.action_id') AS aid,json_extract(payload,'$.call_id') AS cid "
        "FROM events WHERE session_id=? AND seq>? AND seq<=? AND revision=? AND (type='steer' OR "
        "(type='tool_result' AND json_extract(payload,'$.tool')='spawn_agent' "
        "AND json_extract(payload,'$.ok')=1 AND json_extract(payload,'$.truncated') IS NOT 1)) ORDER BY seq",
        (sid, turn["seq"], upto, turn["revision"])):
        if row["type"] == "steer":
            steer = row["ts"]
        else:
            committed.setdefault(row["aid"], (row, steer))
    result = {}
    for child in candidates:
        event, steer = committed.get(child["aid"], (None, 0))
        if event and child["created"] >= steer and (event["cid"] is None or event["cid"] == child["call_id"]):
            result[child["id"]] = event["seq"]
            if scopes is not None and child["files"] is not None:
                scopes[child["id"]] = {p for p in json.loads(child["files"]) if isinstance(p, str)}
    return result


def _same_path(requested, shown, root):
    """允许相对路径写法和工具去掉页码的显示路径，不能把另一个文件的结果移到本件。"""
    from .doctext import split_raw, split_view
    if not isinstance(requested, str) or not isinstance(shown, str):
        return True

    def normalized(path):
        base = split_view(split_raw(path)[0], full_span=True)[0].replace("\\", "/")
        return os.path.normcase(os.path.normpath(os.path.join(root or "", base)))

    return normalized(requested) == normalized(shown)


def _seqs(store, sid, start, upto, messages):
    """按会话索引翻页。并行分支的归并只需要事件号。"""
    kinds = "('tool_result','assistant_message')" if messages else "('tool_result')"
    order = "ASC" if messages else "DESC"
    while start < upto:
        rows = store.q("SELECT seq FROM events WHERE session_id=? AND seq>? AND seq<=? "
                       f"AND type IN {kinds} ORDER BY seq {order} LIMIT ?", (sid, start, upto, _BATCH))
        if not rows:
            return
        for row in rows:
            yield row["seq"]
        if messages:
            start = rows[-1]["seq"]
        else:
            upto = rows[-1]["seq"] - 1


def _batches(seqs):
    it = iter(seqs)
    while ids := tuple(islice(it, _BATCH)):
        yield ids, ",".join("?" for _ in ids)


def reads(store, sid, start, upto, *, include_children=True, messages=False, include_native=False):
    """(start, upto] 内的读件，倒序。核对原值时 messages=True，按正序穿插各自会话的助手消息。"""
    from . import doctext
    turn, upto = _turn(store, sid, start, upto)
    scopes = {}
    limits = _children(store, sid, turn, upto, scopes) if include_children else {}
    limits[sid] = upto
    streams = (_seqs(store, key, start, end, messages) for key, end in limits.items())
    seqs = heapq.merge(*streams, reverse=not messages)
    native = (" OR (a.tool IN ('desktop_word','desktop_excel') AND json_extract(a.args,'$.action')='read' "
              "AND a.tool=json_extract(e.payload,'$.tool'))") if include_native else ""
    for ids, marks in _batches(seqs):
        rows = store.q(
            "SELECT e.seq,e.session_id,e.type,json_extract(a.args,'$.path') AS path,"
            "CASE WHEN e.type='assistant_message' THEN coalesce(json_array_length(e.payload,'$.tool_calls'),0)=0 "
            "AND json_extract(e.payload,'$.file_warning') IS NULL END AS final_report,"
            "CASE WHEN e.type='assistant_message' THEN json_extract(e.payload,'$.page_note') END AS page_note,"
            "json_extract(e.payload,'$.content') AS body,json_extract(e.payload,'$.ok') AS success,"
            "json_extract(e.payload,'$.source_version') AS source_version,json_extract(e.payload,'$.source_local') AS source_local,"
            "json_extract(e.payload,'$.truncated') AS truncated,json_extract(e.payload,'$.tool') AS tool,"
            "json_type(e.payload,'$.image')='text' AS image,a.created,a.state,a.call_id,w.path AS root,"
            "coalesce(nullif(json_array_length(e.payload,'$.images'),0),"
            "case when length(json_extract(e.payload,'$.image'))>0 then 1 else 0 end) AS image_count,"
            "json_extract(e.payload,'$.call_id') AS cid,a.tool AS action_tool,a.revision AS rev,"
            "e.revision AS erev,json_extract(e.payload,'$.action_id') AS action_id "
            "FROM events e LEFT JOIN actions a ON a.id=json_extract(e.payload,'$.action_id') AND a.session_id=e.session_id "
            "LEFT JOIN sessions s ON s.id=e.session_id LEFT JOIN workspaces w ON w.id=s.workspace_id "
            f"WHERE e.seq IN ({marks}) AND (e.type='assistant_message' OR "
            "json_extract(e.payload,'$.tool') IN ('read_file','excel_inspect','excel_read')" + native + ") "
            + ("ORDER BY e.seq" if messages else "ORDER BY e.seq DESC"), ids)
        for row in rows:
            if row["session_id"] == sid and turn and row["erev"] != turn["revision"]:
                continue
            if row["type"] == "assistant_message":
                row["page_note"] = parse(row.get("page_note") or "")[0] or None
                yield row
                continue
            row["success"] = row["success"] == 1
            data = {} if row["session_id"] != sid and not row["success"] else parse(row["body"] or "")[0]
            scope = scopes.get(row["session_id"])
            if scope is not None:
                # 只合并本组负责的文件。越组拒绝留在原会话审计，不能覆盖另一组的有效回执。
                # 无动作号的旧回执按正文路径核对；选页、嵌图规则与 delegation.scope_issue 一致。
                path = row["path"] if row["action_id"] else data.get("path")
                if not isinstance(path, str):
                    continue
                base = doctext.split_view(path)[0] if row["tool"] == "read_file" else path
                if base not in scope:
                    continue
            if row["session_id"] != sid and not row["success"]:
                # 失败不是已读。仅用匹配的失败动作和真实请求路径传递缺项，丢弃错误正文。
                if (row["state"] == "failed" and row["action_tool"] == row["tool"] and row["cid"] == row["call_id"]
                        and row["rev"] == row["erev"] and row["path"] and row["created"] >= turn["ts"]):
                    yield {**row, "data": {}, "body": ""}
                continue
            # 旧账本允许无动作号的直接结果。绑定动作时，旧动作、别的会话和错误路径均不采信。
            if row["action_id"] and row["success"]:
                if (row["state"] != "done" or row["action_tool"] != row["tool"] or row["rev"] != row["erev"]
                        or (turn and row["created"] < turn["ts"])
                        or (row["cid"] is not None and row["cid"] != row["call_id"])
                        or not _same_path(row["path"], data.get("path"), row["root"])):
                    continue
                if row["tool"] == "read_file" and isinstance(row["path"], str) and "#" in row["path"]:
                    # 文本读取只按 offset 分段。模型有时又把偏移写进名字，工具实际仍返回原文件。
                    # 以实际返回的路径和区间归并，不改调用记录，不混入选页、嵌图或网页源码。
                    base, view, _ = doctext.split_view(row["path"], full_span=True)
                    if (view and base == data.get("path") and os.path.splitext(base)[1].lower() in doctext.TEXT_EXT
                            and isinstance(data.get("text"), str) and type(data.get("offset")) is int):
                        row["path"] = base
            yield {**row, "data": data}


def contents(store, seqs):
    """按已核验的事件号顺序分批回取正文，供乱序区间的编号对照。"""
    for ids, marks in _batches(seqs):
        rows = store.q("SELECT seq,json_extract(payload,'$.content') AS body FROM events "
                       f"WHERE seq IN ({marks})", ids)
        by_id = {r["seq"]: r["body"] for r in rows}
        for seq in ids:
            if seq in by_id:
                yield seq, by_id[seq]
