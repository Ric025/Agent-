"""历史回忆：在本工作区以前的任务里查找说过的话（msg_fts 全文索引）。

只有任务（kind='task'）里用户的话和助手的答复进索引，工具结果不进。
检索的做法同 kb_search：3 个字符以上的词走 FTS5，短词用 instr。"""
from __future__ import annotations
import time
from . import tool, S, ToolError

MAX_SESSIONS = 5
MAX_MATCHES = 3
SNIPPET = 240
AROUND = 3
MSG_CHARS = 600
ROLE = {"user": "用户", "assistant": "助手"}
NONE_NOTE = "没有找到。可以换个说法再查一次，或者直接问用户。"


def _date(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts or 0))


def _cut(text, n):
    text = text or ""
    return text if len(text) <= n else text[:n - 1] + "…"


def _snippet(text, words, size=SNIPPET):
    """优先显示出现次数较少的词，避免重复表头把真正命中的编号挤出片段。"""
    if len(text) <= size or not words:
        return _cut(text, size)
    low = text.lower()
    found = [(low.count(term), -len(term), at) for term in {w.lower() for w in words}
             if term and (at := low.find(term)) >= 0]
    p = min(found)[2] if found else 0
    start = max(0, min(p - size // 2, len(text) - size))
    out = text[start:start + size]
    if start > 0:
        out = "…" + out[1:]
    if start + size < len(text):
        out = out[:-1] + "…"
    return out


def search(store, ws_id, query, exclude=None, session_id=None, max_sessions=MAX_SESSIONS, mode=None, *, before=None):
    """mode：只在这个模式的对话里找（docs/两种模式.md 1.3；不给就不限）。返回 hits 列表：[{session_id, title, date, matches: [{seq, role, snippet}]}]，按任务最近更新时间倒序。"""
    words = [w for w in (query or "").split() if w]
    if not words:
        return []
    long_ = [w for w in words if len(w) >= 3] if store.trigram else []
    short = [w for w in words if w not in long_]
    # 先按工作区和模式过滤，再对每个任务取最近几条。不能让一个旧任务占满候选集。
    sql = ("WITH hits AS (SELECT msg_fts.rowid AS rid, session_id, s.title, s.updated, "
           "CAST(seq AS INTEGER) AS n, row_number() OVER (PARTITION BY session_id ORDER BY CAST(seq AS INTEGER) DESC) AS pos "
           "FROM msg_fts JOIN sessions s ON s.id=msg_fts.session_id AND s.workspace_id=msg_fts.workspace_id "
           "WHERE s.kind='task' AND msg_fts.workspace_id=?")
    args = [ws_id]
    if mode:
        sql += " AND coalesce(nullif(s.mode,''),'cariai')=?"
        args.append(mode)
    if long_:
        sql += " AND msg_fts MATCH ?"
        args.append(" AND ".join('"%s"' % w.replace('"', '""') for w in long_))
    for w in short:
        # 用 instr 而不是 LIKE：trigram 表上的 LIKE 会走索引，SQLite 3.37 等版本对不足三个字的词直接返回空
        sql += " AND instr(lower(text), lower(?)) > 0"
        args.append(w)
    if session_id:
        sql += " AND session_id=?"
        args.append(session_id)
        if before is not None:
            sql += " AND CAST(seq AS INTEGER)<?"
            args.append(before)
    elif exclude:
        sql += " AND session_id<>?"
        args.append(exclude)
    sql += (") SELECT h.session_id, h.title, h.updated, h.n AS seq, f.role, f.text "
            "FROM hits h JOIN msg_fts f ON f.rowid=h.rid WHERE h.pos<=? "
            "ORDER BY h.updated DESC, h.session_id, h.n DESC LIMIT ?")
    # 指定任务时只多取一行判断是否可往前翻。返回给模型的条数、跨任务搜索上限均不变。
    limit = MAX_MATCHES + int(bool(session_id))
    args += [limit, max_sessions * limit]
    try:
        rows = store.q(sql, tuple(args))
    except Exception:
        rows = []
    by = {}
    for r in rows:
        by.setdefault(r["session_id"], []).append(r)
    hits = []
    for sid, rs in list(by.items())[:max_sessions]:
        s = rs[0]
        hits.append({"session_id": sid, "title": s["title"] or "（无标题）", "date": _date(s["updated"]),
                     "matches": [{"seq": int(r["seq"]), "role": ROLE.get(r["role"], r["role"]), "snippet": _snippet(r["text"], words)}
                                 for r in reversed(rs[:MAX_MATCHES])]})
        if session_id and len(rs) > MAX_MATCHES:
            hits[-1]["earlier_before"] = int(rs[MAX_MATCHES - 1]["seq"])
    return hits


def sidebar_search(store, ws_id, query, mode=None):
    """侧栏还能按改过的标题查找。历史回忆工具仍只引用真正的发言。"""
    messages = search(store, ws_id, query, mode=mode)
    if not query.strip():
        return messages
    sql = ("SELECT id, title, updated FROM sessions WHERE workspace_id=? AND kind='task' "
           "AND instr(lower(title),lower(?))>0")
    args = [ws_id, query.strip()]
    if mode:
        sql += " AND coalesce(nullif(mode,''),'cariai')=?"
        args.append(mode)
    rows = store.q(sql + " ORDER BY updated DESC LIMIT ?", (*args, MAX_SESSIONS))
    # 标题与正文都命中时显示正文片段，不挤掉其他命中正文的结果。
    remaining = {hit["session_id"]: hit for hit in messages}
    hits = [remaining.pop(s["id"], {"session_id": s["id"], "title": s["title"],
                                    "date": _date(s["updated"]), "matches": []}) for s in rows]
    return hits + list(remaining.values())


def _excerpt(store, sid, limit, *, reverse=False, anchor=None, before=None, kind=None, words=()):
    """按任务和事件号在账本定位几条发言，不把整段对话里的附件、工具参数取回 Python。"""
    column = "CASE type WHEN 'user_message' THEN '$.text' ELSE '$.content' END"
    sql = (f"SELECT seq,type,json_extract(payload,{column}) AS body FROM events "
           "WHERE session_id=? AND type IN ('user_message','assistant_message') "
           f"AND json_type(payload,{column})='text' AND trim(body,?)<>''")
    args = [sid, " \t\n\r\v\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004"
                 "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"]
    if anchor is not None:
        sql += " AND seq<=?" if reverse else " AND seq>?"
        args.append(anchor)
    if before is not None:
        sql += " AND seq<?"
        args.append(before)
    if kind:
        sql += " AND type=?"
        args.append(kind)
    sql += (" ORDER BY seq DESC" if reverse else " ORDER BY seq") + " LIMIT ?"
    return [{"seq": r["seq"], "role": "用户" if r["type"] == "user_message" else "助手",
             "text": _snippet(r["body"], words, MSG_CHARS)} for r in store.q(sql, (*args, limit))]


def around_of(store, s, seq, *, query="", before=None):
    words = query.split()
    left = _excerpt(store, s["id"], AROUND + 1, reverse=True, anchor=seq, before=before, words=words)
    if not left or left[0]["seq"] != seq:
        raise ToolError("这个任务里没有 seq=%s 的发言。around 要填 session_search 结果里某条命中的 seq。" % seq)
    right = _excerpt(store, s["id"], AROUND, anchor=seq, before=before, words=words)
    return {"session_id": s["id"], "title": s["title"] or "（无标题）", "date": _date(s["updated"]),
            "messages": left[::-1] + right}


def overview(store, s):
    first = _excerpt(store, s["id"], 1, kind="user_message")
    last = _excerpt(store, s["id"], 1, kind="assistant_message", reverse=True)
    arts = []
    for r in store.q("SELECT path FROM artifacts WHERE session_id=? ORDER BY created", (s["id"],)):
        if r["path"] not in arts:
            arts.append(r["path"])
    return {"session_id": s["id"], "title": s["title"] or "（无标题）", "date": _date(s["updated"]),
            "first_user_message": first[0]["text"] if first else "",
            "last_assistant_message": last[0]["text"] if last else "", "artifacts": arts}


@tool("session_search", "回查本工作区的历史对话。查本次对话较早的记录时填本任务的 session_id，不填则只查其他任务",
      {"query": S("要找的关键词，几个词即可"),
       "session_id": S("可选：只看这一个任务"),
       "before": {"type": "integer", "description": "传入上一页的 earlier_before，沿用 session_id 和 query 查更早的命中"},
       "around": {"type": "integer", "description": "和 session_id 一起填命中的 seq 查看附近发言，带上 query 时长文按关键词截取"}},
      required=[], risk="read", sub_ok=True,
      output={"type": "object"})
def session_search(ctx, query=None, session_id=None, around=None, before=None):
    store, ws_id = ctx.store, ctx.ws["id"]
    query = (query or "").strip()
    if before is not None and (not session_id or not query or around is not None
                               or type(before) is not int or not 0 < before < 2**63):
        raise ToolError("before 要填上一页的 earlier_before 序号，同时提供 session_id 和 query，不能与 around 同用。")
    if session_id:
        s = store.one("SELECT id, title, updated, kind, workspace_id, status FROM sessions WHERE id=?", (session_id,))
        if not s or s["workspace_id"] != ws_id or s["kind"] != "task":
            raise ToolError("本工作区没有这个任务：%s。session_id 要用 session_search 结果里的值。" % session_id)
        if session_id == ctx.sid and s["status"] == "running":
            # 当前追问本身也可能含同一个编号。它不能占去历史证据的名额。
            current = store.one("SELECT seq FROM events WHERE session_id=? AND type='user_message' "
                                "ORDER BY seq DESC LIMIT 1", (session_id,))
            if current:
                before = min(before, current["seq"]) if before else current["seq"]
        if around is not None:
            return around_of(store, s, int(around), query=query, before=before)
        if not query:
            return overview(store, s)
    elif around is not None:
        raise ToolError("around 要和 session_id 一起用：先用 query 查到命中，再把那条的 session_id 和 seq 填进来。")
    if not query:
        raise ToolError("没有给查找条件。用法：query 填几个关键词；或者 session_id 看某个任务的概况；"
                        "或者 session_id 加 around（某条命中的 seq）看那条前后的对话。")
    exclude = ctx.sid
    if ctx.is_sub:
        me = store.one("SELECT parent_id FROM sessions WHERE id=?", (ctx.sid,))
        exclude = (me or {}).get("parent_id") or ctx.sid
    from .. import modes
    hits = search(store, ws_id, query, exclude=None if session_id else exclude, session_id=session_id,
                  mode=None if session_id else modes.of_ctx(ctx), before=before)
    if not hits:
        return {"hits": [], "note": NONE_NOTE}
    return {"hits": hits}
