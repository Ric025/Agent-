"""只用于隔离的阅读验收。只保存数值和白名单内的结束标志，原始请求和响应均不落盘。"""
import hashlib
import json
import threading
import time


def metadata(data, sid, sub, via_httpx, start, status):
    """统一记录两种 HTTP 客户端的请求信息，不收集请求或错误正文。"""
    headers = time.perf_counter_ns()
    body = json.loads(data)
    messages = body.get("messages", [])
    images = sum(1 for m in messages if isinstance(m.get("content"), list)
                 for part in m["content"] if isinstance(part, dict) and part.get("type") == "image_url")
    return dict(sid=hashlib.sha256(str(sid).encode()).hexdigest()[:10], sub=bool(sub), stream=bool(body.get("stream")),
               transport="httpx" if via_httpx else "urllib", images=images, messages=len(messages),
               tools=len(body.get("tools") or []), bytes=len(data), start=start, headers=headers,
               max_tokens=body.get("max_tokens") or body.get("max_completion_tokens"),
               status=status)


def measure(response, data, sid, sub, via_httpx, start, target):
    """仅观察客户端收到的字节。首次非空内容时间是客户端观测值。"""
    status = getattr(response, "status_code" if via_httpx else "status", None)
    row = metadata(data, sid, sub, via_httpx, start, status)
    pending = b""

    def feed(chunk, full=False):
        nonlocal pending
        if not chunk:
            return
        if isinstance(chunk, str):
            chunk = chunk.encode()
        if full:
            chunks = [chunk]
        else:
            *chunks, pending = (pending + chunk).split(b"\n")
        for raw in chunks:
            raw = raw.strip().removeprefix(b"data:").strip()
            if not raw.startswith(b"{"):
                continue
            try:
                result = json.loads(raw)
                usage = result.get("usage") or {}
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if isinstance(usage.get(key), int):
                        row[key] = usage[key]
                for kind, name in (("prompt", "cached_tokens"), ("completion", "reasoning_tokens")):
                    value = (usage.get(kind + "_tokens_details") or {}).get(name)
                    if isinstance(value, int):
                        row[name] = value
                for item in result.get("choices") or []:
                    reason = item.get("finish_reason")
                    if isinstance(reason, str):
                        known = ("tool_calls", "function_call", "length", "stop", "max_tokens", "end_turn", "error",
                                 "eos", "eos_token", "stop_sequence", "content_filter")
                        row["reason"] = reason if reason in known else "other"
                    part = item.get("delta") or item.get("message") or {}
                    for k in ("content", "reasoning_content", "reasoning", "tool_calls"):
                        if part.get(k):
                            row.setdefault("first", time.perf_counter_ns())
                            row[k] = row.get(k, 0) + len(str(part[k]))
            except (TypeError, AttributeError, ValueError):
                pass

    lock = threading.Lock()

    def done():
        with lock:
            if "end" not in row:
                row["end"] = time.perf_counter_ns()
                target(row.copy())

    if via_httpx and response.is_closed:
        if hasattr(response, "_content"):
            feed(response.content, full=not row["stream"])
        done()
        return
    if via_httpx:
        orig_iter = response.iter_bytes

        def it(*args, **kw):
            for chunk in orig_iter(*args, **kw):
                feed(chunk, full=not row["stream"])
                yield chunk
        response.iter_bytes = it
    else:
        attr = "readline" if row["stream"] else "read"
        original = getattr(response, attr)

        def read(*args, **kw):
            chunk = original(*args, **kw)
            feed(chunk, full=not row["stream"])
            return chunk
        setattr(response, attr, read)
    original_close = response.close

    def close():
        try:
            return original_close()
        finally:
            done()
    response.close = close


def active_seconds(rows):
    """推理的实耗按时间区间的并集计算，扣去并行部分的重复计时。"""
    total = last = 0
    for start, end in sorted((r["start"], r["end"]) for r in rows):
        total += max(0, end - max(start, last))
        last = max(end, last)
    return round(total / 1e9, 3)
