"""只并发执行已授权的独立读操作。调度、结果提交、审批、钩子和写入始终保持顺序。"""
from __future__ import annotations

import copy
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from itertools import chain, islice

from . import cancellation, hooks, kb, policy, toolflow
from .store import digest_of
from .tools import REGISTRY, to_text


def width(cfg):
    value = cfg.get("tools", "max_parallel", default=10)
    return max(1, min(10, value)) if type(value) is int else 1


def _eligible(runner, call, revision, graph):
    """任何不确定项都是分界。不能仅凭工具名、模型传来的字段或 read 风险判断。"""
    from .loop import action_for
    name, cid = call.get("name"), call.get("id")
    tool = runner.tools.get(name)
    if not tool or tool is not REGISTRY.get(name) or not tool.parallel_key or not cid:
        return None
    if runner.cfg.get("approval_mode") == "manual" or runner.store.tool_setting(name) in ("ask", "deny"):
        return None
    if getattr(runner.ctx, "program_parent", None) and runner.store.tool_setting("run_code") == "deny":
        return None
    if graph and (runner.asked(cid) or runner.result_of(cid) is not None):
        return None
    if toolflow.input_issue(runner, call):
        return None
    args = call["arguments"]
    if runner.guard.check(name, args):
        return None
    rulebook = hooks.get(runner.rt)
    if rulebook.rules("pre_tool", name) or rulebook.rules("post_tool", name):
        return None
    ctx = runner.ctx
    if tool.risk_of(ctx, args) != "read" or kb.write_violation(ctx, name, args, "read"):
        return None
    if policy.decide("read", runner.cfg.get("approval_mode") or "auto", runner.store.tool_setting(name)) != "allow":
        return None
    key = tool.parallel_key(ctx, args)
    if key is None:
        return None
    a = action_for(runner.store, runner.sid, cid)
    if a and (a["state"] != "approved" or a["risk"] != "read" or a["tool"] != name
              or a["revision"] != revision or a["args"] != args or a["digest"] != digest_of(name, args, revision)):
        return None
    return key, tool, a


def _invoke(tool, ctx, args):
    try:
        result = cancellation.invoke(tool.handler, ctx, args, tool=tool)
        return True, to_text(result, 1 << 60)[0], getattr(result, "images", None) or getattr(result, "image", None), \
            getattr(result, "extra", None)
    except Exception as exc:
        return False, toolflow.failure(exc), None, None


def _candidates(runner, calls, revision, graph):
    keys = set()
    for call in calls:
        try:
            entry = _eligible(runner, call, revision, graph)
        except Exception:
            return  # 不确定时就在这里分界，回到逐项执行的完整校验
        if not entry or entry[0] in keys:
            return
        keys.add(entry[0])
        yield call, entry[0]


def _start(runner, pool, call, expected, revision, graph, batch_id, limit):
    from .loop import with_display
    rt, store, sid = runner.rt, runner.store, runner.sid
    name, cid, args = call["name"], call["id"], call["arguments"]
    runner.toolset.ensure(name)
    with rt.cv:
        if (cancellation.stopped(runner.ctx) or width(runner.cfg) < limit
                or store.session(sid)["revision"] != revision):
            return None
        try:
            entry = _eligible(runner, call, revision, graph)
        except Exception:
            return None
        if not entry or entry[0] != expected:
            return None
        _, tool, a = entry
        if hooks.pre_tool(runner.ctx, tool, args, "read", cid):
            return None
        if a is None:
            a = store.add_action(sid, revision, cid, name, args, "read", state="approved")
        if rt.start_tool_action(a) != "allow":
            return None
        # 仅本分支已核实无副作用的读取允许在进程中断后重新校验并继续。
        store.set_action(a["id"], "running", {"independent_read": True})
        ctx = copy.copy(runner.ctx)
        ctx.call_id, ctx.action_id = cid, a["id"]
        started = {"action_id": a["id"], "call_id": cid, "tool": name, "args": args, "batch_id": batch_id}
        if call.get("parent_action_id"):
            started["parent_action_id"] = call["parent_action_id"]
        rt.emit(sid, "tool_started", with_display(started, tool, ctx, args))
        future = pool.submit(_invoke, tool, ctx, a["args"])
        if graph:
            runner.host.set_inflight(sid, cid, True)
        return a, call, future


def run(runner, calls, revision, *, graph=False):
    """有空位就从同组取下一份，完成时只提交连续的前缀。子代理不嵌套线程池。
    LangGraph 首个 Send 持有 exec_lock，后续 Send 按原 ID 从账本取结果，仍各自生成 ToolMessage。
    """
    limit = width(runner.cfg)
    if runner.sub or len(calls) < 2 or limit < 2:
        return False, None
    candidates = _candidates(runner, calls, revision, graph)
    first = list(islice(candidates, 2))
    if len(first) < 2:
        return False, None
    remaining = chain(first, candidates)
    queue, running, started = deque(), set(), []
    feeding, interrupted, pause = True, False, None
    # 队首很慢时也只暂存两批结果，避免大量图片和解析结果滞留内存。
    try:
        with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="workspace-read") as pool:
            while True:
                while feeding and len(running) < limit and len(queue) < 2 * limit:
                    candidate = next(remaining, None)
                    entry = (_start(runner, pool, *candidate, revision, graph, calls[0]["id"], limit)
                             if candidate else None)
                    if entry is None:
                        feeding = False
                        break
                    queue.append(entry)
                    started.append(entry[1]["id"])
                    running.add(entry[2])
                if not queue:
                    break
                if feeding and len(queue) < 2 * limit:
                    # 任意一个完成即可补位，即使它的结果尚不能按顺序提交。
                    _, running = wait(running, return_when=FIRST_COMPLETED)
                else:
                    queue[0][2].result()
                while queue and queue[0][2].done():
                    a, call, future = queue.popleft()
                    running.discard(future)
                    ok, full, image, extra = future.result()
                    if interrupted or (not ok and runner.live().pause and not runner.live().cancel):
                        # 补齐先前缺失的回执之前不能先交后面的结果。只重入尚未提交的只读动作。
                        interrupted, feeding = True, False
                        runner.store.set_action(a["id"], "approved")
                        continue
                    _, status = toolflow.commit(runner, a, call, "自动放行", ok, full, image=image, extra=extra)
                    pause = pause or status
                    if (pause or cancellation.stopped(runner.ctx)
                            or runner.counters.failures >= (runner.budget("max_failures") or 4)):
                        feeding = False
    finally:
        if graph:
            for cid in started:
                runner.host.set_inflight(runner.sid, cid, False)
    return bool(started), pause


def interrupted_read(runner, a, call):
    """来自并发批次的未提交读取可重入。旧记录、内容有变或现需审批时保持原有保守恢复。"""
    if a["state"] != "running" or a.get("result") != {"independent_read": True}:
        return False
    tool = runner.tools.get(a["tool"])
    try:
        return (tool is not None and tool is REGISTRY.get(a["tool"]) and tool.parallel_key is not None
                and a["risk"] == "read" and a["tool"] == call.get("name") and call.get("arguments") == a["args"]
                and a["digest"] == digest_of(a["tool"], a["args"], a["revision"])
                and not toolflow.input_issue(runner, call) and not runner.sub
                and runner.store.session(runner.sid)["revision"] == a["revision"]
                and tool.risk_of(runner.ctx, a["args"]) == "read" and tool.parallel_key(runner.ctx, a["args"]) is not None
                and policy.decide("read", runner.cfg.get("approval_mode") or "auto",
                                  runner.store.tool_setting(a["tool"])) == "allow"
                and not hooks.pre_tool(runner.ctx, tool, a["args"], "read", call["id"]))
    except Exception:
        return False
