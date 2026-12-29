"""正在做的任务遇到模型服务短暂掉线，只重试未提交的推理，不重跑工具。"""
from __future__ import annotations

import time

from .llm import Cancelled, LLMError, NO_MODEL


# 端点内的短重试沿用内置客户端原有的 5 秒上限。更长的限流交给可停止、受预算约束的长任务重连。
SHORT_WAIT = 5


def retry_after(headers):
    """只保留等待秒数。兼容秒数、HTTP 日期和部分模型网关的毫秒响应头。"""
    from email.utils import parsedate_to_datetime
    if not headers:
        return 0
    for key, scale in (("Retry-After", 1), ("Retry-After-Ms", 1000)):
        value = headers.get(key) or headers.get(key.lower())
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value.isascii() and value.isdigit():
            # 极长的整数也代表超过本地的最大重连窗口，不能把它截成较短的等待。
            return int(value) / scale if len(value) <= 12 else 86401
        if scale == 1 and len(value) <= 64:
            try:
                dt = parsedate_to_datetime(value)
                if dt.tzinfo is not None:
                    return max(0, dt.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    return 0


def server_wait(exc):
    """只有明确的共享服务限流或繁忙响应才调整退避。不解析错误正文。"""
    if getattr(exc, "status_code", None) not in (429, 503):
        return None
    if isinstance(exc, LLMError):
        return getattr(exc, "retry_after", 0)
    return retry_after(getattr(getattr(exc, "response", None), "headers", None))


def backoff(base, floor):
    if floor is None:
        return base
    import random
    # 只向后错开，不能用负抖动缩短网关指定的等待时间。
    seconds = max(base, floor)
    return seconds + random.uniform(0, min(1, seconds / 4))


def _transient(exc):
    if isinstance(exc, LLMError):
        return exc.kind == "unreachable" and str(exc) != NO_MODEL
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    # 两个内核共用，过渡内核不强制安装 OpenAI / httpx。
    if type(exc).__module__.split(".")[0] not in ("httpx", "httpcore", "openai", "langchain_openai"):
        return False
    code = getattr(exc, "status_code", None)
    if code is not None:
        return code in (408, 425, 429, 500, 502, 503, 504)
    return type(exc).__name__ in {
        "APIConnectionError", "APITimeoutError", "OpenAIConnectionError", "OpenAITimeoutError",
        "ConnectError", "ConnectTimeout",
        "ReadError", "ReadTimeout", "RemoteProtocolError", "WriteError", "WriteTimeout", "PoolTimeout",
    }


def progressed(store, sid, after=None):
    if after is None:
        ev = store.one("SELECT MAX(seq) AS seq FROM events WHERE session_id=? AND type='user_message'", (sid,))
        if not ev or not ev["seq"]:
            return False
        after = ev["seq"]
    return bool(store.one(
        "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='tool_result' "
        "AND json_extract(payload,'$.ok')=1 LIMIT 1", (sid, after)))


def _active_plan(ctx):
    """首个子请求的进度在父任务里。只承认仍在执行且确实属于本组的已落盘派工。"""
    return ctx.is_sub and bool(ctx.store.one(
        "SELECT 1 FROM sessions s JOIN actions a ON a.id=json_extract(s.meta,'$.parent_action_id') "
        "AND a.session_id=s.parent_id WHERE s.id=? AND s.kind='sub' AND a.tool='spawn_agent' "
        "AND a.state='running'", (ctx.sid,)))


def _seconds(ctx):
    seconds = ctx.cfg.get("budgets", "reconnect_seconds", default=120)
    if type(seconds) is not int or not 0 < seconds <= 86400:
        return 0
    from .context import limit_of
    minutes = limit_of(ctx.cfg.get("budgets", "max_minutes"))
    if minutes:
        c = ctx.runner.counters
        seconds = min(seconds, minutes * 60 - (time.time() - c.started - c.waited))
    return max(0, seconds)


MAX_BACKOFF = 30


def _call_cap(ctx):
    """一次模型请求从发出到报错，最多算这么久。超出的部分是电脑睡着了，不算进重连窗口。"""
    timeout = ctx.cfg.get("model", "timeout", default=180)
    return (timeout if type(timeout) in (int, float) and 0 < timeout <= 3600 else 180) + 30


def infer(ctx, fn, cancel):
    """对一次未提交的请求退避重连。重试前由原客户端重新核对端点和资料外传策略。

    版本 39：窗口从 2 分钟加到 30 分钟（budgets.reconnect_seconds）。公司 GPU 服务器重启、换模型要十几分钟，
    长任务跑到一半碰上，以前 2 分钟就停下来等人点继续。窗口只算真正花在等待和重试上的时间：
    电脑合盖睡了几个小时再醒，时钟一下跳过去，以前会被当成"已经连不上几个小时"直接放弃。"""
    budget, spent, mark, waited, attempt = None, 0.0, None, 0.0, 0
    while True:
        try:
            answer = fn()
        except Exception as exc:
            if not _transient(exc) or not ctx.cfg.get("endpoints"):
                raise
            if cancel.is_set() or ctx.rt.closing:
                raise Cancelled() from None
            floor = server_wait(exc)
            now = time.monotonic()
            if budget is None:
                seconds = _seconds(ctx)
                # 明确给出重试时间的服务仍在线。新任务也能等候，不把普通的首轮失联当成长任务重放。
                if not seconds or not (floor or progressed(ctx.store, ctx.sid) or _active_plan(ctx)):
                    raise
                budget = seconds
            else:
                spent += min(max(0.0, now - mark), waited + _call_cap(ctx))
                budget = min(budget, _seconds(ctx))
            mark = now
            delay = backoff(min(MAX_BACKOFF, 2 ** min(attempt, 5)), floor)
            if budget - spent < delay:
                raise
            attempt += 1
            event = {"reason": "reconnect", "attempt": attempt, "delay": delay}
            if floor is not None:
                event["http_status"] = exc.status_code
            ctx.emit("model_retry", event)
            if attempt == 1:
                issue = "模型服务繁忙" if floor is not None else "模型连接中断"
                ctx.emit("notice", {"text": issue + "，已安排约 %d 秒后重试。保留已有进度，不重复执行工具。"
                                    % max(1, round(delay))})
            if cancel.wait(delay) or ctx.rt.closing:
                raise Cancelled() from None
            waited = delay
            if not _seconds(ctx):
                raise
            continue
        if attempt:
            ctx.emit("run_continued", {"reason": "reconnect", "attempts": attempt})
        return answer
