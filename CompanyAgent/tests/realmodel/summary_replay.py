"""对固定的去图历史比较本地折叠和两种模型摘要策略。默认只跑本地，不读取公司模型配置。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

if __package__:
    from . import batch_reading as batch
else:
    import batch_reading as batch

from agent import context, egress, handoff, scanread

FIXTURE = "ebcfd438c763c9d7bf62259fe5d2df737bffe731b382e81440c0138011469c79"
COUNTS = (50, 75, 94)


def load_fixture(path):
    with Path(path).open("rb") as f:
        raw = f.read(100000)
    if hashlib.sha256(raw).hexdigest() != FIXTURE:
        raise ValueError("摘要样例哈希不匹配，未发送请求")
    return json.loads(raw)


def run_model(invoke, events, *, budget, output, legacy=None):
    """两种策略使用同一份合成历史。只保留量化指标和归一化结束原因。"""
    timings = []
    start = time.monotonic()

    def ask(reduced, limit):
        body = context._transcript(None, events, 38000, reduced=reduced)
        text = (legacy or context.COMPRESS_PROMPT) + "\n\n<messages>\n" + body + "\n</messages>"
        if reduced:
            text += "\n" + handoff.BRIEF
        row = {"in_chars": len(text), "max_tokens": limit, "reason": "error"}
        timings.append(row)
        begin = time.monotonic()
        try:
            message = invoke(text, limit)
            usage = {k: v for k, v in (message.usage or {}).items()
                     if k in ("prompt_tokens", "completion_tokens") and type(v) is int and v >= 0}
            row.update(reason=handoff.issue(message.finish, message.tool_calls) or "stop",
                       usage=usage, tools=len(message.tool_calls or []), out_chars=len(message.content or ""))
            return message
        finally:
            row["seconds"] = round(time.monotonic() - begin, 3)

    if legacy:
        try:
            result = ask(False, min(1500, output))
            used = timings[-1]["reason"] == "stop" and bool((result.content or "").strip())
        except Exception:
            used = False
        meta = {"method": "model" if used else "local", "attempts": 1}
    else:
        _, meta = handoff.generate(ask, budget=budget, output=output)
    return {"elapsed": round(time.monotonic() - start, 3), "meta": meta, "timings": timings}


def local_check(events, count):
    folded = scanread.checkpoint(None, events, 25000) or ""
    notes = [e["payload"]["content"].strip() for e in events
             if e["type"] == "assistant_message" and e["payload"].get("content")]
    return {"turns": count, "input_chars": len(context._transcript(None, events, 38000)),
            "folded_chars": len(folded), "notes": len(notes),
            "passed": bool(folded) and len(notes) == count - 1 and all(n in folded for n in notes)}


def live_model(args):
    from agent.lg.models import chat_openai, summary_reply
    cfg = batch.config.Config()
    ep = batch.select(cfg.get("endpoints"), args.model, args.endpoint)
    if not egress.current_endpoint(ep, cfg) or not egress.endpoint_inside(ep, cfg):
        raise ValueError("只能重放到配置中获准的内网服务")
    window = min(args.window, context.window_of(cfg, ep))
    output = context.max_output(cfg, window, ep=ep)
    model = chat_openai(cfg, ep, streaming=False, window=window, for_summary=True)

    def invoke(prompt, limit):
        if not egress.current_endpoint(ep, cfg):
            raise ValueError("该服务已不可用")
        return summary_reply(model.invoke(prompt, max_tokens=limit))

    return invoke, window, output


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fixture", type=Path, required=True, help="0.36.0 发布的摘要样例 JSON")
    ap.add_argument("--out", type=Path, required=True, help="一个新的本地 JSON 文件")
    ap.add_argument("--endpoint", help="配置中的内网服务名称。省略时只做离线核对")
    ap.add_argument("--model", help="同一条配置中的模型 ID")
    ap.add_argument("--window", type=int, default=32768, help="对照窗口上限，默认复用 32K 条件")
    args = ap.parse_args(argv)
    if bool(args.endpoint) != bool(args.model):
        ap.error("真实重放需要同时指定服务名和模型 ID")
    if args.out.exists() or not args.out.parent.is_dir() or args.window < 8192:
        ap.error("请在已有目录内选择新文件并使用至少 8192 的窗口")
    try:
        fixture = load_fixture(args.fixture)
    except (OSError, ValueError):
        ap.error("摘要样例不存在或哈希不匹配，未发请求")
    cases = [fixture["events"][:count * 2 + 1] for count in COUNTS]
    local = [local_check(ev, n) for ev, n in zip(cases, COUNTS)]
    report = {"sample_sha256": FIXTURE, "local": local, "passed": all(s["passed"] for s in local)}
    if args.endpoint:
        os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
        try:
            invoke, window, output = live_model(args)
        except Exception:
            ap.error("无法加载指定内网模型，请核对端点、权限与本机 LangGraph 依赖")
        budget = min(25000, max(800, window - output - 1024))   # 固定重放的 25,000 token 预算，较小窗口按实际缩减
        report.update(window=window, output=output, budget=budget)
        for kind, original in [("old", fixture["old_prompt"]), ("new", None)]:
            report[kind] = []
            for n, events in zip(COUNTS, cases):
                trial = run_model(invoke, events, budget=budget, output=output, legacy=original)
                report[kind].append(dict(trial, turns=n))
                print(kind, n, trial["meta"]["method"], [t["reason"] for t in trial["timings"]], flush=True)
        report["passed"] &= all(s["meta"]["method"] == "model" for s in report["new"])
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("通过" if report["passed"] else "未全部通过", "本地整理", len(local), "次")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
