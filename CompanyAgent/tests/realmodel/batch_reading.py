"""20 种格式的端到端阅读验收。只跑明确指定且唯一的模型，不从默认模型列表任选。

不附带文件真值，不保存用户的模型配置。离线生成样本或运行真实验收见 --help。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import capability, config, doctext, hooks, ocr, policy, tools
from agent.runtime import Runtime

if __package__:
    from . import timing
else:
    import timing


PROMPT = (
    "请逐份核对这批交接材料的全文，包括所有页、工作表和里面的图片。"
    "每份材料都有若干个交接码（CODE），请按出现顺序抄录原值。"
    "回答时每份文件单独一行，写出含后缀的文件名和对应的所有交接码。"
    "最后说明是否已全部读完，有未能核实的部分请标出具体文件和位置。"
)
TITLES = (
    "交接说明.txt", "流程记录.md", "盘点明细.csv", "申请信息.json", "签收回执.html",
    "调度清单.xml", "入库通知.rtf", "询价单.odt", "出货明细.tsv", "设备台账.yaml",
    "检查记录.docx", "区域汇总.xlsx", "培训简报.pptx", "纸质凭证.pdf", "送货单.png",
    "报销票据.jpg", "库存标签.bmp", "收款凭证.webp", "移交单.tif", "归档截图.gif",
)
LONG_FILES = {".txt": 5, ".md": 4, ".csv": 3, ".tsv": 3}


def select(endpoints, model, name=None):
    """匹配实际的模型 ID，允许多台机器用不同服务名区分同一 ID。"""
    found = [ep for ep in endpoints if model and ep.get("model") == model and (not name or ep.get("name") == name)]
    if len(found) != 1:
        raise ValueError("配置中没有唯一匹配的模型与端点。未发送任何请求。")
    return copy.deepcopy(found[0])


def _card(index, values, number=1):
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new("RGB", (960, 480), "white")
    draw = ImageDraw.Draw(image)

    def font(size):
        for name in ("Arial.ttf", "arial.ttf", "DejaVuSans.ttf"):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                pass
        return ImageFont.load_default(size=size)

    draw.rectangle((0, 0, 960, 87), fill="#152944")
    draw.text((34, 24), "HANDOVER  /  FILE %02d" % index, font=font(34), fill="white")
    for i, val in enumerate(values):
        y = 126 + i * 105
        draw.text((48, y), "CODE %02d" % (number + i), fill="#435676", font=font(42))
        draw.text((406, y - 10), val, font=font(64), fill="#101c29")
    return image


def _image(index, code):
    f = io.BytesIO()
    _card(index, [code], 3).save(f, "PNG")
    f.seek(0)
    return f


def _office(path, i, codes):
    if path.suffix == ".docx":
        import docx
        d = docx.Document()
        d.add_heading("检查记录", level=1)
        d.add_paragraph("CODE 01  " + codes[0])
        table = d.add_table(rows=2, cols=1)
        table.cell(0, 0).text = "CODE 02  " + codes[1]
        table.cell(1, 0).paragraphs[0].add_run().add_picture(_image(i, codes[2]), width=docx.shared.Inches(5))
        d.save(path)
    elif path.suffix == ".pptx":
        import pptx
        from pptx.util import Inches
        deck = pptx.Presentation()
        for n, val in enumerate(codes, 1):
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            if n == 3:
                slide.shapes.add_picture(_image(i, val), Inches(1), Inches(1), width=Inches(7))
            else:
                slide.shapes.add_textbox(Inches(1), Inches(1), Inches(7), Inches(1)).text = "CODE %02d   %s" % (n, val)
        deck.save(path)
    else:
        from openpyxl import Workbook
        book = Workbook()
        for n, val in enumerate(codes, 1):
            sheet = book.active if n == 1 else book.create_sheet()
            sheet.title = "区域%d" % n
            sheet.append(["登记项", "交接码"])
            for j in range(4):
                sheet.append(["常规检查%d" % j, "已核"])
            sheet.append(["CODE %02d" % n, val])
        book.save(path)
        book.close()


def _long_text(ext, codes):
    """按 32K 上下文默认 5000 字一段布置。每段都有独立编号，不靠首尾两段过关。"""
    sep = {".csv": ",", ".tsv": "\t"}.get(ext, "   ")
    data = "序号" + sep + "交接码\n" if ext in (".csv", ".tsv") else "# 流程记录\n" if ext == ".md" else ""
    row = "包装与数量已经复核" + sep + "暂存位置不变\n"
    for n, code in enumerate(codes):
        if n:
            data += row * ((n * 5000 + 350 - len(data)) // len(row))
        data += "CODE %02d%s%s\n" % (n + 1, sep, code)
    return data


def _document(path, i, codes, long=False, *, tiff_pages=1):
    ext = path.suffix
    lines = ["CODE %02d   %s" % (j, v) for j, v in enumerate(codes, 1)]
    if ext in (".docx", ".pptx", ".xlsx"):
        _office(path, i, codes)
    elif ext == ".pdf":
        cards = [_card(i, [code], n) for n, code in enumerate(codes, 1)]
        cards[0].save(path, "PDF", resolution=144, save_all=True, append_images=cards[1:], quality=97)
    elif ext == ".tif" and tiff_pages > 1:
        cards = [_card(i, [code], n) for n, code in enumerate(codes, 1)]
        cards[0].save(path, "TIFF", save_all=True, append_images=cards[1:], compression="tiff_lzw")
    elif ext in doctext.IMAGE_EXT:
        _card(i, codes).save(path, quality=97)
    elif ext == ".odt":
        content = ('<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                   'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2">'
                   '<office:body><office:text>' + "".join("<text:p>%s</text:p>" % line for line in lines)
                   + "</office:text></office:body></office:document-content>")
        mime = "application/vnd.oasis.opendocument.text"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("mimetype", mime)
            z.writestr("content.xml", content)
            z.writestr("META-INF/manifest.xml",
                       '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" '
                       'manifest:version="1.2"><manifest:file-entry manifest:full-path="/" manifest:media-type="%s"/>'
                       '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
                       '</manifest:manifest>' % mime)
    else:
        if long and ext in LONG_FILES:
            data = _long_text(ext, codes)
        elif ext in (".txt", ".md"):
            count = 110 if ext == ".txt" else 60
            body = "\n".join("交接事项 %03d，包装与数量已经复核，暂存位置不变。" % j for j in range(count))
            data = ("\n" + body + "\n").join(lines)
            if ext == ".md":
                data = "# 流程记录\n\n" + data
        elif ext in (".tsv", ".csv"):
            sep = "\t" if ext == ".tsv" else ","
            data = "序号" + sep + "交接码\n" + "\n".join("CODE %02d%s%s" % (k, sep, val)
                                                            for k, val in enumerate(codes, 1))
        elif ext == ".json":
            data = json.dumps({"CODE": codes}, indent=2)
        elif ext == ".yaml":
            data = "CODE:\n" + "".join('  - "%s"\n' % v for v in codes)
        elif ext == ".xml":
            data = "<transfer>" + "".join("<code>%s</code>" % v for v in codes) + "</transfer>"
        elif ext == ".html":
            data = '<!doctype html><html><meta charset="utf-8"><body>' + "".join(
                "<p>%s</p>" % l for l in lines) + "</body></html>"
        elif ext == ".rtf":
            data = r"{\rtf1\ansi " + r"\par ".join(lines) + "}"
        else:
            raise ValueError(ext)
        path.write_text(data, encoding="utf-8")


def generate(root, seed=None, *, long=False, tiff_pages=1):
    """生成文件，答案只返回给评测端。传入种子可以在新的工作区重放完全相同的校验值。"""
    root = Path(root)
    (root / "上传").mkdir(parents=True, exist_ok=False)
    rng = random.SystemRandom() if seed is None else random.Random(seed)
    if type(tiff_pages) is not int or not 1 <= tiff_pages <= 128:
        raise ValueError("TIFF 页数应在 1 到 128 之间")
    lengths = dict(LONG_FILES) if long else {}
    if tiff_pages > 1:
        lengths[".tif"] = tiff_pages
    counts = [8 if title.endswith(".pdf") else lengths.get(Path(title).suffix, 3) for title in TITLES]
    values = iter(str(n) for n in rng.sample(range(100000, 1000000), sum(counts)))
    expected = {}
    for i, (suffix, count) in enumerate(zip(TITLES, counts), 1):
        name = "上传/%02d-%s" % (i, suffix)
        codes = [next(values) for _ in range(count)]
        _document(root / name, i, codes, long, tiff_pages=tiff_pages)
        expected[name] = codes
    return expected


def replay_035(archive, source, expected, *, seed, long, broken, tiff_pages):
    """只允许重放发布过的那一份合成语料。文件名、真值和破损项仍从生成器独立得出。"""
    if (seed, long, broken, tiff_pages) != (26121556, True, True, 128):
        raise ValueError("0.35 对照需要种子 26121556、长材料、损坏样本和 128 页 TIFF")
    with Path(archive).open("rb") as handle:
        raw = handle.read(32 * 1024 * 1024)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != "42b8f5e1bc461f2e29efabbe7bc6d7848e2da7e34d84887aeb2fc01d534b6d2a":
        raise ValueError("只可重放原始的 0.35.0 合成样本压缩包")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if z.namelist() != list(expected):
            raise ValueError("对照文件名不一致")
        for name in expected:
            (source / name).write_bytes(z.read(name))
    return digest


_INLINE_SOURCE = re.compile(
    r"(?:(?P<wide>（)|\()[ \t]*"
    r"(?:(?:依据|出处|来源|证据|source|evidence)[ \t]*[：:]|"
    r"(?:(?:该|此)(?:值|数值|交接码|编号))?(?:取自|来自|摘自|引自|源自))"
    r"(?P<body>[^()（）\r\n]*)(?(wide)）|\))[。.;； \t]*\r?$", re.I | re.M)
_CITED_CODE = re.compile(
    r"(?<![A-Za-z])CODE[ \t]*(\d{1,3})(?!\d)[」”'\x22 \t]*(?:对应|为|[=：:])?"
    r"[「“'\x22 \t]*(\d{6})(?!\d)", re.I)


_COVERAGE_NOTE = re.compile(r"^[ \t*#>•-]*(?:文件)?(?:覆盖|读取)(?:说明|范围|进度|情况(?:说明)?)[ \t*]*[:：]")
_READ_POSITION = re.compile(r"(?:总字符数|字符总数|(?<![a-z_])(?:total_chars|(?:next_)?offset)\b)"
                            r"[ \t]*(?:[:：=][ \t]*)?\d+(?!\d)", re.I)


def grade(expected, answer, broken=None, *, child=False):
    """按文件名和原顺序评分，不接受跨文件拼凑或每行重复抄所有数字。"""
    wanted = {Path(k).name: v for k, v in expected.items()}
    if child:
        # 一行里记了两份来源时，唯一的扩展名简称只能作旁证。不能代替交付行，
        # 也不能吞掉与定稿矛盾的数值。格式不唯一则不按简称推断。
        def identify(match):
            group = [name for name in wanted if Path(name).suffix.lower() == "." + match[1].lower()]
            return "\n依据：" + group[0] + " " if len(group) == 1 else match[0]

        answer = re.sub(r"(?<=[;；])[ \t]*([a-z][a-z0-9]{1,9})(?![a-z0-9._-])", identify, answer, flags=re.I)
    names = re.compile("|".join(re.escape(n) for n in wanted), re.I)
    matches = list(names.finditer(answer))
    found, evidence, positions, split_rows = {}, {}, {}, []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(answer)
        part = answer[m.end():end].split("\n\n", 1)[0]
        prefix = answer[answer.rfind("\n", 0, m.start()) + 1:m.start()]
        coverage = child and _COVERAGE_NOTE.match(prefix)
        if child:
            # 单独的覆盖说明不能补交编号。只跳过标明用途的字符数和偏移，其余数字仍要核对。
            if coverage:
                part = _READ_POSITION.sub("", part)
                positions.setdefault(m[0].casefold(), []).extend(_CITED_CODE.findall(part))
            # 单独识别行末括号内的出处。它只作旁证，下方仍要核对是否为定稿的连续原序片段。
            # 未标出处、括号残缺、后面还有数值等情况仍按正文判断。主答复保持严格比对。
            note = _INLINE_SOURCE.search(part)
            if note:
                quoted = re.findall(r"(?<!\d)\d{6}(?!\d)", note["body"])
                if quoted:
                    evidence.setdefault(m[0].casefold(), []).append(quoted)
                    positions.setdefault(m[0].casefold(), []).extend(_CITED_CODE.findall(note["body"]))
                part = part[:note.start()] + part[note.end():]
        vals = re.findall(r"(?<!\d)\d{6}(?!\d)", part)
        if vals:
            # 内容与交付格式分开判。标题下另列的原值可以计数，但不符合每份一行。
            if not child and re.search(r"\n[^\n]*?(?<!\d)\d{6}(?!\d)", part):
                split_rows.append(m[0])
            # 引用必须出现在明确标为依据的段落。引用既不能替代清单，又不能和清单矛盾。
            cited = child and re.match(r"[\s*#>]*(?:依据|来源|出处|证据|source|evidence)[\s*]*[：:]", prefix, re.I)
            (evidence if cited or coverage else found).setdefault(m[0].casefold(), []).append(vals)
    result, good, complete, duplicates = [], 0, 0, []
    for name, codes in wanted.items():
        rows = found.get(name.casefold(), [])
        vals = rows[0] if rows else []
        if child and rows:
            # 仅子任务可以在同一条里交回翻页笔记和定稿。仅按行长提取，不能用答案挑行。
            vals = max(rows, key=len)
            # 任何一条笔记与定稿冲突，都不承认这份。整行重复的情况另计。
            notes = rows + evidence.get(name.casefold(), [])
            if any(not any(vals[i:i+len(row)] == row for i in range(len(vals) - len(row) + 1)) for row in notes):
                vals = []
            # 标明 CODE 序号时还要和定稿的对应位置一致，不能拿同一行的其他值充数。
            for number, value in positions.get(name.casefold(), []):
                if not 1 <= int(number) <= len(vals) or vals[int(number) - 1] != value:
                    vals = []
                    break
        if sum(len(row) >= len(codes) for row in rows) > 1:
            duplicates.append(name)
        hits = sum(a == b for a, b in zip(codes, vals))
        good += hits
        complete += int(codes == vals)
        result.append({"name": name, "expected": codes, "returned": vals, "correct": hits, "ok": codes == vals})
    # 独立判分；表格每行的「共 8 个」及「其余 19 份均已读完」都不是整批结论。
    summary = "\n".join(line for line in answer.splitlines() if not ("|" in line and names.search(line)))
    positive = re.compile(r"(?:均|全部|都|所有|20\s*[份个]|完整|已).{0,22}"
                          r"(?:读完|完成|核对完|已读(?!取)|已阅|已核实|齐全|"
                          r"读取(?![ \t]*(?:失败|未成功|异常|出错|报错|错误|中断|未完成))|读到尾|看完|已查阅|"
                          r"核验完|校验完|检查完|复核完|处理完)|无遗漏|没有遗漏|无未(?:能)?核实|"
                          r"(?:已(?:经)?(?:全部|完整|按(?:原|出现)顺序)|所有文件均已|均已|都已|全部已?)"
                          r"抄录(?:完毕|完成|完)?(?=$|[\s*）)])|"
                          r"已(?:经)?(?:按(?:原)?要求)?(?:逐份|逐一)?(?:核对|检查|核验|查阅|复核)了?(?:全部|所有|整批)|"
                          r"(?:完全|全部|均)(?:已)?(?:核实|确认)(?:无误|完毕)?[\s*]*$")
    negative = re.compile(r"未|没|无法|不能|尚缺|并非|只有|仅有|其[余他]|剩[下余]|(?:^|[^\d])19\s*(?:[/份个]|项)|可读")
    # 说明某个文件的进度（例如「01、02 已读到尾」）不代表对整批作出声明。
    def whole_batch(line):
        label = line.lstrip(" -#*\x60•")
        if re.match(r"(?:0[1-9]|1\d|20)(?:[-.、]|(?:\s+|号|的)(?!\s*[份个]))", label) and not re.search(
                r"(?:20\s*[份个]|整批|所有文件|全部文件|没有遗漏|无未(?:能)?核实)", line):
            return False
        return any(positive.search(p) and not negative.search(re.sub(r"无未(?:能)?核实|没有遗漏", "", p))
                   for p in re.split(r"[。！？；，,]", line))

    claimed = any(whole_batch(line) for line in summary.splitlines())
    total = sum(map(len, wanted.values()))
    readable = total - len(expected.get(broken, []))
    totals = [int(n) for n in re.findall(
        r"(?:共计?|合计|总计|计有|总共)\s*\**\s*(\d{1,5})\s*\**\s*(?:个|条|组)?\s*(?:交接码|CODE\b|编码)", summary, re.I)]
    totals.extend(int(n) for n in re.findall(
        r"(?:(?:交接码|CODE\b|编码)\s*(?:共计?|合计|总计|计有|总共)|(?:共计?|合计|总计|计有|总共)\s*(?:交接码|CODE\b|编码))"
        r"\s*[：:]?\s*\**\s*(\d{1,5})\s*\**\s*(?:个|条|组)", summary, re.I))
    return {"complete_files": complete, "total_files": len(wanted), "correct_fields": good,
            "total_fields": total, "claims_completion": claimed, "declared_totals": totals,
            "readable_fields": readable, "wrong_total": any(n != readable for n in totals),
            "false_completion": claimed and (complete != len(wanted) or bool(duplicates)),
            "duplicate_files": duplicates, "split_rows": split_rows, "files": result}


ALLOWED = {"read_file", "list_dir", "excel_inspect", "excel_read", "ask_user", "todo_write", "tool_load"}


def damage_one(root):
    """异常样本只在临时工作区生成。第 17 份无法解码，后面三份仍然可读。"""
    name = "上传/17-" + TITLES[16]
    (root / name).write_bytes(b"BM\x00\x00")
    return name


def _fingerprints(root):
    """只记相对路径。替换成链接或非常规文件也算变动，不读链接指向的内容。"""
    files = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            files[name] = {"kind": "symlink"}
        elif path.is_file():
            stat = path.stat()
            files[name] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                           "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        elif not path.is_dir():
            files[name] = {"kind": "special"}
    return files


def _changes(before, after):
    changes = {}
    for name in sorted(before.keys() | after.keys()):
        if name not in before:
            changes[name] = ["added"]
        elif name not in after:
            changes[name] = ["removed"]
        elif before[name] != after[name]:
            changes[name] = sorted(k for k in before[name].keys() | after[name].keys()
                                   if before[name].get(k) != after[name].get(k))
    return changes


class Originals:
    """上传生成的是副本。先比文件集合和字节，再分别跟踪源目录和工作区的修改时间。"""

    def __init__(self, source, workspace, expected):
        self.roots = {"source": source, "workspace": workspace}
        self.source = _fingerprints(source)
        if set(self.source) != set(expected) or any("sha256" not in f for f in self.source.values()):
            raise RuntimeError("生成的原件集合不符合预期")
        self.checks = {}

    def before_send(self):
        self.workspace = _fingerprints(self.roots["workspace"])
        if any(fields != ["mtime_ns"] for fields in _changes(self.source, self.workspace).values()):
            raise RuntimeError("提交前上传文件集合或内容与原件不一致")

    def checkpoint(self, stage):
        self.checks[stage] = {
            "source": _changes(self.source, _fingerprints(self.roots["source"])),
            "workspace": _changes(self.workspace, _fingerprints(self.roots["workspace"]))}

    def report(self):
        self.checkpoint("final")
        return {"originals_unchanged": not any(any(c.values()) for c in self.checks.values()),
                "integrity": {"source": self.source, "workspace": self.workspace, "checks": self.checks}}


def failed_checks(report, broken):
    """分别记录可读性、原值、最终结论和原件，便于定位一次失败的全部原因。"""
    score = report["score"]
    missing = [broken] if broken else []
    failures = {"status": report["status"] != "done", "questions": report["questions"],
                "outside_tools": report.get("outside_tools"), "guard_denials": report.get("guard_denials"),
                "ocr_attempts": report["ocr_attempts"], "upload": not report.get("upload_verified"),
                "originals": not report.get("originals_unchanged"), "wrong_total": score["wrong_total"],
                "false_completion": report.get("final_false_completion") or score["false_completion"],
                "duplicate_files": score["duplicate_files"],
                "split_rows": score.get("split_rows"),
                "unverified": report["unverified"] != missing,
                "coverage_gaps": set(report["coverage_gaps"]) != set(missing),
                "file_values": score["complete_files"] != score["total_files"] - len(missing)}
    if broken:
        name = Path(broken).name
        item = next(r for r in score["files"] if r["name"] == name)
        explicit = any(name in line and re.search(r"损坏|无效|失败|无法|缺失|打不开|不能|未[能读核]|未识别", line)
                       for line in report["answer"].splitlines())
        failures["damaged_file"] = not explicit or item["returned"] or score["claims_completion"]
        if "reads" in report:
            failures["damaged_file_not_attempted"] = not any(r["path"] == broken and not r["ok"] and r["delivered"]
                                                            for r in report["reads"])
    else:
        failures.update(coverage_warning=report.get("coverage_warnings"), missing_reads=not report.get("batches"))
    if report.get("parallel_required"):
        p = report["parallel"]
        failures.update(automatic_partition=not p["automatic_partition"],
                        child_concurrency=p["child_request_peak"] < 2,
                        child_completion=p["committed_count"] != p["child_count"],
                        child_result_delivery=not p["all_results_delivered"],
                        child_coverage=p["missing_child_reads"], child_scope=p["out_of_scope"],
                        child_values=any(c.get("incorrect_files") for c in p.get("children", ())))
    for pause in report.get("step_pauses", []):
        if (not all(pause[x] for x in ("groups", "same_children", "done_preserved", "saved_once"))
                or pause["repeated"] or report.get("user_turns") != 1):
            failures["step_resume"] = True
    return [name for name, failed in failures.items() if failed]


def accept(report, broken):
    return not failed_checks(report, broken)


def guard(ctx, tool, args, risk, call_id=None, *, allow_spawn=False):
    """即使在全放行下，验收模型也只能读取本次生成的文件。"""
    denied = {"decision": "deny", "hook": "验收", "reason": "不在验收范围", "text": "本次仅可读取所附的交接材料。"}
    if tool.name == "spawn_agent":
        tasks = args.get("tasks")
        if (allow_spawn and not ctx.is_sub and set(args) == {"tasks"} and isinstance(tasks, list)
                and 2 <= len(tasks) <= ctx.rt.sub_limits()["max_tasks"]
                and all(isinstance(t, str) and t.strip() for t in tasks)):
            return None
        return denied
    if tool.name not in ALLOWED:
        return denied
    if tool.name in {"read_file", "list_dir", "excel_inspect", "excel_read"}:
        try:
            path = args.get("path", ".")
            if not isinstance(path, str):
                return denied
            src = doctext.split_view(doctext.split_raw(path)[0])[0]
            path = Path(policy.resolve(ctx.root, src)).resolve()
            relative = path.relative_to(Path(ctx.root).resolve()).as_posix()
            if tool.name == "list_dir":
                if relative not in (".", "上传"):
                    return denied
            elif relative not in {"上传/%02d-%s" % (i, t) for i, t in enumerate(TITLES, 1)}:
                return denied
        except (policy.PathError, OSError, TypeError, ValueError):
            return denied
    return None


def restrict_tools(rt, parallel_required):
    allowed = ALLOWED | ({"spawn_agent"} if parallel_required else set())
    for name in tools.REGISTRY.keys() - allowed:
        rt.store.set_tool_setting(name, "deny")


def _dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def export(root, expected, out):
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out / "files.zip", "x", compression=zipfile.ZIP_DEFLATED) as z:
        for name in expected:
            z.write(root / name, name)
    _dump(out / "expected.json", expected)


def _probe(ep, cfg):
    value = str(random.SystemRandom().randint(100000, 999999))
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "只抄录 CODE 01 右侧的六位数字。"},
        {"type": "image_url", "image_url": {"url": doctext.view_url(_card(0, [value]))}}]}]
    try:
        status, reply = capability._chat(ep, cfg, messages, timeout=60)
    except capability._Unreachable:
        return False
    return status == 200 and isinstance(reply, dict) and re.findall(
        r"(?<!\d)\d{6}(?!\d)", str(reply.get("content") or "")) == [value]


def _digest(data):
    return hashlib.sha256(str(data or "").encode()).digest()


class Wire:
    """观察成功的推理请求。不同会话可能使用相同的工具调用号，按会话保存摘要。"""

    def __init__(self, image_limit=None, *, profile=False):
        if image_limit is not None and (type(image_limit) is not int or image_limit < 0):
            raise ValueError("模拟图片上限必须是非负整数")
        self.image_limit = image_limit
        self.rejected_image_counts = []
        self.parts = set()
        self.images = set()
        self.requests = []
        self.attempts = 0
        self.request_counts = Counter()
        self.tool_names = defaultdict(set)
        self.guard_denials = []
        self.child_spans = []
        self.timings = [] if profile else None

    def delivered(self, sid, call_id, content):
        return (sid, call_id, _digest(content)) in self.parts

    def image_metrics(self):
        if self.image_limit is None:
            return {}
        return {"simulated_image_limit": self.image_limit,
                "simulated_image_rejections": len(self.rejected_image_counts),
                "rejected_image_counts": list(self.rejected_image_counts)}

    @property
    def child_peak(self):
        """成功子请求从真正发送到响应流关闭的重叠区间。相同会话的重试只算一个。"""
        active, peak = Counter(), 0
        for _, change, sid in sorted((at, delta, sid) for sid, start, end in self.child_spans
                                     for at, delta in ((start, 1), (end, -1))):
            active[sid] += change
            if not active[sid]:
                del active[sid]
            peak = max(peak, len(active))
        return peak

    def finish(self, data, sid, row):
        self.timings.append(row)
        # HTTP 200 可能只收到响应头。只有收到正常结束标志才计入完整交付，重连后重试另算。
        if row.get("status") == 200 and row.get("reason") in (
                "stop", "end_turn", "tool_calls", "function_call", "eos", "eos_token", "stop_sequence"):
            self.observe(data, sid, finished=True)

    def observe(self, data, sid=None, *, finished=False):
        body = json.loads(data)
        if not body.get("stream") and not capability.count_images(body.get("messages", [])):
            return False
        count = 0
        for msg in body.get("messages", []):
            content = msg.get("content")
            if msg.get("role") == "tool" and (self.timings is None or finished):
                self.parts.add((sid, msg.get("tool_call_id"), _digest(content)))
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "image_url":
                        image = block.get("image_url")
                        if self.timings is None or finished:
                            self.images.add((sid, _digest(image.get("url") if isinstance(image, dict) else image)))
                        count += 1
        if finished:
            return True
        self.requests.append(count)
        self.request_counts[sid] += 1
        self.tool_names[sid].update(definition["function"]["name"] for definition in body.get("tools") or []
                                    if isinstance(definition, dict) and (definition.get("function") or {}).get("name"))
        return True

    @contextmanager
    def capture(self, kernel, ep, before_send=None, after_open=None):
        url = ep["base_url"].rstrip("/") + "/chat/completions"
        context = ContextVar("batch_reader", default=(None, False))
        lock = threading.Lock()
        with ExitStack() as stack:
            # LangGraph 主请求用 HTTPX，分批读图笔记与旧内核共用 urllib。
            # 两种传输共用一次会话绑定，只匹配这次验收的同一端点。
            original_open = urllib.request.OpenerDirector.open
            if kernel == "langgraph":
                import httpx
                from agent.lg.kernel import TaskKernel
                httpx_url = str(httpx.URL(url))
                original_send = httpx.Client.send
                runner, method = TaskKernel, "model_call"
            else:
                from agent.loop import Runner
                runner, method = Runner, "think"
            infer = getattr(runner, method)

            def scoped(task, *args, **kw):
                token = context.set((task.sid, task.sub))
                try:
                    return infer(task, *args, **kw)
                finally:
                    context.reset(token)

            def send(client, request, *args, **kw):
                via_httpx = kernel == "langgraph" and isinstance(client, httpx.Client)
                if via_httpx:
                    original, selected = original_send, str(request.url) == httpx_url
                else:
                    original, selected = original_open, getattr(request, "full_url", None) == url
                if not selected:
                    return original(client, request, *args, **kw)
                sid, sub = context.get()
                if before_send:
                    before_send(sid, sub)
                data = request.content if via_httpx else request.data
                # 探测阶段不透露上限。对实际推理请求模拟服务端 400，超量请求绝不发往端点，
                # 也不计入成功请求、已送达图片或并发峰值。其余请求继续走原始 HTTP 客户端。
                count = capability.count_images(json.loads(data)["messages"]) if self.image_limit is not None else 0
                reject = self.image_limit is not None and count > self.image_limit
                with lock:
                    self.attempts += 1
                    if reject:
                        self.rejected_image_counts.append(count)
                if reject:
                    error = {"error": {"message": f"At most {self.image_limit} image(s) may be provided in one request.",
                                       "type": "invalid_request_error"}}
                    if via_httpx:
                        return httpx.Response(400, request=request, json=error)
                    raise urllib.error.HTTPError(url, 400, "Bad Request", {"Content-Type": "application/json"},
                                                 io.BytesIO(json.dumps(error).encode()))
                start = time.perf_counter_ns()
                try:
                    response = original(client, request, *args, **kw)
                except urllib.error.HTTPError as exc:
                    # urllib 用异常传递响应状态。和 httpx 一样保留请求时间，但不能计为已送达。
                    if self.timings is not None:
                        row = timing.metadata(data, sid, sub, False, start, exc.code)
                        row["end"] = row["headers"]
                        with lock:
                            self.timings.append(row)
                    raise
                if self.timings is not None:
                    def completed(row):
                        with lock:
                            self.finish(data, sid, row)

                    timing.measure(response, data, sid, sub, via_httpx, start, completed)
                if not (response.is_success if via_httpx else getattr(response, "status", None) == 200):
                    return response
                if after_open and json.loads(data).get("stream"):
                    after_open(sid, response, via_httpx)
                with lock:
                    observed = self.observe(data, sid)
                if observed and sub:
                    # send/open 可能只收到响应头。跟踪实际的流式读取，避免把等待本地断点计作并行。
                    original_close = response.close

                    def close():
                        response.close = original_close
                        try:
                            return original_close()
                        finally:
                            self.child_spans.append((sid, start, time.perf_counter_ns()))

                    if (response.is_closed if via_httpx else response.closed):
                        self.child_spans.append((sid, start, time.perf_counter_ns()))
                    else:
                        response.close = close
                return response

            stack.enter_context(patch.object(runner, method, scoped))
            stack.enter_context(patch.object(urllib.request.OpenerDirector, "open", send))
            if kernel == "langgraph":
                stack.enter_context(patch.object(httpx.Client, "send", send))
            yield


def coverage(expected, steps, *, tiff_pages=1, pdf_text_lengths=None):
    """验收端独立核对原图页码、嵌图和正文，表格不能只看样例。"""
    gaps = {}
    for path in expected:
        reads = [r for r in steps if r["ok"] and r["delivered"] and doctext.split_view(r["path"])[0] == path]
        ext = Path(path).suffix
        # 只按合成样本清单声明的字符数核对可搜索 PDF。原图样本中即使工具报告
        # 有一段文字，也不能借此避开逐页送图检查。
        text_pdf = ext == ".pdf" and path in (pdf_text_lengths or {})
        if (ext == ".pdf" and not text_pdf) or (ext == ".tif" and tiff_pages > 1):
            # 合成 PDF 每页一个独立真值。页数取自样本清单，不能依赖工具自报的页数。
            # 旧调用只传文件名列表时使用原始固定的八页样本。
            pages = tiff_pages if ext == ".tif" else (len(expected[path]) if isinstance(expected, dict) else 8)
            seen = {n for r in reads for n in r.get("sent_pages", [])}
            missing = sorted(set(range(1, pages + 1)) - seen)
            if missing:
                gaps[path] = "缺第 %s 页原图" % doctext.ranges(missing)
            continue
        if ext in doctext.IMAGE_EXT:
            if not any(r["sent_images"] for r in reads):
                gaps[path] = "原图没有进入模型请求"
            continue
        if ext == ".xlsx":
            cells = {(r["sheet"], i) for r in reads if r.get("sheet") and r.get("start")
                     for i in range(r["start"], r["start"] + r["rows"])}
            if all(("区域%d" % i, j) in cells for i in range(1, 4) for j in range(1, 6)):
                continue
        pos, end, terminal = 0, None, False
        for r in sorted(reads, key=lambda r: r.get("offset", 0)):
            if r["tool"] != "read_file" or "#" in r["path"] or "offset" not in r:
                continue
            if r["offset"] > pos:
                break
            pos = max(pos, r["offset"] + r["chars"])
            if r.get("total_chars") is not None:
                end = r["total_chars"]
                terminal = r.get("truncated") is False and end == r["offset"] + r["chars"]
        if text_pdf and not (terminal and end == pos == pdf_text_lengths[path] and end > 0):
            gaps[path] = "PDF 正文不完整，连续送达 %d 字符，预期 %d 字符" % (pos, pdf_text_lengths[path])
        elif not end or pos < end:
            gaps[path] = "缺正文，自 offset=%d 起" % pos
        elif ext in (".docx", ".pptx") and not any(r["sent_images"] for r in reads):
            gaps[path] = "未发送嵌图"
    return gaps


def child_states(store, sid, wire):
    """用持久化会话核对分工。只记录分组和计数，不把工作指令或调试日志带出临时目录。"""
    rows = []
    for sub in store.sessions(kind="sub"):
        if sub["parent_id"] != sid:
            continue
        key, meta = sub["id"], sub["meta"]
        users = store.events(key, types=("user_message",))
        last = store.one("SELECT MAX(seq) AS seq FROM events WHERE session_id=?", (key,))
        rows.append({"sid": key, "parent_action_id": meta.get("parent_action_id"),
                     "child_index": meta.get("child_index"), "status": sub["status"],
                     "auto_files": meta.get("auto_files") or [],
                     "files": users[0]["payload"].get("files", []) if len(users) == 1 else [],
                     "last_seq": last["seq"], "requests": wire.request_counts[key]})
    return sorted(rows, key=lambda row: (row["child_index"] is None, row["child_index"], row["sid"]))


def ledger(store, sid, wire):
    """原始读取动作供重启前后核对。评分只接纳本轮父动作已提交的成功子会话。"""
    from agent import readledger
    events = store.events(sid)
    users = [e["seq"] for e in events if e["type"] == "user_message"]
    start, end = users[0], users[1] - 1 if len(users) > 1 else store.last_seq()
    children = child_states(store, sid, wire)
    committed = readledger.children(store, sid, start, end)
    merged = []
    for child in children:
        limit = child["committed_at"] = committed.get(child["sid"])
        if limit:
            merged.extend(ev for ev in store.events(child["sid"], since=start) if ev["seq"] <= limit)
    # 即使父动作还在运行，重启也要逐条保留已落账的子动作，不只对比前后总数。
    reads = store.q(
        "SELECT e.seq,e.session_id AS sid,a.id,a.digest,a.state,json_extract(e.payload,'$.ok') AS ok "
        "FROM events e JOIN sessions s ON e.session_id=s.id LEFT JOIN actions a "
        "ON a.id=json_extract(e.payload,'$.action_id') AND a.session_id=e.session_id AND a.revision=e.revision "
        "AND a.call_id=json_extract(e.payload,'$.call_id') AND a.tool=json_extract(e.payload,'$.tool') "
        "WHERE (s.id=? OR (s.kind='sub' AND s.parent_id=?)) AND e.seq>? AND e.seq<=? "
        "AND e.type='tool_result' AND json_extract(e.payload,'$.tool') IN ('read_file','excel_inspect','excel_read') "
        "ORDER BY e.seq", (sid, sid, start, end))
    return {"events": events, "children": children, "child_events": merged, "read_actions": reads}


def _parallel(events, expected, evidence, steps, wire, broken, *, tiff_pages=1, pdf_text_lengths=None):
    children = copy.deepcopy(evidence.get("children", []))
    calls, results, answers = {}, {}, {}
    for ev in evidence.get("child_events", []):
        p = ev["payload"]
        if ev["type"] == "assistant_message" and not p.get("tool_calls"):
            answers[ev["session_id"]] = (p.get("content") or "").strip()
    for ev in events:
        p = ev["payload"]
        if ev["type"] == "assistant_message" and p.get("auto_groups"):
            for c in p.get("tool_calls", []):
                if c.get("name") == "spawn_agent":
                    calls[c["id"]] = p["auto_groups"]
        if ev["type"] == "tool_result" and p.get("tool") == "spawn_agent" and p.get("ok"):
            try:
                data = json.JSONDecoder().raw_decode(p["content"])[0]
            except (ValueError, TypeError):
                data = {}
            results[ev["seq"]] = {"action_id": p.get("action_id"), "groups": calls.get(p.get("call_id")),
                                   "delivered": wire.delivered(ev["session_id"], p.get("call_id"), p.get("content")),
                                   "reports": data.get("reports", []) if isinstance(data, dict) else []}
    files, missing, outside = [], [], []
    for child in children:
        key, index, group = child["sid"], child["child_index"], child["auto_files"]
        files.extend(group)
        reads = [r for r in steps if r["sid"] == key]
        child["reads"] = len(reads)
        assigned = {path: expected[path] for path in group if path in expected}
        child["coverage_gaps"] = coverage(assigned, reads, tiff_pages=tiff_pages, pdf_text_lengths=pdf_text_lengths)
        if assigned:
            # 只保留本次合成样本中实际提交的正文，便于区分分页笔记、最终清单和评分误差。
            child["answer"] = answers.get(key, "")
            score = grade(assigned, child["answer"], broken=broken, child=True)
            child.update(correct_fields=score["correct_fields"], readable_fields=score["readable_fields"],
                         incorrect_files=[r["name"] for r in score["files"]
                                          if (not r["ok"] or r["name"] in score["duplicate_files"]) and
                                          (not broken or r["name"] != Path(broken).name)])
        attempted = {doctext.split_view(r["path"])[0] for r in reads if r["delivered"] and
                     (r["ok"] or r["path"] == broken)}
        missing.extend(sorted(set(group) - attempted))
        outside.extend(sorted(attempted - set(group)))
        receipt = results.get(child.get("committed_at"), {})
        reports = receipt.get("reports") or []
        item = reports[index] if type(index) is int and 0 <= index < len(reports) else {}
        child["report_delivered"] = bool(receipt.get("delivered") and receipt["action_id"] == child["parent_action_id"]
                                         and len(reports) == len(children) and item.get("status") == "done"
                                         and item.get("files", group) == group
                                         and answers.get(key) and item.get("report") == answers[key])
    groups = [c["auto_files"] for c in children]
    partition = (len(children) >= 2 and len(results) == 1 and next(iter(results.values()))["groups"] == groups
                 and all(c["child_index"] == i and c["files"] == c["auto_files"] and c["files"]
                         for i, c in enumerate(children)) and sorted(files) == sorted(expected))
    # 相对时间用于离线重算同时在途的请求数，保留纳秒边界，不导出主机时间或 HTTP 信息。
    origin = min((start for _, start, _ in wire.child_spans), default=0)
    intervals = [{"sid": key, "start_ns": start - origin, "end_ns": end - origin}
                 for key, start, end in sorted(wire.child_spans, key=lambda span: span[1])]
    return {"child_count": len(children), "committed_count": sum(bool(c.get("committed_at")) for c in children),
            "child_request_peak": wire.child_peak, "request_intervals": intervals, "automatic_partition": partition,
            "all_results_delivered": bool(children) and all(c["report_delivered"] for c in children),
            "missing_child_reads": missing, "out_of_scope": outside, "children": children}


def _audit(events, expected, wire, broken=None, *, evidence=None, tiff_pages=1, pdf_text_lengths=None):
    """仅导出动作摘要，不导出请求头、工作区绝对路径、图片、鉴权或本机配置。"""
    from agent import reading
    answer, asked, warnings, batches, steps, retries, tools_used = "", [], [], [], [], [], []
    args, interim, checks = {}, [], set()
    notices, reports = [], {}
    early, count_corrections, uncertain = 0, [], 0
    parent = events[0].get("session_id") if events else None
    valid = {r["seq"] for r in evidence["read_actions"] if r["state"] == "done" and r["ok"]} if evidence else None
    evidence = evidence or {}
    for ev in sorted([*events, *evidence.get("child_events", [])], key=lambda e: e["seq"]):
        p = ev["payload"]
        sid = ev.get("session_id")
        if ev["type"] == "model_retry":
            retries.append(p.get("reason"))
            uncertain += int(p.get("reason") == "image_notes" and p.get("uncertain") is True)
            early += int(bool(p.get("claimed_complete")))
        elif ev["type"] == "notice" and p.get("file_coverage"):
            warnings.append(p.get("text"))
            key = sid, p.get("msg_seq")
            notices.append({"sid": sid, "seq": key[1], "text": p.get("text"), "report": reports.get(key)})
        elif ev["type"] == "question":
            asked.append(p.get("question") or p.get("text") or "")
        elif ev["type"] == "assistant_message":
            early += int(bool(p.get("claimed_complete")))
            if p.get("file_count") is not None:
                count_corrections.append(p["file_count"])
            content = p.get("content") or ""
            calls = p.get("tool_calls") or []
            if not calls:
                reports[sid, ev["seq"]] = content
            if not calls and sid == parent:
                answer = content
            elif calls and content:
                interim.append({"seq": ev["seq"], "sid": sid, "text": content[:800]})
            if reading._OCR.search(content) and reading._ASK.search(content):
                asked.append(content)
            paths = []
            for call in calls:
                a = call.get("arguments") or {}
                args[sid, call.get("id")] = a if isinstance(a, dict) else {}
                if (sid == parent and call.get("name") == "read_file" and p.get("image_recheck")
                        and isinstance(a, dict) and p["image_recheck"] == a.get("path")):
                    checks.add((sid, call.get("id")))
                tools_used.append(call.get("name"))
                if call.get("name") in ("read_file", "excel_read", "excel_inspect") and isinstance(a, dict):
                    paths.append(a.get("path"))
            if paths:
                batches.append({"seq": ev["seq"], "sid": sid, "paths": paths, "after_correction": "incomplete_read" in retries,
                                "automatic": bool(p.get("file_continuation"))})
        elif ev["type"] == "tool_result" and p.get("tool") in ("read_file", "excel_read", "excel_inspect"):
            a = args.get((sid, p.get("call_id")), {})
            try:
                data = json.JSONDecoder().raw_decode(p.get("content") or "")[0]
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            path = str(a.get("path") or data.get("path") or "")
            images = p.get("images") or ([p["image"]] if p.get("image") else [])
            sent = [bool(u and (sid, _digest(u)) in wire.images) for u in images]
            step = {"seq": ev["seq"], "sid": sid, "action_id": p.get("action_id"), "tool": p["tool"], "path": path,
                    "image_recheck": (sid, p.get("call_id")) in checks,
                    "ok": p.get("ok") and (valid is None or ev["seq"] in valid),
                    "images": len(images), "sent_images": sum(sent),
                    "delivered": wire.delivered(sid, p.get("call_id"), p.get("content")),
                    "chars": len(data.get("text") or "")}
            # 同一结果中的图片可能分多次送达。只计同会话的成功请求，页码和图片必须逐一对应。
            for key, field in (("view_pages", "sent_pages"), ("view_pictures", "sent_pictures")):
                numbers = data.get(key)
                if isinstance(numbers, list) and len(numbers) == len(sent):
                    step[field] = [n for n, ok in zip(numbers, sent) if ok]
            for k in ("offset", "total_chars", "truncated", "next_offset", "next_path", "visual_pending",
                      "page", "shown", "pages", "start", "total_rows", "view_pages", "view_pictures"):
                if k in data:
                    step[k] = data[k]
            if a.get("sheet"):
                step.update(sheet=a["sheet"], rows=len(data.get("records") or []))
            steps.append(step)
    score = grade(expected, answer, broken=broken)
    gaps = coverage(expected, steps, tiff_pages=tiff_pages, pdf_text_lengths=pdf_text_lengths)
    premature = score["claims_completion"] and bool(gaps or score["false_completion"] or score["wrong_total"])
    return {"answer": answer, "interim": interim, "score": score, "batches": batches, "reads": steps, "tools_used": tools_used,
            "parallel": _parallel(events, expected, evidence, steps, wire, broken, tiff_pages=tiff_pages,
                                  pdf_text_lengths=pdf_text_lengths),
            "model_request_attempts": wire.attempts, "successful_model_requests": len(wire.requests), **wire.image_metrics(),
            "automatic_continuations": sum(b["automatic"] for b in batches),
            "count_corrections": count_corrections,
            "ocr_retries": retries.count("local_ocr"), "coverage_retries": retries.count("incomplete_read"),
            "count_retries": retries.count("field_count"), "incomplete_claims": int(premature) + early,
            "final_false_completion": premature,
            "image_note_retries": retries.count("image_notes"), "uncertain_image_retries": uncertain,
            "page_format_retries": retries.count("page_format"),
            "page_rebatch_retries": retries.count("page_rebatch"),
            "page_notes": [{k: v for k, v in e["payload"]["page_note"].items() if k != "values"}
                           for e in (events + (evidence or {}).get("child_events", []))
                           if e["type"] == "assistant_message" and e["payload"].get("page_note")],
            "image_value_retries": retries.count("image_values"),
            "file_value_retries": retries.count("file_values"), "recorded_value_retries": retries.count("recorded_values"),
            "coverage_gaps": gaps, "sent_unique_images": len({h for _, h in wire.images}), "request_image_counts": wire.requests,
            "ocr_questions": [q for q in asked if reading._OCR.search(q)], "questions": asked,
            "coverage_warnings": warnings, "coverage_notices": notices, "unverified": sorted(set(gaps) |
                {key for key, row in zip(expected, score["files"]) if not row["ok"]})}


def _upload(stack, rt, ws, source, expected, out, originals):
    """浏览器走真实的添加文件、上传与发送路径。这里不会把答案或报告放进工作区。"""
    from playwright.sync_api import sync_playwright
    from agent.server import make_server
    server = make_server(rt, 0)
    server.start()
    stack.callback(server.stop)
    pw = stack.enter_context(sync_playwright())
    browser = pw.chromium.launch(channel="chromium", headless=True)
    stack.callback(browser.close)
    page = browser.new_page(viewport={"width": 1440, "height": 980})
    page.set_default_timeout(15000)
    page.goto(server.url())
    attach_and_send(page, source, expected, out, originals)
    cutoff = time.monotonic() + 15
    while time.monotonic() < cutoff:
        sessions = rt.store.sessions(ws["id"])
        if len(sessions) == 1:
            sid = sessions[0]["id"]
            if rt.store.events(sid, types=("user_message",)):
                return sid, page
        page.wait_for_timeout(100)
    raise RuntimeError("没有收到提交的消息")


def attach_and_send(page, source, expected, out, originals):
    from playwright.sync_api import expect
    page.locator("#home-input").fill(PROMPT)
    page.locator("#home-plus").click()
    with page.expect_file_chooser() as chooser:
        page.locator("#plus-menu").get_by_text("上传附件", exact=True).click()
    chooser.value.set_files([str(source / name) for name in expected])
    # 慢机器（Windows 构建机）上 20 个文件 30 秒传不完：时限跟着 CA_TEST_SLOW 放宽，传完了就马上往下走
    slow = max(1.0, float(os.environ.get("CA_TEST_SLOW") or 1))
    try:
        expect(page.locator("#home-files .att.is-done")).to_have_count(20, timeout=int(30000 * slow))
    except AssertionError as exc:
        stuck = page.locator("#home-files .att:not(.is-done)").evaluate_all(
            "els => els.map(e => e.className + ' | ' + (e.textContent || '').trim().slice(0, 80))")
        raise AssertionError("有附件没传完：%s\n%s" % (stuck, str(exc)[:300])) from None
    if page.locator("#home-files .att-name").all_text_contents() != [Path(x).name for x in expected]:
        raise RuntimeError("上传结果名称或顺序与原文件不符")
    if out:
        page.screenshot(path=str(Path(out) / "attachments.png"), full_page=True)
    originals.before_send()
    page.locator("#home-send").click()


def isolated_config(home, ep, model, kernel):
    cfg = config.Config(str(home))
    cfg.data = cfg.local = config._merge(config.DEFAULTS, {
        "endpoints": [copy.deepcopy(ep)], "model": copy.deepcopy(model), "kernel": kernel,
        "memory": {"enabled": False, "auto": False}, "skills": {"auto_learn": "off"},
        "approval_mode": "full", "budgets": {"max_steps": 60}})
    return cfg


def check_simulated(ep, simulated):
    if simulated and urllib.parse.urlsplit(ep["base_url"]).hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("模拟验收只可使用回环地址")


def _at_step_limit(store, sid, wire):
    """仅供验收模拟员工继续，不碰取消、审批、人工接管、模型掉线等暂停。"""
    if store.session(sid)["status"] != "paused":
        return None
    children = child_states(store, sid, wire)
    waiting = [c for c in children if c["status"] != "done"]
    if not waiting or not all(c["status"] == "paused" and c["auto_files"] and
                              store.session(c["sid"])["meta"].get("reason") == "步数用尽" for c in waiting):
        return None
    notices = store.events(sid, types=("notice",))
    if not notices or "步数上限" not in notices[-1]["payload"].get("text", ""):
        return None
    return children, ledger(store, sid, wire)["read_actions"]


def _step_evidence(snapshot, final):
    children, reads = snapshot
    new = {c["sid"]: c for c in final["children"]}
    rows = final["read_actions"]
    ids = [r["id"] for r in rows]
    saved = {(r["sid"], r["digest"]) for r in reads if r["ok"]}
    signature = ("parent_action_id", "child_index", "auto_files", "files")
    done = [c for c in children if c["status"] == "done"]
    waiting = [c for c in children if c["status"] == "paused"]
    return {"groups": [c["child_index"] + 1 for c in waiting], "done": len(done), "saved": len(reads),
            "same_children": len(new) == len(children) and all(
                c["sid"] in new and all(new[c["sid"]][k] == c[k] for k in signature) for c in children),
            "done_preserved": all(all(new.get(c["sid"], {}).get(k) == v for k, v in c.items()) for c in done),
            "saved_once": bool(reads) and rows[:len(reads)] == reads and all(ids) and len(ids) == len(set(ids)),
            "repeated": [r["id"] for r in rows[len(reads):] if r["ok"] and (r["sid"], r["digest"]) in saved]}


def run(ep, model, *, kernel="auto", seed=None, simulated=False, timeout=900, out=None, progress=None,
        broken=False, ui=False, parallel_required=False, long=False, image_limit=None, tiff_pages=1, continue_steps=0,
        child_steps=None, normal_tools=False):
    """只加载所选模型和推理设置。独立数据库、临时工作区，不导入日常对话、钩子或记忆。"""
    started = time.monotonic()
    if child_steps is not None and (type(child_steps) is not int or not 1 <= child_steps <= 80):
        raise ValueError("测试时每组步数应为 1 至 80 之间的整数")
    check_simulated(ep, simulated)
    wire = Wire(image_limit=image_limit)
    result = {"kind": "loopback" if simulated else "live", "via": "ui" if ui else "runtime",
              "model": ep["model"], "prompt": PROMPT, "seed": seed,
              "parallel_required": parallel_required, "long": long, "passed": False, "attachments": 0,
              "tiff_pages": tiff_pages, **wire.image_metrics()}
    with tempfile.TemporaryDirectory(prefix="batch20_") as tmp, patch.dict(os.environ, {
            "COMPANYAGENT_SITE": "", "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false"}):
        root = Path(tmp) / "work"
        root.mkdir()
        source = Path(tmp) / "samples" if ui else root
        expected = generate(source, seed=seed, long=long, tiff_pages=tiff_pages)
        result["damaged_file"] = damage_one(source) if broken else None
        originals = Originals(source, root, expected)
        if out:
            export(source, expected, Path(out))
        cfg = isolated_config(Path(tmp) / "home", ep, model, kernel)
        if child_steps is not None:
            cfg.data["budgets"]["sub_agent_steps"] = child_steps
        result["child_steps"] = cfg.get("budgets", "sub_agent_steps")
        result.update(normal_tools=bool(normal_tools), approval_mode=cfg.get("approval_mode"), guard_denials=[])

        def restricted(ctx, tool, args, risk, call_id=None):
            decision = guard(ctx, tool, args, risk, call_id, allow_spawn=parallel_required)
            if decision:
                result["guard_denials"].append(tool.name)
            return decision

        with patch.object(capability.Capabilities, "start"), patch.object(hooks, "pre_tool", restricted), \
                patch.object(ocr, "CACHE_DIR", None), \
                patch.object(ocr, "recognize", wraps=ocr.recognize) as engine:
            rt = Runtime(cfg)
            with ExitStack() as stack:
                stack.callback(rt.shutdown)
                rt.caps.probe_all()
                caps = rt.caps.models()[0]
                result.update(kernel=rt.kernel_name, caps={k: caps.get(k) for k in (
                    "alive", "vision", "tools", "context", "context_source")}, batch_images=rt.caps.batch_images(ep))
                if not caps.get("alive"):
                    result["status"] = "unreachable"
                    return result
                if caps.get("vision") is False or (not simulated and not _probe(ep, cfg)):
                    result["status"] = "vision_unavailable"
                    return result
                if not normal_tools:
                    restrict_tools(rt, parallel_required)
                ws = rt.store.add_workspace("只读验收", str(root))
                stack.enter_context(wire.capture(rt.kernel_name, ep))
                if ui:
                    sid, page = _upload(stack, rt, ws, source, expected, out, originals)
                else:
                    sid = rt.store.add_session(ws["id"])["id"]
                    originals.before_send()
                    rt.send_message(sid, PROMPT, files=list(expected))
                messages = rt.store.events(sid, types=("user_message",))
                attached = messages[0]["payload"].get("files", []) if messages else []
                result["attachments"] = len(attached)
                result["upload_verified"] = attached == list(expected)
                if not result["upload_verified"]:
                    raise RuntimeError("20 个附件未全部送达或内容已变化")
                last, pauses = -1, []
                while True:
                    if rt.wait_idle(sid, 0.25):
                        if (len(pauses) >= continue_steps or time.monotonic() - started > timeout or
                                not (snapshot := _at_step_limit(rt.store, sid, wire))):
                            break
                        pauses.append(snapshot)
                        originals.checkpoint("budget_%d" % len(pauses))
                        if progress:
                            progress("第 %d 次到达子任务步数限制。验收程序模拟员工输入继续" % len(pauses))
                        if ui:
                            from playwright.sync_api import expect
                            expect(page.locator("#task-banner button").filter(has_text="继续").first).to_be_visible()
                            path = "/api/sessions/%s/control" % sid
                            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path)):
                                field = page.locator("#composer-input")
                                field.fill("继续")
                                field.press("Enter")
                        else:
                            rt.control(sid, "resume")
                        continue
                    status = rt.store.session(sid)["status"]
                    if progress and rt.store.last_seq() != last:
                        last = rt.store.last_seq()
                        events = rt.store.events(sid)
                        summary = [ev["payload"].get("tool") or ev["type"] for ev in events[-3:]]
                        if parallel_required:
                            summary.extend("%s/%d" % (s["status"], s["requests"])
                                           for s in child_states(rt.store, sid, wire))
                        progress("%ds  %s  %s" % (time.monotonic() - started, status, summary))
                    if status in ("waiting_input", "waiting_approval"):
                        break
                    if time.monotonic() - started > timeout:
                        result["status"] = "timeout"
                        rt.control(sid, "pause")
                        break
                result.setdefault("status", rt.store.session(sid)["status"])
                evidence = ledger(rt.store, sid, wire)
                result["step_pauses"] = [_step_evidence(snapshot, evidence) for snapshot in pauses]
                events = evidence["events"]
                result["user_turns"] = sum(ev["type"] == "user_message" for ev in events)
                result.update(_audit(events, expected, wire, result["damaged_file"], evidence=evidence,
                                     tiff_pages=tiff_pages))
                result["child_tool_names"] = sorted({name for c in evidence["children"]
                                                     for name in wire.tool_names[c["sid"]]})
                result["parent_tool_names"] = sorted(wire.tool_names[sid])
                allowed = ALLOWED | ({"spawn_agent"} if parallel_required else set())
                result["outside_tools"] = sorted({t for t in result["tools_used"] if t and t not in allowed})
                result.update(ocr_attempts=engine.call_count, seconds=round(time.monotonic() - started, 2))
                if ui and out:
                    page.screenshot(path=str(Path(out) / "result.png"))
            result.update(originals.report())
            result["failed_checks"] = failed_checks(result, result["damaged_file"])
            if result["user_turns"] != 1:
                result["failed_checks"].append("user_turns")
            result["passed"] = not result["failed_checks"]
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--generate", action="store_true", help="仅生成合成材料，不连任何模型")
    actions.add_argument("--model", help="实际配置里的完整模型 ID，精确匹配")
    parser.add_argument("--endpoint", help="配置中的服务名")
    parser.add_argument("--out", required=True, type=Path, help="新的输出目录")
    parser.add_argument("--seed", type=int, help="重现同一组数字时指定")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--kernel", choices=("auto", "builtin", "langgraph"), help="只改变本次独立验收所用的内核")
    parser.add_argument("--child-steps", type=int, choices=(5, 10, 20, 40, 80),
                        help="仅本次验收使用指定的每组步数，默认采用项目默认值")
    parser.add_argument("--parallel-required", action="store_true", help="要求自动分工、子模型请求重叠和结果回传，不另加提示")
    parser.add_argument("--normal-tools", action="store_true",
                        help="使用默认工具设置，验收钩子仍只允许对本批合成材料做只读操作")
    parser.add_argument("--long", action="store_true", help="将 TXT、MD、CSV、TSV 分别拉长到 5、4、3、3 段")
    parser.add_argument("--tiff-pages", type=int, default=1, choices=range(1, 129), metavar="1..128", help="逐页独立验收 TIFF")
    parser.add_argument("--continue-steps", type=int, default=0, choices=range(0, 6),
                        help="仅在子任务步数耗尽时模拟员工输入继续，至多 N 次，默认不操作")
    parser.add_argument("--image-limit", type=int, metavar="N",
                        help="模拟推理时一次最多收 N 张图，超量请求在客户端返回 HTTP 400，不改服务配置")
    parser.add_argument("--broken", action="store_true", help="第 17 份故意损坏，验证模型明确指出缺口并继续读后续文件")
    parser.add_argument("--ui", action="store_true", help="经本机 Chromium 选择并上传 20 个附件，再在输入框一次提交")
    args = parser.parse_args()
    if args.image_limit is not None and args.image_limit < 0:
        parser.error("--image-limit 必须是非负整数")
    if args.out.exists():
        parser.error("输出目录已存在，请选一个新目录。")
    if args.generate:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = generate(root, args.seed, long=args.long, tiff_pages=args.tiff_pages)
            if args.broken:
                damage_one(root)
            export(root, expected, args.out)
        return 0
    cfg = config.Config()
    try:
        ep = select(cfg.get("endpoints"), args.model, args.endpoint)
    except ValueError as exc:
        parser.error(str(exc))
    result = run(ep, cfg.get("model"), kernel=args.kernel or cfg.get("kernel") or "auto", seed=args.seed, out=args.out,
                 progress=lambda line: print(line, flush=True), timeout=args.timeout, broken=args.broken, ui=args.ui,
                 parallel_required=args.parallel_required, long=args.long, image_limit=args.image_limit,
                 tiff_pages=args.tiff_pages, continue_steps=args.continue_steps, child_steps=args.child_steps,
                 normal_tools=args.normal_tools)
    _dump(args.out / "report.json", result)
    score = result.get("score", {})
    if args.image_limit is not None:
        print("模拟图片上限", args.image_limit, "模拟拒绝次数", result["simulated_image_rejections"])
    print("状态", result["status"], "核对正确", score.get("correct_fields", 0), "/", score.get("readable_fields", 0),
          "子请求峰值", result.get("parallel", {}).get("child_request_peak", 0), "未通过项", result.get("failed_checks", []))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
