"""排着的消息的接口（docs/进度和排队.md）。

- GET    /api/sessions/{id}/queue          排着的消息 {"items": [{id, text, files, images, skill, deep, created}], "busy": bool}
- DELETE /api/sessions/{id}/queue/{qid}    删掉排着的一条
- DELETE /api/sessions/{id}/queue          全部删掉
- POST   /api/sessions/{id}/queue/send     上一轮停下、失败或取消之后：把排在最前面的一条交给 Agent（这一轮还在做时回 409）
- POST   /api/sessions/{id}/queue/{qid}/now  这一条现在就说：不等这一轮做完，打断它，马上按这一条来
- 设置 chat：{"busy_input": "queue" | "steer" | "interrupt"}（正在做的时候又发了一句：排队、插话，还是打断）
排队本身在发消息的接口里：POST /api/sessions/{id}/message 的回复多了 queued、id、position、queue。
队列每次变化，事件流里推一条不落账本的 queue 事件：{"items": […]}。"""
from __future__ import annotations

from .server import route, HTTPError, _session_or_404, SETTINGS_EXT
from .msgqueue import BUSY_TEXT, MODES


def _clean_chat(h, v):
    if not isinstance(v, dict) or [k for k in v if k != "busy_input"]:
        raise HTTPError(400, "chat 里只能有 busy_input")
    if "busy_input" in v and v["busy_input"] not in MODES:
        raise HTTPError(400, "chat.busy_input 只能是 %s" % " 或 ".join(MODES))
    return dict(v)


SETTINGS_EXT["chat"] = _clean_chat


def _state(rt, sid):
    with rt.cv:
        return {"items": rt.mq.items(sid), "busy": rt.mq.busy(sid)}


def _delivery_error(rt, sid, code, message):
    if rt.handoff_seq(sid):
        return HTTPError(409, "网页正在由员工接管，排队消息已保留。请先在原任务卡上交还网页。")
    return HTTPError(code, message)


@route("GET", "/api/sessions/([\\w-]+)/queue")
def api_queue(h, qs, sid):
    _session_or_404(h.rt, sid)
    h.send_json(_state(h.rt, sid))


@route("DELETE", "/api/sessions/([\\w-]+)/queue/([\\w-]+)")
def api_queue_remove(h, qs, sid, qid):
    _session_or_404(h.rt, sid)
    if not h.rt.mq.remove(sid, qid):
        raise HTTPError(404, "这条消息已经不在排队了（可能刚刚交给 Agent 了）")
    h.send_json(dict(_state(h.rt, sid), ok=True))


@route("DELETE", "/api/sessions/([\\w-]+)/queue")
def api_queue_clear(h, qs, sid):
    _session_or_404(h.rt, sid)
    n = h.rt.mq.clear(sid)
    h.send_json(dict(_state(h.rt, sid), ok=True, removed=n))


@route("POST", "/api/sessions/([\\w-]+)/queue/send")
def api_queue_send(h, qs, sid):
    rt = h.rt
    _session_or_404(rt, sid)
    with rt.cv:
        if not rt.mq.count(sid):
            raise HTTPError(404, "没有排着的消息")
        sent = rt.mq.flush(sid)
        if sent is None:
            raise _delivery_error(rt, sid, 409, BUSY_TEXT)
    h.send_json(dict(_state(rt, sid), ok=True, sent=sent))


@route("POST", "/api/sessions/([\\w-]+)/queue/([\\w-]+)/steer")
def api_queue_steer(h, qs, sid, qid):
    """排着的一条改成"插话"（不打断，等它做完手上这一步就递进去）；body {"on": false} 改回排队。"""
    _session_or_404(h.rt, sid)
    b = h.body()
    on = b.get("on", True) is not False
    if not h.rt.mq.set_steer(sid, qid, on):
        raise _delivery_error(h.rt, sid, 409, "这条消息插不进去：带着附件或技能的要等这一轮做完；也可能它刚刚已经交给 Agent 了")
    h.send_json(dict(_state(h.rt, sid), ok=True))


@route("POST", "/api/sessions/([\\w-]+)/queue/([\\w-]+)/now")
def api_queue_now(h, qs, sid, qid):
    _session_or_404(h.rt, sid)
    if not h.rt.mq.send_now(sid, qid):
        raise _delivery_error(h.rt, sid, 404, "这条消息已经不在排队了（可能刚刚交给 Agent 了）")
    h.send_json(dict(_state(h.rt, sid), ok=True))
