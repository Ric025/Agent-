"""两套内核共用的交接摘要验收。原始异常、半截摘要和文件内容不进诊断信息。"""
from __future__ import annotations

import re
import time

from .llm import Cancelled, LLMError

BASE_OUTPUT = 1500
BRIEF = ("本次只写简短交接。合并重复步骤，优先保留当前目标、限制、实际进度、未核实部分和下一步。"
         "逐页明细以原始工具记录为准，不逐条重抄，不调用工具，不猜测缺失内容。")
_PLACEHOLDERS = ("Previous conversation was too long to summarize.", "No previous conversation history.")
_ACK = re.compile(r"(?:好的?[，, ]*)?(?:已?(?:收到|接收|记录|确认)(?:了|第\s*[一二三四五六七八九十百\d]+\s*批)?|"
                  r"我?知道了|明白了?|好的?|ok|received|noted|understood|got it)[。.!！\s]*", re.I)


def issue(reason, tools):
    if tools or reason in ("tool_calls", "function_call"):
        return "tool_calls"
    if reason in ("length", "max_tokens", "max_output_tokens"):
        return "length"
    if reason in ("stop", "end_turn", "eos", "eos_token", "stop_sequence"):
        return ""
    if not reason:
        return "missing_finish"
    return "filtered" if reason == "content_filter" else "finish"


def _problem(error):
    from .persistent import _transient, server_wait
    if server_wait(error) is not None:
        return "busy"
    if isinstance(error, LLMError) and error.kind == "output_limit":
        return "length"
    if (isinstance(error, LLMError) and error.kind == "context"
            or type(error).__name__ in ("ContextOverflowError", "ContextWindowExceededError")):
        return "context"
    if isinstance(error, TimeoutError) or type(error).__name__ in ("APITimeoutError", "ReadTimeout"):
        return "timeout"
    return "connection" if _transient(error) else "error"


def generate(ask, *, budget, output, cancel=None, retries=0, can_switch=None):
    """最多做一次内容修复。网络重连另计，等待期间及返回后都可停止。"""
    from .persistent import SHORT_WAIT, _transient, backoff, server_wait
    budget, output = max(1, int(budget)), max(1, int(output))
    limit = min(output, max(BASE_OUTPUT, min(3072, budget // 32)))
    meta = {"method": "model", "attempts": 0}
    started = time.monotonic()
    reduced = False
    network = 0
    retries = min(2, max(0, retries)) if type(retries) is int else 0

    def check():
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    while True:
        check()
        meta.update(attempts=meta["attempts"] + 1, output_limit=limit)
        transient, floor = False, None
        try:
            res = ask(reduced, limit)
            check()
            text = (res.content or "").strip()
            reason = issue(res.finish, res.tool_calls)
            # 部分模型照着历史中“只回复收到”执行。回执即使有 stop 也不能替代交接。
            if not reason and _ACK.fullmatch(text):
                reason = "ack"
            for key in ("prompt_tokens", "completion_tokens"):
                value = (res.usage or {}).get(key)
                if type(value) is int and value >= 0:
                    usage = meta.setdefault("usage", {})
                    usage[key] = usage.get(key, 0) + value
            if not reason and text and text not in _PLACEHOLDERS:
                meta["elapsed_ms"] = round(1000 * (time.monotonic() - started))
                return text, meta
            reason = reason or "empty"
        except Cancelled:
            raise
        except Exception as exc:
            check()
            reason, transient, floor = _problem(exc), _transient(exc), server_wait(exc)
        meta["reason"] = reason
        if not reduced and reason in ("context", "length"):
            reduced = True
            if reason == "length":
                limit = min(output, max(BASE_OUTPUT, budget // 3), 2 * limit)
            continue
        if transient and cancel is not None and network < retries:
            if (floor or 0) <= SHORT_WAIT:
                if cancel.wait(backoff(2 ** network, floor)):
                    raise Cancelled()
            elif not can_switch or not can_switch():
                break
            network += 1
            continue
        break
    check()
    return "", {**meta, "method": "local", "elapsed_ms": round(1000 * (time.monotonic() - started))}
