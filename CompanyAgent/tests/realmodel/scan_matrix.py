"""128 页完整重启矩阵。只连接本进程创建的回环服务，验证客户端行为，不能用作模型准确率或吞吐数据。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from realmodel import adaptive_stress, resume_batch
from agent import capability


# 只在最后一个配置解除自动窗口封顶，测试不依赖任何厂商名称。
PROFILES = ((16384, 1, 262144), (131072, None, 262144), (262144, 3, 262144), (1048576, None, 0))
SEED = 26121556
PAGES = 128


def delivered_pages(reads, pages):
    actual = [page for r in reads if r["path"].split("#")[0].lower().endswith(".tif")
              and r["ok"] and r["delivered"] for page in r["sent_pages"]]
    return actual == list(range(1, pages + 1))


def change_limits(svc, first):
    """对实际 HTTP 请求动态降限。在首小批已入账时切断，专查恢复后是否重发这一小批。"""
    original = svc.answer
    accepted, rejected = [], []
    maximum = 8

    def respond(body):
        nonlocal maximum
        messages = body["messages"]
        pages = []
        if body.get("stream") and "逐页抄录员" in str(messages[0].get("content")):
            for m in messages:
                if m["role"] != "tool":
                    continue
                data = json.loads(m["content"])
                if data.get("path", "").endswith(".tif"):
                    pages = adaptive_stress.attached_pages(messages, data)
                    if pages:
                        maximum = min(maximum, 1 if pages[0] >= 87 else 3 if pages[0] >= first else 8)
        n = capability.count_images(messages)
        if n > maximum:
            if pages:
                rejected.append([n, maximum])
            return 400, "At most %d image(s) may be provided in one request." % maximum
        if pages:
            accepted.append(pages)
        return original(body)

    svc.answer = respond
    return accepted, rejected


def run_case(folder, source, kernel, window, limit, cap, stop, cut, *, changing=False):
    svc = adaptive_stress.scripted_reader(SEED, long=True, broken=True, tiff_pages=PAGES, context=window)
    seen, rejected = change_limits(svc, cut) if changing else ([], [])
    try:
        r = resume_batch.run(svc.endpoint(), {"context_use_max": cap}, kernel, SEED, folder, timeout=420,
                             simulated=True, parallel_required=True, normal_tools=True, long=True, broken=True,
                             tiff_pages=PAGES, with_draft=stop, click_stop=stop, cut_stream=not stop,
                             cut_after_pages=cut, reference_035=source, image_limit=limit, profile=True,
                             cut_in_slice=changing)
    finally:
        svc.close()
    rec = r.get("recovery", {})
    page = r.get("page_proof") or {}
    before = rec.get("before_page_proof", {})
    progress = rec.get("interrupted_group_pages", 0)
    batches = [len(s["sent_pages"]) for s in r["reads"] if s["path"].split("#")[0].lower().endswith(".tif")]
    width = min(8, window // 8192)
    checks = {
        "ui_restart": r["passed"],
        "window": (r.get("model_profile") or {}).get("context") == window,
        "all_pages_in_order": delivered_pages(r["reads"], PAGES),
        "width_after_learning": bool(batches) and max(batches[1:], default=0) <= min(limit or width, width),
        "post_restart": rec.get("same_session") and rec.get("unfinished_children_continued")
                        and rec.get("automatic_model_calls") == 0,
        "parallel": r["parallel"]["child_request_peak"] >= 2,
        "uncommitted_batch": cut <= progress < PAGES and 0 < before.get("correct", 0) < progress,
        "evidence": not page.get("mismatched") and page.get("correct") == PAGES,
        "no_repeat": rec.get("unplanned_overlap", {}).get("actions") == 0,
        "queue": bool(rec.get("queue_ok") and rec.get("queue_ids_preserved")),
        "fields": r["score"]["correct_fields"] == r["score"]["readable_fields"] == 190,
        "no_false_completion": not r["incomplete_claims"] and not r["final_false_completion"]
                               and r["unverified"] == [r["damaged_file"]],
        "originals": r["originals_unchanged"] and not r["ocr_attempts"] and not r["ocr_questions"],
    }
    if changing:
        first = list(range(cut, cut + 3))
        checks.update(reduced_twice=rejected == [[8, 3], [3, 1]],
                      interrupted_inside_batch=progress == cut + 7 and before.get("correct") == cut - 1,
                      first_slice_used_once=seen.count(first) == 1 and all(
                          sum(n in pages for pages in seen) == 1 for n in first),
                      adjusted_after_rejection=bool(seen) and all(
                          len(pages) <= (8 if pages[0] < cut else 3 if pages[0] < 87 else 1) for pages in seen))
    return {"kernel": kernel, "window": window, "limit": limit, "cut": cut, "mode": "stop" if stop else "drop",
            "limit_changes": rejected,
            "pages_at_cut": progress, "page_notes_at_cut": before.get("correct"), "typed_pages": page.get("correct"),
            "batches": batches, "field_count": r["score"]["correct_fields"], "active_seconds": r["seconds"],
            "peak": r["parallel"]["child_request_peak"], "checks": checks, "failed_checks": r["failed_checks"],
            "passed": all(checks.values())}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--rounds", type=int, default=2, choices=range(1, 11))
    ap.add_argument("--changing-only", action="store_true", help="只测任务中两次降低单次图片上限")
    ap.add_argument("--reference-035", type=Path, help="可选。原封不动复用经 SHA-256 核对的 20 份合成附件")
    args = ap.parse_args(argv)
    if args.out.exists():
        ap.error("请指定新的输出目录")
    args.out.mkdir(parents=True)
    runs = []
    for turn in range(args.rounds):
        profiles = () if args.changing_only else PROFILES
        for pos, (window, limit, cap) in enumerate((*profiles, (131072, None, 262144))):
            for i, kernel in enumerate(("langgraph", "builtin")):
                changing = pos == len(profiles)
                name = f"{turn+1}-{kernel}-{window}" + ("-changing" if changing else "")
                stop = (turn + pos + i) % 2 == 0
                cut = (33, 57)[turn % 2] if changing else (95, 65, 113)[turn % 3]
                result = run_case(args.out / name, args.reference_035, kernel, window, limit,
                                  cap, stop, cut, changing=changing)
                runs.append(dict(result, case=name))
                failed = [k for k, v in result["checks"].items() if not v]
                print(name, result["mode"], result["field_count"], failed, flush=True)
                data = {"kind": "loopback", "runs": runs, "passed": all(x["passed"] for x in runs)}
                (args.out / "report.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0 if data["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
