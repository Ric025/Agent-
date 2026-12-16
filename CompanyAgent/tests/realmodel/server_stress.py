"""在同一内网模型前跑多份隔离客户端。默认使用本机脚本服务，只有模拟模式会注入 429/503。"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
from pathlib import Path
import statistics
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from agent import config, egress
from realmodel import adaptive_stress, batch_reading as batch, resume_batch, scan_compare
from realmodel.scan_matrix import SEED, PAGES

# 固定样本与 128K 模拟窗口对应每批 8 页。只拒收这两批的第一次请求。
FAULTS = {17: 429, 49: 503}
WAIT = 1


def throttle_result(rows):
    waits = {str(code): round(rows[page][1] - rows[page][0], 4)
             for page, code in FAULTS.items() if len(rows.get(page, [])) == 2}
    return {"delays_s": waits, "passed": all(len(rows.get(p, [])) == 2 and rows[p][1] - rows[p][0] >= WAIT
                                              for p in FAULTS)}


def peaks(windows):
    """按同机各客户端实发请求的时间区间计算。相接的请求不重叠，活跃客户数按客户去重。"""
    active, clients, requests, current = Counter(), 0, 0, 0
    events = ((t, change, idx) for idx, spans in enumerate(windows) for a, b in spans if a < b
              for t, change in ((a, 1), (b, -1)))
    for _, change, idx in sorted(events):
        active[idx] += change
        if active[idx] == 0:
            del active[idx]
        current += change
        clients, requests = max(clients, len(active)), max(requests, current)
    return clients, requests


class SharedGateway:
    def __init__(self, count):
        self.ready = threading.Barrier(count, timeout=90)
        self.rows = {f"worker-{i}": {p: [] for p in FAULTS} for i in range(count)}
        self.lock = threading.Lock()
        svc = adaptive_stress.scripted_reader(SEED, long=True, broken=True, tiff_pages=PAGES, context=131072)
        self.svc, self.reader = svc, svc.answer
        # 一个 HTTP 服务，别名只用于区分同一批材料的不同客户端，所有别名使用同一个响应函数。
        svc.extra_models = [{"id": alias, "max_model_len": 131072} for alias in self.rows]
        svc.retry_after = WAIT
        svc.answer = self.answer

    def answer(self, body):
        messages = body["messages"]
        if body.get("stream") and "逐页抄录员" in str(messages[0].get("content")):
            for m in messages:
                if m["role"] != "tool":
                    continue
                receipt = json.loads(m["content"])
                if not receipt.get("path", "").endswith(".tif"):
                    continue
                pages = adaptive_stress.attached_pages(messages, receipt)
                if not pages or pages[0] not in FAULTS:
                    break
                page = pages[0]
                with self.lock:
                    times = self.rows[body["model"]][page]
                    first = not times
                if first and page == min(FAULTS):
                    try:
                        self.ready.wait()
                    except threading.BrokenBarrierError:
                        return 400, "并发客户端没有全部到齐"
                with self.lock:
                    times.append(time.monotonic())
                if first:
                    return FAULTS[page], "test busy"
                break
        return self.reader(body)


def select_live(endpoint, model):
    cfg = config.Config()
    ep = batch.select(cfg.get("endpoints"), model, endpoint)
    if not egress.current_endpoint(ep, cfg) or not egress.endpoint_inside(ep, cfg):
        raise ValueError("仅接受当前设置中获准使用的内网模型。")
    return ep, cfg.get("model")


def client(folder, reference, kernel, stop, simulated_ep, endpoint, model, timeout):
    # 密钥只从本机当前设置读取。不放入命令行、进程池任务参数或汇总报告。
    simulated = simulated_ep is not None
    ep, settings = (simulated_ep, {"retries": 1}) if simulated else select_live(endpoint, model)
    hashes = scan_compare.reference_files(reference)
    r = resume_batch.run(ep, settings, kernel, SEED, folder, timeout=timeout, simulated=simulated,
                         parallel_required=True, normal_tools=True, long=True, broken=True,
                         tiff_pages=PAGES, with_draft=stop, click_stop=stop, cut_stream=not stop,
                         cut_after_pages=95, reference_035=reference, profile=True)
    audit = scan_compare.check(folder, hashes)
    timings = r["request_timings"]
    delays = [(t["first"] - t["start"]) / 1e9 for t in timings if t.get("first")]
    spans = [(t["start"], t["end"]) for t in timings if t.get("end")]
    result = {k: audit[k] for k in ("passed", "failed", "checks", "kernel", "mode", "seconds", "attempts",
                                     "correct", "typed", "peak", "stop_ms", "at_cut", "notes_at_cut")}
    result["median_first_s"] = round(statistics.median(delays), 3) if delays else None
    result["tiff_requests"] = audit["vision"].get("requests")
    result["http"] = dict(Counter(str(t.get("status", "")) for t in timings))
    result["window"] = r["model_profile"].get("context")
    return result, spans


def run_wave(args, turn):
    gateway = None if args.endpoint else SharedGateway(args.clients)
    intervals, jobs = [], []
    started = time.monotonic()
    try:
        with ProcessPoolExecutor(args.clients, mp_context=multiprocessing.get_context("spawn")) as pool:
            for idx in range(args.clients):
                alias = f"worker-{idx}"
                kernel = ("langgraph" if idx % 2 == 0 else "builtin") if args.kernel == "both" else args.kernel
                ep = dict(gateway.svc.endpoint(), model=alias) if gateway else None
                folder = args.out / f"{turn+1}-{alias}"
                future = pool.submit(client, folder, args.reference_035, kernel, (idx + turn) % 2 == 0, ep,
                                     args.endpoint, args.model, args.timeout)
                jobs.append((alias, future))
            results = []
            for alias, future in jobs:
                try:
                    row, spans = future.result()
                    intervals.append(spans)
                except Exception as error:
                    # 仅保留类型，模型/网页错误正文可能带有地址或上下文。失败客户端也必须计入。
                    row = {"passed": False, "failed": [type(error).__name__]}
                if gateway:
                    row["throttle"] = throttle_result(gateway.rows[alias])
                    row["passed"] = (row["passed"] and row["throttle"]["passed"]
                                     and all(row["http"].get(str(code)) == 1 for code in FAULTS.values()))
                row["client"] = alias
                results.append(row)
                print(turn + 1, alias, row.get("kernel"), row.get("mode"), row.get("correct"), row["passed"],
                      row.get("throttle", {}), row["failed"], flush=True)
    finally:
        if gateway:
            gateway.svc.close()
    peak_clients, peak_requests = peaks(intervals)
    concurrent = peak_clients == args.clients
    return {"seconds": round(time.monotonic() - started, 2), "overlap": concurrent, "runs": results,
            "peak_clients": peak_clients, "peak_requests": peak_requests,
            "passed": concurrent and all(row["passed"] for row in results)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reference-035", type=Path, required=True, help="使用 0.35.0 原样本包，校验文件摘要")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--clients", type=int, required=True, choices=range(1, 5))
    ap.add_argument("--kernel", choices=("langgraph", "builtin", "both"), default="both")
    ap.add_argument("--rounds", type=int, choices=range(1, 11), default=2)
    ap.add_argument("--timeout", type=int, default=4300)
    ap.add_argument("--endpoint", help="配置中的内网端点名。与 --model 一起指定时执行真实推理")
    ap.add_argument("--model", help="配置中的模型 ID。省略两个参数使用本机回环模拟")
    args = ap.parse_args(argv)
    if bool(args.endpoint) != bool(args.model) or args.timeout <= 0:
        ap.error("端点和模型必须一起指定，超时必须为正数。")
    if args.out.exists():
        ap.error("请指定新的结果目录。")
    scan_compare.reference_files(args.reference_035)
    if args.endpoint:
        select_live(args.endpoint, args.model)
    args.out.mkdir(parents=True)
    report = {"kind": "live" if args.endpoint else "loopback", "corpus": scan_compare.CORPUS,
              "clients": args.clients, "requested": args.rounds, "rounds": [], "passed": False}
    for turn in range(args.rounds):
        wave = run_wave(args, turn)
        report["rounds"].append(wave)
        report["passed"] = len(report["rounds"]) == args.rounds and all(r["passed"] for r in report["rounds"])
        (args.out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        if not wave["passed"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
