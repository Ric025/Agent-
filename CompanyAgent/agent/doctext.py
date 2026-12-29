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
OLD_EXT = {".doc": ".docx", ".rtf": ".docx", ".odt": ".docx", ".wps": ".docx", ".ppt": ".pptx", ".pps": ".pptx", ".odp": ".pptx",
           ".dps": ".pptx"}                  # .wps / .dps：WPS 文字、WPS 演示，和 .doc / .ppt 是同一种文件
MAIL_EXT = {".eml", ".msg"}                  # 版本 38：邮件、另存的网页、压缩包（agent/bundles.py）
WEB_ARCHIVE_EXT = {".mht", ".mhtml"}
ZIP_EXT = {".zip"}
WPS_SHEET_EXT = {".et"}                      # WPS 表格，和 .xls 是同一种文件
# 新格式的几个"兄弟"后缀（版本 38）：带宏的、模板、放映文件。里面和 .docx / .pptx / .xlsx 是同一种东西，只是包里登记的类型不同
# ——python-docx、python-pptx 因为这个登记不认它们（"is not a Word file, content type is …macroEnabled…"）。读的时候不运行宏。
SIBLING_EXT = {".docm": "docx", ".dotx": "docx", ".dotm": "docx",
               ".pptm": "pptx", ".ppsx": "pptx", ".ppsm": "pptx", ".potx": "pptx", ".potm": "pptx",
               ".xltx": "xlsx", ".xltm": "xlsx"}
READABLE = (TEXT_EXT | HTML_EXT | IMAGE_EXT | SHEET_EXT | set(OLD_EXT) | {".docx", ".pdf", ".pptx"}
            | MAIL_EXT | WEB_ARCHIVE_EXT | ZIP_EXT | WPS_SHEET_EXT | set(SIBLING_EXT))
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
        if type(e).__name__ == "DependencyError":       # 加了保护（AES）的 PDF 要 cryptography 才解得开
            raise DocError("这份 PDF 加了保护，这台电脑上缺少解开它要用的组件（cryptography），读不了。")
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


def _looks_big5(raw):
    """这段不是 UTF-8 的中文，像不像繁体的 Big5（版本 38）。GB18030 几乎什么字节都解得开，Big5 的文件按它解不报错，
    出来的是一串不认识的字（"關於第三季度"读成"闽材材…"）。区别在第二个字节：Big5 的常用字有三四成落在 0x40–0x7E，
    简体常用字（GB2312）的第二个字节一律不小于 0xA1。"""
    sample = raw[:200000]
    pairs = low = i = 0
    while i < len(sample) - 1:
        if sample[i] < 0x81:
            i += 1
            continue
        pairs += 1
        low += sample[i + 1] < 0x80
        i += 2
    return pairs >= 20 and low > pairs * 0.15


def _decode(raw):
    for enc in _encodings(raw):
        if enc == "gb18030" and _looks_big5(raw):
            try:
                return raw.decode("cp950")
            except UnicodeDecodeError:
                pass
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

def _docx_text(p, marks=None):
    """段落正文（python-docx 的 Paragraph.text 会遗漏嵌在内容控件里的 run）。
    marks（版本 38）：给了就在脚注、尾注的引用处标上〔注 1〕〔尾注 1〕，并把 {("footnote", 文件里的编号): 第几个} 记进去。"""
    from docx.oxml.ns import qn
    from docx.text.run import Run
    from .docparse import _word_children

    def runs(element):
        for child in _word_children(element):
            if child.tag == qn("w:r"):
                yield Run(child, p).text
                if marks is not None:
                    for kind, label in (("footnote", "注"), ("endnote", "尾注")):
                        for ref in child.findall(qn("w:%sReference" % kind)):
                            key = (kind, ref.get(qn("w:id")))
                            if key not in marks:
                                marks[key] = 1 + sum(1 for k in marks if k[0] == kind)
                            yield "〔%s %d〕" % (label, marks[key])
            elif child.tag in (qn("w:hyperlink"), qn("w:fldSimple")):
                yield from runs(child)
    return "".join(runs(p._p)).strip()


def _docx_extras(d, marks):
    """正文以外的三处文字（版本 38）：脚注、尾注、批注。以前读 Word 不带它们——合同里"依据某号文"的脚注、
    领导写在边上的批注，模型都看不到。返回 [一段文字]，顺序是脚注、尾注、批注。"""
    from docx.oxml import parse_xml
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    parts = {}
    try:
        for rel in d.part.rels.values():
            kind = rel.reltype.rsplit("/", 1)[-1]
            if kind in ("footnotes", "endnotes", "comments") and not rel.is_external:
                parts[kind] = parse_xml(rel.target_part.blob)
    except Exception:
        return []

    def text_of(node):
        lines = [_docx_text(Paragraph(para, d)) for para in node.iter(qn("w:p"))]
        return "\n".join(line for line in lines if line)
    out = []
    for kind, tag, label in (("footnotes", "footnote", "脚注"), ("endnotes", "endnote", "尾注")):
        notes = []
        for node in (parts[kind].findall(qn("w:" + tag)) if kind in parts else []):
            if node.get(qn("w:type")) in ("separator", "continuationSeparator", "continuationNotice"):
                continue
            text = text_of(node)
            if text:
                number = marks.get((tag, node.get(qn("w:id"))))
                notes.append((number if number is not None else 10 ** 6, text))
        notes.sort(key=lambda item: item[0])
        out += ["〔%s%s〕%s" % (label, " %d" % number if number < 10 ** 6 else "", text) for number, text in notes]
    if "comments" in parts:
        where = {}
        try:
            for para in d.element.body.iter(qn("w:p")):
                ids = [n.get(qn("w:id")) for n in para.iter(qn("w:commentRangeStart"), qn("w:commentReference"))]
                if ids:
                    quote = _docx_text(Paragraph(para, d))
                    for i in ids:
                        where.setdefault(i, quote)
        except Exception:
            pass
        for node in parts["comments"].findall(qn("w:comment")):
            text = text_of(node)
            if not text:
                continue
            who = (node.get(qn("w:author")) or "").strip()
            quote = where.get(node.get(qn("w:id"))) or ""
            quote = "（批在这一段：“%s%s”）" % (quote[:40], "……" if len(quote) > 40 else "") if quote else ""
            out.append("〔批注〕%s%s%s" % (who + "：" if who else "", text, quote))
    return out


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
    out, marks = [], {}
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
        t = _docx_text(block, marks)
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
        for b in _docx_boxes(block) + _diagrams(d.part, block._p):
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
    for extra in _docx_extras(d, marks):
        out.append(extra)
        if blocks is not None:
            blocks.append({"text": extra})
    notes = pics.notes()
    try:
        from docx.oxml.ns import qn
        revised = next(d.element.body.iter(qn("w:ins"), qn("w:del"), qn("w:moveFrom")), None) is not None
    except Exception:
        revised = False
    if revised:
        notes.append("这份文档里有还没有接受的修订，这里读出来的是接受全部修订以后的样子（被删掉的内容没有列出）")
    doc = Doc([("", "\n\n".join(out))], notes, kind="docx")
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


DIAGRAM_ITEMS = 200          # 一张图示（SmartArt）最多列这么多项


def diagram_text(blob):
    """SmartArt 图示（组织结构图、流程图）里的字（版本 38）。图示的字不在页面里，单独存在一份"图示数据"里，
    以前读 PPT、读 Word 完全读不到——一页组织结构图，模型看到的是空白。按上下级关系排成缩进的列表。"""
    import xml.etree.ElementTree as ET
    if b"<!DOCTYPE" in blob[:4096] or b"<!ENTITY" in blob[:4096]:
        return ""
    try:
        root = ET.fromstring(blob)
    except ET.ParseError:
        return ""
    dgm = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
    a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    texts, order, top = {}, [], None
    for pt in root.iter(dgm + "pt"):
        kind, pid = pt.get("type") or "node", pt.get("modelId")
        if kind == "doc":
            top = pid
        if kind not in ("node", "asst", "doc"):
            continue
        body = pt.find(dgm + "t")
        lines = ["".join(t.text or "" for t in para.iter(a + "t")).strip() for para in body.iter(a + "p")] if body is not None else []
        text = " ".join(line for line in lines if line)
        if text or kind == "doc":
            texts[pid] = text
            order.append(pid)
    children = {}
    for cxn in root.iter(dgm + "cxn"):
        if (cxn.get("type") or "parOf") != "parOf":
            continue
        try:
            rank = int(cxn.get("srcOrd") or 0)
        except ValueError:
            rank = 0
        children.setdefault(cxn.get("srcId"), []).append((rank, cxn.get("destId")))
    out, seen = [], set()

    def walk(pid, depth):
        if pid in seen or len(out) >= DIAGRAM_ITEMS or depth > 12:
            return
        seen.add(pid)
        if texts.get(pid):
            out.append("  " * depth + "- " + texts[pid])
            depth += 1
        for _, child in sorted(children.get(pid, []), key=lambda item: item[0]):
            if child in texts:
                walk(child, depth)
    if top is not None:
        walk(top, 0)
    for pid in order:                                   # 没连上的（或者没有上下级信息的）也列出来
        if pid not in seen and texts.get(pid) and len(out) < DIAGRAM_ITEMS:
            out.append("- " + texts[pid])
    return "〔图示〕\n" + "\n".join(out) if out else ""


def _diagrams(part, element=None):
    """这个部件（一页幻灯片、Word 正文）引用的图示。element 给了就只要这个元素里画的那几张，按出现的先后。"""
    try:
        rels = {rid: rel for rid, rel in part.rels.items() if rel.reltype.endswith("/diagramData") and not rel.is_external}
        if not rels:
            return []
        if element is not None:
            wanted = element.xpath(".//*[local-name()='relIds']/@*[local-name()='dm']")
            rels = {rid: rels[rid] for rid in wanted if rid in rels}
        return [text for text in (diagram_text(rel.target_part.blob) for rel in rels.values()) if text]
    except Exception:
        return []


CHART_ROWS = 60              # 一张图表最多列这么多个类别


def _chart_number(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return ("%.4f" % v).rstrip("0").rstrip(".") if v != int(v) else str(int(v))
    return str(v)


def _slide_charts(shapes, depth=0):
    """这一页上的图表（版本 38）：标题和画图用的数（类别 × 系列）。以前读 PPT 完全不提图表——一页"各地区销售额"的柱状图，
    模型连这一页有图都不知道。数取自 PPT 里存的那份图表数据，不是从图上认的。组合里的也算。"""
    out = []
    for sh in shapes:
        try:
            if getattr(sh, "shape_type", None) == 6 and depth < 4:        # 组合
                out += _slide_charts(sh.shapes, depth + 1)
                continue
            if not getattr(sh, "has_chart", False):
                continue
            chart = sh.chart
            title = ""
            try:
                if chart.has_title and chart.chart_title.has_text_frame:
                    title = chart.chart_title.text_frame.text.strip().replace("\n", " ")
            except Exception:
                title = ""
            rows = None
            for plot in chart.plots:
                cats = [str(c) for c in plot.categories]
                series = [(se.name or "系列 %d" % (n + 1), list(se.values)) for n, se in enumerate(plot.series)]
                if not series:
                    continue
                if rows is None:
                    rows = [["类别"]] + [[c] for c in cats[:CHART_ROWS]]
                for name, values in series:
                    rows[0].append(str(name))
                    for i in range(1, len(rows)):
                        rows[i].append(_chart_number(values[i - 1]) if i - 1 < len(values) else "")
            head = "〔图表%s〕" % ("：" + title if title else "")
            if rows and len(rows) > 1:
                more = len(cats) - CHART_ROWS if len(cats) > CHART_ROWS else 0
                out.append(head + "\n" + md_table(rows) + ("\n（还有 %d 个类别没有列出）" % more if more else ""))
            else:
                out.append(head + "（图表的数据读不出来，要看图）")
        except Exception:
            continue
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
    body += _slide_charts(sl.shapes)
    body += _diagrams(sl.part)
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
        if sl._element.get("show") in ("0", "false") and text:
            text = "（这一页在放映时是隐藏的）\n" + text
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
        if "encrypt" in str(e).lower() or "password" in str(e).lower():
            raise DocError(LOCKED_FILE)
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


PDF_EXTRAS = 60              # 一页最多列这么多项表单内容、这么多条批注


def _pdf_value(v):
    """PDF 里的一个值 → 给人看的字（多行并成一行）。"""
    try:
        v = v.get_object() if hasattr(v, "get_object") else v
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            return "、".join(x for x in (_pdf_value(item) for item in v) if x)
        if isinstance(v, bytes):
            v = v.decode("utf-8", "replace")
        return re.sub(r"\s*[\r\n]+\s*", " ", str(v)).strip()
    except Exception:
        return ""


def _pdf_page_extras(page):
    """这一页上不在正文里的两样东西（版本 38）：表单里填的内容、别人加的批注。
    填好的 PDF 表单（报销单、申请表），填进去的字存在表单域里，取正文取不到——以前模型只看得到印好的"姓名：  金额：  "，
    看不到填了什么；审合同时加在 PDF 上的便签、文字批注也一样。返回一段文字，没有就是 ""。"""
    try:
        annots = page.get("/Annots")
        annots = annots.get_object() if annots is not None and hasattr(annots, "get_object") else annots
        if not annots:
            return ""
        fields, empty, comments, seen = [], 0, [], set()
        for ref in annots:
            a = ref.get_object() if hasattr(ref, "get_object") else ref
            kind = str(a.get("/Subtype", ""))
            if kind == "/Widget":
                names, ftype, value, label, node = [], None, None, "", a
                for _ in range(8):                      # 名字、类型、值可能挂在上一级的域上
                    if "/T" in node:
                        names.insert(0, _pdf_value(node["/T"]))
                    if ftype is None and "/FT" in node:
                        ftype = str(node["/FT"])
                    if value is None and "/V" in node:
                        value = node["/V"]
                    if not label and "/TU" in node:
                        label = _pdf_value(node["/TU"])
                    parent = node.get("/Parent")
                    if parent is None:
                        break
                    node = parent.get_object()
                name = label or ".".join(x for x in names if x) or "（没有名字的一项）"
                if ftype == "/Btn":
                    try:
                        flags = int(a.get("/Ff", node.get("/Ff", 0)) or 0)
                    except Exception:
                        flags = 0
                    if flags & 0x10000:                 # 普通按钮（提交、重置），不是勾选项
                        continue
                    state = _pdf_value(value).lstrip("/")
                    shown = "未勾选" if state in ("", "Off") else "已勾选" if state in ("Yes", "On", "1") else "选了 " + state
                elif ftype == "/Sig":
                    shown = "已签名" if value is not None else "未签名"
                else:
                    shown = _pdf_value(value).lstrip("/") if ftype == "/Ch" else _pdf_value(value)
                    if not shown:
                        empty += 1
                        continue
                if (name, shown) not in seen:
                    seen.add((name, shown))
                    fields.append("%s：%s" % (name, shown))
            elif kind not in ("/Link", "/Popup", ""):
                text = _pdf_value(a.get("/Contents"))
                if text:
                    who = _pdf_value(a.get("/T"))
                    comments.append("〔批注〕%s%s" % (who + "：" if who else "", text))
        out = []
        if fields:
            more = "\n（这一页还有 %d 项没有列出）" % (len(fields) - PDF_EXTRAS) if len(fields) > PDF_EXTRAS else ""
            blank = "\n（另有 %d 项没有填）" % empty if empty else ""
            out.append("〔表单里填的内容〕\n" + "\n".join(fields[:PDF_EXTRAS]) + more + blank)
        if comments:
            out.append("\n".join(comments[:PDF_EXTRAS])
                       + ("\n（这一页还有 %d 条批注没有列出）" % (len(comments) - PDF_EXTRAS) if len(comments) > PDF_EXTRAS else ""))
        return "\n\n".join(out)
    except Exception:
        return ""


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
        extra = _pdf_page_extras(page)
        if extra:
            text = (text + "\n\n" if text else "") + extra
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


# ---------------- 后缀和内容对不上的文件（版本 38） ----------------
# 业务系统"导出 Excel"给的常常是一张网页表格或者一份 XML，后缀却写 .xls；"导出 Word"给的是网页或 RTF，后缀写 .doc；
# 也有人直接把 .xls 改名成 .xlsx。以前只看后缀：这些文件一律"打不开（XLRDError）"，还让用户自己去另存。
# 现在先看文件开头，认出里面实际是什么，按实际内容读，并在结果里说一句。

_FAMILY = {".docx": "zip", ".xlsx": "zip", ".xlsm": "zip", ".pptx": "zip", ".odt": "zip", ".odp": "zip", ".zip": "zip",
           ".doc": "ole", ".wps": "ole", ".xls": "ole", ".et": "ole", ".ppt": "ole", ".pps": "ole", ".dps": "ole", ".msg": "ole",
           ".pdf": "pdf", ".rtf": "rtf"}
_CANON = {"pdf": ".pdf", "docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx", "doc": ".doc", "xls": ".xls", "ppt": ".ppt",
          "rtf": ".rtf", "html": ".html", "mht": ".mht", "eml": ".eml", "msg": ".msg", "odt": ".odt", "odp": ".odp", "zip": ".zip"}
_KIND_NAMES = {"pdf": "一份 PDF", "docx": "新格式的 Word 文档", "xlsx": "新格式的 Excel 表格", "pptx": "新格式的 PPT",
               "doc": "旧格式的 Word 文档", "xls": "旧格式的 Excel 表格", "ppt": "旧格式的 PPT", "rtf": "一份 RTF 文档",
               "html": "一张网页（业务系统导出的文件常常是这样）", "mht": "一份网页存档", "eml": "一封邮件", "msg": "一封 Outlook 邮件",
               "odt": "一份 OpenDocument 文档", "odp": "一份 OpenDocument 演示", "zip": "一个压缩包", "text": "纯文字",
               "sheetxml": "一份 XML 表格（Excel 2003 XML，业务系统导出的文件常常是这样）", "wordxml": "一份 XML 文档（Word 2003 XML）"}
_TEXT_INSIDE = {".xls", ".et", ".doc", ".wps", ".rtf"}      # 业务系统把制表符分隔的文字、纯文字直接起名 .xls / .doc 的，确实常见
EMPTY_FILE = "这个文件是空的（0 字节），可能没有下载完，或者保存的时候出了问题。"
LOCKED_FILE = "这个文件加了打开密码，读不了。去掉密码以后再给我（在 Office 里：文件 → 信息 → 保护）。"


def _family(head):
    """文件开头这一段属于哪一类外壳：pdf / zip / ole / rtf，都不是返回 ""。"""
    if head.startswith(b"%PDF") or b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole"
    if head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"{\\rtf"):
        return "rtf"
    return ""


def _real_kind(path, family, head):
    """这个文件里面实际是什么（_KIND_NAMES 的键）。加了密码的返回 "locked"，认不出返回 ""。"""
    if family in ("pdf", "rtf"):
        return family
    if family == "zip":
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist()[:20000])
                kind = z.read("mimetype")[:120].decode("ascii", "replace") if "mimetype" in names else ""
        except Exception:
            return ""
        for marker, found in (("word/document.xml", "docx"), ("xl/workbook.xml", "xlsx"), ("ppt/presentation.xml", "pptx")):
            if marker in names:
                return found
        if "opendocument.text" in kind:
            return "odt"
        if "opendocument.presentation" in kind:
            return "odp"
        return "" if "xl/workbook.bin" in names or kind else "zip"
    if family == "ole":
        from . import oldformats
        try:
            streams = oldformats.Ole(path).paths
        except Exception:
            return ""
        if "EncryptedPackage" in streams or "EncryptionInfo" in streams:
            return "locked"
        for marker, found in (("WordDocument", "doc"), ("Workbook", "xls"), ("Book", "xls"), ("PowerPoint Document", "ppt"),
                              ("__properties_version1.0", "msg")):
            if marker in streams:
                return found
        return ""
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = head.decode("utf-16", "replace")
    else:
        if b"\x00" in head:
            return ""
        text = head.decode("utf-8", "replace")
    low = text.lstrip("\ufeff \t\r\n").lower()
    if "urn:schemas-microsoft-com:office:spreadsheet" in low or 'progid="excel.sheet"' in low:
        if low.startswith("<?xml") or low.startswith("<workbook"):
            return "sheetxml"
    if 'progid="word.document"' in low or "schemas.microsoft.com/office/word/2003/wordml" in low:
        return "wordxml"
    if re.match(r"(mime-version|from|received|return-path|date|subject|to|content-type):", low) and "content-type:" in low:
        return "eml" if re.search(r"^(subject|to|received):", low, re.M) else "mht"
    if low.startswith("<") and re.search(r"<(html|!doctype\s+html|table|body|meta|head|div)\b", low):
        return "html"
    return "text" if looks_text(path) or head.startswith((b"\xff\xfe", b"\xfe\xff")) else ""


def mislabelled(path, ext):
    """后缀说的和文件里实际的对不上时，返回实际是什么（_KIND_NAMES 的键）；对得上、或者认不出，返回 ""。
    空文件、加了密码的文件在这里直接说清楚。管三类：Office、PDF 这些有固定外壳的后缀；不认识的后缀；
    文本后缀和没有后缀的（下载下来没有后缀的 PDF、改名成 .csv 的 Excel——只在里面确实是 Office 或 PDF 时才改读法）。"""
    want = "zip" if ext in SIBLING_EXT else _FAMILY.get(ext)
    textlike = want is None and (ext in TEXT_EXT or ext in HTML_EXT or ext == "")
    if want is None and ext in READABLE and not textlike:
        return ""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return ""
    if not head:
        if want is None:
            return ""
        raise DocError(EMPTY_FILE)
    family = _family(head)
    if want is not None and family == want:
        if want == "zip" and ext != ".zip" and not head.startswith(b"PK\x03\x04"):
            raise DocError(EMPTY_FILE.replace("是空的（0 字节）", "里面什么都没有"))
        return ""
    if want is None and (not family or textlike and family == "rtf"):
        return ""                                       # 不是这几种外壳：照原来的办法（是文字就当文本读）
    kind = _real_kind(path, family, head)
    if kind == "locked":
        raise DocError(LOCKED_FILE)
    if kind == "zip" and (want is not None or textlike):
        return ""                                       # 后缀说是 Office 或文本，里面是个普通压缩包：让原来的读法去处理
    if kind == "text" and ext not in _TEXT_INSIDE:
        return ""                                       # 新格式、PDF 的后缀下面是一段"文字"：多半是坏文件，不当正文给出去
    if _CANON.get(kind) == ext:
        return ""
    return kind


def _is_sheet_xml(path):
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    return _real_kind(path, "", head) == "sheetxml"


def read_sheet_xml(path):
    """Excel 2003 XML（SpreadsheetML）：一张表一段，一行一行，格子用制表符隔开——和 read_xls 给出来的样子一样。"""
    import xml.etree.ElementTree as ET
    with open(path, "rb") as f:
        data = f.read(200 * 1024 * 1024)
    if b"<!DOCTYPE" in data[:8192] or b"<!ENTITY" in data[:8192]:
        raise DocError("这份 XML 表格里带了自定义的声明，为安全起见没有解析。")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise DocError("这份 XML 表格读不出来（文件可能不完整）。")
    ns = "{urn:schemas-microsoft-com:office:spreadsheet}"
    segs, limited = [], []
    for n, sheet in enumerate(root.iter(ns + "Worksheet"), 1):
        name = sheet.get(ns + "Name") or "Sheet%d" % n
        lines, count = [], 0
        for row in sheet.iter(ns + "Row"):
            cancellation.checkpoint()
            count += 1
            if count > SHEET_MAX_ROWS:
                lines.append("……（只读取了前 %d 行）" % SHEET_MAX_ROWS)
                limited.append(name)
                break
            cells = []
            for cell in row.iter(ns + "Cell"):
                at = cell.get(ns + "Index")
                if at and at.isdigit():                 # ss:Index="5"：前面空着几格
                    cells += [""] * (int(at) - 1 - len(cells))
                value = cell.find(ns + "Data")
                cells.append(re.sub(r"\s+", " ", "".join(value.itertext())).strip() if value is not None else "")
            if any(cells):
                lines.append("\t".join(cells))
        segs.append(("工作表 %s" % name, "\n".join(lines)))
    if not segs:
        raise DocError("这份 XML 表格里没有找到工作表。")
    doc = Doc(segs, kind="xls")
    doc.limited_sheets = limited
    return doc


_MAIN_TYPES = {
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
             ("application/vnd.ms-word.document.macroEnabled.main+xml",
              "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
              "application/vnd.ms-word.template.macroEnabledTemplate.main+xml")),
    "pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
             ("application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
              "application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml",
              "application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml",
              "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml",
              "application/vnd.ms-powerpoint.template.macroEnabled.main+xml")),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
             ("application/vnd.ms-excel.sheet.macroEnabled.main+xml",
              "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml",
              "application/vnd.ms-excel.template.macroEnabled.main+xml")),
}


def _plain_main_type(copy, kind):
    """带宏的、模板、放映文件：把包里登记的"主文档类型"改成普通的那种（只改临时副本），读的库才肯打开。没有要改的就不动。"""
    usual, others = _MAIN_TYPES.get(kind, ("", ()))
    try:
        with zipfile.ZipFile(copy) as z:
            types = z.read("[Content_Types].xml").decode("utf-8")
            if not any(other in types for other in others):
                return
            for other in others:
                types = types.replace(other, usual)
            items = [(info, z.read(info.filename)) for info in z.infolist() if info.filename != "[Content_Types].xml"]
        with zipfile.ZipFile(copy, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", types)
            for info, data in items:
                z.writestr(info.filename, data, compress_type=info.compress_type)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return


def _read_as(path, ext, kind, need, raw, *, offset, views, recognize, depth):
    """按实际内容读一个后缀对不上的文件，并在结果里说明。"""
    if kind == "sheetxml":
        doc = read_sheet_xml(path)
    elif kind in ("text", "wordxml"):
        with open(path, "rb") as f:
            text = _decode(f.read())
        if kind == "wordxml":
            # Word 2003 XML：只要 <w:t> 里的字，一个 <w:p> 一段（嵌的图片是一大段 base64，不能当正文）
            import html
            paras = ("".join(re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", para, re.S)) for para in text.split("</w:p>"))
            text = "\n".join(html.unescape(para).strip() for para in paras if para.strip())
        doc = Doc([("", text)], kind="text")
    else:
        with tempfile.TemporaryDirectory(prefix="ca-read-", ignore_cleanup_errors=True) as tmp:
            copy = os.path.join(tmp, "file" + _CANON[kind])
            try:
                shutil.copyfile(path, copy)
            except OSError as e:
                raise DocError("这个文件现在打不开（%s），可能正被别的程序占用，或者没有权限。" % type(e).__name__)
            _plain_main_type(copy, kind)
            doc = read(copy, need, raw, offset=offset, views=0, recognize=recognize, depth=depth + 1)
        if getattr(doc, "pictures", None):              # 嵌的图指着那份临时副本，副本已经删了
            doc.pictures = []
    if SIBLING_EXT.get(ext) == kind:                    # .docm、.ppsx 这些本来就是这一种，不用说"后缀对不上"
        return doc
    doc.notes.insert(0, "这个文件的后缀是 %s，里面实际是%s，已经按实际内容读出来" % (ext or "空的", _KIND_NAMES[kind]))
    if ext in SHEET_EXT | WPS_SHEET_EXT and kind in ("html", "mht", "sheetxml", "text"):
        doc.notes.insert(1, "它不是真正的 Excel 文件，excel_read、excel_query 打不开它；表格内容以这里读出来的为准")
    return doc


# ---------------- 邮件、网页存档、压缩包（版本 38，解析在 agent/bundles.py） ----------------

BUNDLE_READ = 200            # 一个压缩包、一封邮件里最多读这么多个文件的内容，再多的只列名字
BUNDLE_DEPTH = 2             # 包里的包、邮件里的邮件，最多往里读这么多层


def _names(items, limit=12):
    return "、".join(items[:limit]) + ("等 %d 个" % len(items) if len(items) > limit else "")


def _read_members(members, label, need, recognize, depth, segs, notes, used=0):
    """把压缩包里的文件、邮件的附件一个个读出来，接在 segs 后面。读够 need 个字就先停（返回 False：后面还有）。"""
    locked, skipped, pictures, failed, complete = [], [], [], [], True
    with tempfile.TemporaryDirectory(prefix="ca-read-", ignore_cleanup_errors=True) as tmp:
        for n, member in enumerate(members):
            cancellation.checkpoint()
            ext = os.path.splitext(member.name)[1].lower()
            if member.locked:
                locked.append(member.name)
                continue
            if need is not None and used >= need or n >= BUNDLE_READ:
                complete = False
                break
            if ext in MAIL_EXT | ZIP_EXT and depth >= BUNDLE_DEPTH:
                skipped.append(member.name)
                continue
            if ext not in READABLE and ext != "" and (member.size is None or member.size > 2 * 1024 * 1024):
                skipped.append(member.name)
                continue
            from . import bundles
            try:
                data = member.load()
            except bundles.BundleError as e:
                failed.append("%s（%s）" % (member.name, e))
                continue
            copy = os.path.join(tmp, "m%d%s" % (n, ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ""))
            with open(copy, "wb") as f:
                f.write(data)
            del data
            try:
                sub = read(copy, None if need is None else max(need - used, 2000), recognize=recognize, depth=depth + 1)
            except DocError as e:
                if ext in IMAGE_EXT and not recognize:
                    pictures.append(member.name)
                elif str(e).startswith("暂不支持") or ext in UNSUPPORTED_HINTS:
                    skipped.append(member.name)
                else:
                    failed.append("%s（%s）" % (member.name, str(e).rstrip("。")))
                continue
            for loc, text in sub.segs:
                if text.strip():
                    segs.append(("%s %s%s" % (label, member.name, " · " + loc if loc else ""), text))
                    used += len(text)
            for note in sub.notes[:3]:
                notes.append("%s：%s" % (member.name, note))
            if getattr(sub, "unread", None):
                notes.append("%s：第 %s 页是扫描页，这里读不出来" % (member.name, ranges(sub.unread)))
            if not sub.complete:
                complete = False
    if locked:
        notes.append("这些加了密码，读不了：" + _names(locked))
    if pictures:
        notes.append("这些是图片，这里只能列出名字、看不到图（把它单独另存出来就能看）：" + _names(pictures))
    if skipped:
        notes.append("这些不是能直接读的类型，只列了名字：" + _names(skipped))
    if failed:
        notes.append("这些没读出来：" + _names(failed, 6))
    return complete


def read_mail(path, *, need=None, recognize=True, depth=0):
    """一封邮件（.eml / .msg）：发件人、收件人、时间、主题、附件名，正文；能读的附件接在后面。"""
    from . import bundles, webread
    try:
        mail = bundles.mail_msg(path) if read_extension(path) == ".msg" else bundles.mail_eml(path)
    except bundles.BundleError as e:
        raise DocError(str(e))
    if not (mail.sender or mail.to or mail.subject or mail.date or mail.attachments):
        # 一个邮件头都没有解出来：它多半不是邮件（比如别的东西起了这个后缀）。是文字就当文字读，不是就明说
        if read_extension(path) == ".eml" and looks_text(path):
            with open(path, "rb") as f:
                return Doc([("", _decode(f.read()))], ["这个文件的后缀是 .eml，里面没有邮件的格式，当作普通文字读出来"], kind="text")
        raise DocError("这个文件读不出来（里面没有邮件的内容，可能坏了）。")
    notes, body = [], mail.body
    if not body and mail.html:
        body = webread.extract_html(mail.html)[1].strip()
    if not body:
        body = "（这封邮件没有正文）" if not mail.html else "（正文读不出来）"
    segs = [("", (mail.head() + "\n\n" + body).strip())]
    complete = _read_members(mail.attachments, "附件", need, recognize, depth, segs, notes, used=len(segs[0][1]))
    return Doc(segs, notes, complete, kind="text")


def read_web_archive(path, raw=False):
    """另存成单个文件的网页（.mht / .mhtml）：取出里面的网页，和 .html 一样读。"""
    from . import bundles, webread
    try:
        data, charset = bundles.web_archive(path)
    except bundles.BundleError as e:
        raise DocError(str(e))
    page = webread.decode(data, charset)
    if raw:
        return Doc([("", page)], kind="text")
    title, text, js = webread.extract_html(page)
    if not text.strip():
        return Doc([("", page)], ["这个网页存档里没读出正文，下面是源码"], kind="text")
    head = ("# %s\n\n" % title.strip()) if title and title.strip() and title.strip() not in text[:200] else ""
    return Doc([("", head + text)], ["这是另存下来的网页的正文（去掉了脚本和样式）。要看源码：路径后面加 #源码"], kind="html")


def read_zip(path, *, need=None, recognize=True, depth=0):
    """压缩包：先列出里面有哪些文件，能读的一个个读出来接在后面。不往磁盘上的工作区解压任何东西。"""
    from . import bundles
    try:
        members, total = bundles.zip_members(path)
    except bundles.BundleError as e:
        raise DocError(str(e))
    if not members:
        return Doc([("", "这个压缩包是空的。")], kind="text")
    listing = ["压缩包里有 %d 个文件%s：" % (total, "（只列出前 %d 个）" % len(members) if total > len(members) else "")]
    listing += ["- %s（%s%s）" % (m.name, bundles.human(m.size), "，加了密码" if m.locked else "") for m in members]
    segs, notes = [("", "\n".join(listing))], []
    complete = _read_members(members, "压缩包里的", need, recognize, depth, segs, notes, used=len(segs[0][1]))
    return Doc(segs, notes, complete, kind="text")


# 几种常见但读不了的格式：说清楚是什么、怎么变成能读的（版本 38；以前一律"暂不支持 .xxx 类型"）
_OTHER_ARCHIVE = "这种压缩包（%s）读不了，能直接读的是 .zip。请解压以后把里面的文件给我，或者重新打成 .zip。"
UNSUPPORTED_HINTS = {
    ".xlsb": "这是 Excel 的二进制工作簿（.xlsb），读不了。请在 Excel 里另存为 .xlsx 再给我。",
    ".ods": "这是 OpenDocument 表格（.ods），读不了。请另存为 .xlsx 再给我。",
    ".numbers": "这是苹果 Numbers 的表格，读不了。请在 Numbers 里导出为 Excel（.xlsx）再给我。",
    ".pages": "这是苹果 Pages 的文档，读不了。请在 Pages 里导出为 Word（.docx）或 PDF 再给我。",
    ".key": "这是苹果 Keynote 的演示，读不了。请在 Keynote 里导出为 PowerPoint（.pptx）或 PDF 再给我。",
    ".heic": "这是苹果手机的照片格式（.heic），读不了。请转成 .jpg 或 .png 再给我（截一张图也行）。",
    ".heif": "这是 .heif 格式的照片，读不了。请转成 .jpg 或 .png 再给我（截一张图也行）。",
    ".rar": _OTHER_ARCHIVE % ".rar", ".7z": _OTHER_ARCHIVE % ".7z", ".tar": _OTHER_ARCHIVE % ".tar", ".gz": _OTHER_ARCHIVE % ".gz",
    ".tgz": _OTHER_ARCHIVE % ".tgz",
    ".dwg": "这是 CAD 图纸（.dwg），读不了。请导出成 PDF 再给我。",
    ".vsd": "这是 Visio 图（.vsd），读不了。请导出成 PDF 再给我。", ".vsdx": "这是 Visio 图（.vsdx），读不了。请导出成 PDF 再给我。",
    ".mp3": "这是录音，读不了（这个助手不听音频）。有文字稿的话把文字稿给我。",
    ".wav": "这是录音，读不了（这个助手不听音频）。有文字稿的话把文字稿给我。",
    ".m4a": "这是录音，读不了（这个助手不听音频）。有文字稿的话把文字稿给我。",
    ".mp4": "这是视频，读不了。有文字稿或者截图的话给我。", ".mov": "这是视频，读不了。有文字稿或者截图的话给我。",
}


# ---------------- 入口 ----------------

def read(path, need=None, raw=False, *, offset=0, views=0, recognize=True, layout_cache=None, depth=0):
    ext = read_extension(path)
    real = mislabelled(path, ext)
    if real:
        return _read_as(path, ext, real, need, raw, offset=offset, views=views, recognize=recognize, depth=depth)
    if ext in SIBLING_EXT:
        return _read_as(path, ext, SIBLING_EXT[ext], need, raw, offset=offset, views=views, recognize=recognize, depth=depth)
    if ext in MAIL_EXT:
        return read_mail(path, need=need, recognize=recognize, depth=depth)
    if ext in WEB_ARCHIVE_EXT:
        return read_web_archive(path, raw)
    if ext in ZIP_EXT:
        return read_zip(path, need=need, recognize=recognize, depth=depth)
    if ext in HTML_EXT:
        return read_html(path, raw)
    if ext == ".xml" and not raw and _is_sheet_xml(path):
        # Excel 的"XML 电子表格 2003"默认就存成 .xml：按表格读，不把一屏尖括号丢给模型
        doc = read_sheet_xml(path)
        doc.notes.insert(0, "这是一份 Excel 2003 XML 表格，已经按表格读出来。要看 XML 原文：路径后面加 #源码")
        return doc
    if ext in TEXT_EXT or ext == "":
        with open(path, "rb") as f:
            return Doc([("", _decode(f.read()))], kind="text")
    if ext == ".docx":
        return read_docx(path, recognize=recognize and not views)
    if ext == ".pdf":
        return read_pdf(path, need, offset=offset, views=views, recognize=recognize, layout_cache=layout_cache)
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx(path)
    if ext == ".xls" or ext in WPS_SHEET_EXT:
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
    raise DocError(UNSUPPORTED_HINTS.get(ext) or
                   "暂不支持读取 %s 类型的文件。能读的有：文本、Word、Excel、PPT、PDF、网页、图片、邮件（.eml .msg）、压缩包（.zip）"
                   % (ext or "这种"))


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
