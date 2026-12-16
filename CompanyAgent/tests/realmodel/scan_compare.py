"""独立复查 0.35 固定样本的重启报告。仅访问本地验收目录，输出不含模型回复、端点、会话号和路径。"""
from __future__ import annotations

import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import statistics
import zipfile

if __package__:
    from .timing import active_seconds
else:
    from timing import active_seconds


CORPUS = "42b8f5e1bc461f2e29efabbe7bc6d7848e2da7e34d84887aeb2fc01d534b6d2a"
EXPECTED = "7dc9596c3c743f9a0f361dab4cb57737718983f9d0ba64e48c908467508bd3bc"
DAMAGED = "上传/17-库存标签.bmp"
TIFF = "上传/19-移交单.tif"
ALL_PAGES = list(range(1, 129))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def reference_files(archive):
    with Path(archive).open("rb") as f:
        binary = f.read(32 * 1024 * 1024)
    if digest(binary) != CORPUS:
        raise ValueError("样本包与发布的原版不一致")
    with zipfile.ZipFile(BytesIO(binary)) as z:
        return {p: digest(z.read(p)) for p in z.namelist()}


def delivered_values(answer, expected, damaged):
    """核对固定材料中每份文件的整行编号，不能只提取六位从而忽略同时交付的错码。"""
    okay, matched = True, 0
    for name, codes in expected.items():
        pattern = re.compile(r"(?<![\w.-])" + re.escape(Path(name).name) + r"(?![\w/-]|\.\w)")
        rows = [line for line in answer.splitlines() if pattern.search(line)]
        numbers = [n for line in rows for n in re.findall(r"(?<![A-Za-z0-9_-])\d{4,}(?![A-Za-z0-9_-]|\.\d)", line)]
        if name == damaged:
            if numbers or not any(re.search(r"损坏|破损|失败|未能核实|未核实|无法|读不到|打不开", s) for s in rows):
                okay = False
        elif len(rows) != 1 or numbers != codes:
            okay = False
        else:
            matched += len(codes)
    return okay, matched


def paired_notes(reads, notes):
    """逐批核对源事件号、原图数、同一文件版本和实际交付页序。只核对固定的 128 页样本。"""
    if not reads or len(notes) != len(reads):
        return False
    version = notes[0].get("version")
    if not version or len({r["seq"] for r in reads}) != len(reads):
        return False
    for read, note in zip(reads, notes):
        pages = read.get("sent_pages")
        if (not pages or read["seq"] != note.get("source_seq") or note.get("version") != version
                or note.get("total") != len(ALL_PAGES) or note.get("pages") != pages
                or read.get("sent_images") != len(pages) or read.get("images") != len(pages)):
            return False
    return [n for r in reads for n in r["sent_pages"]] == ALL_PAGES


def vision_cost(timings, sid):
    """以 TIFF 所在单文件组的已结束带图请求作比较，排除其他组和主任务的文字汇总。"""
    label = digest(sid.encode())[:10]
    rows = sorted((x for x in timings if x["sid"] == label and x["images"] and x["status"] == 200
                   and x.get("end") and x.get("reason") in ("stop", "tool_calls", "end_turn", "eos")),
                  key=lambda x: x["start"])
    delays = [(x["first"] - x["start"]) / 1e9 for x in rows if x.get("first")]
    curve = [x.get("prompt_tokens") for x in rows]
    def total(field):
        return sum(x[field] for x in rows) if rows and all(type(x.get(field)) is int for x in rows) else None

    return {"requests": len(rows), "prompt": total("prompt_tokens"), "completion": total("completion_tokens"),
            "curve": curve, "images": total("images"), "active_s": active_seconds(rows),
            "median_first_s": round(statistics.median(delays), 3) if delays else None}


def check_pages(reads, saved):
    """失败记录可能没有页号。保留实际送达的断点，同时让缺回执这一项明确失败。"""
    pages, cut = [], []
    valid = len({s.get("sid") for s in reads}) == 1
    for item in reads:
        sent = item.get("sent_pages")
        if (not item.get("ok") or not item.get("delivered") or not item.get("sid")
                or not isinstance(sent, list) or not sent or any(type(n) is not int for n in sent)
                or sent != item.get("view_pages")):
            valid = False
            continue
        pages.extend(sent)
        if item.get("action_id") in saved:
            cut.extend(sent)
    return cut, valid and pages == ALL_PAGES


def check(folder, hashes, *, baseline=False):
    p = Path(folder)
    report = json.loads((p / "report.json").read_text(encoding="utf-8"))
    expected = json.loads((p / "expected.json").read_text(encoding="utf-8"))
    if digest(json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()) != EXPECTED:
        raise ValueError("独立标准答案不匹配")
    r, integrity = report["recovery"], report["integrity"]
    okay, correct = delivered_values(report["answer"], expected, DAMAGED)
    originals = all({path: rec["sha256"] for path, rec in integrity[side].items()} == hashes
                    for side in ("source", "workspace"))
    checks_on_disk = all(integrity["checks"].get(stage) == {"source": {}, "workspace": {}}
                         for stage in ("before_kill", "after_resume", "final"))
    reads = [s for s in report["reads"] if s["path"].split("#")[0] == TIFF]
    notes = [m for m in report.get("page_notes", []) if m["path"] == TIFF]
    proof = report.get("page_proof") or {}
    saved, actions = set(r["saved_read_action_ids"]), [s["action_id"] for s in report["reads"]]
    cut, pages_ok = check_pages(reads, saved)
    flags = ("same_session", "same_children", "completed_children_preserved_once",
             "unfinished_children_continued", "saved_read_actions_preserved_once")
    square, stream = r.get("square") or {}, r.get("stream_interruption") or {}
    clicked = all(square.get(k) for k in ("ui_ack", "no_inflight", "draft_preserved", "queue_unchanged", "no_new_groups"))
    interrupted = bool(stream.get("first_event_bytes") and stream.get("no_reply_committed"))
    par = report["parallel"]
    timing = report.get("request_timings") or []
    mode = "drop" if report["cut_stream"] else "stop"
    checks = {
        "harness": report["passed"] and not report["failed_checks"] and report["status"] == "done",
        "fixture": report["corpus_sha256"] == CORPUS and report["upload_verified"] and report["attachments"] == 20,
        "read_only": originals and checks_on_disk and report["originals_unchanged"] and not report["outside_tools"],
        "ocr": not report["ocr_attempts"] and not report["ocr_questions"],
        "pages": pages_ok,
        "values": okay and correct == 190 and not report["score"]["duplicate_files"],
        "damage": report["unverified"] == [DAMAGED] and set(report["coverage_gaps"]) == {DAMAGED}
                  and not report["incomplete_claims"] and not report["final_false_completion"],
        "parallel": par["automatic_partition"] and par["child_count"] == par["committed_count"] >= 2
                    and par["child_request_peak"] >= 2 and par["all_results_delivered"],
        "cut": bool(cut) and cut == ALL_PAGES[:len(cut)] and len(cut) < 128
               and (interrupted if mode == "drop" else clicked),
        "resume": all(r[k] for k in flags) and r["automatic_model_calls"] == 0
                  and r["before"] == r["after_resume"] == "paused",
        "actions": not r["repeated_saved_reads"] and not r["unplanned_overlap"]["actions"]
                   and len(actions) == len(set(actions)) and None not in actions
                   and saved <= set(actions) and len(saved) == r["reads_before_crash"],
        "queue": r["queue_ok"] and r["queue_ids_preserved"] and r["queue_delivered_once_in_order"]
                 and r["queue_answers_exact"] and r["queue_replies"] == ["收到甲", "收到乙"]
                 and len(r["queue_before"]) == 2 and r["queue_before"] == r["queue_after_resume"]
                 and not r["queue_after_continue"],
    }
    if not baseline:
        checks["per_page_notes"] = (paired_notes(reads, notes) and proof.get("correct") == 128
                                    and not proof["pending"] and not proof["mismatched"])
    bad = [key for key, value in checks.items() if not value]
    return {"passed": not bad, "failed": bad, "checks": {k: bool(v) for k, v in checks.items()},
            "kind": report["kind"], "kernel": report["kernel"], "baseline": baseline,
            "mode": mode, "limit": report.get("simulated_image_limit"), "seconds": report["seconds"],
            "attempts": report["model_request_attempts"], "inference_s": active_seconds(timing),
            "vision": vision_cost(timing, reads[0]["sid"]) if reads else {},
            "batches": [s.get("sent_pages", []) for s in reads], "correct": correct,
            "typed": None if baseline else proof.get("correct"), "at_cut": len(cut),
            "notes_at_cut": (r.get("before_page_proof") or {}).get("correct") if not baseline else None,
            "stop_ms": square.get("elapsed_ms"), "parallel": par["child_count"], "peak": par["child_request_peak"],
            "new_reads": r["reads_after_continue"], "saved_reads": len(saved),
            "rebatches": report.get("page_rebatch_retries", 0)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directories", nargs="+", type=Path, help="新版 resume_batch --profile 的输出目录")
    ap.add_argument("--baseline", action="append", type=Path, default=[],
                    help="可重复提供旧版同口径的实测目录。旧版没有结构化逐页笔记，仍需核对原图和最终交付")
    ap.add_argument("--reference-035", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.out.exists():
        ap.error("请指定新的结果文件")
    hashes = reference_files(args.reference_035)
    runs = [check(p, hashes, baseline=True) for p in args.baseline] + [check(p, hashes) for p in args.directories]
    for i, r in enumerate(runs, 1):
        print(i, r["kind"], r["kernel"], r["mode"], r["seconds"], r["correct"], r["failed"])
    passed = all(r["passed"] for r in runs)
    with args.out.open("x", encoding="utf-8") as f:
        json.dump({"passed": passed, "corpus": CORPUS, "runs": runs}, f, indent=2, ensure_ascii=False)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
