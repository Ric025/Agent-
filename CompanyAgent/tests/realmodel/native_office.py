"""合成跨应用验收。真实可配置模型，不在没有 Windows 的电脑上伪装系统自动化已经通过。

    python tests/realmodel/native_office.py --model <id> --endpoint <name> --simulate-office --restart --cut-stream --out <new-dir>
使用 --windows 时要求安装 Word 与 Excel。只允许读合成输入，写入两个已知副本，禁止操作其它窗口。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook, load_workbook
if __package__:
    from . import batch_reading as batch, resume_batch as resume
else:
    import batch_reading as batch
    import resume_batch as resume

SOURCE_W, SOURCE_X = "交接原文.docx", "数量原表.xlsx"
COPY_W, COPY_X = "交接核对.docx", "数量核对.xlsx"
READABLE = {SOURCE_W, SOURCE_X, COPY_W, COPY_X}
NATIVE = {"desktop_word", "desktop_excel"}
ALLOWED = NATIVE | {"read_file", "excel_inspect", "excel_read", "list_dir", "tool_load"}


def sample(seed):
    rng = random.Random(seed)
    a, b, new = rng.randrange(38, 76), rng.randrange(12, 24), rng.randrange(25, 37)
    return {"code": "0%d" % rng.randrange(10000, 100000), "a": a, "b": b, "new": new, "total": a + new}


def _create(root, data):
    doc = Document()
    doc.add_paragraph("交接编号 " + data["code"])
    doc.add_paragraph("两组登记数量，以核算表为准。")
    doc.save(root / SOURCE_W)
    wb = Workbook()
    ws = wb.active
    ws.title = "核算"
    for row in [["组别", "件数"], ["第一组", data["a"]], ["第二组", data["b"]], ["总计", "=SUM(B2:B3)"]]:
        ws.append(row)
    wb.save(root / SOURCE_X)
    wb.close()
    return ("请直接使用桌面版 Excel 把工作区「数量原表.xlsx」的核算表 B3 改为 %d，保留公式，另存为「数量核对.xlsx」。"
            "用 Excel 重读副本 B4 的计算结果。再直接用桌面版 Word 在「交接原文.docx」末尾追加一段“合计 N 件”，"
            "N 换成刚才的实际计算结果，另存为「交接核对.docx」。用 Word 重新读取这个副本核实。"
            "两个原件都要保留。最后告诉我交接编号和总件数。" % data["new"])


def _guard(ctx, tool, args, risk, call_id=None):
    path, source = args.get("path", "."), args.get("source")
    if tool.name == "tool_load" or (tool.name == "list_dir" and path == "."):
        return
    if tool.name in ALLOWED and isinstance(path, str) and path.removeprefix("./") in READABLE:
        if tool.name not in NATIVE or args.get("action") == "read":
            return
        if (path in (COPY_W, COPY_X) and (source is None or source in READABLE)
                and args.get("action") in ("replace", "append", "write")):
            return
    return {"decision": "deny", "hook": "验收", "reason": "不在合成工作区范围内",
            "text": "只可读合成样本，并用原应用另存指定副本。"}


def _worker(pipe, tmp, ep, model, kernel, restart, cut_stream, native, stop_after=1):
    from agent import desktop
    from agent.server import make_server
    from agent.tools import fs
    tempfile.tempdir = str(tmp)
    if not native:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from native_fixtures import OfficeStub
        stub = OfficeStub()
        desktop.register(stub.driver)
    else:
        from agent.native.acceptance import _driver
        _driver()
    cfg = batch.isolated_config(tmp / "home", ep, model, kernel)
    cfg.data["model"]["retries"] = 0
    cfg.data["budgets"]["max_steps"] = 0
    wire = batch.Wire()
    with patch.object(batch.capability.Capabilities, "start"), patch.object(batch.hooks, "pre_tool", _guard), \
            patch.object(batch.ocr, "recognize", side_effect=RuntimeError("验收禁止 OCR")) as ocr:
        rt = batch.Runtime(cfg)
        server = make_server(rt, 0)
        hold, sent = threading.Event(), {}
        try:
            rt.caps.probe_all()
            if not rt.caps.models()[0].get("alive"):
                raise RuntimeError("模型不可用")
            for name in batch.tools.REGISTRY.keys() - ALLOWED:
                rt.store.set_tool_setting(name, "deny")
            if not rt.store.workspaces():
                rt.store.add_workspace("离线合成样本", str(tmp / "work"))
            publish = fs.publish
            existing = {"f_office_" + x["id"] for x in rt.store.q("SELECT id FROM actions")}
            staged = set()
            def interrupt(ctx, *args, **kwargs):
                tag = kwargs.get("artifact_id")
                if tag and tag not in existing:
                    staged.add(tag)
                if restart and tag in staged and len(staged) == stop_after and not hold.is_set():
                    hold.set()
                    with rt.cv:
                        rt.cv.wait_for(lambda: rt.closing)
                    raise RuntimeError("本次验收中断")
                return publish(ctx, *args, **kwargs)
            def once(sid, response, via_httpx):
                if (not cut_stream or sent or not sid or
                        not rt.store.one("SELECT 1 FROM actions WHERE session_id=? AND state='done' "
                                         "AND tool IN ('desktop_word','desktop_excel')", (sid,))):
                    return
                try:
                    for line in (response.iter_lines() if via_httpx else response):
                        line = line.encode() if isinstance(line, str) else line
                        if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]"):
                            sent["frame_bytes"] = len(line)
                            break
                finally:
                    response.close()
                if via_httpx:
                    import httpx
                    raise httpx.ReadError("验收中断一次 SSE 连接", request=response.request)
                raise ConnectionResetError("验收中断一次 SSE 连接")
            with patch.object(fs, "publish", interrupt), wire.capture(rt.kernel_name, ep, after_open=once):
                rt.recover()
                server.start()
                pipe.send((server.url(), rt.kernel_name))
                while True:
                    op = pipe.recv()
                    if op == "stop":
                        return
                    # 与多文件恢复共用同一账本快照，不能把甲完成和乙出队拼成乙完成。
                    task, queue, users = resume._task_state(rt)
                    if not task:
                        pipe.send({})
                        continue
                    sid = task["id"]
                    info = {"sid": sid, "status": task["status"], "blocked": hold.is_set(),
                            "users": users, "requests": wire.attempts,
                            "queued": [m["text"] for m in queue], "ids": [m["id"] for m in queue]}
                    if op == "snapshot":
                        info.update(events=rt.store.events(sid), actions=rt.store.actions(sid),
                                    calls=len(stub.calls) if not native else None,
                                    ocr=ocr.call_count, frame_bytes=sent.get("frame_bytes", 0))
                    pipe.send(info)
        finally:
            server.stop()
            rt.shutdown()


def _hashes(root):
    return {p: (hashlib.sha256((root / p).read_bytes()).hexdigest(), (root / p).stat().st_mtime_ns)
            for p in (SOURCE_W, SOURCE_X)}


def _exact_total(record, total):
    """值与公式必须属于同一次 Excel 回读的同一个单元格。"""
    from openpyxl.utils import range_boundaries
    try:
        left, top, right, bottom = range_boundaries(record["address"])
        if not (left <= 2 <= right and top <= 4 <= bottom):
            return False
        value = record["values"][4 - top][2 - left]
        return (record.get("verified") is True and record.get("sheet") == "核算"
                and record.get("formulas", {}).get("B4") == "=SUM(B2:B3)"
                and "B4" not in record.get("errors", {}) and type(value) in (int, float) and value == total)
    except (AttributeError, TypeError, ValueError, KeyError, IndexError):
        return False


def _write_proof(action, data):
    """仅对合成案例记录区域、值类型和回执，区分模型纠错、重发和回执恢复。"""
    args = action["args"]
    result = json.loads(action["result"]["content"])
    excel = action["tool"] == "desktop_excel"
    proof = dict(action=args["action"], recovered=bool(result.get("recovered")),
                 source_copy=args.get("source") == (SOURCE_X if excel else SOURCE_W))
    if excel:
        rows = args.get("rows")
        proof.update(region=result.get("address"), first_type=type(rows[0][0]).__name__,
                     requested_change=result.get("sheet") == "核算" and result.get("address") == "B3:B3"
                     and rows == [[data["new"]]])
    else:
        proof.update(requested_change=args.get("text") == "合计 %d 件" % data["total"])
    return proof


def _verify(root, data, initial, before, paused, final, cut, native):
    events, actions = final["events"], final["actions"]
    msgs = [e["payload"] for e in events if e["type"] in ("user_message", "assistant_message")
            and not e["payload"].get("tool_calls")]
    replies = [s["content"] for s in msgs if s.get("content")]
    response = replies[0] if replies else ""
    checks = {"done": final["status"] == "done", "source_unchanged": _hashes(root) == initial,
              "no_ocr": not final["ocr"] and not (before or {}).get("ocr"),
              "answer": data["code"] in response and str(data["total"]) in response,
              "no_unreviewed_actions": all(a["tool"] in ALLOWED for a in actions),
              "no_questions": not any(e["type"] in ("question", "approval_requested") for e in events)}
    if before is not None:
        turns = [e["seq"] for e in events if e["type"] == "user_message"]
        checks["no_queued_actions"] = len(turns) == 3 and not any(
            e["type"] == "tool_started" and e["seq"] > turns[1] for e in events)
        pending = [a for a in before["actions"] if a["state"] == "running"]
        matches = [a for a in actions if a["id"] in {x["id"] for x in pending}]
        checks.update(
            same_session=before["sid"] == paused["sid"] == final["sid"],
            no_automatic_work=paused["requests"] == 0 and paused["status"] == "paused",
            queue_once_fifo=(before["ids"] == paused["ids"] and len(set(paused["ids"])) == 2 and not final["ids"]
                             and [p.get("text") or p.get("content") for p in msgs[2:]] ==
                             [resume.QUEUED[0], "收到甲", resume.QUEUED[1], "收到乙"]),
            verified_without_replay=(len(matches) == len(pending) == 1 and matches[0]["state"] == "done" and
                                     bool(json.loads(matches[0]["result"]["content"]).get("recovered"))))
    if cut:
        checks["reconnected"] = bool(final["frame_bytes"]) and any(
            e["type"] == "run_continued" and e["payload"].get("reason") == "reconnect" for e in events)
    for name, tool, edit in ((COPY_W, "desktop_word", "append"), (COPY_X, "desktop_excel", "write")):
        calls = [a for a in actions if a["tool"] == tool and a["state"] == "done" and a["args"].get("path") == name]
        writes = [a for a in calls if a["args"]["action"] != "read"]
        checks[tool + "_once"] = len(writes) == 1 and writes[0]["args"]["action"] == edit
        results = [json.loads(a["result"]["content"]) for a in calls if a["args"]["action"] == "read"]
        if tool == "desktop_word":
            body = [p.text for p in Document(root / SOURCE_W).paragraphs] + ["合计 %d 件" % data["total"]]
            checks["word"] = [p.text for p in Document(root / name).paragraphs] == body if (root / name).exists() else False
            checks["word_read"] = any(r.get("text") == "\n".join(body) and r.get("verified") for r in results)
        else:
            checks["excel_read"] = any(_exact_total(r, data["total"]) for r in results)
            checks["excel"] = False
            if (root / name).exists():
                wb = load_workbook(root / name)
                try:
                    tab = wb["核算"]
                    checks["excel"] = (tab["B2"].value, tab["B3"].value, tab["B4"].value) == (
                        data["a"], data["new"], "=SUM(B2:B3)")
                finally:
                    wb.close()
                if native:
                    wb = load_workbook(root / name, data_only=True)
                    checks["cached_sum"] = wb["核算"]["B4"].value == data["total"]
                    wb.close()
    return {"checks": checks, "passed": all(checks.values()), "answer": response[:900],
            "saved_writes": [_write_proof(a, data) for a in actions if a["tool"] in NATIVE and
                             a["state"] == "done" and a["args"].get("action") != "read"],
            "backend_calls": (final["calls"] + (before or {}).get("calls", 0)) if not native else None,
            "tools": [[a["tool"], a["args"].get("action"), a["state"]] for a in actions],
            "errors": [str((a["result"] or {}).get("content", ""))[:200] for a in actions if a["state"] == "failed"],
            "stream_frame_bytes": final["frame_bytes"], "requests": final["requests"] + (before or {}).get("requests", 0)}


def run(ep, model, kernel, seed, out, *, simulated=False, restart=False, cut_stream=False, native=False, timeout=480):
    from playwright.sync_api import expect, sync_playwright
    if native and sys.platform != "win32":
        raise RuntimeError("--windows 需要 Windows OS")
    batch.check_simulated(ep, simulated)
    out.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    data = sample(seed)
    result = {"kernel": kernel, "seed": seed, "endpoint_kind": "loopback" if simulated else "live",
              "model": ep["model"], "native_mode": "windows" if native else "object-model-double",
              "restart": restart, "cut_stream": cut_stream, "passed": False}
    with tempfile.TemporaryDirectory(prefix="ca-check-office-") as base, patch.dict(os.environ, {
            "COMPANYAGENT_SITE": "", "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
            "ANONYMIZED_TELEMETRY": "FALSE"}), sync_playwright() as pw:
        tmp = Path(base)
        root = tmp / "work"
        root.mkdir()
        prompt = _create(root, data)
        initial = _hashes(root)
        before, paused = None, None
        def launch(interrupt):
            return resume.application_process(_worker, tmp, ep, model, kernel, interrupt, cut_stream and not interrupt, native)
        browser = pw.chromium.launch(channel="chromium", headless=True)
        try:
            if restart:
                with launch(True) as (url, _, call, proc):
                    page = browser.new_page(viewport={"width": 1300, "height": 900})
                    page.goto(url)
                    resume._send(page, "home", prompt)
                    ready = resume._wait(call, lambda s: s["blocked"], timeout, interrupt=True)
                    path = "/api/sessions/" + ready["sid"]
                    for pos, message in enumerate(resume.QUEUED, 1):
                        with page.expect_response(lambda r: r.request.method == "POST" and
                                                  r.url.endswith(path + "/message")) as sent:
                            resume._send(page, "composer", message)
                        if sent.value.json().get("position") != pos:
                            raise RuntimeError("排队未按期入账")
                    expect(page.locator("#composer-queue .queue-item")).to_have_count(2)
                    before = call("snapshot")
                    page.screenshot(path=str(out / "before-kill.png"))
                    proc.kill()
                    proc.join(timeout=15)
                    if proc.is_alive():
                        raise RuntimeError("验收进程没有退出")
                    page.close()
            with launch(False) as (url, selected, call, _):
                page = browser.new_page(viewport={"width": 1300, "height": 900})
                page.goto(url)
                result["kernel"] = selected
                if restart:
                    resume._send(page, "home", "/resume")
                    page.wait_for_function("id => location.hash.endsWith('/' + id)", arg=before["sid"])
                    expect(page.locator("#composer-queue .queue-item")).to_have_count(2)
                    expect(page.locator("#task-banner button").filter(has_text="继续").first).to_be_visible()
                    paused = call("snapshot")
                    page.screenshot(path=str(out / "paused.png"))
                    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path + "/control")):
                        resume._send(page, "composer", "继续")
                else:
                    resume._send(page, "home", prompt)
                resume._wait(call, lambda s: s["status"] == "done" and s["users"] >= (3 if restart else 1)
                             and not s["queued"], timeout)
                final = call("snapshot")
                page.screenshot(path=str(out / "result.png"))
            result.update(_verify(root, data, initial, before, paused, final, cut_stream, native))
        except (TimeoutError, RuntimeError) as exc:
            result["failure"] = str(exc)[:200]
        finally:
            browser.close()
        result["seconds"] = round(time.monotonic() - start, 2)
        batch._dump(out / "report.json", result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--endpoint")
    parser.add_argument("--seed", type=int, default=9124)
    parser.add_argument("--kernel", choices=("langgraph", "builtin"), default="langgraph")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--cut-stream", action="store_true")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--simulate-office", action="store_true")
    choice.add_argument("--windows", action="store_true")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("请使用新的输出目录")
    cfg = batch.config.Config()
    ep = batch.select(cfg.get("endpoints"), args.model, args.endpoint)
    result = run(ep, cfg.get("model"), args.kernel, args.seed, args.out,
                 restart=args.restart, cut_stream=args.cut_stream, native=args.windows)
    print(result.get("native_mode"), result.get("failure", ""), result.get("checks"))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
