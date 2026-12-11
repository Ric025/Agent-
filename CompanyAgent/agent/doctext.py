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
import os, re, shutil, struct, subprocess, sys, tempfile

from . import ocr

TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log", ".xml", ".yaml", ".yml", ".ini", ".py", ".js", ".sql", ".sh", ".bat",
            ".css", ".ts", ".java", ".c", ".h", ".cpp", ".go", ".rs", ".toml", ".cfg", ".conf", ".properties", ".srt", ".vtt"}
HTML_EXT = {".html", ".htm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
SHEET_EXT = {".xlsx", ".xlsm", ".xls"}
OLD_EXT = {".doc": ".docx", ".rtf": ".docx", ".odt": ".docx", ".wps": ".docx", ".ppt": ".pptx", ".pps": ".pptx", ".odp": ".pptx"}
READABLE = TEXT_EXT | HTML_EXT | IMAGE_EXT | SHEET_EXT | set(OLD_EXT) | {".docx", ".pdf", ".pptx"}
RAW_MARKS = ("#源码", "#raw")

SHEET_MAX_ROWS = 2000
PAGE_MIN_CHARS = 20          # 一页的文字不到这么多：当它是扫描件，去认图
IMAGE_MIN = (160, 60)        # 文档里的图片小于这个（图标、分隔线）不认
DOC_MAX_IMAGES = 40          # 一份文档里最多认这么多张图
CONVERT_SECONDS = 120
OCR_NOTE = "文字是识别出来的，可能有个别错字"


class DocError(Exception):
    """预期内的读不了：原因直接给用户看。"""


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


def split_view(path):
    """路径后面带"看哪几页／哪几张图"的（版本 34）：
        合同.pdf#3        → (合同.pdf, "page", [3])
        合同.pdf#3-6      → (合同.pdf, "page", [3, 4, 5, 6])
        方案.docx#图2     → (方案.docx, "pic", [2])
        汇报.pptx#图2-5   → (汇报.pptx, "pic", [2, 3, 4, 5])
    没有返回 (路径, None, [])。"""
    m = re.match(r"^(.*\.[A-Za-z0-9]{2,5})#(图|pic|img)?(?:p|第)?(\d{1,5})(?:\s*(?:-|–|—|~|至|到)\s*第?(\d{1,5}))?(?:页|张)?$",
                 path or "", re.I)
    if not m:
        return path, None, []
    a = int(m.group(3))
    b = int(m.group(4)) if m.group(4) else a
    if b < a:
        a, b = b, a
    return m.group(1), ("pic" if m.group(2) else "page"), list(range(a, min(b, a + VIEW_SPAN - 1) + 1))


VIEW_MAX_SIDE = 1600        # 给模型看的图最长边：再大模型也是缩小了看，只是多占上下文
VIEW_QUALITY = 82


def view_url(img):
    """一张图（路径、字节、PIL 图片）→ 给模型看的 data URL（JPEG，太大的缩小，透明底铺白）。打不开抛 DocError。"""
    import base64, io
    try:
        from PIL import Image
        if isinstance(img, (bytes, bytearray)):
            im = Image.open(io.BytesIO(bytes(img)))
        elif isinstance(img, str):
            im = Image.open(img)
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


def pdf_page_view(path, number):
    """PDF 的第 number 页（从 1 数）→ (这一页的文字, 给模型看的图的 data URL 或 None, 总页数)。"""
    try:
        import pypdf
        rd = pypdf.PdfReader(path)
        if rd.is_encrypted and not rd.decrypt(""):
            raise DocError("这份 PDF 加了密码，读不了。")
        total = len(rd.pages)
    except DocError:
        raise
    except Exception as e:
        raise DocError("这份 PDF 打不开（%s）。" % type(e).__name__)
    if not 1 <= number <= total:
        raise DocError("这份 PDF 只有 %d 页，没有第 %d 页。" % (total, number))
    page = rd.pages[number - 1]
    try:
        text = (page.extract_text() or "").strip()
    except Exception:
        text = ""
    img = ocr.render_pdf_page(path, number - 1)
    if img is None:
        img = ocr._largest_image(page)
    return text, (view_url(img) if img is not None else None), total


def pdf_pages_view(path, numbers, images=True):
    """PDF 的几页（页码从 1 数）→ ([(页码, 这一页的文字, 图的 data URL 或 None)], 总页数)。只打开一次文件。
    页码超出范围的那几个不给；一个都不在范围里抛 DocError。images=False 不画图（模型看不了图时省事）。"""
    try:
        import pypdf
        rd = pypdf.PdfReader(path)
        if rd.is_encrypted and not rd.decrypt(""):
            raise DocError("这份 PDF 加了密码，读不了。")
        total = len(rd.pages)
    except DocError:
        raise
    except Exception as e:
        raise DocError("这份 PDF 打不开（%s）。" % type(e).__name__)
    want = [n for n in numbers if 1 <= n <= total]
    if not want:
        raise DocError("这份 PDF 只有 %d 页，没有第 %s 页。" % (total, ranges(list(numbers)) or "?"))
    out = []
    for n in want:
        page = rd.pages[n - 1]
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        url = None
        if images:
            img = ocr.render_pdf_page(path, n - 1)
            if img is None:
                img = ocr._largest_image(page)
            if img is not None:
                try:
                    url = view_url(img)
                except DocError:
                    url = None
        out.append((n, text, url))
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


def _decode(raw):
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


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

    def __init__(self, path):
        self.path, self.count, self.skipped, self.seen, self.failed = path, 0, 0, {}, ""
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
        import hashlib
        key = hashlib.sha1(blob).hexdigest()[:20]
        if key in self.seen:
            return None, ""                         # 同一张图（页眉的标志、重复的截图）出现过了
        self.seen[key] = True
        w, h = ocr.image_size(blob)
        if w < IMAGE_MIN[0] or h < IMAGE_MIN[1]:
            return None, ""
        self.blobs.append(blob)
        return len(self.blobs), self._read(key, blob)

    def _read(self, key, blob):
        hit = ocr.cached(self.path, "blob:" + key)
        if hit is not None:
            return hit
        if not ocr.available():
            self.skipped += 1
            self.failed = ocr.why_not()
            return ""
        if self.count >= DOC_MAX_IMAGES:
            self.skipped += 1
            self.failed = "图片太多，只认了前 %d 张" % DOC_MAX_IMAGES
            return ""
        self.count += 1
        try:
            return ocr.remember(self.path, "blob:" + key, ocr.recognize(blob))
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

def _docx_blobs(p, d):
    """这一段里嵌的图片（字节）。"""
    out = []
    try:
        for rid in p._p.xpath(".//a:blip/@r:embed"):
            part = d.part.related_parts.get(rid)
            if part is not None:
                out.append(part.blob)
    except Exception:
        pass
    return out


def _docx_boxes(p):
    """这一段里文本框的字（正文段落的 text 里不包含它们）。同一个文本框在文件里会存两份（新旧两种写法），去重。"""
    out = []
    try:
        for tp in p._p.xpath(".//w:txbxContent//w:p"):
            t = "".join(x.text or "" for x in tp.xpath(".//w:t")).strip()
            if t and t not in out:
                out.append(t)
    except Exception:
        pass
    return out


def read_docx(path):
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
    pics = _Pictures(path)
    out = []
    for block in docparse._iter_docx_blocks(d):
        if isinstance(block, Table):
            rows = []
            for r in block.rows:
                cells, seen = [], set()
                for c in r.cells:
                    if id(c._tc) in seen:          # 合并过的格子会重复出现
                        continue
                    seen.add(id(c._tc))
                    cells.append(c.text.strip())
                if any(cells):
                    rows.append(cells)
            if rows:
                out.append(md_table(rows))
            continue
        t = block.text.strip()
        if t:
            level = None
            try:
                level = docparse.style_rank(block.style.name) or docparse._outline_level(block)
            except Exception:
                level = None
            out.append(("#" * min(level, 6) + " " + t) if level else t)
        for b in _docx_boxes(block):
            if b != t:
                out.append(b)
        for blob in _docx_blobs(block, d):
            it = pics.mark(blob)
            if it:
                out.append(it)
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


def read_pptx(path):
    try:
        import pptx
    except ImportError:
        raise DocError("读 PPT 文件要 python-pptx 组件，这台电脑上没有装。")
    try:
        prs = pptx.Presentation(path)
    except Exception as e:
        raise DocError("这份 PPT 打不开（%s）。" % type(e).__name__)
    pics = _Pictures(path)
    segs = []
    for i, sl in enumerate(prs.slides):
        _, text = slide_text(sl, pics)
        segs.append(("第%d张" % (i + 1), text))
    doc = Doc(segs, pics.notes(), kind="pptx")
    doc.pictures = pics.blobs
    return doc


# ---------------- Excel ----------------

def read_xlsx(path):
    try:
        import openpyxl
    except ImportError:
        raise DocError("读 Excel 文件要 openpyxl 组件，这台电脑上没有装。")
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as e:
        raise DocError("这份 Excel 打不开（%s）。" % type(e).__name__)
    fb = None
    try:
        fb = openpyxl.load_workbook(path, read_only=True, data_only=False)     # 同一份文件再开一次，取公式
    except Exception:
        fb = None
    segs, formulas = [], 0
    try:
        for ws in wb.worksheets:
            frows = None
            if fb is not None and ws.title in fb.sheetnames:
                frows = fb[ws.title].iter_rows(values_only=True)
            lines = []
            for n, row in enumerate(ws.iter_rows(values_only=True)):
                frow = next(frows, None) if frows is not None else None
                if n >= SHEET_MAX_ROWS:
                    lines.append("……（只读取了前 %d 行）" % SHEET_MAX_ROWS)
                    break
                cells = []
                for j, c in enumerate(row):
                    if c is None and frow is not None and j < len(frow) and isinstance(frow[j], str) and frow[j].startswith("="):
                        cells.append(frow[j])           # 这个公式没有算过的结果（文件不是用 Excel 存的）：显示公式本身
                        formulas += 1
                    else:
                        cells.append(_cell(c))
                if any(cells):
                    lines.append("\t".join(cells))
            segs.append(("工作表 %s" % ws.title, "\n".join(lines)))
    finally:
        wb.close()
        if fb is not None:
            fb.close()
    notes = ["有 %d 个格子是没算过的公式，显示的是公式本身" % formulas] if formulas else []
    return Doc(segs, notes, kind="xlsx")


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
    return Doc(segs, kind="xls")


# ---------------- PDF ----------------

def read_pdf(path, need=None):
    try:
        import pypdf
    except ImportError:
        raise DocError("读 PDF 文件要 pypdf 组件，这台电脑上没有装。")
    try:
        rd = pypdf.PdfReader(path)
        if rd.is_encrypted and not rd.decrypt(""):
            raise DocError("这份 PDF 加了密码，读不了。请先去掉密码，或者把内容另存一份。")
        total = len(rd.pages)
    except DocError:
        raise
    except Exception as e:
        raise DocError("这份 PDF 打不开（%s）。" % type(e).__name__)
    segs, got, read_by_ocr, unread, why, complete = [], 0, [], [], "", True
    for i in range(total):
        if need is not None and got > need:
            complete = False
            break
        page = rd.pages[i]
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if len(re.sub(r"\s", "", text)) < PAGE_MIN_CHARS:
            try:
                seen = ocr.pdf_page_text(path, i, page).strip()
                if len(seen) > len(text):
                    text = seen
                    read_by_ocr.append(i + 1)
            except ocr.OcrError as e:
                if not text:
                    unread.append(i + 1)
                    why = str(e)
        segs.append(("第%d页" % (i + 1), text))
        got += len(text) + 12
    notes = []
    if read_by_ocr:
        notes.append("第 %s 页是扫描件，%s" % (ranges(read_by_ocr), OCR_NOTE))
    if unread:
        notes.append("第 %s 页没有文字（多半是扫描件），读不出来：%s" % (ranges(unread), why))
    if not complete:
        notes.append("这份 PDF 共 %d 页，现在读到第 %d 页；接着用 offset 往后读" % (total, len(segs)))
    doc = Doc(segs, notes, complete, kind="pdf")
    doc.scanned, doc.unread, doc.pages = read_by_ocr, unread, total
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
            prof = "-env:UserInstallation=file:///" + os.path.join(d, "lo-profile").replace(os.sep, "/").lstrip("/")
            r = subprocess.run([so, prof, "--headless", "--norestore", "--convert-to", target.lstrip("."), "--outdir", d, src],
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
            r = subprocess.run(["/usr/bin/textutil", "-convert", "docx", "-output", dst, src],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=CONVERT_SECONDS)
            return r.returncode == 0 and os.path.isfile(dst)
        out.append(("macOS 自带的 textutil", by_textutil))
    return out


def convert_old(path, how=None):
    """旧格式的文件 → 转好的新格式文件的路径（放在缓存目录里，同一个文件只转一次）。转不了抛 DocError。"""
    ext = os.path.splitext(path)[1].lower()
    target = OLD_EXT[ext]
    base = os.path.join(ocr.CACHE_DIR, "converted") if ocr.CACHE_DIR else os.path.join(tempfile.gettempdir(), "companyagent-converted")
    dst = os.path.join(base, ocr._key(path, "conv") + target)
    if os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return dst
    os.makedirs(base, exist_ok=True)
    kind = "Word" if target == ".docx" else "PPT"
    ways = converters(ext, target) if how is None else how
    for name, fn in ways:
        try:
            if fn(os.path.abspath(path), dst):
                return dst
        except Exception:
            continue
    raise DocError("试过 " + "、".join(n for n, _ in ways) + "，没转成。" if ways else "")


def read_old(path):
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
            doc = read_docx(new) if OLD_EXT[ext] == ".docx" else read_pptx(new)
            doc.notes.insert(0, "原文件是旧格式（%s），已经转成新格式来读" % ext)
            return doc
        except DocError:
            pass
    raise DocError(why)


# ---------------- 入口 ----------------

def read(path, need=None, raw=False):
    ext = os.path.splitext(path)[1].lower()
    if ext in HTML_EXT:
        return read_html(path, raw)
    if ext in TEXT_EXT or ext == "":
        with open(path, "rb") as f:
            return Doc([("", _decode(f.read()))], kind="text")
    if ext == ".docx":
        return read_docx(path)
    if ext == ".pdf":
        return read_pdf(path, need)
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx(path)
    if ext == ".xls":
        return read_xls(path)
    if ext == ".pptx":
        return read_pptx(path)
    if ext in IMAGE_EXT:
        return read_image(path)
    if ext in OLD_EXT:
        return read_old(path)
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
