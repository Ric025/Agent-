"""旧格式的文件直接读出文字（版本 33）：.doc / .wps（Word 97–2003）、.ppt / .pps（PowerPoint 97–2003）、.rtf、.odt / .odp。

只用标准库，自己解析文件，**不打开 Word、WPS、PowerPoint**。原来打算让这台电脑上的 Office 把文件另存成新格式——
用户遇到过：程序在后台开着 Office，他再去开那几个文件就一直弹"文件正在使用，只读打开吗"。所以这条路整个不要了：
读文件绝不启动、绝不操控任何窗口程序，也不碰原文件（只读打开，读完就关）。

    doc_text(path)   .doc / .wps → 文字（表格的格子用 " | " 隔开）
    ppt_slides(path) .ppt / .pps → [每页的文字]
    rtf_text(path)   .rtf → 文字
    odf_text(path)   .odt / .odp → 文字

读不了的（加了密码、Word 6/95 那一代更老的格式、文件坏了）抛 OldFormatError，话是给用户看的。"""
from __future__ import annotations
import re, struct, zipfile


class OldFormatError(Exception):
    pass


# ---------------- OLE 复合文件（.doc / .ppt / .xls 的外壳） ----------------

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_END, _FREE = 0xFFFFFFFE, 0xFFFFFFFF
MAX_STREAM = 400 * 1024 * 1024


class Ole:
    """只读的 OLE 复合文件：streams 是 {流的名字: (起始扇区, 大小)}，read(名字) 取出一个流。
    版本 38：paths 是按目录树走出来的 {"存储/子存储/流": (起始扇区, 大小)}，dirs 是所有存储的路径，read_path(路径) 取一个流。
    Outlook 的 .msg 里，每个收件人、每个附件各占一个存储，里面的流同名——只按名字取就分不清是谁的。"""

    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        d = self.data
        if d[:8] != OLE_MAGIC or len(d) < 512:
            raise OldFormatError("这不是旧格式的 Office 文件（可能是扩展名写错了，或者文件坏了）。")
        self.sec = 1 << struct.unpack_from("<H", d, 30)[0]
        self.mini = 1 << struct.unpack_from("<H", d, 32)[0]
        n_fat, dir_start = struct.unpack_from("<I", d, 44)[0], struct.unpack_from("<I", d, 48)[0]
        self.cutoff = struct.unpack_from("<I", d, 56)[0]
        minifat_start, n_minifat = struct.unpack_from("<II", d, 60)
        difat_start, n_difat = struct.unpack_from("<II", d, 68)
        difat = list(struct.unpack_from("<109I", d, 76))
        per = self.sec // 4
        seen = set()
        while difat_start not in (_END, _FREE) and n_difat > 0 and difat_start not in seen:
            seen.add(difat_start)
            block = struct.unpack_from("<%dI" % per, d, self._off(difat_start))
            difat += block[:-1]
            difat_start = block[-1]
        self.fat = []
        for s in difat[:max(n_fat, 0)] if n_fat <= len(difat) else difat:
            if s in (_END, _FREE):
                continue
            self.fat += struct.unpack_from("<%dI" % per, d, self._off(s))
        self.streams, root = {}, None
        raw = self._chain(dir_start)
        entries = []
        for i in range(0, len(raw) - 127, 128):
            n = struct.unpack_from("<H", raw, i + 64)[0]
            kind = raw[i + 66]
            if kind not in (1, 2, 5) or not 2 <= n <= 64:
                entries.append(None)
                continue
            name = raw[i: i + n - 2].decode("utf-16-le", "replace")
            start, size = struct.unpack_from("<I", raw, i + 116)[0], struct.unpack_from("<Q", raw, i + 120)[0]
            if self.sec == 512:
                size &= 0xFFFFFFFF
            entries.append((name, kind) + struct.unpack_from("<III", raw, i + 68) + (start, size))
            if kind == 5:
                root = (start, size)
            elif kind == 2:
                self.streams.setdefault(name, (start, size))
        self.paths, self.dirs = {}, []
        todo, seen = [(entries[0][4], "")] if entries and entries[0] and entries[0][1] == 5 else [], set()
        while todo:                                     # 每个存储的孩子是一棵二叉树：左、右是兄弟，child 是下一层
            i, prefix = todo.pop()
            if i >= len(entries) or i in seen or entries[i] is None:
                continue
            seen.add(i)
            name, kind, left, right, child, start, size = entries[i]
            todo += [(left, prefix), (right, prefix)]
            if kind == 1:
                self.dirs.append(prefix + name)
                todo.append((child, prefix + name + "/"))
            elif kind == 2:
                self.paths[prefix + name] = (start, size)
        self.ministream = self._chain(root[0])[: root[1]] if root and root[0] not in (_END, _FREE) else b""
        mf = self._chain(minifat_start) if n_minifat and minifat_start not in (_END, _FREE) else b""
        self.minifat = struct.unpack("<%dI" % (len(mf) // 4), mf[: len(mf) // 4 * 4]) if mf else ()

    def _off(self, sector):
        o = (sector + 1) * self.sec
        if o + self.sec > len(self.data) + self.sec:
            raise OldFormatError("这个文件不完整，读不出来。")
        return o

    def _chain(self, start, limit=MAX_STREAM):
        out, s, seen = [], start, set()
        while s not in (_END, _FREE) and s < len(self.fat) and s not in seen and len(out) * self.sec < limit:
            seen.add(s)
            o = (s + 1) * self.sec
            out.append(self.data[o: o + self.sec])
            s = self.fat[s]
        return b"".join(out)

    def read(self, name):
        if name not in self.streams:
            return None
        return self._stream(*self.streams[name])

    def read_path(self, path):
        """按目录树里的完整路径取一个流（"__attach_version1.0_#00000000/__substg1.0_37010102"）。没有返回 None。"""
        if path not in self.paths:
            return None
        return self._stream(*self.paths[path])

    def _stream(self, start, size):
        if size < self.cutoff:                          # 小的流放在"迷你流"里
            out, s, seen = [], start, set()
            while s not in (_END, _FREE) and s < len(self.minifat) and s not in seen:
                seen.add(s)
                out.append(self.ministream[s * self.mini: (s + 1) * self.mini])
                s = self.minifat[s]
            return b"".join(out)[:size]
        return self._chain(start, size + self.sec)[:size]


# ---------------- .doc ----------------

def _fields(text):
    """域：\\x13 域代码 \\x14 显示出来的结果 \\x15。只留结果（超链接的字、目录的条目），域代码不要。"""
    out, stack = [], []
    for ch in text:
        if ch == "\x13":
            stack.append("code")
        elif ch == "\x14":
            if stack:
                stack[-1] = "result"
        elif ch == "\x15":
            if stack:
                stack.pop()
        elif not stack or all(s == "result" for s in stack):
            out.append(ch)
    return "".join(out)


def _doc_clean(text):
    text = _fields(text)
    text = text.replace("\x07\x07", "\n").replace("\x07", " | ")           # 一格结束、一行结束
    text = re.sub(r"[\r\x0b\x0c]", "\n", text)
    text = text.replace("\x1e", "-").replace("\x1f", "").replace("\xa0", " ")
    text = re.sub(r"[\x00-\x08\x0e-\x1f]", "", text)                        # 图片、批注之类的占位符
    lines = [ln.rstrip(" |").rstrip() if ln.strip(" |") == "" else ln.rstrip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def doc_text(path):
    ole = Ole(path)
    wd = ole.read("WordDocument")
    if not wd or len(wd) < 0x1AA:
        raise OldFormatError("这个文件里没有 Word 的正文，读不出来。")
    ident, nfib = struct.unpack_from("<HH", wd, 0)
    flags = struct.unpack_from("<H", wd, 0x0A)[0]
    if flags & 0x0100:
        raise OldFormatError("这份文档加了密码，读不了。")
    if nfib < 0x00C1:
        raise OldFormatError("这是 Word 6 / 95 那一代更老的格式，读不了。请用 Word 或 WPS 打开后另存为 .docx 再给我。")
    table = ole.read("1Table" if flags & 0x0200 else "0Table") or ole.read("1Table") or ole.read("0Table")
    ccp = struct.unpack_from("<8i", wd, 0x4C)       # 正文、脚注、页眉页脚、宏、批注、尾注、文本框、页眉里的文本框
    fc_clx, lcb_clx = struct.unpack_from("<II", wd, 0x1A2)
    if not table or not lcb_clx or fc_clx + lcb_clx > len(table):
        raise OldFormatError("这个文件的结构不完整，读不出来。")
    clx, i, pieces = table[fc_clx: fc_clx + lcb_clx], 0, None
    while i < len(clx):
        if clx[i] == 1:
            i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
        elif clx[i] == 2:
            lcb = struct.unpack_from("<I", clx, i + 1)[0]
            pieces = clx[i + 5: i + 5 + lcb]
            break
        else:
            break
    if not pieces or len(pieces) < 16:
        raise OldFormatError("这个文件的结构不完整，读不出来。")
    n = (len(pieces) - 4) // 12
    cps = struct.unpack_from("<%dI" % (n + 1), pieces, 0)
    out = []
    for k in range(n):
        fc = struct.unpack_from("<I", pieces, 4 * (n + 1) + 8 * k + 2)[0]
        count = cps[k + 1] - cps[k]
        if count <= 0 or count > MAX_STREAM:
            continue
        if fc & 0x40000000:                              # 一个字一个字节（西文）
            o = (fc & 0x3FFFFFFF) // 2
            out.append(wd[o: o + count].decode("cp1252", "replace"))
        else:                                            # 一个字两个字节
            o = fc & 0x3FFFFFFF
            out.append(wd[o: o + 2 * count].decode("utf-16-le", "replace"))
    full = "".join(out)
    main = max(0, ccp[0])
    parts = [_doc_clean(full[:main])]
    notes = _doc_clean(full[main: main + max(0, ccp[1])])                    # 脚注
    skip = main + sum(max(0, c) for c in ccp[1:5])
    ends = _doc_clean(full[skip: skip + max(0, ccp[5])])                     # 尾注
    boxes = _doc_clean(full[skip + max(0, ccp[5]): skip + max(0, ccp[5]) + max(0, ccp[6])])     # 文本框
    for title, body in (("脚注", notes), ("尾注", ends), ("文本框里的字", boxes)):
        if body:
            parts.append("〔%s〕\n%s" % (title, body))
    return "\n\n".join(p for p in parts if p)


# ---------------- .ppt ----------------

_PPT_TEXT_CHARS, _PPT_TEXT_BYTES = 0x0FA0, 0x0FA8
_PPT_SLIDE_LIST, _PPT_PERSIST, _PPT_HEADER = 0x0FF0, 0x03F3, 0x0F9F
_PPT_SLIDE, _PPT_NOTES, _PPT_MASTER = 0x03EE, 0x03F0, 0x03F8


def _ppt_records(data, start, end, depth=0):
    """(类型, 实例, 是不是容器, 内容起点, 内容终点)，一层。"""
    i = start
    while i + 8 <= end:
        ver_inst, typ, ln = struct.unpack_from("<HHI", data, i)
        body, stop = i + 8, min(end, i + 8 + ln)
        yield typ, ver_inst >> 4, (ver_inst & 0x0F) == 0x0F, body, stop
        i = i + 8 + ln


def _ppt_text(data, typ, a, b):
    raw = data[a:b]
    t = raw.decode("utf-16-le", "replace") if typ == _PPT_TEXT_CHARS else raw.decode("latin-1")
    return re.sub(r"[\r\x0b]", "\n", t).replace("\x00", "").strip()


def _ppt_all_text(data, a, b, out, depth=0):
    if depth > 30:
        return
    for typ, inst, box, s, e in _ppt_records(data, a, b):
        if typ in (_PPT_TEXT_CHARS, _PPT_TEXT_BYTES):
            t = _ppt_text(data, typ, s, e)
            if t:
                out.append(t)
        elif box:
            _ppt_all_text(data, s, e, out, depth + 1)


def _ppt_persist(ole, data):
    """对象编号 → 它在流里的位置（最新一次保存的为准）。读不出来返回空表。"""
    cu = ole.read("Current User")
    if not cu or len(cu) < 20:
        return {}
    off, table, seen = struct.unpack_from("<I", cu, 16)[0], {}, set()
    while off and off not in seen and off + 24 <= len(data):
        seen.add(off)
        if struct.unpack_from("<H", data, off + 2)[0] != 0x0FF5:           # UserEditAtom
            break
        last_edit, pdir = struct.unpack_from("<II", data, off + 16)
        if pdir + 8 <= len(data) and struct.unpack_from("<H", data, pdir + 2)[0] == 0x1772:
            i, end = pdir + 8, min(len(data), pdir + 8 + struct.unpack_from("<I", data, pdir + 4)[0])
            while i + 4 <= end:
                v = struct.unpack_from("<I", data, i)[0]
                i += 4
                for k in range(v >> 20):
                    if i + 4 > end:
                        break
                    table.setdefault((v & 0xFFFFF) + k, struct.unpack_from("<I", data, i)[0])
                    i += 4
        off = last_edit
    return table


def ppt_slides(path):
    """每页的文字（列表里一项是一页，按放映的顺序）。备注的字附在最后一项。"""
    ole = Ole(path)
    data = ole.read("PowerPoint Document")
    if not data:
        if "EncryptedSummary" in ole.streams:
            raise OldFormatError("这份演示文稿加了密码，读不了。")
        raise OldFormatError("这个文件里没有 PowerPoint 的内容，读不出来。")
    table = _ppt_persist(ole, data)
    slides, boxes, notes = [], [], []          # slides: [(对象编号, [大纲里的字])]；boxes: [(位置, [这一页里所有的字])]

    def walk(a, b, depth=0):
        if depth > 30:
            return
        for typ, inst, box, s, e in _ppt_records(data, a, b):
            if typ == _PPT_SLIDE_LIST and box:
                if inst == 0:                                # 幻灯片的大纲文字：一个 SlidePersistAtom 开始一页
                    cur = None
                    for t2, _, box2, s2, e2 in _ppt_records(data, s, e):
                        if t2 == _PPT_PERSIST and s2 + 4 <= e2:
                            cur = (struct.unpack_from("<I", data, s2)[0], [])
                            slides.append(cur)
                        elif t2 in (_PPT_TEXT_CHARS, _PPT_TEXT_BYTES) and cur is not None:
                            t = _ppt_text(data, t2, s2, e2)
                            if t:
                                cur[1].append(t)
            elif typ in (_PPT_SLIDE, _PPT_NOTES) and box:
                got = []
                _ppt_all_text(data, s, e, got)
                (boxes if typ == _PPT_SLIDE else notes).append((s - 8, got))
            elif typ == _PPT_MASTER:
                continue                                     # 母版上的"单击此处添加标题"不要
            elif box:
                walk(s, e, depth + 1)

    walk(0, len(data))
    by_off = dict(boxes)
    if slides and table and all(table.get(pid) in by_off for pid, _ in slides):
        pages = [(outline, by_off[table[pid]]) for pid, outline in slides]          # 按放映顺序对上每一页
    elif slides and len(slides) == len(boxes):
        pages = [(outline, got) for (_, outline), (_, got) in zip(slides, boxes)]
    else:
        pages = [([], got) for _, got in boxes] or [(outline, []) for _, outline in slides]
    out = []
    for outline, got in pages:
        lines = list(outline) + [t for t in got if t not in outline]
        out.append("\n".join(t for t in dict.fromkeys(lines) if t.strip("* ")))
    said = set(t for _, got in notes for t in got if t.strip("* "))
    said -= set(t for outline, got in pages for t in outline + got)
    if said:
        out.append("〔备注〕\n" + "\n".join(t for _, got in notes for t in dict.fromkeys(got) if t in said))
    if not any(s.strip() for s in out):
        raise OldFormatError("这份演示文稿里没读出文字（可能全是图片）。")
    return out


# ---------------- .rtf ----------------

_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer", "headerl", "headerr", "footerl",
             "footerr", "themedata", "colorschememapping", "latentstyles", "datastore", "generator", "listtable",
             "listoverridetable", "rsidtbl", "xmlnstbl", "fldinst", "shpinst", "nonshppict", "pgdsctbl", "filetbl", "revtbl"}
_RTF_CHARS = {"par": "\n", "line": "\n", "sect": "\n", "page": "\n", "tab": "\t", "cell": " | ", "row": "\n", "emdash": "—",
              "endash": "–", "lquote": "‘", "rquote": "’", "ldblquote": "“", "rdblquote": "”", "bullet": "•", "~": " "}
_RTF_TOKEN = re.compile(r"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|(.)", re.S)


def rtf_text(path):
    with open(path, "rb") as f:
        src = f.read().decode("latin-1")
    if not src.lstrip().startswith("{\\rtf"):
        raise OldFormatError("这不是 RTF 文件（可能是扩展名写错了）。")
    codec = "cp1252"
    m = re.search(r"\\ansicpg(\d+)", src[:4000])
    if m:
        codec = "cp" + m.group(1)
    try:
        b"".decode(codec)
    except LookupError:
        codec = "cp1252"
    out, stack, skip, uc, pending, to_skip = [], [], False, 1, bytearray(), 0

    def flush():
        if pending:
            if not skip:
                out.append(bytes(pending).decode(codec, "replace"))
            pending.clear()

    for m in _RTF_TOKEN.finditer(src):
        word, arg, hexv, sym, brace, ch = m.groups()
        if hexv:
            if to_skip:
                to_skip -= 1
            else:
                pending.append(int(hexv, 16))
            continue
        flush()
        if brace == "{":
            stack.append((skip, uc))
        elif brace == "}":
            if stack:
                skip, uc = stack.pop()
        elif word:
            to_skip = 0
            if word in _RTF_SKIP:
                skip = True
            elif word == "uc":
                uc = int(arg or 1)
            elif word == "u" and arg is not None:
                n = int(arg)
                if not skip:
                    out.append(chr(n + 65536 if n < 0 else n))
                to_skip = uc
            elif word in _RTF_CHARS and not skip:
                out.append(_RTF_CHARS[word])
        elif sym:
            if sym == "*":
                skip = True                                  # {\*\xxx …}：不认识可以跳过的那一类
            elif sym in "\\{}" and not skip:
                out.append(sym)
            elif sym in _RTF_CHARS and not skip:
                out.append(_RTF_CHARS[sym])
        elif ch is not None:
            if to_skip:
                to_skip -= 1
            elif not skip:
                out.append(ch)
    flush()
    text = "".join(out)
    lines = [ln.rstrip(" |").rstrip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# ---------------- .odt / .odp ----------------

def odf_text(path):
    import xml.etree.ElementTree as ET
    try:
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("content.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        raise OldFormatError("这个文件打不开（可能坏了，或者加了密码）。")
    tag = lambda el: el.tag.rsplit("}", 1)[-1]
    out = []

    def inline(el):
        s = el.text or ""
        for c in el:
            t = tag(c)
            s += "\t" if t == "tab" else "\n" if t == "line-break" else " " * int(c.get(next((k for k in c.attrib if k.endswith("}c")), ""), 1) or 1) \
                if t == "s" else inline(c)
            s += c.tail or ""
        return s

    def walk(el):
        for c in el:
            t = tag(c)
            if t == "table-row":
                cells = [" ".join(inline(p).strip() for p in cell.iter() if tag(p) in ("p", "h")).strip()
                         for cell in c if tag(cell) == "table-cell"]
                if any(cells):
                    out.append(" | ".join(cells))
            elif t == "h":
                out.append("# " + inline(c).strip())
            elif t == "p":
                out.append(inline(c).strip())
            elif t == "page":
                out.append("")
                walk(c)
            else:
                walk(c)

    walk(root)
    out = [ln for ln in out if not re.fullmatch(r"<[a-z/ -]{2,20}>", ln)]       # 页码、日期的占位符
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
