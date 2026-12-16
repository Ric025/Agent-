"""把文件变成给模型读的文字（版本 33）。read_file、文件预览、资料库收录都走这里。

    read(路径, need=None, raw=False) -> Doc        Doc.segs = [(出处, 文字)]，Doc.notes = 要告诉模型的话，Doc.complete

直接认的：
  · 文本、Markdown、CSV、代码 …… 原样
  · Word（.docx）      按原文顺序：标题变成 # 号，表格变成 Markdown 表格，文本框里的字、图片里的字（文字识别）
  · Excel（.xlsx/.xlsm/.xls）  一张表一段，一行一行；没算过的公式显示公式本身
  · PPT（.pptx）       一页一段：标题、要点、表格、图片里的字、备注
  · PDF               一页一段；没有文字的页（扫描件）自动做文字识别
  · 网页（.html/.htm）  去掉脚本、样式、导航，只留正文；要看源码在路径后面加 #源码
  · 图片（.png/.jpg/…） 文字识别
  · 旧格式（.doc/.ppt/.rtf/.odt）  先用这台电脑上的 Word、WPS 或 LibreOffice 转成新格式（macOS 用自带的 textutil）

文字识别是可选的组件（agent/ocr.py，离线）。没装时照常读有文字的部分，并且在 notes 里说清哪几页读不出来、为什么，
不装作读完了。

need：只要前面这么多字就够了（read_file 分段读时用）。扫描件一页要认一两秒，一百页的合同不用一次认完：
认到够数就停，Doc.complete = False，接着往后读时再认后面的（认过的有缓存）。"""
from __future__ import annotations
import hashlib
import os, re, shutil, struct, subprocess, sys, tempfile
import threading
from collections import OrderedDict
from contextlib import ExitStack
from pathlib import Path
import zipfile

from . import cancellation, ocr

TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log", ".xml", ".yaml", ".yml", ".ini", ".py", ".js", ".sql", ".sh", ".bat",
            ".css", ".ts", ".java", ".c", ".h", ".cpp", ".go", ".rs", ".toml", ".cfg", ".conf", ".properties", ".srt", ".vtt"}
HTML_EXT = {".html", ".htm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
SHEET_EXT = {".xlsx", ".xlsm", ".xls"}
OLD_EXT = {".doc": ".docx", ".rtf": ".docx", ".odt": ".docx", ".wps": ".docx", ".ppt": ".pptx", ".pps": ".pptx", ".odp": ".pptx"}
READABLE = TEXT_EXT | HTML_EXT | IMAGE_EXT | SHEET_EXT | set(OLD_EXT) | {".docx", ".pdf", ".pptx"}
RAW_MARKS = ("#源码", "#raw")

SHEET_MAX_ROWS = 2000
PAGE_MIN_CHARS = 20          # 字很少且不能确认只有文字时，还需看图
IMAGE_MIN = (160, 60)        # 文档里的图片小于这个（图标、分隔线）不认
DOC_MAX_IMAGES = 40          # 一份文档里最多认这么多张图
CONVERT_SECONDS = 120
OCR_NOTE = "文字是识别出来的，可能有个别错字"


class DocError(Exception):
    """预期内的读不了：原因直接给用户看。"""


class PageRangeError(DocError):
    """页码错误与无法解码的文件需分别处理。"""


def read_extension(path):
    """版本目录中的只读副本沿用原格式，不改路径、权限判断或版本命名。"""
    ext = os.path.splitext(path)[1].lower()
    if ext[1:2].isdigit():
        from . import policy, versions
        p = Path(path)
        if p.parent.parent.name.casefold() == policy.INTERNAL_DIR and p.parent.name in dict(versions.KINDS):
            stamp = versions.STAMP.fullmatch(p.name)
            if stamp:
                original = Path(stamp["name"]).suffix.lower()
                if original in {".docx", ".xlsx", ".xlsm", ".pptx", ".pdf"}:
                    return original
    return ext


class Doc:
    def __init__(self, segs=None, notes=None, complete=True, kind=""):
        self.segs, self.notes, self.complete, self.kind = segs or [], notes or [], complete, kind

    @property
    def text(self):
        return "\n\n".join(("【%s】\n%s" % (loc, t)) if loc else t for loc, t in self.segs)


def split_raw(path):
    """路径后面带 #源码 的：(真正的路径, True)。"""
    for m in RAW_MARKS:
        if path.endswith(m):
            return path[:-len(m)], True
    return path, False


def split_page(path):
    """路径后面带 #页码 的（合同.pdf#3）：(真正的路径, 3)。没有返回 (路径, None)。"""
    m = re.match(r"^(.*\.[A-Za-z0-9]{2,5})#(?:p|第)?(\d{1,5})页?$", path or "")
    return (m.group(1), int(m.group(2))) if m else (path, None)


VIEW_SPAN = 50              # #3-60 这样的范围一次最多认这么多个


def split_view(path, *, full_span=False):
    """路径后面带"看哪几页／哪几张图"的（版本 34）：
        合同.pdf#3        → (合同.pdf, "page", [3])
        合同.pdf#3-6      → (合同.pdf, "page", [3, 4, 5, 6])
        方案.docx#图2     → (方案.docx, "pic", [2])
        汇报.pptx#图2-5   → (汇报.pptx, "pic", [2, 3, 4, 5])
    没有返回 (路径, None, [])。"""
    m = re.match(r"^(.*\.[A-Za-z0-9]{2,5}(?:\.\d{8}-\d{6})?)#(图|pic|img)?(?:p|第)?(\d{1,5})(?:\s*(?:-|–|—|~|至|到)\s*第?(\d{1,5}))?(?:页|张)?$",
                 path or "", re.I)
    # 有时间戳的文件名只在应用自己的版本目录里按原扩展名解释。
    if not m or len(read_extension(m[1])) > 6:
        return path, None, []
    a = int(m.group(3))
    b = int(m.group(4)) if m.group(4) else a
    if b < a:
        a, b = b, a
    span = range(a, b + 1)
    # 需要续读的工具只对 range 切片，既不展开所有页也不截掉最后一个页码。
    return m.group(1), ("pic" if m.group(2) else "page"), span if full_span else list(span[:VIEW_SPAN])


VIEW_MAX_SIDE = 1600        # 给模型看的图最长边：再大模型也是缩小了看，只是多占上下文
VIEW_QUALITY = 82


def view_url(img):
    """一张图（路径、字节、PIL 图片）→ 给模型看的 data URL（JPEG，太大的缩小，透明底铺白）。打不开抛 DocError。"""
    import base64, io
    try:
        from PIL import Image
        if isinstance(img, (bytes, bytearray, str, os.PathLike)):
            src = io.BytesIO(bytes(img)) if isinstance(img, (bytes, bytearray)) else img
            # GIF、多帧 TIFF 即使解码首帧也会占用原文件。只关闭本函数打开的文件。
            with Image.open(src) as original:
                im = original.copy()
        else:
            im = img
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        w, h = im.size
        if max(w, h) > VIEW_MAX_SIDE:
            k = VIEW_MAX_SIDE / float(max(w, h))
            im = im.resize((max(1, int(w * k)), max(1, int(h * k))))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=VIEW_QUALITY)
    except Exception as e:
        raise DocError("这张图片打不开（%s）。" % type(e).__name__)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def image_pages_view(path, nums, limit, *, images, recognize):
    """多页 TIFF 和动图按实际帧号取本批，后续页不解码、不写到原目录。"""
    try:
        from PIL import Image
        with Image.open(path) as source:
            total = getattr(source, "n_frames", 1)
            selected = nums or range(1, total + 1)
            if not 1 <= selected[0] <= total:
                raise PageRangeError("该图片共 %d 页，没有第 %d 页。" % (total, selected[0]))
            end = min(selected[-1], total)
            result = []
            for n in range(selected[0], min(end + 1, selected[0] + limit)):
                cancellation.checkpoint()
                source.seek(n - 1)
                frame = source.copy()
                text = ""
                if recognize:
                    try:
                        text = ocr.image_text(path) if total == 1 else ocr.frame_text(path, n, frame)
                    except ocr.OcrError as exc:
                        if not images:
                            raise DocError("这是一张图片，里面的字读不出来：%s。" % exc)
                result.append((n, text, view_url(frame) if images else None))
            return result, total, range(result[-1][0] + 1, end + 1)
    except (DocError, cancellation.Cancelled):
        raise
    except Exception as exc:
        raise DocError("这张图片打不开（%s）。" % type(exc).__name__)


def _pdf_reader(path):
    try:
        import pypdf
    except ImportError:
        raise DocError("读 PDF 文件要 pypdf 组件，这台电脑上没有装。")
    try:
        rd = pypdf.PdfReader(path)
        if rd.is_encrypted and not rd.decrypt(""):
            raise DocError("这份 PDF 加了密码，读不了。请先去掉密码，或者把内容另存一份。")
        return rd, len(rd.pages)
    except DocError:
        raise
    except Exception as e:
        raise DocError("这份 PDF 打不开（%s）。" % type(e).__name__)


def _pdf_text(page):
    try:
        return (page.extract_text() or "").strip()
    except Exception:
        return ""


_TEXT_ONLY_OPS = frozenset(b"""BT ET Tf Td TD Tm T* Tj TJ ' " TL Tc Tw Tz Ts
                              q Q cm rg RG g G k K""".split())


def _needs_ocr(text, page):
    short = re.sub(r"\s", "", text)
    if len(short) >= PAGE_MIN_CHARS:
        return False
    # 只对含可选数字且内容流仅有文字的短页省去转图。短水印、空页和解析异常仍看原页。
    if "\ufffd" in short or not any(c.isdecimal() for c in short):
        return True
    try:
        if page.get("/Annots"):
            return True
        ops = page.get_contents().operations
        return not ops or any(op not in _TEXT_ONLY_OPS for _, op in ops)
    except Exception:
        return True


def _pdf_layout(page):
    """带可选页眉的整页扫描图，不能仅凭字数判为文字页。按实际绘制面积跳过小标志。"""
    large = False
    try:
        if "/Resources" not in page or "/XObject" not in page["/Resources"]:
            return _pdf_text(page), False
        objects = page["/Resources"]["/XObject"]
        area = float(page.cropbox.width) * float(page.cropbox.height)

        def inspect(op, args, matrix, _tm):
            nonlocal large
            if op != b"Do" or large or not args or args[0] not in objects:
                return
            a, b, c, d = matrix[:4]
            # PDF 把图片绘在单位方块内，矩阵行列式的绝对值是变换后面积，含旋转。
            if 0 < area * .35 <= abs(a * d - b * c):
                large = objects[args[0]].get("/Subtype") == "/Image"

        text = (page.extract_text(visitor_operand_before=inspect) or "").strip()
        return text, large and len(re.sub(r"\s", "", text)) < 512
    except Exception:
        return _pdf_text(page), False


def pdf_content(path, index, page, text=None, image=None, *, recognize=True, large=False):
    """正文、指定页、资料库用同一规则。→ (文字, 是否采用了识别结果, 缺字原因)。"""
    if text is None:
        text, large = _pdf_layout(page)
    if not large and not _needs_ocr(text, page):
        return text, False, ""
    if not recognize:
        return text, False, "本次只读取原文和可用图像，未做本机文字识别"
    try:
        seen = ocr.pdf_page_text(path, index, page, image=image).strip()
    except ocr.OcrError as e:
        return text, False, str(e)
    if large and text and seen and seen not in text:
        return (seen if text in seen else text + "\n" + seen), True, ""
    if len(seen) > len(text):
        return seen, True, ""
    if large and text:
        return text, False, "仅取得页面文字，无法确认图中正文"
    return text, False, "" if seen else "本机文字识别没有认出字"


def _pdf_picture(path, index, page):
    img = ocr.pdf_image(path, index, page)
    if img is not None:
        try:
            return img, view_url(img)
        except DocError:
            pass
    return img, None


def _pdf_notes(scanned, unread, why, partial=()):
    notes = []
    if scanned:
        notes.append("第 %s 页是扫描件，%s" % (ranges(scanned), OCR_NOTE))
    if unread:
        notes.append("第 %s 页没有文字（多半是扫描件），读不出来：%s" % (ranges(unread), why))
    if partial:
        notes.append("第 %s 页有大幅图片，仅返回可选文字，图中正文读不出来，请用能看图的模型核对" % ranges(partial))
    return notes


def preview_page(path, number, *, recognize=False):
    """员工手动看这一页。只有完整渲染的 PDF 才能标为原页，不能用页里最大的图片代替。"""
    if read_extension(path) != ".pdf":
        rows, total, _ = image_pages_view(path, [number], 1, images=True, recognize=recognize)
        _, text, picture = rows[0]
        note = ("本页文字来自本机识别，请对照原图" if text else "本机没有识别出文字，请查看原图") if recognize else ""
        return text, picture, total, note, True
    reader, total = _pdf_reader(path)
    if not 1 <= number <= total:
        raise PageRangeError("这份 PDF 共 %d 页，没有第 %d 页。" % (total, number))
    page = reader.pages[number - 1]
    text, large = _pdf_layout(page)
    can_recognize = large or _needs_ocr(text, page)
    img = ocr.render_pdf_page(path, number - 1)
    notes = []
    if img is None:
        notes.append("本机无法绘制这一页，请下载原件核对")
    if recognize and can_recognize:
        text, used, error = pdf_content(path, number - 1, page, text, img, large=large)
        notes.append("包含本机识别的文字，请对照原页" if used else error or "未识别出更多文字")
    elif large and text:
        notes.append("仅提取可选文字，图片内容请对照原页")
    return text, view_url(img) if img is not None else "", total, "。".join(notes), can_recognize


def pdf_page_view(path, number):
    pages, total = pdf_pages_view(path, [number])
    return pages[0][1], pages[0][2], total


def pdf_pages_view(path, numbers, images=True, notes=None, *, recognize=True):
    """从 1 数。即使没有视觉模型，指定页也照常认字；带图时只渲染一次。"""
    rd, total = _pdf_reader(path)
    want = [n for n in numbers if 1 <= n <= total]
    if not want:
        raise DocError("这份 PDF 只有 %d 页，没有第 %s 页。" % (total, ranges(list(numbers)) or "?"))
    out, scanned, unread, partial, why = [], [], [], [], ""
    for n in want:
        cancellation.checkpoint()
        page = rd.pages[n - 1]
        img, url = _pdf_picture(path, n - 1, page) if images else (None, None)
        text, large = _pdf_layout(page)
        text, used, err = pdf_content(path, n - 1, page, text, img, recognize=recognize, large=large)
        if used:
            scanned.append(n)
        elif large and text and not url:
            partial.append(n)
        elif not text and not url:
            unread.append(n)
            why = err
        out.append((n, text, url))
    if notes is not None:
        notes.extend(_pdf_notes(scanned, unread, why, partial))
    return out, total


PAGE_MARK = re.compile(r"【第(\d+)页】")
PIC_MARK = re.compile(r"〔图(\d+)〕")


def ranges(nums):
    """[3, 4, 5, 9] → "3–5、9"。"""
    out, start, prev = [], None, None
    for n in sorted(set(nums)):
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append((start, prev))
            start = prev = n
    if start is not None:
        out.append((start, prev))
    return "、".join(str(a) if a == b else "%d–%d" % (a, b) for a, b in out)


def _encodings(start):
    if start.startswith((b"\xff\xfe", b"\xfe\xff")):
        return ("utf-16",)
    return ("utf-8-sig", "gb18030")


def _decode(raw):
    for enc in _encodings(raw):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def number_boundary(text, start, stop):
    """分批时避免把一串数字从中间切开。超长数字串和极小预算仍确保向前推进。"""
    if not (start < stop < len(text) and text[stop].isdecimal()):
        return stop
    prev = stop
    while prev > start and stop - prev < 32 and text[prev - 1].isdecimal():
        prev -= 1
    if prev <= start or stop - prev >= 32:
        return stop
    return prev


def text_slice(path, offset, limit):
    """大日志按字符而非字节翻页。跳过前文只保留一个小块，保留 Windows 换行符。"""
    with open(path, "rb") as f:
        encs = _encodings(f.read(2))
    for enc in (*encs, None):
        try:
            with open(path, encoding=enc or "utf-8", errors="strict" if enc else "replace", newline="") as f:
                skipped = 0
                while skipped < offset:
                    piece = f.read(min(65536, offset - skipped))
                    if not piece:
                        return "", skipped
                    skipped += len(piece)
                chunk = f.read(limit + 1)
                return chunk[:number_boundary(chunk, 0, limit)], None if len(chunk) > limit else skipped + len(chunk)
        except UnicodeDecodeError:
            continue


def _cell(v):
    from .docparse import _cell as c
    return c(v)


def md_table(rows):
    """[[格, 格], …] → Markdown 表格。第一行当表头。"""
    rows = [[str(c).replace("|", "｜").replace("\n", " ").strip() for c in r] for r in rows if r]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


class _Pictures:
    """一份文档里的图片：够大的才认，最多认 DOC_MAX_IMAGES 张，同一张图只认一次。"""

    def __init__(self, path, recognize=True):
        self.path, self.count, self.skipped, self.seen, self.failed = path, 0, 0, {}, ""
        self.recognize = recognize
        self.blobs = []         # 够大的、没重复的图，按在文档里出现的先后（版本 34：能看图的模型直接看，编号从 1 数）

    def mark(self, blob):
        """一张嵌在文档里的图 → 放进文字里的那几行：〔图N〕，认出字来的话后面跟着字。太小的、出现过的返回 ""。"""
        n, it = self.take(blob)
        if n is None:
            return ""
        return "〔图%d〕" % n + ("\n〔图片里的字：\n%s\n〕" % it if it else "")

    def text(self, blob):
        return self.take(blob)[1]

    def take(self, blob):
        """→ (编号, 认出来的字)。太小的、出现过的：(None, "")。"""
        if not blob:
            return None, ""
        key = hashlib.sha1(blob).hexdigest()[:20]
        if key in self.seen:
            return None, ""                         # 同一张图（页眉的标志、重复的截图）出现过了
        self.seen[key] = True
        w, h = ocr.image_size(blob)
        if w < IMAGE_MIN[0] or h < IMAGE_MIN[1]:
            return None, ""
        self.blobs.append(blob)
        return len(self.blobs), self._read(blob) if self.recognize else ""

    def _read(self, blob):
        # 命中缓存也占一个编号，保证同一份文档冷读和续读时的字符位置一致。
        if len(self.blobs) > DOC_MAX_IMAGES:
            self.skipped += 1
            self.failed = "图片太多，只认了前 %d 张" % DOC_MAX_IMAGES
            return ""
        try:
            text = ocr.embedded_text(self.path, blob)
            if text:
                self.count += 1
            return text
        except ocr.OcrError as e:
            self.skipped += 1
            self.failed = str(e)
            return ""

    def notes(self):
        out = []
        if self.count:
            out.append("里面 %d 张图片上的字是识别出来的，可能有个别错字" % self.count)
        if self.skipped:
            out.append("还有 %d 张图片里的字没读出来（%s）" % (self.skipped, self.failed))
        return out


# ---------------- Word ----------------

def _docx_text(p):
    """段落正文（python-docx 的 Paragraph.text 会遗漏嵌在内容控件里的 run）。"""
    from docx.oxml.ns import qn
    from docx.text.run import Run
    from .docparse import _word_children

    def runs(element):
        for child in _word_children(element):
            if child.tag == qn("w:r"):
                yield Run(child, p).text
            elif child.tag in (qn("w:hyperlink"), qn("w:fldSimple")):
                yield from runs(child)
    return "".join(runs(p._p)).strip()


def _docx_rows(table, read_picture):
    """聊天和资料库共用。按内容顺序展开嵌套表格，两个相邻的同值单元格仍然是两列。"""
    from docx.oxml.ns import qn
    from docx.table import Table, _Cell
    from .docparse import _word_blocks, _word_children
    # row.cells 按视觉网格补齐合并格，且跳过包在内容控件内的行和格。按 XML 实体读一次。
    for row in _word_children(table._tbl):
        if row.tag != qn("w:tr"):
            continue
        cancellation.checkpoint()
        cells = []
        for node in _word_children(row):
            if node.tag != qn("w:tc"):
                continue
            cell = _Cell(node, table)
            parts = []
            for item in _word_blocks(cell._tc, cell):
                if isinstance(item, Table):
                    parts.extend(" | ".join(r) for r in _docx_rows(item, read_picture))
                    continue
                text = _docx_text(item)
                parts.append(text)
                parts.extend(s for s in _docx_boxes(item) if s != text)
                parts.extend(read_picture(blob) for blob in _docx_blobs(item))
            cells.append(" ".join(filter(None, parts)))
        if any(cells):
            yield cells


def _docx_blobs(p):
    """这一段里嵌的图片（字节）。"""
    out = []
    try:
        for rid in p._p.xpath(".//a:blip[not(ancestor::w:del or ancestor::w:moveFrom)]/@r:embed"):
            part = p.part.related_parts.get(rid)     # 页眉、页脚和正文的关系编号相互独立
            if part is not None:
                out.append(part.blob)
    except Exception:
        pass
    return out


def _docx_boxes(p):
    """这一段里文本框的字（正文段落的 text 里不包含它们）。同一个文本框在文件里会存两份（新旧两种写法），去重。"""
    out = []
    try:
        for tp in p._p.xpath(".//w:txbxContent//w:p[not(ancestor::w:del or ancestor::w:moveFrom)]"):
            t = "".join(x.text or "" for x in tp.xpath(".//w:t")).strip()
            if t and t not in out:
                out.append(t)
    except Exception:
        pass
    return out


def read_docx(path, *, recognize=True, blocks=None):
    try:
        import docx
    except ImportError:
        raise DocError("读 Word 文件要 python-docx 组件，这台电脑上没有装。")
    from . import docparse
    from docx.table import Table
    try:
        d = docx.Document(path)
    except Exception as e:
        raise DocError("这份 Word 文件打不开（%s）。如果它其实是旧格式改的后缀，请用 Word 另存为 .docx。" % type(e).__name__)
    pics = _Pictures(path, recognize)
    out = []
    for prefix, block in docparse._iter_docx_blocks(d):
        cancellation.checkpoint()
        if isinstance(block, Table):
            rows = list(_docx_rows(block, pics.mark))
            if rows:
                out.append((prefix + "\n" if prefix else "") + md_table(rows))
                if blocks is not None:
                    if prefix:
                        blocks.append({"text": prefix})
                    blocks.append({"table": rows})
            continue
        t = _docx_text(block)
        if t:
            level = None
            try:
                level = docparse.style_rank(block.style.name) or docparse._outline_level(block)
            except Exception:
                level = None
            heading = "#" * min(level, 6) + " " if level and not prefix else ""
            out.append(prefix + heading + t)
            if blocks is not None:
                blocks.append({"text": prefix + t, "level": len(heading.strip())})
        for b in _docx_boxes(block):
            if b != t:
                out.append(b)
                if blocks is not None:
                    blocks.append({"text": b})
        for blob in _docx_blobs(block):
            it = pics.mark(blob)
            if it:
                out.append(it)
                if blocks is not None:
                    blocks.append({"text": it})
    doc = Doc([("", "\n\n".join(out))], pics.notes(), kind="docx")
    doc.pictures = pics.blobs
    return doc


# ---------------- PPT ----------------

def _slide_blobs(shapes):
    out = []
    for sh in shapes:
        if getattr(sh, "shape_type", None) == 6 or sh.__class__.__name__ == "GroupShape":
            out += _slide_blobs(sh.shapes)
        elif getattr(sh, "shape_type", None) == 13:      # 图片
            try:
                out.append(sh.image.blob)
            except Exception:
                pass
    return out


def slide_text(sl, pics=None):
    """一页幻灯片 → (标题, 文字)。"""
    from . import docparse
    title_shape = sl.shapes.title if sl.shapes.title is not None else None
    title = title_shape.text_frame.text.strip().replace("\n", " ") if title_shape is not None and title_shape.has_text_frame else ""
    lines, tables = docparse._shape_texts(sl.shapes, title_shape)
    body = ([title] if title else []) + lines
    for t in tables:
        body.append(md_table([r.split(" | ") for r in t.split("\n")]))
    if pics is not None:
        for blob in _slide_blobs(sl.shapes):
            it = pics.mark(blob)
            if it:
                body.append(it)
    try:
        if sl.has_notes_slide:
            notes = sl.notes_slide.notes_text_frame.text.strip()
            if notes:
                body.append("备注：" + notes)
    except Exception:
        pass
    return title, "\n".join(body).strip()


def read_pptx(path, *, recognize=True):
    try:
        import pptx
    except ImportError:
        raise DocError("读 PPT 文件要 python-pptx 组件，这台电脑上没有装。")
    try:
        prs = pptx.Presentation(path)
    except Exception as e:
        raise DocError("这份 PPT 打不开（%s）。" % type(e).__name__)
    pics = _Pictures(path, recognize)
    segs = []
    for i, sl in enumerate(prs.slides):
        cancellation.checkpoint()
        _, text = slide_text(sl, pics)
        segs.append(("第%d张" % (i + 1), text))
    doc = Doc(segs, pics.notes(), kind="pptx")
    doc.pictures = pics.blobs
    return doc


# ---------------- Excel ----------------

class UnverifiedCell(str):
    """表格中没有可靠结果的单元格。保留可读原文，和碰巧同名的正常文字区分。"""


class ExcelValues:
    """只读工作簿。仅遇到公式时打开数值缓存，不运行公式，不写回原文件。"""

    CACHE_NOTE = "公式值来自文件中的缓存，未重新计算。"

    def __init__(self, path):
        self.path = path
        self.cache = None
        self.uncached = 0
        self.cached = 0
        self.resources = ExitStack()

    def _open(self, data_only):
        import openpyxl
        source = self.path
        # openpyxl 会拒绝有时间戳的后缀。只对已有版本使用文件对象，两个视图各自持有句柄。
        if read_extension(source) in (".xlsx", ".xlsm") and not str(source).lower().endswith((".xlsx", ".xlsm")):
            source = self.resources.enter_context(open(source, "rb"))
        book = openpyxl.load_workbook(source, read_only=True, data_only=data_only)
        self.resources.callback(book.close)
        return book

    def __enter__(self):
        try:
            self.book = self._open(False)
        except BaseException:
            self.resources.close()
            raise
        return self

    def __exit__(self, *_):
        self.resources.close()

    def rows(self, ws, *, formulas_by_cell=None):
        ws.reset_dimensions()  # 部分导出工具把整张表误标为 A1:A1
        cached_rows, scanned = None, 0
        for n, row in enumerate(ws.iter_rows(), 1):
            cancellation.checkpoint()
            values = [UnverifiedCell(c.value) if c.data_type == "e" else c.value for c in row]
            formulas = [j for j, c in enumerate(row) if c.data_type == "f"]
            if formulas:
                if cached_rows is None:
                    if self.cache is None:
                        self.cache = self._open(True)
                    sheet = self.cache[ws.title]
                    sheet.reset_dimensions()
                    cached_rows = sheet.iter_rows()
                while scanned < n:
                    cancellation.checkpoint()
                    cached = next(cached_rows, ())
                    scanned += 1
                for j in formulas:
                    formula = values[j]
                    raw = formula if isinstance(formula, str) else getattr(formula, "text", "")
                    if formulas_by_cell is not None:
                        formulas_by_cell[n - 1, j] = raw or "公式原文不可用"
                    if j < len(cached) and cached[j].value is not None:
                        cell = cached[j]
                        self.cached += 1
                        values[j] = UnverifiedCell(cell.value) if cell.data_type == "e" else cell.value  # 包括 0 和 False
                    else:
                        self.uncached += 1
                        values[j] = UnverifiedCell("〔未计算公式〕" + (raw or "结果未缓存"))
            yield values


def read_xlsx(path, *, grid_limit=0):
    segs, limited = [], []
    # 只为预览保留真实单元格边界。不能从制表符、换行符猜测行列。
    sheets, remaining = [], grid_limit
    try:
        with ExcelValues(path) as reader:
            for ws in reader.book.worksheets:
                lines = []
                if grid_limit and len(sheets) < 64:
                    grid = {"name": ws.title, "rows": [], "limited": False}
                    sheets.append(grid)
                else:
                    grid = None
                for n, row in enumerate(reader.rows(ws)):
                    if n >= SHEET_MAX_ROWS:
                        limited.append(ws.title)
                        if grid is not None:
                            grid["limited"] = True
                        lines.append("……（只读取了前 %d 行）" % SHEET_MAX_ROWS)
                        break
                    cells = [_cell(c) for c in row]
                    if any(cells):
                        lines.append("\t".join(cells))
                        if grid is not None:
                            shown = [v if isinstance(v, str) else cells[j] for j, v in enumerate(row[:20])]
                            cost = sum(len(c) + 1 for c in shown)
                            if cost > remaining or n >= 100:
                                grid["limited"] = True
                                grid = None
                            else:
                                remaining -= cost
                                grid["limited"] |= any(cells[20:])
                                grid["rows"].append({"number": n + 1, "cells": shown})
                segs.append(("工作表 %s" % ws.title, "\n".join(lines)))
    except ImportError:
        raise DocError("读 Excel 文件要 openpyxl 组件，这台电脑上没有装。")
    except cancellation.Cancelled:
        raise
    except Exception as e:
        raise DocError("这份 Excel 打不开（%s）。" % type(e).__name__)
    notes = ["有 %d 个格子是没算过的公式，显示的是公式本身" % reader.uncached] if reader.uncached else []
    if reader.cached:
        notes.append(reader.CACHE_NOTE)
    doc = Doc(segs, notes, kind="xlsx")
    doc.limited_sheets = limited
    if grid_limit:
        doc.sheets = sheets
        doc.complete = not limited
        if len(sheets) < len(segs):
            doc.notes.append("表格视图最多列出前 64 张工作表")
    return doc


def read_xls(path):
    try:
        import xlrd
    except ImportError:
        raise DocError("这是旧格式的 Excel（.xls），读它要 xlrd 组件，这台电脑上没有装。请用 Excel 另存为 .xlsx 再给我。")
    try:
        wb = xlrd.open_workbook(path)
    except Exception as e:
        raise DocError("这份 Excel 打不开（%s）。" % type(e).__name__)
    segs = []
    for sh in wb.sheets():
        lines = []
        for r in range(sh.nrows):
            cancellation.checkpoint()
            if r >= SHEET_MAX_ROWS:
                lines.append("……（只读取了前 %d 行）" % SHEET_MAX_ROWS)
                break
            cells = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                v = cell.value
                if cell.ctype == 3:                     # 日期
                    try:
                        v = xlrd.xldate_as_datetime(v, wb.datemode)
                    except Exception:
                        pass
                elif cell.ctype == 4:                   # 真假
                    v = bool(v)
                elif cell.ctype in (0, 6):
                    v = None
                cells.append(_cell(v))
            if any(cells):
                lines.append("\t".join(cells))
        segs.append(("工作表 %s" % sh.name, "\n".join(lines)))
    doc = Doc(segs, kind="xls")
    doc.limited_sheets = [sh.name for sh in wb.sheets() if sh.nrows > SHEET_MAX_ROWS]
    return doc


# ---------------- PDF ----------------

class PDFLayoutCache:
    """只在本次任务存放 PDF 自带的可选文字和版式标记。不保留文件句柄、图片或 OCR 结果。"""
    MAX_PAGES = 2048
    MAX_CHARS = 1_000_000

    def __init__(self):
        self.lock = threading.Lock()
        self.pages = OrderedDict()
        self.chars = 0

    @staticmethod
    def identity(reader):
        # 对解析器实际打开的字节做摘要，避免同名、同大小、同修改时间的新文件命中。
        # 非内存输入或超大文件沿用原解析路径，避免为了缓存额外加载整份文件。
        stream = getattr(reader, "stream", None)
        if hasattr(stream, "getbuffer"):
            try:
                with stream.getbuffer() as data:
                    if len(data) <= 64 * 1024 * 1024:
                        return hashlib.sha256(data).digest()
            except (BufferError, OSError, TypeError, ValueError):
                pass
        return None

    def layout(self, page, digest, index):
        key = digest, index
        with self.lock:
            if key in self.pages:
                self.pages.move_to_end(key)
                return self.pages[key]
        value = _pdf_layout(page)
        size = len(value[0])
        if 0 < size <= self.MAX_CHARS:
            with self.lock:
                if key not in self.pages:
                    self.chars += size
                    self.pages[key] = value
                    while len(self.pages) > self.MAX_PAGES or self.chars > self.MAX_CHARS:
                        self.chars -= len(self.pages.popitem(last=False)[1][0])
        return value


def read_pdf(path, need=None, *, offset=0, views=0, recognize=True, layout_cache=None):
    """顺读时按 Doc.text 的实际长度切段。仅对本段要展示的页画图，避免扫描件被整本预读。"""
    rd, total = _pdf_reader(path)
    digest = layout_cache.identity(rd) if layout_cache is not None else None
    segs, got, scanned, unread, why = [], 0, [], [], ""
    pictures, failed_views, partial = [], [], []
    # 资料库、完整预览（need=None）仍能取全本。只读文字也不在首次调用里认几百页。
    limit = views or (12 if recognize and ocr.available() else 0)
    taken = 0
    for i in range(total):
        cancellation.checkpoint()
        if need is not None and got >= need:
            break
        page, n = rd.pages[i], i + 1
        text, large = layout_cache.layout(page, digest, i) if digest is not None else _pdf_layout(page)
        loc = "第%d页" % n
        marker = got + (2 if i else 0)         # 正文段之间有两个换行
        if large or _needs_ocr(text, page):
            present = marker >= offset and (need is None or marker < need)
            if present and need is not None and limit and taken >= limit:
                break
            img = url = None
            if present:
                taken += 1
                if views:
                    img, url = _pdf_picture(path, i, page)
                    if url:
                        pictures.append((n, url))
                    else:
                        failed_views.append(n)
            text, used, err = pdf_content(path, i, page, text, img, recognize=recognize, large=large)
            if used:
                scanned.append(n)
            elif large and text and not url and present:
                partial.append(n)
            elif not text and not url and present:
                unread.append(n)
                why = err
        segs.append((loc, text))
        got = marker + len(loc) + 3 + len(text)
    notes = _pdf_notes(scanned, unread, why, partial)
    if failed_views:
        notes.append("第 %s 页画不成图" % ranges(failed_views))
    complete = len(segs) == total
    if not complete:
        notes.append("这份 PDF 共 %d 页，现在读到第 %d 页；接着用 offset 往后读" % (total, len(segs)))
    doc = Doc(segs, notes, complete, kind="pdf")
    doc.scanned, doc.unread, doc.pages, doc.views = scanned, sorted(unread + partial), total, pictures
    return doc


# ---------------- 网页、图片 ----------------

def read_html(path, raw=False):
    with open(path, "rb") as f:
        data = f.read()
    if raw:
        return Doc([("", _decode(data))], kind="text")
    from . import webread
    page = webread.decode(data)
    title, text, js = webread.extract_html(page)
    if not text.strip() or (js and len(text.strip()) < 20):        # 没有正文，或者只有一两个词而网页是脚本生成的
        return Doc([("", page)], ["这个网页文件里没读出正文（内容多半是脚本生成的），下面是源码"], kind="text")
    head = ("# %s\n\n" % title.strip()) if title and title.strip() and title.strip() not in text[:200] else ""
    return Doc([("", head + text)], ["这是网页的正文（去掉了脚本和样式）。要看或者要改源码：路径后面加 #源码"], kind="html")


def read_image(path):
    try:
        text = ocr.image_text(path)
    except ocr.OcrError as e:
        raise DocError("这是一张图片，里面的字读不出来：%s。" % e)
    if not text.strip():
        return Doc([("", "")], ["这张图片里没有认出文字"], kind="image")
    return Doc([("", text)], ["这是一张图片，" + OCR_NOTE], kind="image")


# ---------------- 旧格式：先转成新格式 ----------------

def find_soffice():
    p = shutil.which("soffice") or shutil.which("libreoffice")
    if p:
        return p
    for c in (r"C:\Program Files\LibreOffice\program\soffice.exe", r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
              "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
        if os.path.isfile(c):
            return c
    return None


def converters(ext, target):
    """自己读不出来时（更老的 Word 6/95 之类）的后备：能把旧格式转成新格式的程序，按先后试：[(名字, 做法)]。
    做法(源文件, 目标文件) 成功返回 True。只有不带窗口的命令行转换（LibreOffice、macOS 的 textutil）；
    **不操控 Word、WPS、PowerPoint**——那会在后台留下开着的 Office，用户再开文件就弹"文件正在使用"。"""
    out = []
    so = find_soffice()
    if so:
        def by_soffice(src, dst):
            d = os.path.dirname(dst)
            # 用单独的配置目录：不碰用户自己开着的 LibreOffice，也不会被它占着而转不了
            prof = "-env:UserInstallation=" + Path(d, "lo-profile").absolute().as_uri()
            r = cancellation.run_local([so, prof, "--headless", "--norestore", "--convert-to", target.lstrip("."), "--outdir", d, src],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=CONVERT_SECONDS)
            made = os.path.join(d, os.path.splitext(os.path.basename(src))[0] + target)
            if r.returncode == 0 and os.path.isfile(made):
                if made != dst:
                    os.replace(made, dst)
                return True
            return False
        out.append(("LibreOffice", by_soffice))
    if sys.platform == "darwin" and target == ".docx" and os.path.isfile("/usr/bin/textutil"):
        def by_textutil(src, dst):
            r = cancellation.run_local(["/usr/bin/textutil", "-convert", "docx", "-output", dst, src],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=CONVERT_SECONDS)
            return r.returncode == 0 and os.path.isfile(dst)
        out.append(("macOS 自带的 textutil", by_textutil))
    return out


def convert_old(path, how=None):
    """旧格式的文件 → 转好的新格式文件的路径（放在缓存目录里，同一个文件只转一次）。转不了抛 DocError。"""
    ext = os.path.splitext(path)[1].lower()
    target = OLD_EXT[ext]
    base = os.path.join(ocr.CACHE_DIR, "converted") if ocr.CACHE_DIR else os.path.join(tempfile.gettempdir(), "companyagent-converted")
    key = ocr._key(path, "conv2")
    dst = os.path.join(base, key + target)
    if os.path.isfile(dst) and zipfile.is_zipfile(dst):
        return dst
    os.makedirs(base, exist_ok=True)
    ways = converters(ext, target) if how is None else how
    for name, fn in ways:
        cancellation.checkpoint()
        try:
            # 各次转换独享输出和用户配置。进程中断、失败、源文件被换掉都不能污染缓存。
            with tempfile.TemporaryDirectory(dir=base, prefix="convert-") as folder:
                staged = os.path.join(folder, "out" + target)
                if not fn(os.path.abspath(path), staged) or not zipfile.is_zipfile(staged):
                    continue
                cancellation.checkpoint()
                if key != ocr._key(path, "conv2"):
                    break
                os.replace(staged, dst)
                return dst
        except cancellation.Cancelled:
            raise
        except Exception:
            continue
    raise DocError("试过 " + "、".join(n for n, _ in ways) + "，没转成。" if ways else "")


def read_old(path, *, recognize=True):
    """旧格式（.doc .wps .rtf .odt .ppt .pps .odp）：自己解析，直接读出文字（agent/oldformats.py）。
    读不出来、而这台电脑上有 LibreOffice 或 textutil 时，转成新格式再读。都不行才说读不了。"""
    from . import oldformats
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in (".doc", ".wps"):
            return Doc([("", oldformats.doc_text(path))], kind="text")
        if ext == ".rtf":
            return Doc([("", oldformats.rtf_text(path))], kind="text")
        if ext in (".odt", ".odp"):
            return Doc([("", oldformats.odf_text(path))], kind="text")
        pages = oldformats.ppt_slides(path)
        return Doc([("备注" if t.startswith("〔备注〕") else "第 %d 页" % (i + 1), t.replace("〔备注〕\n", "", 1))
                    for i, t in enumerate(pages) if t.strip()], kind="slides")
    except oldformats.OldFormatError as e:
        why = str(e)
    except (OSError, ValueError, IndexError, struct.error, UnicodeError) as e:
        why = "这个文件读不出来（%s）。" % type(e).__name__
    if "密码" not in why:
        try:
            new = convert_old(path)
            reader = read_docx if OLD_EXT[ext] == ".docx" else read_pptx
            doc = reader(new, recognize=recognize)
            doc.notes.insert(0, "原文件是旧格式（%s），已经转成新格式来读" % ext)
            return doc
        except DocError:
            pass
    raise DocError(why)


# ---------------- 入口 ----------------

def read(path, need=None, raw=False, *, offset=0, views=0, recognize=True, layout_cache=None):
    ext = read_extension(path)
    if ext in HTML_EXT:
        return read_html(path, raw)
    if ext in TEXT_EXT or ext == "":
        with open(path, "rb") as f:
            return Doc([("", _decode(f.read()))], kind="text")
    if ext == ".docx":
        return read_docx(path, recognize=recognize and not views)
    if ext == ".pdf":
        return read_pdf(path, need, offset=offset, views=views, recognize=recognize, layout_cache=layout_cache)
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx(path)
    if ext == ".xls":
        return read_xls(path)
    if ext == ".pptx":
        return read_pptx(path, recognize=recognize and not views)
    if ext in IMAGE_EXT:
        if not recognize:
            raise DocError("本次不使用本机文字识别，需用能看图的模型读取图片。")
        return read_image(path)
    if ext in OLD_EXT:
        return read_old(path, recognize=recognize)
    if looks_text(path):                    # 不认识的后缀：里面是文字就当文本读
        with open(path, "rb") as f:
            return Doc([("", _decode(f.read()))], kind="text")
    raise DocError("暂不支持读取 %s 类型的文件。能读的有：文本、Word、Excel、PPT、PDF、网页、图片" % (ext or "这种"))


def looks_text(path, probe=8192):
    """文件开头这一段是不是文字（没有 0 字节，按 UTF-8 或 GB18030 解得开）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(probe)
    except OSError:
        return False
    if not head:
        return True
    if b"\x00" in head:
        return False
    for enc in ("utf-8", "gb18030"):
        try:
            head.decode(enc)
            return True
        except UnicodeDecodeError as e:
            if e.start >= len(head) - 4:         # 只是最后一个字被截断了
                return True
    return False
