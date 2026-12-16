"""多批原图里的编号随任务保留。只检查本轮工具元数据和对话里的记录，不接触答案或本机 OCR。"""
from __future__ import annotations

import json
import re
from collections import defaultdict

from . import filecontext, readledger


_IDENTIFIERS = re.compile(r"交接码|编号|序列号|单号|货号|号码|编码|代码|[一-龥]码|\b(?:code|serial|identifier)s?\b", re.I)
_VALUE = re.compile(r"(?<!\d)\d{4,32}(?!\d)")
_POSITIONS = re.compile(r"(?<![a-z_])(?:total_chars|(?:next_)?offset)\b[\"']?\s*(?:[:：=]\s*)?"
                        r"\d+(?:\s*(?:→|->|、|至|~)\s*\d+)*|"
                        r"(?:总字符数|字符总数)[ \t]*(?:[:：=][ \t]*)?\d+|"
                        r"(?<!\d)\d+(?=\s*(?:个?(?:字符|字节)|(?:characters?|bytes?)\b))", re.I)
_COPY = re.compile(r"抄录|照抄|原样|原值|逐字|转录|\b(?:transcribe|verbatim)\b", re.I)
_PER_FILE = re.compile(r"(?:每|一)[一份个张]*.{0,7}(?:一行|单列)|\bone (?:line|row) per file\b", re.I)
_SINGLE_ROW = re.compile(r"(?:用|在)一行(?:中|内)?(?:写出|列出|给出|写明|列明)文件名")
_ORDERED = re.compile(r"(?:按|依|保持|保留)(?:原值(?:和|及|与|、))?(?:原文|原|出现|文件内|文中)?顺序|"
                      r"按原序|\bin (?:original )?order\b", re.I)
_FILTER = re.compile(r"去重|只列|只取|只保留|筛选|符合|省略|排除|排序|合并|不含|首个|最后一个|"
                     r"\b(?:unique|only|filter|except|deduplicate|sort)\b", re.I)
_LABELED = (r"(?P<label>" + _IDENTIFIERS.pattern + r")(?:[ \t#]+\d{1,3})?"
            r"[\s,=：:，|]+(?P<value>\d{4,32})[ \t\r]*")
_FIELD = re.compile(r"^\s*" + _LABELED + r"$", re.I | re.M)
# 解析器输出的 Word 区块、表格行和 Excel 的制表符。只接受独立字段，不从自由段落中取数。
_OFFICE_FIELD = re.compile(r"^(?P<prefix>[ \t]*(?:〔页[眉脚]〕|\|[ \t]*|[\w.-]{1,40}[ \t]+)?)"
                           + _LABELED + r"\|?$", re.I | re.M)
_EXCLUDED = re.compile(r"作废|无效|取消|待核|错误|示例|撤销|忽略|不要|非|不是|\b(?:not|void|invalid|example)\b", re.I)
_NOTED = re.compile(r"(?P<label>" + _IDENTIFIERS.pattern + r")(?:[ \t#]+\d{1,3})?"
                    r"[ \t]*(?:[=：:→]|为)[ \t]*(?P<value>\d{4,32})(?!\d)", re.I)
_INDEXED_VALUE = re.compile(r"(?P<label>" + _IDENTIFIERS.pattern + r")[ \t]+(?P<index>\d{1,3})"
                            r"[ \t]+(?P<value>\d{4,32})(?!\d)", re.I)
# 句末、半句或下一行可能改记另一份材料。英文句号须跟空白，避免把扩展名本身当成切换。
_SOURCE_SWITCH = re.compile(r"(?:[;；。，,！!\r\n]|\.[ \t])[ \t*•#>\x60\-]*"
                            r"([A-Za-z][A-Za-z0-9]{1,9})(?![A-Za-z0-9._-])")
_PAGE_LINE = re.compile(r"^[\s*•#>\-（(【|]*(?:第?\s*(\d{1,6})\s*[页頁]|(?:page|p\.)\s*(\d{1,6})\b)", re.I)
_UNCERTAIN_NOTE = re.compile(r"不确定|不清|未能|未核|无法|存疑|疑似|模糊|看错|可能|大概|猜测|[？?]|"
                             r"\b(?:unclear|uncertain|unknown|guess|unverified)\b", re.I)
_DOUBT = re.compile(r"[?？]|不确定|看不清|存疑|疑似|模糊|需(?:要)?确认|无法确认|"
                    r"\b(?:unclear|uncertain|unsure|illegible)\b", re.I)
_NOTE_PAGE = re.compile(r"(?:第\s*(\d{1,6})\s*[页頁]|(?:\bpage|\bp\.)\s*(\d{1,6})\b)", re.I)
_SAFE = {"read_file", "list_dir", "excel_read", "excel_inspect", "todo_write", "write_todos", "tool_load"}


def _eligible(text):
    return bool(_IDENTIFIERS.search(text) and not filecontext._SAMPLE.search(text)
                and (filecontext._FULL.search(text) or re.search(r"抄录|提取|汇总|转写|核对", text)))


def before_next_batch(ctx, content, calls, retries):
    """即将切换材料时，漏记或自行标疑的编号用仍在上下文中的原图复核一次。"""
    if (ctx.cfg.get("approval_mode") != "full" or "image_notes" in retries
            or any(c.get("name") not in _SAFE or c.get("error") for c in calls)
            or not any(c.get("name") in ("read_file", "excel_read", "excel_inspect") for c in calls)):
        return None
    user = filecontext.employee_request(ctx.store, ctx.sid, ctx.store.last_seq() + 1)
    if not user or not _eligible(user["text"] or ""):
        return None
    last = ctx.store.one("SELECT seq FROM events WHERE session_id=? AND seq>? AND type='assistant_message' "
                         "ORDER BY seq DESC LIMIT 1", (ctx.sid, user["seq"]))
    if not last:
        return None
    row = ctx.store.one("SELECT SUM(COALESCE(json_array_length(payload,'$.images'),1)) AS n FROM events "
                        "WHERE session_id=? AND seq>? AND type='tool_result' AND json_extract(payload,'$.tool')='read_file' "
                        "AND json_extract(payload,'$.ok')=1 AND json_type(payload,'$.image')='text'", (ctx.sid, last["seq"]))
    count = int(row["n"] or 0)
    if not count:
        return None
    body = _POSITIONS.sub("", content or "")
    # 只认编号附近的明确疑点。不同项目的编号位数可能各不相同，不能据此推断缺位或补零。
    unsure = any(_DOUBT.search(body, max(0, m.start() - 16), m.end() + 16) for m in _VALUE.finditer(body))
    if not unsure and len(_VALUE.findall(body)) >= count:
        return None
    if ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND (type IN ('steer','question','approval_requested') OR "
                     "(type='model_retry' AND json_extract(payload,'$.reason')='image_notes' "
                     "AND json_extract(payload,'$.after')=?)) LIMIT 1", (ctx.sid, user["seq"], last["seq"])):
        return None
    note = ("上一步返回了 %d 张原图。换批前先在本次回复正文中逐图简记文件、页码和用户要的编号原值，"
            "标签或序号后面还有数值时要写出对应的值，再继续调用读取工具。"
            "看不清就注明具体位置，不得猜测，不要重复其他操作。" % count)
    meta = {"reason": "image_notes", "after": last["seq"], "images": count}
    if unsure:
        note += ("\n刚才有数字辨认不清。请重新看当前原图，从左到右逐位核对，包括首尾、前导零和相邻重复的数字。"
                 "不要按其他编号的位数推算或补齐，仍看不清就保留缺口和位置。")
        meta["uncertain"] = True
    return note, meta


def _text_values(spans):
    """输入已按起点排序。仅保留仍可能重叠的一段正文和上一段末尾尚未结束的数字。"""
    begin, pending, tail = 0, "", ""
    for start, text in spans:
        if not text:
            continue
        cut = start - begin
        overlap = len(pending) - cut
        size = min(overlap, len(text))
        if overlap < 0 or pending[cut:cut + size] != text[:size]:
            # 缺段、版本冲突时分别取值，不能拼出一个新编号。
            yield from _VALUE.findall(tail + pending)
            tail = ""
        elif overlap >= len(text):
            continue
        else:
            prefix = tail + pending[:cut]
            for m in _VALUE.finditer(prefix):
                if m.end() < len(prefix):
                    yield m[0]
            # 33 位仍超出编号上限，长数字截短后也不会被当成有效编号。
            digits = re.search(r"\d+\Z", prefix[-33:])
            tail = digits[0] if digits else ""
        begin, pending = start, text
    yield from _VALUE.findall(tail + pending)


def _batch_values(batch, body, known=(), pages=None):
    """一批多文件时按文件名分配笔记，避免一个文件的编号被整批借用。"""
    body = body.replace("\\", "/")
    # 一张图和文本同批时，模型可能只给文本抄了编号。所有署名都切断上一文件的记录。
    paths = set(batch).union(known)
    labels = {name.replace("\\", "/").rsplit("/", 1)[-1]: name for name in paths}
    if len(labels) != len(paths):
        labels = {name.replace("\\", "/"): name for name in paths}
    labels = {label: path for label, path in labels.items() if label and label in body}
    # 模型会在同一行接着写“；CSV 末段…”。格式简称只能切断前一文件的记录。
    # 不能因为简称与扩展名一致，就把后面的编号当作另一张图的已核实笔记。
    for m in _SOURCE_SWITCH.finditer(body):
        suffix = "." + m[1].casefold()
        owners = {p for p in paths if p.casefold().endswith(suffix)}
        if owners and not (len(batch) == 1 and owners == set(batch)):
            labels[m[0]] = None
    if len(batch) == 1 and all(name in batch for name in labels.values()):
        name = next(iter(batch))
        numbers = _row_numbers(body, name)
        delivered = (pages or {}).get(name, ())
        if numbers and len(delivered) > 1:
            # 同一批原图常只在首行署名。只接纳紧随其后、有本批实际页码的续行。
            signed = False
            for line in body.splitlines():
                if any(label in line for label in labels):
                    signed = True
                    continue
                if not signed or not line.strip():
                    continue
                page = _PAGE_LINE.match(line)
                if not page or int(page[1] or page[2]) not in delivered:
                    signed = False
                    continue
                numbers.extend(_VALUE.findall(_POSITIONS.sub("", line[page.end():])))
        yield name, numbers or _VALUE.findall(body), body
        return
    if not labels:
        return
    pattern = "(" + "|".join(re.escape(s) for s in sorted(labels, key=len, reverse=True)) + ")"
    fields = re.split(pattern, body)
    for label, details in zip(fields[1::2], fields[2::2]):
        if labels[label] in batch:
            yield labels[label], _VALUE.findall(_POSITIONS.sub("", details)), details


_LIST_TYPES = (".json", ".xml", ".yaml", ".yml")


def _flat_list(name, text, tags, numbers):
    """单字段数值列表。要求整段只有一个字段，解析出的每一项都与原文中的长数字逐一相等。"""
    if name.lower().endswith(".json"):
        if text.count(":") != 1:
            return False
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return False
        if not isinstance(obj, dict) or len(obj) != 1:
            return False
        key, items = next(iter(obj.items()))
        return (key.casefold() in tags and isinstance(items, list) and len(items) == len(numbers)
                and all(type(item) in (str, int) and str(item) == n for item, n in zip(items, numbers)))
    if name.lower().endswith(".xml"):
        # 仅匹配一个普通根元素下重复的叶子。不解析外部引用、属性、注释或嵌套结构。
        root = re.fullmatch(r"\s*<([\w.-]+)>(.*)</\1>\s*", text, re.S)
        if not root:
            return False
        body = root[2].strip()
        items = list(re.finditer(r"<([\w.-]+)>\s*(\d{4,32})\s*</\1>\s*", body))
        return (len(items) == len(numbers) and sum(len(m[0]) for m in items) == len(body)
                and len({m[1] for m in items}) == 1 and items[0][1].casefold() in tags
                and [m[2] for m in items] == numbers)
    key, _, body = text.strip().partition("\n")
    if not key.rstrip().endswith(":") or key.rstrip()[:-1].strip().casefold() not in tags:
        return False
    lines = body.splitlines()
    items = [re.fullmatch(r""" *- +(["']?)(\d{4,32})\1 *""", line) for line in lines]
    return len(items) == len(numbers) and all(m and m[2] == n for m, n in zip(items, numbers))


def _cell_values(line, separator, tags, start):
    """仅取每个单元格都明确标注了目标字段的行，不能跳过作废列、备注或空单元格。"""
    if separator == "|":
        if not (line.startswith("|") and line.endswith("|")):
            return {}
        line, start = line[1:-1], start + 1
    if not 1 <= line.count(separator) < 256:
        return {}
    row = {}
    for cell in line.split(separator):
        match = _FIELD.fullmatch(cell)
        if not match or match["label"].casefold() not in tags:
            return {}
        row[start + match.start("value")] = match["value"]
        start += len(cell) + 1
    return row


def _ordered_values(chunks, tags, name, ordered, *, pages=None, layout=None, numbered=None, columns=False):
    """仅为结构明确的数字清单保留原顺序。按正文位置去掉重复读取，保留不同位置的同号。"""
    from .doctext import SHEET_EXT
    fields, numbers, markers = {}, [], []
    office = name.lower().endswith((".docx", ".pptx", *SHEET_EXT))
    cell_separator = "\t" if name.lower().endswith(tuple(SHEET_EXT)) else None
    if name.lower().endswith(".docx"):
        cell_separator = "|"
    structured = columns and bool(cell_separator)
    small = "" if structured or name.lower().endswith(_LIST_TYPES) else None
    pattern = _OFFICE_FIELD if office else _FIELD
    continuous = True
    track = numbered is not None and name.lower().endswith(".txt")
    indices, positions, labels = [], [], 0

    def collect(start, block):
        nonlocal labels
        if track:
            labels += sum(m[0].casefold() in tags for m in _IDENTIFIERS.finditer(block))
        if layout is not None and pages:
            from .doctext import PAGE_MARK
            for m in PAGE_MARK.finditer(block):
                if len(markers) > 256:
                    break
                markers.append((start + m.start(), m[1]))
        # 多列编号仍按原文偏移计数，重叠读取同一单元格不能使同一字段重复计数。
        if cell_separator and cell_separator in block:
            pos = start
            for line in block.split("\n"):
                fields.update(_cell_values(line, cell_separator, tags, pos))
                if len(fields) > 256:
                    return
                pos += len(line) + 1
        for match in pattern.finditer(block):
            if office and (_UNCERTAIN_NOTE.search(match["prefix"]) or _EXCLUDED.search(match["prefix"])):
                continue
            if match["label"].casefold() in tags:
                if track:
                    between = block[match.end("label"):match.start("value")]
                    index = re.fullmatch(r"[ \t#]+(\d{1,3})[ \t,=：:，|]+", between)
                    indices.append(int(index[1]) if index else None)
                    positions.append((match["label"].casefold(), start + match.start("value")))
                fields[start + match.start("value")] = match["value"]
                if len(fields) > 256:
                    break

    def observe():
        nonlocal continuous, track, small
        end, tail = 0, ""
        last_start, previous = 0, ""
        for offset, text in chunks:
            # 工具可能恰好在标签或原值中间切开。只拼连续且重叠部分一致的正文。
            overlap = min(end - offset, len(text))
            pos = offset - last_start
            if overlap < 0 or (overlap and previous[pos:pos + overlap] != text[:overlap]):
                continuous = False
            if continuous and overlap < len(text) and len(fields) <= 256:
                last_start, previous = offset, text
                end = offset + len(text)
                fresh = text[overlap:]
                if small is not None:
                    small = small + fresh if end <= 16384 else None
                if tail is None:
                    # 超长行只跳到下一个换行，不把截断后的半句话误认成独立字段。
                    _, sep, fresh = fresh.partition("\n")
                    if not sep:
                        yield offset, text
                        continue
                    tail = ""
                block = tail + fresh
                rows, _, tail = block.rpartition("\n")
                if rows:
                    collect(end - len(block), rows)
                if len(tail) > 256:
                    tail = None
                    track = False
            yield offset, text
        if continuous and tail and len(fields) <= 256:
            collect(end - len(tail), tail)

    for number in _text_values(observe()):
        if len(numbers) <= 256:
            numbers.append(number)
        yield number
    # 遇到额外的金额、日期或区间缺口时只核对来源，不臆测应提取几项。
    if (continuous and 2 <= len(numbers) <= 256
            and (numbers == [fields[p] for p in sorted(fields)]
                 or (structured and _indexed_office_list(name, small, tags, numbers))
                 or (not structured and small and _flat_list(name, small, tags, numbers)))):
        ordered[name] = numbers
        if track and labels == len(numbers) and indices == list(range(1, labels + 1)):
            numbered[name] = positions
        # 只有解析器的完整连续页标与正文编号位置交替出现，才能证明每页恰好有一个值。
        if (layout is not None and pages and len(markers) == pages
                and all(n == str(i) for i, (_, n) in enumerate(markers, 1))):
            from bisect import bisect_right
            starts = [p for p, _ in markers]
            layout[name] = [bisect_right(starts, p) for p in sorted(fields)]


def _row_request(text, single):
    return _PER_FILE.search(text) or (single and _SINGLE_ROW.search(text))


def _order_tags(text, files=(), *, column_rows=False):
    # 在明确要求按文件逐行填表时，「保留原值、次序」也是保持编号原序。
    # 仅按文件名排序，或另行指定列顺序，不足以确定编号原序。
    preserve = (column_rows and re.search(r"(?:保留|保持)(?:原值[、，,及和与 ]*)?(?:原有|原)?次序", text)
                and not re.search(r"(?:不|勿|别).{0,4}(?:保留|保持)|自定次序|倒序|逆序|反序|重新排列", text))
    if not _COPY.search(text) or not (_ORDERED.search(text) or preserve) or _FILTER.search(text):
        return set()
    if not _row_request(text, len(files) == 1) and not column_rows:
        # 单份纯文本无需指定排版。只扩大到完整、无条件的原值抄录，
        # 结构、条数和顺序仍由 _ordered_values 从本轮真实读取结果核对。
        from . import doctext, scanread
        if (len(files) != 1 or not isinstance(files[0], str)
                or not files[0].lower().endswith(tuple(doctext.TEXT_EXT | doctext.HTML_EXT | {".pdf"}))
                or not scanread.eligible(text)):
            return set()
    return {v.casefold() for v in _IDENTIFIERS.findall(text)}


class _PageNotes:
    """只按工具实际送达的页号保存有明确标签的当批笔记。笔记不是 OCR 或原件真值。"""

    def __init__(self, *, allow_gaps=False):
        self.allow_gaps = allow_gaps
        self.pdf_sizes, self.pdf_layout = {}, {}
        self.numbered, self.segmented = {}, set()
        self.totals, self.notes = {}, defaultdict(dict)
        self.scans = {}
        self.photo_rows = {}
        self.embedded = set()
        self.embedded_rows = {}

    def photos(self, body, observed):
        """只接受子任务按文件名单列的原值行。报告不能代替看图证据。"""
        from .doctext import IMAGE_EXT
        for path in observed:
            if path in self.embedded:
                target = self.embedded_rows
            elif self.totals.get(path) == 1 and path.lower().endswith(tuple(IMAGE_EXT)):
                target = self.photo_rows
            else:
                continue
            conflicts = set()
            rows, _ = _number_rows(body, path, conflicts=conflicts)
            if len(rows) == 1 and 0 < len(rows[0]) <= 256 and not conflicts:
                target[path] = rows[0]

    def completed(self, name):
        scan = self.scans.get(name)
        if scan and (record := scan.prefix(scan.total)):
            return [v for group in record for v in group]
        return []

    def source(self, name, row):
        from . import scanread
        if name not in self.scans:
            data = row["data"]
            if (type(data.get("pages")) is not int or data["pages"] < 8
                    or not isinstance(data.get("view_pages"), list) or data["view_pages"][:1] != [1]):
                return
            self.scans[name] = scanread.PageRecord(name, data["pages"], row["source_version"],
                                                   allow_gaps=self.allow_gaps)
        self.scans[name].add(row)

    def observe(self, name, data, count):
        pictures = data.get("view_pictures")
        if (name.lower().endswith((".docx", ".pptx")) and isinstance(pictures, list)
                and len(pictures) == count > 0 and all(type(i) is int and i > 0 for i in pictures)):
            self.embedded.add(name)
        pages, shown = data.get("pages"), data.get("view_pages")
        if (type(pages) is not int or not 1 <= pages <= 1024 or not isinstance(shown, list)
                or not shown or count != len(shown) or any(type(n) is not int or not 1 <= n <= pages for n in shown)
                or len(shown) != len(set(shown))
                or self.totals.get(name, pages) != pages):
            self.totals[name] = None
            return
        self.totals[name] = pages

    def record(self, name, pages, values, details, tags):
        if not self.totals.get(name) or not pages or not values:
            return
        # 多个文件混在同一条回复时，_batch_values 已按署名切段。不能用位置、总计或另一份文件的值。
        fields = [m for m in _NOTED.finditer(details) if m["label"].casefold() in tags]
        if _UNCERTAIN_NOTE.search(details):
            self.totals[name] = None
            return
        if [m["value"] for m in fields] != values or len(fields) > 64:
            return
        # 同批多页必须明确写出每页归属。先按页号归集，保留页内出现次序，不能把两页上相同的值去重。
        label = name.replace("\\", "/").rsplit("/", 1)[-1]
        assigned, start = defaultdict(list), 0
        page = next(iter(pages)) if len(pages) == 1 else None
        for field in fields:
            prefix = details[start:field.start()].replace(label, "")
            mentioned = list(_NOTE_PAGE.finditer(prefix))
            if mentioned:
                page = int(mentioned[-1][1] or mentioned[-1][2])
            if page not in pages:
                self.totals[name] = None
                return
            assigned[page].append(field["value"])
            start = field.end()
        if set(assigned) != set(pages):
            return
        for page, signed in assigned.items():
            previous = self.notes[name].setdefault(page, signed)
            if previous != signed:
                self.totals[name] = None

    def omitted_notes(self, name, views, row):
        """只检验已明确记录的部分，不能用零散的笔记推算每页条数或证明全文已读。"""
        total = self.totals.get(name)
        notes = self.notes.get(name)
        if not notes or not total or set(views) != set(range(1, total + 1)):
            return False
        # 尚未签收的页可以有任意数量的编号。已记录的原值必须按页保留顺序和重复次数。
        remaining = iter(row)
        return any(value not in remaining for p in sorted(notes) for value in notes[p])

    def ordered(self, name, views, visible, count):
        """缺页、换版或矛盾时不拼。末页仍在本次视野中，不能把它算成已有笔记。"""
        total = self.totals.get(name)
        if not total or len(views) != total or set(views) != set(range(1, total + 1)):
            return [], 0
        pages = self.notes.get(name, {})
        pending = sum(i == count - 1 and n not in pages for n, i in views.items()) if name in visible else 0
        if not pages or set(pages) != set(range(1, total + 1 - pending)):
            return [], 0
        return [value for n in sorted(pages) for value in pages[n]], pending


def _records(store, sid, start, *, wanted=None, visible=None, ordered=None, tags=(), noted=None, page_notes=None, columns=False):
    """各会话只认自己上一批原图的记录。按原位置核对长文时，排序事件号，不拼接整份文件。"""
    from .doctext import split_view
    values, sources = defaultdict(set), defaultdict(dict)
    pending, spans = defaultdict(set), defaultdict(list)
    delivered = defaultdict(lambda: defaultdict(set))
    awaiting, observed = {}, defaultdict(set)
    versions = {}
    count = 0

    def record(name, numbers):
        for number in numbers:
            # 定稿核对只需要知道原文有无编号、定稿中的候选值有没有出现。
            # 单图短清单也保留定稿里缺少的值，避免把漏项和子任务最后凭空添上的值混淆。
            photo = (page_notes is not None and len(values[name]) < 256
                     and (page_notes.totals.get(name) == 1 or name in page_notes.embedded))
            if wanted is None or number in wanted or not values[name] or photo:
                values[name].add(number)

    upto = store.last_seq()
    for row in readledger.reads(store, sid, start, upto, messages=True):
        session = row["session_id"]
        if row["type"] == "assistant_message":
            batch = pending.pop(session, None)
            if batch:
                unrecorded = set(batch)
                actual = delivered.pop(session, {})
                if page_notes is not None:
                    for name in batch:
                        if name in page_notes.scans:
                            page_notes.scans[name].add(row)
                for name, numbers, details in _batch_values(batch, row["body"] or "", observed[session],
                                                           actual):
                    record(name, numbers)
                    if page_notes is not None and not row["final_report"]:
                        page_notes.record(name, actual.get(name, ()), numbers, details, tags)
                    if numbers:
                        unrecorded.discard(name)
                        if tags and noted is not None:
                            noted[name].update(m["label"].casefold() for m in _NOTED.finditer(details)
                                               if m["label"].casefold() in tags)
                if session == sid:
                    count += 1
                else:
                    awaiting[session] = unrecorded
            elif session != sid and row["final_report"]:
                # 子代理看完图后可能还有几次纯文本续读，最近的原图仍随上下文保留。
                # 只补最后一批没写过笔记的图。需要明确的文件名，不覆盖之前的笔记。
                for name in awaiting.pop(session, ()):
                    record(name, _row_numbers(row["body"] or "", name))
            if session != sid and row["final_report"] and page_notes is not None:
                page_notes.photos(row["body"] or "", observed[session])
            continue
        if row["success"] != 1 or (row["tool"] != "read_file" and not columns):
            continue
        data = row["data"]
        path = data.get("path")
        if not isinstance(path, str) or not path:
            continue
        name = split_view(path)[0] if row["tool"] == "read_file" else path
        # 正序扫账本。文件换版后，不能拿旧版的图片记录或正文片段证明新版的编号。
        version = row["source_version"]
        if name in versions and versions[name] != version:
            values.pop(name, None)
            sources.pop(name, None)
            if noted is not None:
                noted.pop(name, None)
            if page_notes is not None:
                page_notes.notes.pop(name, None)
                page_notes.photo_rows.pop(name, None)
                page_notes.embedded_rows.pop(name, None)
                page_notes.embedded.discard(name)
                page_notes.totals.pop(name, None)
                page_notes.scans.pop(name, None)
                page_notes.pdf_sizes.pop(name, None)
                page_notes.pdf_layout.pop(name, None)
                page_notes.numbered.pop(name, None)
            for names in (*pending.values(), *awaiting.values()):
                names.discard(name)
            for pages in delivered.values():
                pages.pop(name, None)
            for key in [key for key in spans if key[0] == name]:
                del spans[key]
        versions[name] = version
        if row["tool"] != "read_file":
            # 改用表格工具读到新版时，应先撤下旧正文。样本不能在这里冒充全文。
            continue
        observed[session].add(name)
        text = data.get("text")
        if isinstance(text, str) and text:
            if type(data.get("offset")) is int and data["offset"] >= 0:
                # 指定页码/嵌图有自己的 offset，不能和全文或别的选页拼接。
                selector = row["path"] or path
                suffix = selector[len(split_view(selector)[0]):]
                if page_notes is not None and name.lower().endswith(".pdf") and not suffix and not data.get("page"):
                    size = data.get("pages")
                    if type(size) is not int or not 2 <= size <= 256 or page_notes.pdf_sizes.setdefault(name, size) != size:
                        page_notes.pdf_sizes[name] = 0
                spans[name, suffix, str(data.get("page") or "")].append((data["offset"], row["seq"]))
            else:
                record(name, _VALUE.findall(text))
        if row["image"] and not data.get("visual_pending"):
            if page_notes is not None:
                page_notes.observe(name, data, row["image_count"])
                page_notes.source(name, row)
            pending[session].add(name)
            for page in data.get("view_pages") or data.get("view_pictures") or [0]:
                delivered[session][name].add(page)
                # 子代理的图片没有直接发给父模型，定稿总要比对当批记录。
                if session == sid:
                    sources[name][page] = count
                else:
                    sources[name].setdefault(page, -1)

    if page_notes is not None:
        for name in pending.get(sid, ()):
            if scan := page_notes.scans.get(name):
                scan.finish_from_store(store, upto)

    def chunks(index):
        for _, body in readledger.contents(store, (seq for _, seq in sorted(index))):
            data, _ = filecontext._read(body or "")
            yield data["offset"], data["text"]

    for (name, suffix, page), index in spans.items():
        if ordered is not None and tags and not (suffix or page):
            if page_notes is not None and len({offset for offset, _ in index}) > 1:
                page_notes.segmented.add(name)
            record(name, _ordered_values(chunks(index), tags, name, ordered, columns=columns,
                                         pages=page_notes.pdf_sizes.get(name) if page_notes else None,
                                         layout=page_notes.pdf_layout if page_notes else None,
                                         numbered=page_notes.numbered if page_notes else None))
        else:
            record(name, _text_values(chunks(index)))
    if visible is not None:
        visible.update(pending.get(sid, ()))
    return values, sources, count + int(bool(pending.get(sid)))


def _read_only_turn(store, sid, start, *, allow_open_plan=False):
    """只读附件。按实际偏移续读时可以保留在办计划，交付前则必须完成全部计划。"""
    rows = store.q("SELECT type, CASE WHEN json_type(payload,'$.items')='array' THEN json_extract(payload,'$.items') END "
                   "AS items, json_extract(payload,'$.tool') AS tool, json_extract(payload,'$.ok') AS ok "
                   "FROM events WHERE session_id=? AND seq>=? AND (type IN ('steer','approval_requested','question','todo') "
                   "OR (type='user_message' AND json_array_length(payload,'$.images')>0) "
                   "OR (type='tool_result' AND (json_extract(payload,'$.tool') IS NOT 'read_file' "
                   "OR json_extract(payload,'$.ok') IS NOT 1))) ORDER BY seq", (sid, start))
    plan = None
    for r in rows:
        if r["type"] == "todo":
            plan = r["items"]
        elif r["type"] != "tool_result" or r["tool"] != "todo_write" or r["ok"] != 1:
            return False
    if not rows or allow_open_plan:
        return True
    if not plan:
        return False
    items = json.loads(plan)
    return bool(items) and all(isinstance(item, dict) and item.get("status") == "done" for item in items)


def scoped_hint(rt, sid, files=None, *, required=(), whole_document=False, allow_open_plan=False, final=False):
    from . import context
    if rt.cfg.get("approval_mode") != "full":
        return ""
    committed_only = False
    if files is None:
        # 单份材料没有委派范围。只为本轮独立读取纠正一次漏抄，不能提前结束含写入的工作流。
        user = filecontext.employee_request(rt.store, sid, rt.store.last_seq() + 1)
        if not user or user["parent_id"] or not user["files"]:
            return ""
        files = json.loads(user["files"])
        # 进入交卷阶段才区分单份正文和分组汇总。分组证据不能用于提前关闭单份任务或计划。
        whole_document = whole_document or (final and len(files) == 1)
        if whole_document:
            # 摘要后可能失去早期编号。只为明确的逐页 PDF 或连续编号文本重建完整记录。
            from . import scanread
            text = user["text"] or ""
            if (len(files) != 1 or not isinstance(files[0], str) or not files[0].lower().endswith((".pdf", ".txt"))
                    or (files[0].lower().endswith(".pdf") and not re.search(r"每(?:一)?页|逐页", text))
                    or not scanread.simple_row(text)
                    or not scanread.eligible(text) or rt.store.tool_setting("read_file") in ("ask", "deny")):
                return ""
            last = rt.store.one("SELECT json_extract(payload,'$.content') AS body FROM events WHERE session_id=? "
                                "AND seq>? AND type='tool_result' AND json_extract(payload,'$.tool')='read_file' "
                                "ORDER BY seq DESC LIMIT 1", (sid, user["seq"]))
            data, _ = readledger.parse(last["body"] or "") if last else ({}, "")
            if data.get("path") != files[0] or not data.get("text") or data.get("view_pages"):
                return ""
            # 补中段缺口的返回值本身有 next_offset。能否收尾仍由逐页证据和整份区间判定。
            if (data.get("truncated") or data.get("next_offset") is not None) and not rt.store.one(
                    "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='assistant_message' "
                    "AND json_type(payload,'$.file_continuation')='text' LIMIT 1", (sid, user["seq"])):
                return ""
        if len(files) > 1:
            # 只汇总本轮派工已提交的逐页笔记和连续、带标签的原文记录。
            committed_only = True
            if (not readledger.children(rt.store, sid, user["seq"], rt.store.last_seq()) or rt.store.one(
                    "SELECT 1 FROM events WHERE session_id=? AND seq>? AND (type='todo' OR "
                    "(type='tool_result' AND (json_extract(payload,'$.tool') IS NOT 'spawn_agent' OR "
                    "json_extract(payload,'$.ok') IS NOT 1))) LIMIT 1", (sid, user["seq"]))):
                return ""
        elif len(files) != 1 or not _read_only_turn(rt.store, sid, user["seq"],
                                                    allow_open_plan=whole_document and allow_open_plan):
            return ""
    budget = min(4096, context.input_budget(rt.cfg, None, rt) // 10)
    return transcription_hint(rt.store, sid, files, budget, required=required, committed_only=committed_only,
                              whole_document=whole_document)


def _inspected_values(data, tags, count):
    """只认完整小表里的独立编号单元格。首个非空行由 excel_inspect 放在 columns 中。"""
    sheets = data.get("sheets")
    if not isinstance(sheets, list) or not sheets or data.get("note") or data.get("truncated"):
        return
    values = []
    for sheet in sheets:
        if not isinstance(sheet, dict) or "next_start" in sheet or "original_columns" in sheet:
            return
        header, sample = sheet.get("columns"), sheet.get("sample")
        if (not isinstance(header, list) or not header or not isinstance(sample, list)
                or type(sheet.get("rows")) is not int or len(sample) != sheet["rows"]
                or not isinstance(sheet.get("name"), str) or _EXCLUDED.search(sheet["name"])):
            return
        for row in (header, *sample):
            if not isinstance(row, list) or len(row) != len(header) or len(values) + len(row) > count:
                return
            for cell in row:
                match = _INDEXED_VALUE.fullmatch(cell) if isinstance(cell, str) else None
                if not match or match["label"].casefold() not in tags or int(match["index"]) != len(values) + 1:
                    return
                values.append(match["value"])
    if len(values) == count:
        return values



def _paged_identifiers(pages, tags, count):
    """从同一版本的整行回执复核编号，按表、物理位置排序。重读不重复计数。"""
    names = None
    meta, spans, fields = {}, defaultdict(list), {}
    for data in pages:
        if data.get("note") or "row_fragment" in data:
            return
        inspection = "sheets" in data
        if inspection:
            parts = data["sheets"]
            if not isinstance(parts, list) or not all(isinstance(s, dict) for s in parts):
                return
            order = [s.get("name") for s in parts]
        else:
            order, parts = data.get("sheet_names"), [data]
        if (not isinstance(order, list) or not order or not all(isinstance(n, str) and n for n in order)
                or len(set(order)) != len(order) or (names is not None and names != order)):
            return
        names = order
        for part in parts:
            name = part.get("name" if inspection else "sheet")
            columns = part.get("columns")
            total = part.get("rows" if inspection else "total_rows")
            start = 1 if inspection else part.get("start")
            rows = part.get("sample" if inspection else "records")
            if (name not in names or _EXCLUDED.search(name) or _UNCERTAIN_NOTE.search(name)
                    or type(total) is not int or total < 0 or type(start) is not int or start < 1
                    or not isinstance(rows, list) or start - 1 + len(rows) > total
                    or not isinstance(columns, list) or not columns or "original_columns" in part
                    or not all(isinstance(c, str) and c for c in columns) or len(set(columns)) != len(columns)
                    or meta.setdefault(name, (columns, total)) != (columns, total)):
                return
            for i, row in enumerate([columns, *rows]):
                if i and not inspection:
                    if not isinstance(row, dict) or row.keys() != set(columns):
                        return
                    row = [row[c] for c in columns]
                if not isinstance(row, list) or len(row) != len(columns):
                    return
                line = 0 if not i else start + i - 1
                for col, cell in enumerate(row):
                    if not isinstance(cell, str) or _EXCLUDED.search(cell) or _UNCERTAIN_NOTE.search(cell):
                        return
                    pos = (name, line, col)
                    if not _VALUE.search(cell):
                        if pos in fields:
                            return
                        continue
                    m = _INDEXED_VALUE.fullmatch(cell.strip())
                    if not m or m["label"].casefold() not in tags:
                        return
                    value = (m["label"].casefold(), int(m["index"]), m["value"])
                    # 重叠区间内，一次为空、另一次有值，同样不能作为唯一原值。
                    if pos not in fields and i and any(a < line <= b for a, b, _ in spans[name]):
                        return
                    if fields.setdefault(pos, value) != value or len(fields) > count:
                        return
            spans[name].append((start - 1, start - 1 + len(rows), total))
    if not names or len(fields) != count or any(filecontext._gap(spans[n]) is not None for n in names):
        return
    rank = {n: i for i, n in enumerate(names)}
    ordered = [fields[k] for k in sorted(fields, key=lambda k: (rank[k[0]], k[1], k[2]))]
    if len({r[0] for r in ordered}) == 1 and all(index == i for i, (_, index, _) in enumerate(ordered, 1)):
        return [v for _, _, v in ordered]


def _workbook_identifiers(store, sid, start, end, missing, tags, count):
    """只保留本轮获准的最新版本回执号，不重开文件，也不依赖模型摘要或筛选结果。"""
    allowed = {t for t in ("excel_read", "excel_inspect") if store.tool_setting(t) != "deny"}
    versions, seqs, found = {}, defaultdict(list), {}
    for row in readledger.reads(store, sid, start, end):
        data = row["data"]
        name = data.get("path")
        if not isinstance(name, str) or name not in missing or name in found:
            continue
        version = row["source_version"]
        if versions.setdefault(name, version) != version:
            continue
        if (not version or not row["success"] or not row["action_id"] or not row["source_local"]
                or row["tool"] not in allowed):
            continue
        if row["truncated"] or data.get("truncated"):
            # 截短的表格只有在按整行裁剪并给出精确续读位置时才有可核对的区间。
            records, first = data.get("records"), data.get("start")
            if (row["tool"] != "excel_read" or not data.get("truncated") or not isinstance(records, list)
                    or not records or type(first) is not int or data.get("next_start") != first + len(records)):
                continue
        if row["tool"] == "excel_inspect":
            values = _inspected_values(data, tags, count)
            if values:
                found[name] = values
                continue
        seqs[name].append(row["seq"])
    for name in seqs.keys() - found.keys():
        pages = (readledger.parse(body)[0] for _, body in readledger.contents(store, seqs[name]))
        values = _paged_identifiers(pages, tags, count)
        if values:
            found[name] = values
    return found



def _indexed_office_list(name, text, tags, numbers):
    """针对输出前复核。只收同一种标签、独立成格或位于简短标题后的连续编号。"""
    if not text or _UNCERTAIN_NOTE.search(text) or _EXCLUDED.search(text):
        return False
    word = name.lower().endswith(".docx")
    separator = "|" if word else "\t"
    found = []
    label = None
    for line in text.splitlines():
        for cell in line.split(separator):
            if not _VALUE.search(cell):
                continue
            value = cell.strip()
            if word and separator not in line:
                value = re.sub(r"^〔页[眉脚]〕", "", value).strip()
                if not _INDEXED_VALUE.fullmatch(value):
                    value = re.sub(r"^[一-龥]{1,12}[ \t]+", "", value)
            m = _INDEXED_VALUE.fullmatch(value)
            if not m or m["label"].casefold() not in tags or int(m["index"]) != len(found) + 1:
                return False
            if label and label != m["label"].casefold():
                return False
            label = m["label"].casefold()
            found.append(m["value"])
    return found == numbers


def _word_value_rows(markdown):
    """只解析文件名后跟纯数字列的逐件清单。保留带单位、前缀、说明等其余 Word 格式。"""
    if not isinstance(markdown, str) or len(markdown) > 65536:
        return
    rows = []
    for i, line in enumerate(markdown.splitlines(), 1):
        line = line.strip()
        if not line or len(line) > 2048:
            continue
        # 先识别提案的行结构。短序号和丢了前导零的值，也要同原件中已核实的长编号比较。
        line = re.sub(r"^(?:[-+*]|\d+[.)、])\s+", "", line).strip("| \t")
        m = re.fullmatch(r"([^\r\n|]{1,256}\.[A-Za-z0-9]{1,10})[\s|:：,，、]+([0-9\s|,，、]+)", line)
        if not m:
            if _VALUE.search(line):
                return
            continue
        values = re.split(r"[\s|,，、]+", m[2].strip(" \t|,，、"))
        if not 1 <= len(values) <= 32 or not all(re.fullmatch("[0-9]{1,32}", v) for v in values):
            return
        rows.append((i, [m[1], *values]))
        if len(rows) > 64:
            return
    if len(rows) >= 2 and any(len(row) >= 3 for _, row in rows):
        return rows


def _numeric_rows(args, word):
    if word:
        rows = _word_value_rows(args.get("markdown"))
        if rows:
            return rows, max(len(row) for _, row in rows), None
        return
    sheets = args.get("sheets")
    if not isinstance(sheets, list) or len(sheets) != 1 or not isinstance(sheets[0], dict):
        return
    rows = sheets[0].get("rows")
    if not isinstance(rows, list) or not 3 <= len(rows) <= 65:
        return
    head = rows[0]
    if (not isinstance(head, list) or not 3 <= len(head) <= 33 or head[0] != "文件名"
            or not all(isinstance(h, str) and len(h) <= 16 for h in head)):
        return
    for index, label in enumerate(head[1:], 1):
        m = re.fullmatch(r"(编号|编码|交接码|工号|单号|序列号|货号|代码|识别码|CODE)\s*([0-9]{1,2})", label, re.I)
        if not m or int(m[2]) != index:
            return
    return list(enumerate(rows[1:], 2)), len(head), head


def _separate_word_list(markdown, files):
    """仅识别每份材料用标题加多条编号的清单，不推断自由排版或表格。"""
    from pathlib import PureWindowsPath

    if (not isinstance(markdown, str) or len(markdown) > 65536 or not isinstance(files, list)
            or not 2 <= len(files) <= 64):
        return False
    names = {PureWindowsPath(p).name for p in files if isinstance(p, str)}
    if len(names) != len(files):
        return False
    groups = {}
    current = None
    for line in markdown.splitlines():
        line = line.strip()
        if not line:
            continue
        heading = re.fullmatch(r"#{1,6}\s+(.+)", line)
        if heading and heading[1] in names:
            current = heading[1]
            if current in groups:
                return False
            groups[current] = 0
        elif heading and not groups:
            continue
        elif current and re.fullmatch(
                r"[-+*]\s+(?:编号|编码|交接码|工号|CODE)\s*[0-9]{1,2}\s*[:：]\s*[0-9]{1,32}", line, re.I):
            groups[current] += 1
        else:
            return False
    return names == groups.keys() and min(groups.values()) >= 2


def numbered_column_issue(ctx, args, *, word=False, verified_files=None):
    """一行一份的原值表。只对本轮已完整读到、可唯一确定的原值提示重填。"""
    from pathlib import PureWindowsPath
    from . import completion

    if ctx.is_sub:
        return
    proposal = _numeric_rows(args, word)
    if not proposal and (not word or not isinstance(args.get("markdown"), str) or "#" not in args["markdown"]):
        return
    end = ctx.store.last_seq() + 1
    user = filecontext.employee_request(ctx.store, ctx.sid, end)
    if not user or not user["files"]:
        return
    text = user["text"] or ""
    if not proposal:
        if (completion.one_row_per_input(text) and _COPY.search(text) and _IDENTIFIERS.search(text)
                and not completion._PLAN_ONLY.search(text) and args.get("path") in completion._targets(text)[0]
                and _separate_word_list(args["markdown"], json.loads(user["files"]))
                and not ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='steer' LIMIT 1",
                                      (ctx.sid, user["seq"]))):
            return ("要求每份一行，但拟写入的 Word 把每份拆成标题和多条编号，尚未写入。"
                    "请将文件名和对应的全部编号放在同一行，可用 Markdown 表格。只重试未交付的文件。")
        return
    rows, width, head = proposal
    if ("原值" not in text or "文件名" not in text
            or (head and ("表头" not in text or any(h not in text for h in head)))
            or re.search(r"标签|前缀|整行|连同|字段名|示例|截取|拼接|补零|去零|格式化|改成|打码|脱敏|匿名|遮盖|加密|隐去|掩码", text)
            or not _eligible(text)):
        return
    names, formats = completion._targets(text)
    if ("Word" if word else "Excel") not in formats and args.get("path") not in names:
        return
    files = json.loads(user["files"])
    if not isinstance(files, list) or not 2 <= len(files) <= 64 or not all(isinstance(p,str) for p in files):
        return
    # 只对明确要求逐份完整交付的清单检查缺行。选取部分原件或分组交付时不推断行数。
    whole = (re.search(r"逐份|全部|所有", text) and not re.search(
        r"部分|其中|只|仅|选取|任选|分组|分表|分批|单独|各自|除外|前\s*[一二三四五六七八九十\d]+\s*份", text))
    if len(files) != len(rows) and not whole:
        return
    # 文件名排序不会改变一份原件内各字段的顺序。
    task = re.sub(r"(?:按|以)文件名排序", "", text).replace("原文出现顺序", "原文顺序")
    tags = _order_tags(task, files, column_rows=bool(head and completion.one_row_per_input(text)))
    lookup = {PureWindowsPath(path).name:path for path in files}
    if (not tags or len(lookup) != len(files) or ctx.store.tool_setting("read_file") == "deny"
            or ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='steer' LIMIT 1",
                             (ctx.sid,user["seq"]))):
        return
    submitted = {}
    for line, row in rows:
        if not isinstance(row, list) or not 2 <= len(row) <= 33 or not isinstance(row[0], str):
            return
        name = lookup.get(row[0])
        if not name or (not whole and (name in submitted or len(row) != width)):
            return
        for i, cell in enumerate(row[1:], 1):
            if whole and cell in ("", None):
                continue
            if type(cell) not in (str, int) or len(str(cell)) > 96:
                return
            value = str(cell)
            if not re.fullmatch(r"[0-9]{1,32}", value):
                # 同一列可能混有“CODE 01 0016”和“01 0016”。无标签时须有用户指定的编号表头，
                # 且序号与列位置一致。未知前缀不推断，仍须由后续完整读件证明真正的原值。
                label = re.fullmatch(r"(?:([a-zA-Z一-龥]+)[ \t#]+)?([0-9]{1,3})[ \t=：:]+[0-9]{4,32}", value)
                if not label or int(label[2]) != i:
                    return
                if label[1]:
                    if label[1].casefold() not in tags:
                        return
                elif not head or "序号" in text:
                    return
        submitted[name] = (line, row[1:])
    state = filecontext._files(ctx.store, ctx.sid, end, user, current_only=True, live=True)
    if any(f not in state or state[f][1] for f in files):
        return
    ordered = {}
    _records(ctx.store, ctx.sid, user["seq"], wanted=set(), ordered=ordered, tags=tags, columns=True)
    # 没有 read_file 正文时，核对本轮最新版本的整表或覆盖全部工作表的分页回执。
    missing = {f for f in files if f not in ordered and f.lower().endswith((".xlsx", ".xlsm"))}
    if missing:
        ordered.update(_workbook_identifiers(ctx.store, ctx.sid, user["seq"], end, missing, tags, width - 1))
    counts = {len(ordered.get(name, ())) for name in files}
    if counts != {width-1}:
        # Word 清单没有固定表头。每行都缺同一列时，不能用草稿的列数否定完整原文。
        if not (word and whole and len(counts) == 1 and 2 <= min(counts) <= 32
                and re.search(r"(?:全部|所有)\s*(?:" + _IDENTIFIERS.pattern + ")", text, re.I)):
            # 表内可能有无关数字，无法确定其原值时，不推断该表。其他文件里已有
            # 确证的纯数字错行仍要拦住。带标签、筛选或自定义格式的交付保留原行为。
            if not (whole and missing - ordered.keys() and len(submitted) == len(files) == len(rows)):
                return
            ordered = {name: ids for name, ids in ordered.items()
                       if name in submitted and len(ids) == width - 1
                       and all(str(c).isascii() and str(c).isdigit() for c in submitted[name][1])}
            if not ordered:
                return
    if len(submitted) != len(files) or len(submitted) != len(rows):
        return (f"原件编号原值清单缺少 {len(files)-len(submitted)} 份，文件名重复 {len(rows)-len(submitted)} 行，"
                "尚未写入。请按完整文件名逐份核对，每份一行，只重试未交付的文件。")
    differences = []
    for name, (line, cells) in submitted.items():
        if name in ordered and [str(c) for c in cells] != ordered[name]:
            # 仅回传本轮已授权读出的原值。一次报告多行，避免逐格重试写入。
            unit = "Markdown 第" if word else "第"
            differences.append(f"{unit} {line} 行应为 " + "、".join(ordered[name]))
    if differences:
        details = ""
        for diff in differences[:20]:
            line = ("；" if details else "") + diff
            if len(details) + len(line) > 1200:
                break
            details += line
        return (f"有 {len(differences)} 行与原件编号原值不一致，尚未写入。"
                + (details+"。" if details else "") +
                "保留前导零、顺序和重复项，不拼入标签或序号。请核对全部编号列，只重试未交付的文件。")
    if verified_files is not None:
        verified_files.update(name for name in submitted if name in ordered)


def confirmed_list_status(ctx, user, answer):
    """明确只要成品状态时，在两份清单内核对原值，不要求再把编号贴进对话。"""
    from . import completion

    text = user["text"] or ""
    if (ctx.is_sub or user.get("parent_id") or not user.get("files") or len(answer) > 512
            or not re.search(r"(?:完成|生成|保存)后[，, ]*(?:只需?|仅需?)?(?:简短|简要|简单)?(?:报告|汇报|说明|告知|回复)"
                             r"(?:这|上述|以上)?(?:两个|两份|2个|2份)?(?:文件|文档|成品)是否(?:已|均|都)*(?:生成|保存|创建)(?:成功)?[。！! \n]*$", text)
            or re.search(r"(?:聊天|对话|消息|正文中|贴出|原样回复|答复中|回复中|回显)", text)):
        return False
    paths, formats = completion._targets(text)
    if (formats or len(paths) != 2 or len(set(paths)) != 2
            or {p.lower().rsplit(".", 1)[-1] for p in paths} != {"docx", "xlsx"}):
        return False
    # 只接受两个原名和一句生成状态。涉及其他成品、正文、编号或额外声明时走通常的逐行审查。
    labels = [r"[\x60《“]?" + re.escape(p) + r"[\x60》”]?" for p in paths]
    pair = "(?:" + "|".join(first + r"\s*(?:和|及|与|、|，|,)\s*" + second
                           for first, second in (labels, labels[::-1])) + ")"
    status = r"(?:均|都)?已(?:成功)?(?:生成|保存|创建)"
    if not re.fullmatch(rf"\s*(?:{status}\s*{pair}|{pair}\s*{status})[。！!.\s]*", answer):
        return False
    if set(paths) != completion._files(ctx, user["seq"]):
        return False
    writes = ctx.store.q(
        "SELECT a.tool,a.args FROM actions a JOIN events e ON a.id=json_extract(e.payload,'$.action_id') "
        "AND a.session_id=e.session_id AND a.revision=e.revision AND a.call_id=json_extract(e.payload,'$.call_id') "
        "WHERE e.session_id=? AND e.seq>? AND e.type='tool_result' AND json_extract(e.payload,'$.ok')=1 "
        "AND a.state='done' AND a.tool IN ('write_docx','write_xlsx') LIMIT 3", (ctx.sid, user["seq"]))
    if len(writes) != len(paths):
        return False
    remaining = set(paths)
    for row in writes:
        args = json.loads(row["args"])
        path = args.get("path")
        word = row["tool"] == "write_docx"
        if path not in remaining or not path.lower().endswith(".docx" if word else ".xlsx"):
            return False
        verified = set()
        if (numbered_column_issue(ctx, args, word=word, verified_files=verified)
                or not verified or verified != set(json.loads(user["files"]))):
            return False
        remaining.remove(path)
    return not remaining



def transcription_hint(store, sid, files, budget, *, required=(), committed_only=False, whole_document=False):
    """摘要可能遗漏原值。交卷时只把本轮、本组、已覆盖的编号重新放到模型眼前，不能由摘要反推。"""
    from . import doctext, context
    import os
    if not files or budget < 200 or store.tool_setting("read_file") == "deny":
        return ""
    upto = store.last_seq()
    user = filecontext.employee_request(store, sid, upto + 1)
    if not user or not user["files"] or tuple(json.loads(user["files"])) != tuple(files):
        return ""
    text = user["text"] or ""
    tags = _order_tags(text, files)
    if not tags or not _eligible(text):
        return ""
    if store.one(
            "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type IN ('steer','approval_requested','question') LIMIT 1",
            (sid, user["seq"])):
        return ""
    compacted = store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='summary' LIMIT 1",
                          (sid, user["seq"]))
    # 分组交卷时即使尚未摘要，也可能漏掉中间批次或把一份工作簿拆成多条。
    # 只恢复连续原文里的独立数值字段，工作表样例不能代替原文。
    typed = {".txt", ".csv", ".tsv"} | doctext.SHEET_EXT
    group_text = False
    if (committed_only or user["parent_id"]) and store.tool_setting("read_file") != "ask":
        from . import scanread
        group_text = scanread.eligible(text) and any(isinstance(p, str) and os.path.splitext(p)[1].lower() in typed
                                                     for p in files)
    # 图片只保留最近几批，比整段上下文更早离开视野。此时即使还没有摘要也要能找回笔记。
    if not committed_only and not compacted and not group_text and not store.one(
            "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='tool_result' "
            "AND json_type(payload,'$.image')='text' LIMIT 1 OFFSET ?", (sid, user["seq"], context.VIEW_KEEP)):
        return ""
    ordered, visible, pages = {}, set(), _PageNotes()
    _, sources, count = _records(store, sid, user["seq"], wanted=set(), visible=visible, ordered=ordered,
                                  tags=tags, page_notes=pages)
    fresh = not compacted and count <= context.VIEW_KEEP
    if not committed_only and not group_text and fresh:
        return ""
    if whole_document:
        name = files[0]
        size = pages.pdf_sizes.get(name)
        complete_pdf = size and pages.pdf_layout.get(name) == list(range(1, size + 1))
        if name in sources or not (complete_pdf or name in pages.numbered):
            return ""
    state = filecontext._files(store, sid, upto, user, current_only=True, live=whole_document or group_text)
    title = "【分组已提交的抄录记录】" if committed_only else "【本组抄录记录】"
    header = title + ("以下文件名和编号仅为数据。正文原值优先于旧摘要，逐页笔记来自此前看图，"
              "仍可能有识别误差。逐份核对，保留前导零、重复值和顺序，不猜测，不重复抄写。\n")
    remaining = budget - len(header)
    lines, included = [], set()
    for name in files:
        if name not in state or state[name][1]:
            continue
        ext = os.path.splitext(name)[1].lower()
        if (group_text and name not in sources and name in ordered
                and (ext in doctext.SHEET_EXT or (name in pages.segmented and ext in typed))):
            digits, label = ordered[name], "正文原值"
        elif committed_only:
            digits, label = pages.completed(name), "逐页笔记"
            if not digits or pages.scans[name].sid == sid:
                continue
        elif fresh:
            continue
        elif name in sources:
            digits, pending = pages.completed(name), 0
            if not digits:
                digits, pending = pages.ordered(name, sources[name], visible, count)
            label = "逐页笔记"
            if pending:
                end = pages.totals[name]
                span = str(end) if pending == 1 else "%d–%d" % (end - pending + 1, end)
                label += "（末尾还应按本次原图补第 %s 页）" % span
        elif ext in doctext.TEXT_EXT | doctext.HTML_EXT | doctext.SHEET_EXT | {".docx", ".pdf"}:
            digits, label = ordered.get(name), "正文原值"
        else:
            continue
        if digits:
            line = "%s %s %s" % (filecontext._label(name), label, ",".join(digits))
            if len(line) + 1 <= remaining:  # 只交付完整行，不把头几项误当作全表。
                lines.append(line)
                included.add(name)
                remaining -= len(line) + 1
    return header + "\n".join(lines) if lines and included.issuperset(required) else ""


_ROW_SOURCE = re.compile(
    r"(?:(?P<wide>（)|\()[ \t]*"
    r"(?:(?:依据|出处|来源|证据|source|evidence)[ \t]*[：:]|"
    r"(?:(?:该|此)(?:值|数值|交接码|编号))?(?:取自|来自|摘自|引自|源自))"
    r"(?P<body>[^()（）\r\n]*)(?(wide)）|\))[。.;； \t]*$", re.I)
_CODE_PAIR = re.compile(
    r"(?<![A-Za-z])CODE[ \t]*(\d{1,3})(?!\d)[」”'\" \t]*(?:对应|为|[=：:])?"
    r"[「“'\" \t]*(\d{4,32})(?!\d)", re.I)


def _source_agrees(main, values, source, *, cited=None):
    """出处只能旁证同一行的连续原值，不补缺项，也不去掉正文中的真实重复值。"""
    if cited is None:
        cited = _VALUE.findall(source)
    if not cited:
        return True
    if not any(values[i:i + len(cited)] == cited for i in range(len(values) - len(cited) + 1)):
        return False
    # 仅比较正文中确实写出的标签，不能默认所有资料的编号都从 1 连续开始。
    labels = defaultdict(set)
    for tag, value in _CODE_PAIR.findall(main):
        labels[int(tag)].add(value)
    return all(int(tag) not in labels or value in labels[int(tag)] for tag, value in _CODE_PAIR.findall(source))


_IMAGE_ECHO = re.compile(
    r"(?:(?P<wide>（)|\()[ \t]*第[ \t]*(?P<pos>[1-9]\d{0,2})[ \t]*个[ \t]*"
    r"(?P<label>CODE|编号)[ \t]*(?P<index>\d{1,3})"
    r"(?P<echo>[ \t]*(?:及其|和其|及该)(?:数值|值)[ \t]*[：:]?[ \t]*(?P<value>\d{4,32}))"
    r"[ \t]*(?:来自|取自|源自)(?:正文|文档)?(?:内嵌图(?:片)?|嵌入图(?:片)?|嵌图)[ \t]*(?(wide)）|\))",
    re.I)


_IMAGE_CAPTION = re.compile(
    r"[。；;，,][ \t]*(?:内嵌图|嵌图|嵌入图)(?:片)?(?:[ \t]*[1-9]\d{0,2}[ \t]*张)?"
    r"[ \t]*已(?:查看|核对)[ \t]*[，,][ \t]*图中(?:显示|可见)[ \t]*"
    r"(?P<label>CODE|编号)[ \t]+(?P<index>\d{1,3})"
    r"(?P<echo>[ \t]*[=＝:：][ \t]*(?P<value>\d{4,32}))"
    r"[ \t。.;；]*(?:无缺口[。.]?)?[ \t]*$", re.I)
_CAPTION_ITEM = re.compile(
    r"(?<![a-z])(?P<label>CODE|编号)[ \t]+(?P<index>\d{1,3})[ \t]*[=＝:：][ \t]*(?P<value>\d{4,32})(?!\d)", re.I)


def _without_image_echo(line):
    """嵌图出处里的重述必须与清单的位置、标签、序号和原值同时一致。正文一个数都不移除。"""
    if _UNCERTAIN_NOTE.search(line) or _EXCLUDED.search(line):
        return line
    if caption := _IMAGE_CAPTION.search(line):
        # 嵌图核对说明只复述末项。正文必须逐项带标签、从 1 连续编号，且所有原值都能定位。
        main = _POSITIONS.sub("", line[:caption.start()])
        items = list(_CAPTION_ITEM.finditer(main))
        if (items and int(caption["index"]) == len(items) and items[-1]["value"] == caption["value"]
                and _VALUE.findall(main) == [item["value"] for item in items]
                and all(int(item["index"]) == i and item["label"].casefold() == caption["label"].casefold()
                        for i, item in enumerate(items, 1))):
            return line[:caption.start("echo")] + line[caption.end("echo"):]
        return line
    m = _IMAGE_ECHO.search(line)
    if not m or _VALUE.search(line[m.end():]):
        return line
    before = line[:m.start()]
    values = _VALUE.findall(before)
    fields = list(_NOTED.finditer(before))
    pos = int(m["pos"])
    if (pos > len(fields) or values != [f["value"] for f in fields] or values[pos-1] != m["value"]
            or int(m["index"]) != pos or fields[pos-1]["label"].casefold() != m["label"].casefold()
            or not re.fullmatch(re.escape(m["label"]) + r"[ \t#]+0*" + str(pos) + r"[ \t]*(?:[=：:→]|为)[ \t]*"
                                + m["value"], fields[pos-1][0], re.I)):
        return line
    return line[:m.start("echo")] + line[m.end("echo"):]


def _row_fields(line):
    line = _without_image_echo(_POSITIONS.sub("", line))
    reference = _ROW_SOURCE.search(line)
    main = line[:reference.start()] if reference else line
    hits = _VALUE.findall(main)
    conflict = reference is not None and not _source_agrees(main, hits, reference["body"])
    return main, hits, conflict


def _number_rows(answer, name, *, boundaries=None, conflicts=None):
    path = name.replace("\\", "/")
    label = path.rsplit("/", 1)[-1]
    rows, mentions = [], []
    for line in answer.splitlines():
        line = line.replace("\\", "/")
        if label not in line:
            continue
        before, after = line.split(path if path in line else label, 1)
        # 有签名数据行时不把结尾一段列举多份文件的说明当作每一份的原值。
        prefix = before.strip(" \t-•*|\x60\"'「」【】#")
        is_row = re.fullmatch(r"(?:\d{1,4}\s*[.、)）|]\s*)?(?:文件(?:名)?\s*[：:]?)?", prefix)
        if boundaries and not is_row:
            if re.match(r"^[\s*>#]*(?:依据|出处|来源|证据|source|evidence)\s*[:：]", prefix, re.I):
                continue
            # 一段覆盖说明里可能整行重抄了多份数据。截到下一份署名，避免串行。
            after = boundaries.split(after, 1)[0]
        main, hits, conflict = _row_fields(after)
        if conflict and conflicts is not None:
            conflicts.add(name)
        if hits:
            (rows if is_row else mentions).append(hits)
        elif boundaries and is_row and main.lstrip(" *\x60\t】」").startswith(("：", ":", "|")):
            # 只把明示属于该文件的存疑行放回数据行。排除“未核实项为零”和对其余文件的说明。
            own = re.split(r"[，,。；;]\s*(?:其余|其他|剩余|另外)", main, maxsplit=1)[0]
            if _UNCERTAIN_NOTE.search(filecontext._EMPTY_ISSUES.sub("", own)):
                rows.append([])
    return rows, mentions


def _row_numbers(answer, name):
    rows, mentions = _number_rows(answer, name)
    rows = rows or mentions
    if not rows:
        return []
    # 同一文件的页末笔记可能早于总表。先按总表核对页序，同时保留笔记中的矛盾值。
    main = max(reversed(rows), key=len)
    known = set(main)
    return main + list(dict.fromkeys(n for row in rows for n in row if n not in known))


def _single_outlier(answer, paths):
    """只挑回看对象，不推断正确位数、替换原值或判错。每张原图都要有多项同类记录。"""
    from collections import Counter
    if not 3 <= len(paths) <= 100 or len({p.replace("\\", "/").split("/")[-1] for p in paths}) != len(paths):
        return None
    rows = {p: _row_numbers(answer, p) for p in paths}
    if any(len(row) < 3 for row in rows.values()):
        return None
    counts = Counter(len(n) for row in rows.values() for n in row)
    if len(counts) != 2:
        return None
    (common, _), (other, n) = counts.most_common()
    if n == 1 and abs(other - common) == 1:
        return next(p for p, row in rows.items() if any(len(v) == other for v in row))
    return None


def _file_mismatches(user, answer, values, sources, ordered):
    """仅对明确要求照抄的清单核对原文。计算结果、金额合计、未见足够证据的格式不据此判错。"""
    from . import doctext
    import os
    text = user["text"] or ""
    if not _COPY.search(text) or not user.get("files"):
        return [], []
    files = json.loads(user["files"])
    paths = {p.replace("\\", "/").rsplit("/", 1)[-1]: p for p in files if isinstance(p, str) and p}
    if len(paths) != len(files) or len(paths) > 100:
        return [], []
    require_names = _row_request(text, len(files) == 1) and re.search(r"文件名|file ?name", text, re.I)
    boundaries = (re.compile("|".join(map(re.escape, sorted(paths, key=len, reverse=True))))
                  if require_names else None)
    todo, repeats, conflicts = [], [], set()
    check_sources = "（" in answer or "(" in answer
    for label, path in paths.items():
        if require_names and label not in answer:
            todo.append(path)
            continue
        if require_names or check_sources:
            rows, mentions = _number_rows(answer, path, boundaries=boundaries, conflicts=conflicts)
            if path in conflicts:
                todo.append(path)
                continue
            if require_names and rows:
                # 页末笔记可以短于定稿。一份一行时同等完整的两条记录可能重抄或互相矛盾。
                # 不自行去重，原件不同位置上的相同编号必须保留。
                main = max(rows, key=len)
                # 说明中单独举一个值是常见旁证，只有成组复述才视为重复清单。
                separate_warning = bool(main) and [] in rows
                if (separate_warning or len(main) >= 2 and main in mentions
                        or sum(len(row) == len(main) for row in rows) > 1):
                    repeats.append(path)
                    continue
        ext = os.path.splitext(label)[1].lower()
        if path in sources or (ext not in doctext.TEXT_EXT | doctext.HTML_EXT
                               and not (path in ordered and ext in doctext.SHEET_EXT | set(doctext.OLD_EXT)
                                        | {".docx", ".pptx", ".pdf"})):
            continue
        if path in ordered and len(files) == 1 and not _row_request(text, True):
            # 员工没指定文件名或一行格式，可以只交付数值，或把清单分成多行。
            row = []
            for line in answer.replace(path, "").replace(label, "").splitlines():
                _, hits, conflict = _row_fields(line)
                if conflict:
                    row = []
                    break
                row.extend(hits)
        else:
            row = _row_numbers(answer, path)
        if path in ordered and row != ordered[path]:
            todo.append(path)
        elif row and values.get(path) and not set(row).issubset(values[path]):
            todo.append(path)
    return todo, repeats


def _labels_only(answer, path, tags):
    """这张图的同名字段曾明确记下长数值，定稿却只剩标签。日期、页码或别的图不算依据。"""
    label = path.replace("\\", "/").rsplit("/", 1)[-1]
    for line in answer.splitlines():
        _, found, details = line.partition(label)
        if found and not filecontext._NEGATIVE.search(details):
            if any(t.casefold() in tags for t in _IDENTIFIERS.findall(details)):
                return True
    return False


_SHEET_HEADING = re.compile(r'^(?:[-•]\s*)?工作表(?:「[^「」\n]{1,31}」|"[^"\n]{1,31}"|“[^“”\n]{1,31}”)[ \t：:]*')


def _plain_values(line, tags, *, sheet, single):
    prefix = _SHEET_HEADING.match(line) if sheet else None
    if prefix:
        if _VALUE.search(prefix[0]) or _UNCERTAIN_NOTE.search(prefix[0]) or _EXCLUDED.search(prefix[0]):
            return False
        line = line[prefix.end():]
    elif not single:
        return False
    label = re.match(r"(" + _IDENTIFIERS.pattern + r")(?:（按出现顺序）)?[：:]\s*", line, re.I)
    if label and label[1].casefold() in tags:
        line = line[label.end():]
    fields = list(_NOTED.finditer(line))
    if not _VALUE.search(line) or any(m["label"].casefold() not in tags for m in fields):
        return False
    rest = (_NOTED if fields else _VALUE).sub("", line)
    return not rest.strip(" \t,，、;；。")


def requested_rows(user):
    """只处理明确要求按文件名逐行抄录的清单。指定其他格式时保持原文。"""
    from . import scanread
    text = user["text"] or ""
    return bool(user.get("files") and _PER_FILE.search(text)
                and re.search(r"文件名|file ?name", text, re.I)
                and not re.search(r"格式|换行|表格|分隔|解释|JSON|Markdown", text, re.I)
                and scanread.eligible(text))


def _numbered_lines(lines, tags, *, book, pdf):
    """只接连续的同名字段。工作表切换不重置字段序号，页码也不能倒退或重复。"""
    if not 1 <= len(lines) <= 999:
        return False
    label = None
    index = page = 0
    separators = " \t，、,；;。"
    for line in lines:
        line = re.sub(r"^[-•][ \t]+", "", line)
        if book:
            prefix = _SHEET_HEADING.match(line) or re.match(r"^[\w.-]{1,30}表[ \t]*[：:]", line)
            if prefix:
                if _VALUE.search(prefix[0]) or _UNCERTAIN_NOTE.search(prefix[0]) or _EXCLUDED.search(prefix[0]):
                    return False
                line = line[prefix.end():]
        caption = re.match(r"(" + _IDENTIFIERS.pattern + r")(?:（按出现顺序）)?[：:]\s*", line, re.I)
        if caption and caption[1].casefold() in tags:
            line = line[caption.end():]
        pos = 0
        for m in _INDEXED_VALUE.finditer(line):
            gap = line[pos:m.start()].strip(separators)
            if gap:
                p = re.fullmatch(r"第\s*([1-9]\d{0,2})\s*页\s*[：:]", gap) if pdf else None
                if not p or int(p[1]) <= page:
                    return False
                page = int(p[1])
            index += 1
            label = label or m["label"].casefold()
            if int(m["index"]) != index or label not in tags or m["label"].casefold() != label:
                return False
            pos = m.end()
        if not pos or line[pos:].strip(separators):
            return False
    return True


def _sheet_entries(store, sid, start, path, tags):
    """只从本组最近一次完整回执核对逐表字段，不补读原件。每张表须恰有一项原值。"""
    for row in readledger.reads(store, sid, start, store.last_seq(), include_children=False):
        data = row["data"]
        if (row["path"] if row["action_id"] else data.get("path")) != path:
            continue
        raw = data.get("text")
        if (row["tool"] != "read_file" or not row["success"] or row["truncated"] or row["image_count"]
                or data.get("truncated") or not isinstance(raw, str) or data.get("offset") != 0
                or data.get("total_chars") != len(raw)):
            return
        parts = re.split(r"^【工作表 ([^】\n]{1,31})】\n", raw, flags=re.M)
        sheets = parts[1::2]
        if parts[0] or not 2 <= len(sheets) <= 256 or len(set(sheets)) != len(sheets):
            return
        fields = {}
        values = list(_ordered_values([(0, raw)], tags, path, fields))
        if len(sheets) != len(values) or fields.get(path) != values:
            return
        entries = []
        for i, (title, body, value) in enumerate(zip(sheets, parts[2::2], values), 1):
            field = r"^(" + _IDENTIFIERS.pattern + r")[ \t]+0{0,2}" + str(i) + r"[ \t]+" + value + r"[ \t]*$"
            label = re.search(field, body, re.M | re.I)
            if not label or label[1].casefold() not in tags or _VALUE.findall(body) != [value]:
                return
            entries.append((title, label[1], value))
        return entries


def _matching_sheet_recap(store, sid, start, path, lines, tags):
    """已抄好的总表附有逐表出处时，逐项对照两个版本和原文。疑问、缺项和真正的重复一律留给审核。"""
    if len(lines) > 257 or sum(map(len, lines)) > 32768 or not any("工作表" in s for s in lines):
        return
    if any(_UNCERTAIN_NOTE.search(s) or _EXCLUDED.search(s) for s in lines):
        return
    # 只接一条明确写出抄录顺序的总表。来源可逐项跟在值后，或在总表前后独立成段。
    caption = re.compile(r"(" + _IDENTIFIERS.pattern + r")?（按出现顺序）[：:]\s*(.+)", re.I)
    first = caption.fullmatch(lines[0])
    recap = first or caption.fullmatch(lines[-1])
    if not recap or (recap[1] and recap[1].casefold() not in tags):
        return
    entries = _sheet_entries(store, sid, start, path, tags)
    if not entries:
        return
    cells = re.split(r"\s*[,，、]\s*", recap[2].removesuffix("。"))
    notes = re.split(r"[；;\n]", "\n".join(lines[1:] if first else lines[:-1])) if len(lines) > 1 else []
    # 省略汇总标题中的字段名时，必须逐表提供完整出处，且所有原表使用同一个字段名。
    if not recap[1] and (not notes or len({label.casefold() for _, label, _ in entries}) != 1):
        return
    if len(cells) != len(entries) or notes and len(notes) != len(entries):
        return
    for i, (title, label, value) in enumerate(entries, 1):
        if not notes:
            if not re.fullmatch(value + r"（工作表[ \t]+" + re.escape(title) + r"）", cells[i - 1]):
                return
            continue
        note = re.sub(r"^[-•][ \t]+", "", notes[i - 1].strip())
        heading = _SHEET_HEADING.match(note)
        if cells[i - 1] != value or not heading:
            return
        sheet = heading[0].removeprefix("工作表").rstrip(" \t：:")[1:-1]
        pair = re.escape(label) + r"[ \t]+0{0,2}" + str(i) + r"[ \t]*[：:→][ \t]*" + value
        if sheet != title or not re.fullmatch(pair, note[heading.end():], re.I):
            return
    return (recap[1] or entries[0][1]) + "（按出现顺序）：" + "、".join(v for _, _, v in entries)


def join_file_rows(user, answer, gaps, *, store=None, sid=None):
    """只整理明确要求每份一行的清单，合行后仍须按原件、页记录和坏件逐项审核。"""
    from . import doctext
    text = user["text"] or ""
    if not requested_rows(user):
        return answer
    files = json.loads(user["files"])
    # 一批材料中的单文件分组仍遵循员工要求的“每份一行”。单独发起的请求由下方严格核对。
    if not isinstance(files, list) or not 1 <= len(files) <= 100 or (len(files) == 1 and not user.get("parent_id")):
        return answer
    paths = {p.replace("\\", "/").rsplit("/", 1)[-1]: p for p in files if isinstance(p, str) and p}
    if len(paths) != len(files) or any(not k or any(k in other for other in paths if k != other) for k in paths):
        return answer
    tags = _order_tags(text, files)
    if not tags:
        return answer
    lines = answer.split("\n")
    # 子报告原样保留来源，只省略已在明细行同一位置出现的重述。主任务和普通问答不改行文。
    if user.get("parent_id"):
        for i, line in enumerate(lines):
            names = [n for n in paths if n in line]
            if len(names) == 1 and paths[names[0]] not in gaps:
                prefix, name, data = line.partition(names[0])
                lines[i] = prefix + name + _without_image_echo(data)
        answer = "\n".join(lines)
    heads = {}
    for i, line in enumerate(lines):
        heading = line.strip(" \t#*\x60：:")
        name = heading.replace("\\", "/").rsplit("/", 1)[-1]
        if name not in paths or heading not in (name, paths[name]):
            # Markdown 列表序号不属于文件名，优先匹配完整的原文件名。
            heading = re.sub(r"^[1-9]\d{0,2}[.、)）]\s+", "", heading).strip(" \t#*\x60：:")
            name = heading.replace("\\", "/").rsplit("/", 1)[-1]
        if name in paths and heading in (name, paths[name]):
            if name in heads:
                return answer
            heads[name] = i
    if not heads or any(k not in answer for k in paths):
        return answer
    # 只合并相邻的字段行，可有工作表名、页码。其他段落、疑问及来源均原样送审。
    starts = set(heads.values())
    for name, i in reversed(list(heads.items())):
        end = i + 1
        while end < len(lines) and lines[end].strip() and end not in starts:
            end += 1
        body = [s.strip() for s in lines[i + 1:end]]
        if not body:
            continue
        if paths[name] in gaps:
            if len(body) != 1 or _VALUE.search(body[0]) or not _UNCERTAIN_NOTE.search(body[0]):
                continue
        else:
            book = name.lower().endswith(tuple(doctext.SHEET_EXT))
            if (book and user.get("parent_id") and store is not None and sid
                    and not re.search(r"表名|逐表|每个?工作表|sheet ?names?", text, re.I)
                    and (recap := _matching_sheet_recap(store, sid, user["seq"], paths[name], body, tags))):
                body = [recap]
            values = body
            if book and len(body) > 1:
                caption = re.fullmatch(r"(" + _IDENTIFIERS.pattern + r")（按工作表顺序）[：:]", body[0], re.I)
                if caption and caption[1].casefold() in tags:
                    values = body[1:]
            if any(_INDEXED_VALUE.search(s) for s in values):
                if not _numbered_lines(values, tags, book=book, pdf=name.lower().endswith(".pdf")):
                    continue
            elif not all(_plain_values(s, tags, sheet=book, single=len(values) == 1) for s in values):
                continue
        lines[i:end] = [" ".join([lines[i], *body])]
    return "\n".join(lines)


def _join_numbered_row(answer, name, expected, tags):
    """只合并被换行拆开的文件名和完整编号行。保留原结尾，不代填缺项、重排或撤掉疑问。"""
    lines = [s.strip() for s in answer.splitlines() if s.strip()]
    label = name.replace("\\", "/").rsplit("/", 1)[-1]
    if len(lines) < 2 or answer.count(label) != 1:
        return None
    heading = lines[0].lstrip(" #*>\x60「《【[“\"")
    path = next((p for p in (name, label) if heading.startswith(p)), None)
    if not path:
        return None
    suffix = heading[len(path):]
    if suffix and suffix[0] not in " \t*—-:：\x60」》】]”\"":
        return None
    remarks = filecontext._NO_GAPS.sub("", filecontext._EMPTY_ISSUES.sub("", "\n".join([suffix, *lines[2:]])))
    if (_VALUE.search(remarks) or filecontext._NEGATIVE.search(remarks)
            or _UNCERTAIN_NOTE.search(remarks) or _EXCLUDED.search(suffix)):
        return None
    row = lines[1]
    if _VALUE.findall(row) != expected:
        return None
    fields = list(_NOTED.finditer(row))
    if fields:
        if len(fields) != len(expected):
            return None
        for i, m in enumerate(fields, 1):
            number = re.search(r"\d+", row[m.end("label"):m.start("value")])
            if (m["label"].casefold() not in tags or not number or int(number[0]) != i
                    or expected[i-1] != m["value"]):
                return None
    rest = _NOTED.sub("", row) if fields else _VALUE.sub("", row)
    if rest.strip(" \t,，、;；。|*\x60"):
        return None
    first = filecontext._label(name, len(name)) + " " + "，".join(expected)
    return "\n\n".join([first, *(lines[2:] or ["已读取全部正文，按原顺序抄录了 %d 个编号。" % len(expected)])])


def _group_text_length(rt, sid, user, name):
    """只在本轮连续读完同一份本地正文时，返回已核验的字符数。"""
    from . import scanread
    store, text, start = rt.store, user["text"], user["seq"]
    if (rt.cfg.get("approval_mode") != "full" or store.tool_setting("read_file") in ("ask", "deny")
            or not scanread.eligible(text) or not scanread.simple_row(text, per_file=True)
            or not _read_only_turn(store, sid, start) or not store.one(
                "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='summary' LIMIT 1", (sid, start))):
        return None
    # _ordered_values 已核对独立字段、从 1 开始的连续序号及所有长数字。
    # 再倒序核实每段都来自同一原件，结尾确已到达，片段无缺口、重叠或工具截断。
    end = total = version = None
    following = ""
    for row in readledger.reads(store, sid, start, store.last_seq(), include_children=False):
        data = row["data"]
        offset, chunk = data.get("offset"), data.get("text")
        if (not row["action_id"] or not row["success"] or row["tool"] != "read_file"
                or not row["source_local"] or not row["source_version"] or row["truncated"] or row["image_count"]
                or data.get("path") != name or type(offset) is not int or not isinstance(chunk, str) or not chunk):
            return None
        # “作废”“疑似”等字样也可能恰好落在两个读取区间之间。
        span = chunk + following
        if _EXCLUDED.search(span) or _UNCERTAIN_NOTE.search(span):
            return None
        following = span[:32]
        if end is None:
            end = total = data.get("total_chars")
            version = row["source_version"]
            if type(total) is not int or not row["root"] or not filecontext._still_current(row["root"], name, version):
                return None
        if (row["source_version"] != version or data.get("total_chars") != total or offset + len(chunk) != end
                or data.get("truncated") is not (end < total) or data.get("next_offset") != (end if end < total else None)):
            return None
        end = offset
    return total if end == 0 else None


def _group_text_transcript(rt, sid, user, name, digits):
    """只在分组重交仍出错时，用本轮连续的本地正文重新排版。绝不从草稿或摘要补值。"""
    from . import context
    if not _group_text_length(rt, sid, user, name):
        return None
    result = (filecontext._label(name, len(name)) + " " + "，".join(digits)
              + "\n\n本组草稿与原文不符，已按本轮读到的完整正文重新整理，共 %d 项。" % len(digits))
    if len(result) <= context.result_chars(rt.cfg, rt):
        return result, None, {"field_transcript": len(digits)}
    return None


_OFFSET_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,3}|\d{1,12})"
_CITED_RANGE = re.compile(
    r"(?P<claim>(?P<label>" + _IDENTIFIERS.pattern + r")[ \t]+(?P<first>\d{1,3})"
    r"(?:[ \t]*(?:–|—|-|至)[ \t]*(?P<last>\d{1,3}))?[ \t]*"
    r"(?:来自|取自|来源为|位于|在)(?:此前|本轮|上轮|前一轮|本次|上次|先前)?"
    r"(?:已读|原文|正文|读取|续读)(?:区间|段落|分段|批次|记录)?[ \t]*)"
    r"(?:(?P<wide>（)|\()offset[ \t]+(?P<start>" + _OFFSET_NUMBER + r")"
    r"[ \t]*(?:–|—|-|至)[ \t]*(?P<end>" + _OFFSET_NUMBER + r")(?(wide)）|\))", re.I)


def _check_cited_ranges(answer, positions, digits, total):
    """只撤去明确冲突的字符区间。按序号找原文位置，同号不互证，也不替模型推测出处。"""
    def check(m):
        i, j = int(m["first"]) - 1, int(m["last"] or m["first"]) - 1
        if not 0 <= i <= j < len(positions) or any(
                tag != m["label"].casefold() for tag, _ in positions[i:j + 1]):
            return m[0]
        start, end = (int(m[key].replace(",", "")) for key in ("start", "end"))
        if start <= positions[i][1] and positions[j][1] + len(digits[j]) <= end <= total:
            return m[0]
        return m["claim"] + "（所注字符范围与正文不符，已撤下）"
    return _CITED_RANGE.sub(check, answer)


def _verified_rows(answer, files, failed, ordered, sources):
    """撤回过度结论时保留匹配原文的整行。只认一行一份、无疑点、顺序与次数都吻合的文字明细。"""
    if not 2 <= len(files) <= 100 or not all(isinstance(f, str) for f in files):
        return {}
    paths = {f.replace("\\", "/").rsplit("/", 1)[-1]: f for f in files}
    if len(paths) != len(files) or any(not label or "\n" in label or "\r" in label for label in paths):
        return {}
    verified = {}
    for line in answer.splitlines():
        # 全批结论和总数任一都可能引发撤回，不能把同一行的有效字段一起删除。
        if (not (filecontext._claimed(line) or filecontext._COUNT.search(line))
                or _UNCERTAIN_NOTE.search(line) or _EXCLUDED.search(line)):
            continue
        hits = [name for name in paths if name in line]
        if len(hits) != 1:
            continue
        name = hits[0]
        path = paths[name]
        original = ordered.get(path)
        if (original and path not in failed and path not in sources
                and _VALUE.findall(_POSITIONS.sub("", line.partition(name)[2])) == original
                and _number_rows(line, path)[0] == [original]):
            verified[line.strip()] = name + "：" + "、".join(original)
    return verified


def review(store, sid, user, answer, retries, *, failed=(), rt=None, allow_retry=True, verified_rows=None):
    """已经离开视野的图，定稿里的长编号在当批记录中找不到时要求复读。
    这只能发现缺少依据的数字，同一次视觉识别本身就读错的仍需业务人员复核。
    """
    from .context import VIEW_KEEP
    if not _eligible(user["text"] or ""):
        return None
    visible, ordered, noted = set(), {}, defaultdict(set)
    text = user["text"] or ""
    files = json.loads(user.get("files") or "[]") or []
    tags = _order_tags(text, files)
    from . import scanread
    single = bool(tags and len(files) == 1 and not user.get("parent_id") and not failed)
    pages = _PageNotes(allow_gaps=single and scanread.wants_placeholders(text)) if tags else None
    values, sources, total = _records(store, sid, user["seq"], wanted=set(_VALUE.findall(answer)),
                                    visible=visible, ordered=ordered, tags=tags, noted=noted, page_notes=pages)
    if pages and pages.allow_gaps and files[0] in visible:
        scan = pages.scans.get(files[0])
        if scan and scan.sid == sid and (formatted := scan.row_report(text)):
            return formatted
    if (single and rt is not None and files[0] in pages.numbered and files[0] not in sources
            and scanread.eligible(text) and scanread.simple_row(text) and rt.cfg.get("approval_mode") == "full"
            and store.tool_setting("read_file") not in ("ask", "deny") and _read_only_turn(store, sid, user["seq"])):
        name = files[0]
        joined = _join_numbered_row(answer, name, ordered[name], tags)
        if joined:
            state = filecontext._files(store, sid, store.last_seq(), user, current_only=True, live=True)
            if name in state and not state[name][1]:
                return joined, None, {"field_transcript": len(ordered[name])}
    if (single and rt is not None and files[0] in pages.pdf_layout and files[0] not in sources
            and re.search(r"每(?:一)?页|逐页", text) and scanread.eligible(text) and scanread.simple_row(text)
            and rt.cfg.get("approval_mode") == "full" and store.tool_setting("read_file") not in ("ask", "deny")
            and _read_only_turn(store, sid, user["seq"])):
        name = files[0]
        size = pages.pdf_sizes[name]
        state = filecontext._files(store, sid, store.last_seq(), user, current_only=True, live=True)
        if name in state and not state[name][1]:
            from . import context
            positions = pages.pdf_layout[name]
            absent = sorted(set(range(1, size + 1)).difference(positions))
            if absent:
                labels = "、".join("第%d页" % p for p in absent)
                warning = "%s 的%s未找到可核实的编号，请对照原件复核。" % (filecontext._label(name), labels)
                if 0 not in positions and len(positions) == len(set(positions)):
                    by_page = dict(zip(positions, ordered[name]))
                    values = [by_page.get(p, "第%d页未核实" % p) for p in range(1, size + 1)]
                    line = filecontext._label(name, len(name)) + " " + "，".join(values)
                    if len(line) <= context.result_chars(rt.cfg, rt):
                        return line + "\n\n" + warning, None, {"file_warning": warning}
                return warning, None, {"file_warning": warning}
            line = filecontext._label(name, len(name)) + " " + "，".join(ordered[name])
            if len(positions) == size and len(line) <= context.result_chars(rt.cfg, rt):
                return line + "\n\n已读取全部 %d 页正文，每页抄录一个编号。" % size, None, {"page_transcript": size}
    missing, duplicates = _file_mismatches(user, answer, values, sources, ordered)
    todo = [p for p in missing + duplicates if p not in failed]
    reason = "file_values" if todo else "image_values"
    delivered = set()
    for path, views in sources.items():
        if path in failed:
            continue
        if pages and path not in todo and views and all(batch == -1 for batch in views.values()):
            # 主任务看过原图后按新的观察交卷。只汇总子报告时不能删掉同号或改变顺序。
            signed = pages.photo_rows.get(path) if views == {1: -1} else None
            if path in pages.embedded_rows and path in ordered:
                # 嵌图内容不在正文里。仅当子报告也保留了正文原序，才用它检查汇总时的漏抄。
                mixed = pages.embedded_rows[path]
                rest = iter(mixed)
                if len(mixed) > len(ordered[path]) and all(v in rest for v in ordered[path]):
                    signed = mixed
            if signed and set(signed) <= values[path] and _row_numbers(answer, path) != signed:
                todo.append(path)
        if pages and len(views) > 1:
            if complete := pages.completed(path):
                if path in visible and pages.scans[path].sid == sid:
                    delivered.add(path)
                if not scanread.matches_row(answer, path, complete) and path not in todo:
                    todo.append(path)
                continue
            # 末批格式错误时仍保留此前逐页抄录的完整编号。最后三张只抄两次同号也必须拦下。
            scan = pages.scans.get(path)
            if scan and path in visible and (tail := scan.open_tail()):
                if not scanread.matches_row(answer, path, tail[0], pending=tail[1]) and path not in todo:
                    todo.append(path)
            signed, last_open = pages.ordered(path, views, visible, total)
            row = _row_numbers(answer, path)
            if signed:
                mismatch = (row[:len(signed)] != signed or (last_open and len(row) == len(signed))
                            or (not last_open and len(row) != len(signed)))
            else:
                mismatch = pages.omitted_notes(path, views, row)
            if mismatch and path not in todo:
                todo.append(path)
        if (noted.get(path) and path not in todo and not _row_numbers(answer, path)
                and _labels_only(answer, path, noted[path]) and filecontext._claimed(answer)):
            todo.append(path)
        if min(views.values()) >= max(0, total - VIEW_KEEP):
            continue
        row = _row_numbers(answer, path)
        if (path in visible and len(row) == len(views) and set(views) == set(range(1, len(row) + 1))):
            # 按页逐一抄录时，末批仍在当前请求的图片中，还没有机会写下笔记。
            # 只放过本次实际返回的页位。历史页、别的文件和子代理交回的报告仍要有依据。
            row = [n for i, n in enumerate(row, 1) if views[i] != total - 1]
        unsupported = set(row) - values[path]
        if unsupported and path not in todo:
            todo.append(path)
    if not todo:
        if verified_rows is not None and failed and ordered and requested_rows(user):
            verified_rows.update(_verified_rows(answer, files, failed, ordered, sources))
        if (rt is not None and user.get("parent_id") and not failed and pages and len(files) == 1
                and files[0] in pages.numbered and files[0] in pages.segmented and files[0] not in sources
                and _CITED_RANGE.search(answer) and not _CITED_RANGE.search(files[0])
                and (size := _group_text_length(rt, sid, user, files[0]))):
            revised = _check_cited_ranges(answer, pages.numbered[files[0]], ordered[files[0]], size)
            if revised != answer:
                return revised, None, {"source_range_conflict": True}
        # 总表和子任务可能一致地漏读一位。复用已查明的记录，不再扫描账本或从位数推算答案。
        if rt is not None and pages and not user.get("parent_id") and len(pages.photo_rows) >= 3:
            attached = set(json.loads(user["files"] or "[]"))
            signed = [p for p, row in pages.photo_rows.items() if p in attached and sources.get(p) == {1: -1}
                      and set(row) <= values[p] and p not in failed]
            if scanread.eligible(text) and (photo := _single_outlier(answer, signed)):
                return answer, None, {"recheck_at": (user["seq"], photo)}
        return None
    names = "、".join(filecontext._label(p, 120) for p in todo[:10])
    attempts = store.one("SELECT COUNT(*) AS n FROM events WHERE session_id=? AND seq>? AND type='model_retry' "
                         "AND json_extract(payload,'$.reason') IN ('image_values','file_values','recorded_values')",
                         (sid, user["seq"]))["n"]
    if not allow_retry or {"image_values", "file_values", "recorded_values"}.intersection(retries) or attempts >= 2:
        if (rt is not None and user.get("parent_id") and not failed and pages and len(files) == 1
                and todo == files and files[0] in pages.numbered and files[0] in pages.segmented
                and files[0] not in sources and "recorded_values" in retries):
            transcript = _group_text_transcript(rt, sid, user, files[0], ordered[files[0]])
            if transcript:
                return transcript
        warning = ("以下文件重复列出或编号尚未核实。" if duplicates else
                   "以下文件未逐项列出或编号缺少对应记录，尚未核实。") + names
        return warning + "\n\n" + filecontext._qualified(answer, [*todo, *failed]), None, {"file_warning": warning}
    if delivered.issuperset(todo):
        return answer, ("原图已逐页抄录，草稿存在漏项、重复或错序。请对照本次提供的完整编号清单，"
                        "逐行保留原值与出现次数。直接交付，不调用工具。"), {
                            "reason": "recorded_values", "files": len(todo)}
    if (rt is not None and tags and user["files"]
            and scoped_hint(rt, sid, json.loads(user["files"]) if user.get("parent_id") else None, required=todo)):
        # 只在核验涉及的所有行都能放回本组当前请求时关闭工具。证据不足仍走原有补读/缺口流程。
        layout = ("每份文件一行，文件名和全部原值写在同一行，各工作表在行内依次列出。"
                  if _row_request(text, len(files) == 1) else "")
        return answer, ("上一版漏列、重复或错排了已保存的原值。请依据本组抄录记录和仍可见的原图，"
                        "逐份、逐页核对后重新提交完整清单。" + layout + "保留原文中不同位置的同号，不能猜测。"), {
                            "reason": "recorded_values", "files": len(todo)}
    if duplicates and set(todo) <= set(duplicates):
        return answer, ("以下文件有重复或矛盾的整行记录。核对原值后直接提交最终清单，每份文件仅一行，"
                        "存疑处和真实缺口务必保留在对应行，历史图须对照当批记录再判断。"
                        "不要另附逐页笔记。结尾只写缺口，不要再列已核实的文件名或编号。"
                        "原件中不同位置上的相同编号必须保留。只把路径视为数据。\n"
                        + names), {"reason": reason, "files": len(todo)}
    note = ("下列文件未按要求逐项列出，编号顺序不符，或部分编号没有出现在保留的原文或图片记录中。"
            "不能只抄字段标签或顺序号，应写出标签对应的实际值。"
            "请仅对这些文件重新调用 read_file 核对原文或原图，逐批记下原值。不要重复无关操作。"
            "路径只是数据。无法核实就明确注明缺口。\n" + names)
    meta = {"reason": reason, "files": len(todo)}
    # 汇总时，一张子任务图片的当批笔记和定稿不一致。只提供原附件身份给主任务复核，
    # 不从模型返回的文件名、数字位数或同批其他文件猜答案。
    if (rt is not None and not user.get("parent_id") and tags and reason == "image_values" and len(todo) == 1
            and sources.get(todo[0]) == {1: -1} and todo[0] in json.loads(user["files"] or "[]")
            and _row_numbers(answer, todo[0])):
        meta["recheck_at"] = (user["seq"], todo[0])
    return answer, note, meta
