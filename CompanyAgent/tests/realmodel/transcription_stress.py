"""用本机脚本模型模拟扫描材料末次汇总漏页。只检查客户端能否找回已记录的值，不评价模型识字能力。"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from realmodel import adaptive_stress, batch_reading as batch, resume_batch


class DroppedPages:
    """逐页模拟视觉回答，第一次交卷只写末页。重试时只使用当次带回的逐页笔记和仍有图片的末页。"""

    def __init__(self, service, name, values):
        self.service = service
        self.name, self.label = name, Path(name).name
        self.values = values
        self.positions = {v: i + 1 for i, v in enumerate(values)}
        self.summaries = self.drafts = self.restored = 0

    def __call__(self, request):
        code, reply = self.service(request)
        if code != 200:
            return code, reply
        messages = request["messages"]
        if "逐页抄录员" in str(messages[0].get("content")):
            # 模拟末批有一项模糊，进入常规汇总路径后再注入漏页。两种路径都需要独立验收。
            if reply.get("content", "").endswith("|" + self.values[-1]):
                return 200, dict(reply, content="?")
            return code, reply
        user = "\n".join(str(m["content"]) for m in messages if m["role"] == "user")
        if self.name not in user:
            return code, reply
        if not request.get("stream") or (len(messages) == 2 and not request.get("tools")):
            self.summaries += 1
            return 200, {"role": "assistant", "content": "摘要仅剩第 1 个编号，之前的数字已省略。"}
        if "本组" not in user:
            return code, reply
        lines = reply.get("content", "").splitlines()
        if reply.get("tool_calls"):
            for i, line in enumerate(lines):
                if line.startswith(self.label):
                    nums = [n for n in re.findall(r"\d{6}", line) if n in self.positions]
                    lines[i] = self.label + " " + "，".join(
                        f"第{self.positions[n]}页，CODE {self.positions[n]:02d} = {n}" for n in nums)
        else:
            self.drafts += 1
            current = messages[-1]
            memo = current["content"] if current["role"] == "user" else None
            row = next((line for line in memo.splitlines() if self.name in line and "逐页笔记" in line), ""
                       ) if isinstance(memo, str) else ""
            numbers = re.findall(r"\d{6}", row)
            has_image = any(isinstance(m.get("content"), list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"]) for m in messages)
            self.restored += int(numbers == self.values[:-1] and has_image)
            result = [] if self.drafts == 1 else numbers
            if has_image:
                result.append(self.values[-1])
            lines = [self.label + " " + " ".join(result) if line.startswith(self.label) else line for line in lines]
        return code, dict(reply, content="\n".join(lines))


def exercise(out, kernel, seed, pages, cut, window):
    with tempfile.TemporaryDirectory() as tmp:
        expected = batch.generate(tmp, seed, long=True, tiff_pages=pages)
    scan = next(name for name in expected if name.endswith(".tif"))
    service = adaptive_stress.scripted_reader(seed, long=True, broken=True, tiff_pages=pages, context=window)
    dropped = DroppedPages(service.answer, scan, expected[scan])
    service.answer = dropped
    try:
        report = resume_batch.run(service.endpoint(), {}, kernel, seed, out, timeout=420, simulated=True,
                                  parallel_required=True, cut_stream=True, cut_after_reads=cut,
                                  long=True, broken=True, tiff_pages=pages)
    finally:
        service.close()
    recovery = report.get("recovery", {})
    checks = {
        "read_and_restart": report["passed"],
        "first_draft_rejected": dropped.drafts == 2 and report.get("recorded_value_retries") == 1,
        "complete_notes": dropped.restored == 2,
        "no_repeat": recovery.get("overlap", {}).get("actions") == 0,
        "no_false_claim": not report.get("incomplete_claims") and not report.get("final_false_completion"),
        "fifo": bool(recovery.get("queue_ok")),
        "originals": bool(report.get("originals_unchanged")),
    }
    return {"kernel": kernel, "seed": seed, "window": window, "pages": pages, "cut": cut,
            "summaries": dropped.summaries, "drafts": dropped.drafts, "restored": dropped.restored,
            "checks": checks, "passed": all(checks.values()), "seconds": report["seconds"],
            "correct": report["score"]["correct_fields"], "readable": report["score"]["readable_fields"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--kernel", default="both", choices=["builtin", "langgraph", "both"])
    parser.add_argument("--seed", type=int, default=26121556)
    parser.add_argument("--pages", type=int, default=128, choices=range(32, 129), metavar="32..128")
    parser.add_argument("--cut", type=int)
    parser.add_argument("--window", type=int, default=16384)
    parser.add_argument("--rounds", type=int, default=1, choices=range(1, 11))
    args = parser.parse_args()
    cut = args.cut if args.cut is not None else args.pages * 3 // 4 - 1
    if not 0 < cut < args.pages or args.window < 8192:
        parser.error("断点应大于 0 且小于页数，模拟上下文至少为 8192。")
    if args.out.exists():
        parser.error("请使用新的输出目录。")
    args.out.mkdir(parents=True)
    kernels = ("builtin", "langgraph") if args.kernel == "both" else (args.kernel,)
    runs = []
    for i in range(args.rounds):
        for kernel in kernels:
            trial = exercise(args.out / ("%s-%d" % (kernel, i + 1)), kernel, args.seed + i,
                             args.pages, cut, args.window)
            print(kernel, trial["correct"], "/", trial["readable"],
                  [k for k, ok in trial["checks"].items() if not ok], flush=True)
            runs.append(trial)
            batch._dump(args.out / "report.json", {"kind": "loopback", "runs": runs,
                        "passed": len(runs) == args.rounds * len(kernels) and all(r["passed"] for r in runs)})
    return 0 if all(r["passed"] for r in runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
