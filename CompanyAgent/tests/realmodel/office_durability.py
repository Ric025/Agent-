"""长办公任务故障注入。只使用本机回环模型，生成并检查独立临时目录里的合成样本。

例：python tests/realmodel/office_durability.py --rounds 3 --cycles 24 --out <新目录>
默认 Office 对象替身。--windows 必须在装有 Microsoft Office 的 Windows 交互会话中使用。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest.mock import patch
from contextlib import closing

from docx import Document
from openpyxl import load_workbook

if __package__:
    from . import native_office as office
else:
    import native_office as office
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fake_openai import FakeOpenAI

ui = office.resume


def _require(ok, why):
    if not ok:
        raise RuntimeError(why)


def _line(i, data):
    return "第 %03d 批，共 %d 件" % (i, data["total"] + i - 1)


def _peer(cycles, data):
    """只看当前请求中最后一条应用回执来确定接下来的步骤，不向重启后的进程泄露进度。"""
    fake = FakeOpenAI("本机长任务", model="office-stress", max_len=32768)
    probe = fake.answer

    def answer(body):
        if not body.get("stream"):
            return probe(body)
        messages = body["messages"]
        last = messages[-1]
        user = next((str(m["content"]) for m in reversed(messages) if m["role"] == "user"), "")
        for message in ("收到甲", "收到乙"):
            if message in user:
                return 200, {"role": "assistant", "content": message}

        def tc(seq, tool, action, path, **params):
            args = json.dumps(dict(action=action, path=path, **params), ensure_ascii=False)
            return 200, {"role": "assistant", "content": "", "tool_calls": [
                {"id": "office-step-%d" % seq, "type": "function", "function": {"name": tool, "arguments": args}}]}

        def update(i):
            return tc(4*i-3, "desktop_excel", "write", office.COPY_X, sheet="核算", address="B3",
                      rows=[[data["new"] + i - 1]], **({"source": office.SOURCE_X} if i == 1 else {}))

        if last["role"] != "tool":
            return update(1)
        try:
            reply = json.JSONDecoder().raw_decode(last["content"])[0]
            if reply["action"] == "write":
                return tc(4*reply["version"]-2, "desktop_excel", "read", office.COPY_X, sheet="核算", address="B4")
            if reply["action"] == "append":
                return tc(4*reply["version"], "desktop_word", "read", office.COPY_W)
            if reply["path"] == office.COPY_X:
                i = int(reply["values"][0][0]) - data["total"] + 1
                return tc(4*i-1, "desktop_word", "append", office.COPY_W, text=_line(i, data),
                          **({"source": office.SOURCE_W} if i == 1 else {}))
            index = int(re.findall(r"第 (\d+) 批", reply["text"])[-1])
            if index < cycles:
                return update(index+1)
            return 200, {"role": "assistant", "content": "已核实 %d 批，编号 %s。" % (cycles, data["code"])}
        except (KeyError, ValueError, TypeError, IndexError):
            return 200, {"role": "assistant", "content": "无法继续，缺少有效回执。"}

    fake.answer = answer
    return fake


def _verify(root, data, originals, cycles, native, cuts, history, final):
    events, actions = final["events"], final["actions"]
    versions = {office.COPY_W: [], office.COPY_X: []}
    recovered = []
    checks = {}
    done = [a for a in actions if a["state"] == "done" and a["tool"] in office.NATIVE]
    checks["actions_once"] = len(actions) == len(done) == cycles * 4 == len(set(a["call_id"] for a in done))
    results = [e["payload"] for e in events if e["type"] == "tool_result"]
    checks["receipts_once"] = (len(results) == cycles * 4 and all(r["ok"] for r in results) and
                               len(set(r["action_id"] for r in results)) == len(results))
    for row in done:
        if row["args"]["action"] != "read":
            reply, _ = json.JSONDecoder().raw_decode(row["result"]["content"])
            if reply.get("recovered"):
                recovered.append(row["id"])
    checks["recovered_only_interrupted_writes"] = recovered == [h["action"] for h in history] and len(recovered) == len(cuts)
    checks["reconnected_after_each_restart"] = sum(e["type"] == "run_continued" and
        e["payload"].get("reason") == "reconnect" for e in events) == len(cuts)
    checks["no_unexpected_stops"] = not any(e["type"] in ("approval_requested", "question", "loop_guard") for e in events)
    for e in events:
        if e["type"] == "artifact":
            versions[e["payload"]["path"]].append(e["payload"]["version"])
    checks["versions_contiguous"] = all(v == list(range(1, cycles + 1)) for v in versions.values())
    checks["originals_unchanged"] = office._hashes(root) == originals
    expected = [p.text for p in Document(root / office.SOURCE_W).paragraphs] + [_line(i, data) for i in range(1, cycles+1)]
    checks["word_exact"] = [p.text for p in Document(root / office.COPY_W).paragraphs] == expected
    wb = load_workbook(root / office.COPY_X)
    try:
        sheet = wb["核算"]
        checks["excel_final"] = (sheet["B3"].value == data["new"] + cycles - 1 and sheet["B4"].value == "=SUM(B2:B3)")
    finally:
        wb.close()
    if native:
        wb = load_workbook(root / office.COPY_X, data_only=True)
        try:
            checks["cached_formula"] = wb["核算"]["B4"].value == data["total"] + cycles - 1
        finally:
            wb.close()
    turns = [e["payload"].get("content") or e["payload"].get("text") for e in events
             if e["type"] in ("assistant_message", "user_message") and not e["payload"].get("tool_calls")]
    checks["queue_fifo"] = (not final["ids"] and len(turns) == 6 and data["code"] in turns[1] and
                            turns[2:] == [ui.QUEUED[0], "收到甲", ui.QUEUED[1], "收到乙"])
    checks["ocr_none"] = not final["ocr"] and all(not h["ocr"] for h in history)
    checks["stream_cuts"] = final["frame_bytes"] > 0 and all(h["stream"] for h in history[1:])
    if not native:
        checks["backend_calls_once"] = final["calls"] + sum(h["calls"] for h in history) == cycles * 4
    return {"checks": checks, "cuts_after_writes": cuts, "actions": len(actions), "versions": {k: len(v) for k, v in versions.items()},
            "summaries": sum(e["type"] == "summary" for e in events), "passed": all(checks.values())}


def exercise(browser, kernel, cycles, seed, *, native=False, timeout=240):
    from playwright.sync_api import expect
    start = time.monotonic()
    data = office.sample(seed)
    cuts = [1, cycles, 2*cycles-1]
    model = {"retries": 0, "caps": {"tools": True}}
    outcome = {"kernel": kernel, "seed": seed, "cycles": cycles, "passed": False,
               "native_mode": "windows" if native else "object-model-double", "model": "loopback"}
    with tempfile.TemporaryDirectory(prefix="ca-repeat-") as base, closing(_peer(cycles, data)) as peer:
        tmp = Path(base)
        root = tmp / "work"
        root.mkdir()
        office._create(root, data)
        originals = office._hashes(root)
        ep = peer.endpoint(kind="openai")
        old = 0
        sid, ids, history = None, [], []
        try:
            for index, stop in enumerate([*cuts, None]):
                with ui.application_process(office._worker, tmp, ep, model, kernel, bool(stop), index > 0,
                                            native, stop - old if stop else 1) as (url, engine, call, proc):
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    try:
                        page.goto(url)
                        _require(engine == kernel, "执行内核不匹配")
                        if not index:
                            ui._send(page, "home", "直接用 Excel 更新 %d 批数据，核实每次计算，再直接用 Word 逐批追加并回读，"
                                     "仅处理副本。最终请报告批数与编号。" % cycles)
                        else:
                            ui._send(page, "home", "/resume")
                            page.wait_for_function("id => location.hash.endsWith('/' + id)", arg=sid)
                            expect(page.locator("#composer-queue .queue-item")).to_have_count(2)
                            state = call("snapshot")
                            _require(state["sid"] == sid and state["status"] == "paused" and not state["requests"]
                                     and state["ids"] == ids and state["users"] == 1 and not state["calls"],
                                     "查找任务时提前执行或队列已改变")
                            with page.expect_response(lambda r, sid=sid: r.request.method == "POST" and
                                                      r.url.endswith("/api/sessions/" + sid + "/control")):
                                ui._send(page, "composer", "继续")
                        if stop:
                            state = ui._wait(call, lambda s: s["blocked"], timeout, interrupt=True)
                            if not index:
                                sid = state["sid"]
                                for pos, text in enumerate(ui.QUEUED, 1):
                                    with page.expect_response(lambda r, sid=sid: r.request.method == "POST" and
                                                              r.url.endswith("/api/sessions/" + sid + "/message")) as sent:
                                        ui._send(page, "composer", text)
                                    _require(sent.value.json().get("position") == pos, "排队位置不符")
                            snap = call("snapshot")
                            ids = ids or snap["ids"]
                            _require(snap["ids"] == ids and len(set(ids)) == 2 and snap["queued"] == ui.QUEUED,
                                     "进程中断前队列改变")
                            active = [a for a in snap["actions"] if a["state"] == "running"]
                            _require(len(active) == 1 and len(snap["actions"]) == 2*stop-1, "强杀位置与当前进度不符")
                            history.append({"action": active[0]["id"], "ocr": snap["ocr"], "calls": snap["calls"],
                                            "stream": bool(snap["frame_bytes"])})
                            proc.kill()
                            proc.join(15)
                            _require(not proc.is_alive(), "测试进程未退出")
                            old = stop
                            print(kernel, "中断", index+1, "已写", stop, "排队", len(ids), flush=True)
                        else:
                            ui._wait(call, lambda s: s["status"] == "done" and s["users"] >= 3 and not s["queued"], timeout)
                            final = call("snapshot")
                            outcome.update(_verify(root, data, originals, cycles, native, cuts, history, final))
                    finally:
                        page.close()
        except Exception as exc:
            outcome["error"] = str(exc)[:180] if isinstance(exc, RuntimeError) else type(exc).__name__
        outcome["seconds"] = round(time.monotonic() - start, 2)
        outcome["interruptions"] = len(history)
        return outcome


def main():
    from playwright.sync_api import sync_playwright
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--cycles", type=int, choices=range(2, 101), default=24)
    parser.add_argument("--windows", action="store_true")
    parser.add_argument("--kernel", choices=["builtin", "langgraph", "both"], default="both")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.windows and sys.platform != "win32":
        parser.error("--windows 只在 Windows 下提供")
    args.out.mkdir(parents=True, exist_ok=False)
    kernels = ["builtin", "langgraph"] if args.kernel == "both" else [args.kernel]
    reports = []
    with patch.dict(os.environ, {"COMPANYAGENT_SITE": "", "LANGSMITH_TRACING": "false",
                                  "LANGCHAIN_TRACING_V2": "false", "ANONYMIZED_TELEMETRY": "FALSE"}), sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", headless=True)
        try:
            for i in range(args.rounds):
                for kernel in kernels:
                    outcome = exercise(browser, kernel, args.cycles, 26011401+i, native=args.windows)
                    reports.append(outcome)
                    print(i+1, kernel, outcome, flush=True)
                    office.batch._dump(args.out / "report.json", {"runs": reports, "passed":
                        len(reports) == args.rounds * len(kernels) and all(r["passed"] for r in reports)})
        finally:
            browser.close()
    return 0 if all(r["passed"] for r in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
