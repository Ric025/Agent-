"""只用脚本自建的本机回环，检查未知模型名、不同窗口、网关参数与图片限制的组合。

两套实际执行内核跑完整文件任务，模拟服务根据固定真值返回交接码。用于验证分批、传输、验收和原件保护，
不评估模型识字、算术或推理能力，不读取员工配置。用 --out 新目录 --rounds 3 复跑。
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from agent import capability, doctext
from fake_openai import FakeOpenAI
from realmodel import batch_reading as batch


def attached_pages(messages, receipt):
    """以真正紧贴每张图的页码为准。原工具回执可能覆盖当前多批，需分别核对位置和份数。"""
    parts = messages[-1]["content"]
    if not isinstance(parts, list):
        return []
    pages = []
    for i, part in enumerate(parts):
        if part.get("type") != "image_url":
            continue
        m = re.search(r"（第\s*(\d+)\s*页）$", parts[i - 1].get("text", "")) if i else None
        if not m:
            return []
        pages.append(int(m[1]))
    original = receipt.get("view_pages") or []
    if not pages or pages[0] not in original:
        return []
    start = original.index(pages[0])
    return pages if pages == original[start:start + len(pages)] else []


def scripted_reader(seed, *, long=False, broken=False, tiff_pages=1, context=32768, model="loopback-only"):
    with tempfile.TemporaryDirectory() as tmp:
        expected = batch.generate(tmp, seed, long=long, tiff_pages=tiff_pages)
        damaged = batch.damage_one(Path(tmp)) if broken else None
    service = FakeOpenAI("回环", model=model, vision=True, max_len=context)
    probe = service.answer

    def respond(body):
        if not body.get("stream"):
            return probe(body)
        user = "\n".join(str(m["content"]) for m in body["messages"] if m["role"] == "user")
        for reply in ("收到乙", "收到甲"):
            if reply in user:
                return 200, {"role": "assistant", "content": reply}
        child = "本组" in user
        group = [f for f in expected if f in user] if child else list(expected)
        if child:
            time.sleep(.13)
        follow, notes = {}, []
        for msg in body["messages"]:
            if msg["role"] == "assistant":
                notes.clear()
            if msg["role"] != "tool":
                continue
            try:
                data = json.JSONDecoder().raw_decode(msg["content"])[0]
            except (TypeError, ValueError):
                continue
            path = data.get("path")
            if path not in group:
                continue
            if ("逐页抄录员" in body["messages"][0]["content"] and not body.get("tools")
                    and data.get("view_pages")):
                # 脚本视觉模型只回答本批实际带图的页。服务端绝不替客户端规划下一次读取。
                refs = attached_pages(body["messages"], data)
                if not refs or len(refs) != capability.count_images(body["messages"]):
                    return 200, {"role": "assistant", "content": "?"}
                rows = ["P%d|%s" % (n, expected[path][n - 1]) for n in refs]
                return 200, {"role": "assistant", "content": "\n".join(rows)}
            if data.get("view_pages") and data.get("pages", 0) > 1:
                notes.append(Path(path).name + " " + " ".join(expected[path][n - 1] for n in data["view_pages"]))
            elif path != damaged and (Path(path).suffix in doctext.IMAGE_EXT or data.get("view_pictures")):
                notes.append(Path(path).name + " " + " ".join(expected[path]))
            follow.pop(path, None)
            if data.get("next_offset"):
                follow[path] = {"path": path, "offset": data["next_offset"]}
            elif data.get("next_path") or data.get("visual_pending"):
                follow[path] = {"path": data.get("next_path") or path}
        if follow and body.get("tools"):
            return 200, {"role": "assistant", "content": "\n".join(notes), "tool_calls": [
                {"type": "function", "id": "next-" + str(i),
                 "function": {"name": "read_file", "arguments": json.dumps(args)}}
                for i, args in enumerate(follow.values())]}
        answer = "\n".join(Path(f).name + " " + ("原图损坏，无法核实" if f == damaged else " ".join(expected[f]))
                           for f in group)
        if not child:
            answer += "\n其余 19 份均已核实。" if damaged else "\n全部读完。"
        return 200, {"role": "assistant", "content": answer}

    service.answer = respond
    return service


# 模型名称不含已知家族或容量信息。窗口只从 /models 检测，最后一组在隔离配置中解除默认封顶。
PROFILES = (
    (32768, 1, "max_completion_tokens", 262144),
    (131072, 2, "max_tokens", 262144),
    (262144, 4, "max_completion_tokens", 262144),
    (1048576, 3, "max_tokens", 262144),
    (1048576, 8, "max_completion_tokens", 0),
)


def run_profile(kernel, index, turn, seed):
    window, image_limit, token_field, ceiling = PROFILES[index]
    broken = turn % 3 == 2
    pages = (5, 3, 7)[(turn - 1) % 3]
    model = "unknown-visual-" + chr(97 + index)
    server = scripted_reader(seed, long=True, broken=broken, tiff_pages=pages, context=str(window), model=model)
    base = server.answer
    rejected, accepted = Counter(), []
    lock = threading.Lock()

    def respond(body):
        images = capability.count_images(body["messages"])
        with lock:
            for name in ("max_completion_tokens" if token_field == "max_tokens" else "max_tokens",
                         "temperature", "chat_template_kwargs", "stream_options"):
                if name in body:
                    rejected[name] += 1
                    return 400 if name != "stream_options" else 422, "Unsupported parameter: " + name
            if token_field not in body or body["model"] != model:
                return 400, "missing required parameter"
            if images > image_limit:
                rejected["images"] += 1
                return 400, "At most %d image(s) may be provided in one request." % image_limit
            if body.get("stream"):
                accepted.append((images, body[token_field]))
        return base(body)
    server.answer = respond
    try:
        report = batch.run(server.endpoint(), {"context_use_max": ceiling, "temperature": .3, "thinking": False},
                           kernel=kernel, seed=seed, timeout=150, simulated=True, parallel_required=True,
                           broken=broken, long=True, tiff_pages=pages)
    finally:
        server.close()
    caps = report.get("caps", {})
    target = min(window, ceiling or window)
    checks = {
        "kernel": report.get("kernel") == kernel,
        "visual": caps.get("vision") is True and caps.get("tools") is True,
        "context": caps.get("context") == target,
        "bounded": bool(accepted) and all(n <= image_limit and 0 < output <= target // 4 for n, output in accepted),
        "wire": any(n for n, _ in accepted) and report.get("successful_model_requests") == len(accepted),
        "negotiated": all(rejected[k] > 0 for k in ("temperature", "chat_template_kwargs", "stream_options")),
        "all_pages": len({page for r in report.get("reads", []) if r["path"].split("#")[0].endswith(".tif")
                          for page in r.get("sent_pages", [])}) == pages,
        "passed": report.get("passed") is True,
    }
    return {"kernel": kernel, "profile": index, "turn": turn, "seed": seed, "advertised": window,
            "window": caps.get("context"), "ceiling": ceiling, "max_images": image_limit, "token_field": token_field,
            "peak_images": max((n for n, _ in accepted), default=0), "rejected": dict(rejected),
            "requests": len(accepted), "tiff_pages": pages, "broken": broken,
            "peak": report.get("parallel", {}).get("child_request_peak"),
            "children": report.get("parallel", {}).get("child_count"),
            "correct": report.get("score", {}).get("correct_fields"),
            "elapsed": report.get("seconds"), "checks": checks,
            "failures": report.get("failed_checks", []), "passed": all(checks.values())}, report


def run(out, rounds=3, seed=731310):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    runs = []
    for turn in range(1, rounds + 1):
        for i in range(len(PROFILES)):
            for kernel in ("builtin", "langgraph"):
                brief, report = run_profile(kernel, i, turn, seed + 100 * turn + i)
                runs.append(brief)
                batch._dump(out / ("%02d-%d-%s.json" % (turn, i, kernel)), report)
                print(turn, i, kernel, "通过" if brief["passed"] else
                      [k for k, ok in brief["checks"].items() if not ok], brief["failures"], flush=True)
    result = {"kind": "loopback", "rounds": rounds, "runs": runs, "passed": bool(runs) and all(r["passed"] for r in runs)}
    batch._dump(out / "report.json", result)
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--rounds", type=int, default=3, choices=range(1, 21))
    ap.add_argument("--seed", type=int, default=731310)
    opts = ap.parse_args()
    raise SystemExit(0 if run(opts.out, opts.rounds, opts.seed)["passed"] else 1)
