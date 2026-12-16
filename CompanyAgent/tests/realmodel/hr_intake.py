"""隔离的行政、人事连续换批验收。仅使用内建本机模拟服务，不读配置，不接收服务地址。"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import Lock
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from agent import capability, doctext, ocr, readledger
from agent.runtime import Runtime
from fake_openai import FakeOpenAI
from realmodel import batch_reading
from realmodel.deepseek_stress import reply

PROMPT = ("请逐份核对本次交接材料的全文，包括各个工作表。按文件列出所有交接码（CODE），保留原值和顺序。"
          "每份一行，先写完整文件名和后缀，再写交接码。没读完请标明缺口。")
EXTS = ("docx", "xlsx", "txt", "csv", "md")
TITLES = ("入职登记", "培训台账", "行政通知", "工位清单", "领用记录")
MARKER = re.compile(r"CODE\s+\d\d\s+(\d{6})(?!\d)")
PROFILES = {"default": EXTS, "word": ("docx",), "excel": ("xlsx",), "pdf": ("pdf",),
            "mixed": ("docx", "xlsx", "pdf", "docx", "xlsx")}


def generate(root, turn, profile="default", pdf_pages=4):
    import docx
    import openpyxl
    folder = root / f"合成批次{turn:02}"
    folder.mkdir()
    expected = {}
    types = PROFILES[profile]
    for i in range(20):
        ext = types[i % len(types)]
        title = "培训凭证" if ext == "pdf" else TITLES[EXTS.index(ext)]
        file = folder / f"{i + 1:02}-{title}.{ext}"
        values = [f"{turn}{i + 1:02}{n:03}" for n in range(1, 5)]
        labels = [f"CODE {n:02} {v}" for n, v in enumerate(values, 1)]
        if file.suffix == ".docx":
            d = docx.Document()
            d.sections[0].header.paragraphs[0].text = labels[0]
            d.add_paragraph("人力资源部 " + labels[1])
            d.add_table(1, 1).cell(0, 0).add_table(1, 1).cell(0, 0).text = labels[2]
            d.sections[0].footer.paragraphs[0].text = labels[3]
            d.save(file)
        elif file.suffix == ".xlsx":
            wb = openpyxl.Workbook(write_only=True)
            records = wb.create_sheet("签到记录")
            records.append(["模拟工号", "批次备注"])
            records.append(["TEST-01", labels[0]])
            for n in range(2, 400):
                records.append([f"TEST-{n:03}", "已登记" if n != 199 else labels[1]])
            records.append(["TEST-400", None, labels[2]])
            wb.create_sheet("补充页").append(["登记依据", labels[3]])
            wb.save(file)
            wb.close()
        elif file.suffix == ".pdf":
            from test_kb import make_pdf
            pages = [[f"Training register  |  synthetic file {i+1:02d}  |  page {k+1:03d} of {pdf_pages}",
                      "Check the full text before listing the handover codes."] for k in range(pdf_pages)]
            for at, text in zip((0, pdf_pages//2-1, pdf_pages//2, pdf_pages-1), labels):
                pages[at].append(text)
            make_pdf(file, pages)
        else:
            pad = "人事与行政合成材料，登记事项已核对。\n" * (260 if file.suffix == ".txt" else 2)
            file.write_text(("\n" + pad).join(labels), encoding="utf-8")
        expected[file.relative_to(root).as_posix()] = values
    return expected


def fingerprint(root):
    return {p.relative_to(root).as_posix(): (sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


class Reader:
    """只从实际送达的工具消息里摘录。回环服务不知道标准答案，不分配子任务。"""
    def __init__(self, svc):
        self.default = svc.answer
        self.lock = Lock()
        self.chunks = defaultdict(dict)
        self.peak = self.active = 0
        self.recalled = set()

    def __call__(self, body):
        if not body.get("stream"):
            return self.default(body)
        messages = body["messages"]
        user = "\n".join(str(m["content"]) for m in messages if m["role"] == "user")
        child = "本组" in user
        current, more, reports = defaultdict(dict), {}, []
        for m in messages:
            if m["role"] != "tool":
                continue
            try:
                data = json.JSONDecoder().raw_decode(m["content"])[0]
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if "reports" in data:
                reports = [x.get("report", "") for x in data["reports"]]
            name = data.get("path")
            if not name or name not in user or not child:
                continue
            offset, chunk = int(data.get("offset", 0)), data.get("text") or ""
            current[name][offset] = chunk
            with self.lock:
                self.chunks[name][offset] = chunk
            more.pop(name, None)
            if data.get("next_offset"):
                more[name] = {"path": name, "offset": data["next_offset"]}
        if not child:
            return reply("\n".join(reports) + "\n全部读完。")
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.06)
        with self.lock:
            self.active -= 1
        if more and body.get("tools"):
            return reply(calls=[(f"next-{i}", "read_file", args) for i, args in enumerate(more.values())])
        notes = {json.loads(n): v.split(",") for n, v in re.findall(
            r'^("[^"\n]+") 正文原值 ([\d,]+)$', user, re.M)}
        names = list(dict.fromkeys([*current, *notes]))
        with self.lock:
            self.recalled.update(notes)
        # 只根据本次请求里的原文或明确提供的抄录记录答题，不能查看旁路留存的 chunks。
        lines = []
        for name in names:
            raw = "".join(s for _, s in sorted(current[name].items()))
            lines.append(Path(name).name + " " + " ".join(notes.get(name, MARKER.findall(raw))))
        return reply("\n".join(lines))


def delivered(chunks, source):
    pos = 0
    for offset, text in sorted(chunks.items()):
        if offset != pos or not text or source[offset:offset + len(text)] != text:
            return False
        pos += len(text)
    return pos == len(source)


def audit(store, sid, cut, root, expected, reader, before, ocr_calls, pdf_pages=4):
    events = store.events(sid, since=cut)
    start = next(e["seq"] for e in events if e["type"] == "user_message")
    committed = readledger.children(store, sid, start, store.last_seq())
    sub_events = [e for key, seq in committed.items() for e in store.events(key, since=start) if e["seq"] <= seq]
    finals = [e["payload"]["content"] for e in events
              if e["type"] == "assistant_message" and not e["payload"].get("tool_calls")]
    groups = [g for e in events for g in e["payload"].get("auto_groups", [])]
    sources = {k: doctext.read(root / k, recognize=False).text for k in expected}
    good = sum(delivered(reader.chunks[k], text) and MARKER.findall(text) == expected[k]
               for k, text in sources.items())
    # 不能只和解析器自己的输出比。逐页、逐行验证服务实际收到了样本里所有位置。
    positions = []
    for name in expected:
        body = "".join(value for _, value in sorted(reader.chunks[name].items()))
        if name.endswith(".pdf"):
            entries = re.findall(r"synthetic file (\d+)  \|  page (\d+) of (\d+)", body)
            positions.append(entries == [(Path(name).name[:2], f"{n:03}", str(pdf_pages))
                                         for n in range(1, pdf_pages + 1)])
        elif name.endswith(".xlsx"):
            positions.append(re.findall(r"TEST-(\d+)", body) == ["01"] + [f"{n:03}" for n in range(2, 401)]
                             and "补充页" in body and "签到记录" in body)
        elif name.endswith(".docx"):
            positions.append("〔页眉〕" in body and "〔页脚〕" in body and MARKER.findall(body) == expected[name])
    answer = finals[-1] if finals else ""
    rows = answer.splitlines()
    correct = sum(rows.count(Path(k).name + " " + " ".join(vs)) == 1 for k, vs in expected.items())
    checks = {
        "completed": store.session(sid)["status"] == "done",
        "partition": len(committed) == len(groups) > 1 and
                     sorted(k for group in groups for k in group) == sorted(expected),
        "concurrent": reader.peak > 1,
        "all_text": good == len(expected),
        "all_positions": all(positions),
        "all_values": correct == len(expected) and len(re.findall(r"\b\d{6}\b", answer)) == 4 * len(expected),
        "all_sources_unchanged": before == fingerprint(root),
        "only_reads": all(e["payload"]["tool"] == "read_file" and e["payload"]["ok"]
                          for e in sub_events if e["type"] == "tool_result") and
                      all(e["payload"]["tool"] == "spawn_agent" for e in events if e["type"] == "tool_result"),
        "no_ocr": not ocr_calls and "OCR" not in answer.upper(),
        "no_intervention": not any(e["type"] in ("question", "approval_requested", "error")
                                   for e in events + sub_events),
    }
    return dict(files=len(expected), full_deliveries=good, exact_rows=correct, fields=correct * 4,
                chars=sum(map(len, sources.values())), groups=len(groups), peak=reader.peak,
                summaries=sum(e["type"] == "summary" for e in events + sub_events),
                recalls=len(reader.recalled.intersection(expected)), ocr_calls=ocr_calls,
                checks=checks, passed=all(checks.values()))


def run(kernel, mode, window, rounds, profile="default", pdf_pages=4):
    with tempfile.TemporaryDirectory() as d, ExitStack() as cleanup:
        tmp = Path(d)
        root = tmp / "只读验收"
        root.mkdir()
        svc = FakeOpenAI("仅限回环", model="synthetic-office", max_len=window, vision=True)
        cleanup.callback(svc.close)
        ep = svc.endpoint(kind="vllm")
        batch_reading.check_simulated(ep, True)
        cfg = batch_reading.isolated_config(tmp / "app", ep, {"timeout": 30, "retries": 0}, kernel)
        cleanup.enter_context(patch.object(capability.Capabilities, "start"))
        engine = cleanup.enter_context(patch.object(ocr, "recognize", wraps=ocr.recognize))
        rt = Runtime(cfg)
        cleanup.callback(rt.shutdown)
        rt.caps.probe_all()
        ws = rt.store.add_workspace(root.name, str(root))
        sid = rt.store.add_session(ws["id"], mode=mode)["id"]
        reader = Reader(svc)
        svc.answer = reader
        cases = []
        for turn in range(1, rounds + 1):
            reader.peak = 0
            names = generate(root, turn, profile, pdf_pages)
            before = fingerprint(root)
            cut = rt.store.last_seq()
            rt.send_message(sid, PROMPT, files=list(names))
            idle = rt.wait_idle(sid, 80)
            if not idle:
                raise TimeoutError("本轮任务未按时结束")
            result = audit(rt.store, sid, cut, root, names, reader, before, engine.call_count, pdf_pages)
            result.update(mode=mode, kernel=kernel, window=window, turn=turn, profile=profile,
                          pdf_pages=sum(pdf_pages for k in names if k.endswith(".pdf")),
                          reading_segments=sum(len(reader.chunks[k]) for k in names))
            cases.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if not result["checks"]["completed"]:
                break
        return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--kernel", choices=("builtin", "langgraph", "both"), default="both")
    parser.add_argument("--mode", choices=("cariai", "hspace", "both"), default="both")
    parser.add_argument("--windows", type=int, nargs="+", default=[16384, 32768, 1048576])
    parser.add_argument("--rounds", type=int, choices=range(1, 10), default=3)
    parser.add_argument("--profile", choices=tuple(PROFILES), default="default", help="每批 20 份，mixed 含 8 份 Word、8 本 Excel 和 4 份 PDF")
    parser.add_argument("--pdf-pages", type=int, default=4, help="每份可搜索 PDF 的页数，4 到 128")
    args = parser.parse_args()
    if not 4 <= args.pdf_pages <= 128:
        parser.error("每份 PDF 页数应在 4 到 128 之间")
    if args.out.exists():
        parser.error("输出文件已经存在，请使用新路径")
    if any(n < 8192 for n in args.windows):
        parser.error("窗口至少为 8192")
    kernels = ("builtin", "langgraph") if args.kernel == "both" else [args.kernel]
    modes = ("cariai", "hspace") if args.mode == "both" else [args.mode]
    with patch.dict(os.environ, {"COMPANYAGENT_SITE": "", "NO_PROXY": "localhost,127.0.0.1,::1"}):
        cases = [case for kernel in kernels for mode in modes for window in args.windows
                 for case in run(kernel, mode, window, args.rounds, args.profile, args.pdf_pages)]
    passed = all(c["passed"] for c in cases)
    args.out.parent.mkdir(exist_ok=True, parents=True)
    args.out.write_text(json.dumps({"kind": "loopback", "passed": passed, "cases": cases},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
