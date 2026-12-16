"""文字识别（OCR）：把图片、扫描件里的字认出来（版本 33）。

在这台电脑上离线做，不联网、不把图片发到任何地方。引擎是 RapidOCR（PaddleOCR 的模型，用 onnxruntime 跑；
LangChain 的 PDF 加载器认图片里的字用的也是它），识别中文和英文。是可选的组件：没装时 available() 是 False，
调用的人照常读有文字的部分，并且明说"这几页是扫描件，读不出来"。

    available() / why_not()          有没有这个组件
    image_text(图片)                  一张图 → 文字（图片可以是路径、字节、PIL 图片）
    pdf_page_text(pdf 路径, 第几页)    PDF 的一页 → 文字（先把这一页画成图，要 pypdfium2；没有就取这一页里最大的那张图）
    lines(结果)                       引擎给的一个个文字框 → 按行排好的文字

认过的结果存在数据目录的 cache/ocr 里（按文件路径、修改时间、大小、第几页）：同一个文件再读一遍、接着往后读都不用重认。"""
from __future__ import annotations
import hashlib, io, os, tempfile, threading
from collections import OrderedDict

from . import cancellation

CACHE_DIR = None            # 运行时定成 <数据目录>/cache/ocr；None 时只在内存里记
MIN_SCORE = 0.5             # 引擎自己觉得不太像字的不要
RENDER_SCALE = 2.0          # PDF 一页画成图时放大几倍（72dpi × 2 = 144dpi，小字才认得清）
MAX_SIDE = 4000             # 图太大先缩小：再大也认不出更多字，只会更慢
_lock = threading.Lock()    # 引擎一次认一张
_engine = None
_failed = ""                # 上一次没加载起来的原因（不反复试）
_memory = OrderedDict()
_cache_lock = threading.RLock()
_render_lock = threading.Lock()    # PDFium 跨文档也不能并发。位图复制完、句柄关好才离开锁。
_pending = [threading.Lock() for _ in range(32)]     # 同一页的并发请求共用第一次识别
_MEMORY_LIMIT = 512


class OcrError(Exception):
    pass


def _load():
    """把引擎加载起来（第一次要一两秒）。两个包名都认：老的 rapidocr_onnxruntime（模型在包里），新的 rapidocr。"""
    global _engine, _failed
    if _engine is not None or _failed:
        return _engine
    err = ""
    for name in ("rapidocr_onnxruntime", "rapidocr"):
        try:
            mod = __import__(name)
            _engine = mod.RapidOCR()
            return _engine
        except ImportError as e:
            err = err or "没有装文字识别组件（rapidocr-onnxruntime）"
        except Exception as e:
            err = "文字识别组件加载不起来：%s: %s" % (type(e).__name__, e)
    _failed = err
    return None


_found = None               # 这台电脑上装没装文字识别的包（只查一次）


def _installed():
    """装没装这个包。只看有没有，不把它加载起来：加载要两三秒（三个模型），不能为了回答"有没有"就让界面等。"""
    global _found
    if _found is None:
        import importlib.util
        _found = False
        for name in ("rapidocr_onnxruntime", "rapidocr"):
            try:
                if importlib.util.find_spec(name) is not None:
                    _found = True
                    break
            except (ImportError, ValueError):
                continue
    return _found


def available():
    """有没有文字识别可用。真正加载放在第一次认字的时候；那时候加载不起来，以后这里就回答没有。"""
    if _engine is not None:
        return True
    if _failed:
        return False
    return _installed()


def disable(reason="没有装文字识别组件"):
    """当成没有这个组件（测试用：不管这台电脑上装没装，结果都一样）。"""
    global _engine, _failed
    with _lock:
        _engine, _failed = None, reason
        with _cache_lock:
            _memory.clear()


def why_not():
    """没有这个组件时给用户看的一句话；有的话是空字符串。"""
    return "" if available() else (_failed or "没有装文字识别组件（rapidocr-onnxruntime）")


def reset(engine=None):
    """测试用：换一个假的引擎，或者清掉重来。"""
    global _engine, _failed
    with _lock:
        _engine, _failed = engine, ""
        with _cache_lock:
            _memory.clear()


# ---------------- 文字框 → 按行排好的文字 ----------------

def _rows(result):
    """两种包的返回值都化成 [(框的四个角, 文字, 把握)]。"""
    if result is None:
        return []
    if isinstance(result, tuple):                   # 老包：(结果, 用时)
        result = result[0]
    if result is None:
        return []
    if hasattr(result, "txts"):                     # 新包：一个对象
        boxes, txts = getattr(result, "boxes", None), getattr(result, "txts", None)
        scores = getattr(result, "scores", None)
        if boxes is None or txts is None:
            return []
        return [(boxes[i], txts[i], (scores[i] if scores is not None else 1.0)) for i in range(len(txts))]
    return [(r[0], r[1], r[2] if len(r) > 2 else 1.0) for r in result]


def lines(result, min_score=MIN_SCORE):
    """文字框按从上到下、从左到右排成行：竖直方向上中心差不到半个字高的算同一行。"""
    items = []
    for box, text, score in _rows(result):
        text = str(text or "").strip()
        try:
            if not text or float(score) < min_score:
                continue
            xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
        except (TypeError, ValueError, IndexError):
            continue
        items.append((min(ys), max(ys), min(xs), max(xs), text))
    if not items:
        return ""
    items.sort(key=lambda t: ((t[0] + t[1]) / 2, t[2]))
    out, cur, cy, ch = [], [], None, None
    for top, bottom, left, right, text in items:
        mid, h = (top + bottom) / 2, max(1.0, bottom - top)
        if cur and abs(mid - cy) <= 0.5 * min(ch, h):
            cur.append((left, right, text))
        else:
            if cur:
                out.append(cur)
            cur, cy, ch = [(left, right, text)], mid, h
    out.append(cur)
    res = []
    for row in out:
        row.sort()
        parts, prev_right = [], None
        for left, right, text in row:
            if prev_right is not None:
                gap = left - prev_right
                size = max(1.0, (right - left) / max(1, len(text)))          # 大概一个字多宽
                parts.append("    " if gap > 3 * size else (" " if gap > 0.4 * size else ""))
            parts.append(text)
            prev_right = right
        res.append("".join(parts))
    return "\n".join(res)


# ---------------- 存认过的结果 ----------------

def _key(path, page):
    try:
        st = os.stat(path)
        sig = "%s|%d|%d|%d|%d|%s" % (os.path.realpath(path), st.st_mtime_ns, st.st_ctime_ns,
                                       st.st_ino, st.st_size, page)
    except OSError:
        sig = "%s|%s" % (path, page)
    return hashlib.sha1(sig.encode("utf-8", "replace")).hexdigest()


def _keep(k, text):
    with _cache_lock:
        _memory[k] = text
        _memory.move_to_end(k)
        while len(_memory) > _MEMORY_LIMIT:
            _memory.popitem(last=False)
    return text


def cached(path, page):
    k = _key(path, page)
    with _cache_lock:
        if k in _memory:
            _memory.move_to_end(k)
            return _memory[k]
    if CACHE_DIR:
        try:
            with open(os.path.join(CACHE_DIR, k[:2], k + ".txt"), encoding="utf-8") as f:
                return _keep(k, f.read())
        except (OSError, UnicodeError):
            pass
    return None


def remember(path, page, text, key=None):
    k = key or _key(path, page)
    _keep(k, text)
    if CACHE_DIR:
        tmp = None
        try:
            d = os.path.join(CACHE_DIR, k[:2])
            os.makedirs(d, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=d, suffix=".tmp", delete=False) as f:
                tmp = f.name
                f.write(text)
            os.replace(tmp, os.path.join(d, k + ".txt"))
        except OSError:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return text


def _once(path, page, load):
    key = _key(path, page)
    with cancellation.interruptible_lock(_pending[int(key[:2], 16) % len(_pending)]):
        hit = cached(path, page)
        if hit is not None:
            return hit
        text = load()
        cancellation.checkpoint()
        # 识别过程中源文件可能已被另一个进程替换，不能把旧文字存到新版本名下。
        return remember(path, page, text, key) if key == _key(path, page) else text


# ---------------- 认字 ----------------

def _as_array(img):
    """路径、字节、PIL 图片 → 引擎要的数组。太大的先缩小；带透明底的铺成白底。"""
    import numpy as np
    from PIL import Image
    if isinstance(img, (bytes, bytearray)):
        im = Image.open(io.BytesIO(bytes(img)))
    elif isinstance(img, str):
        im = Image.open(img)
    else:
        im = img
    if getattr(im, "n_frames", 1) > 1:               # 动图、多页 TIFF：只认第一张
        im.seek(0)
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    w, h = im.size
    if max(w, h) > MAX_SIDE:
        k = MAX_SIDE / float(max(w, h))
        im = im.resize((max(1, int(w * k)), max(1, int(h * k))))
    return np.asarray(im)[:, :, ::-1].copy()        # RGB → BGR（引擎按 OpenCV 的习惯来）


def recognize(img):
    """一张图 → 文字。没有引擎、图片打不开都抛 OcrError。"""
    with cancellation.interruptible_lock(_lock):
        eng = _load()
        cancellation.checkpoint()
        if eng is None:
            raise OcrError(_failed or "没有装文字识别组件")
        try:
            arr = _as_array(img)
        except Exception as e:
            raise OcrError("这张图片打不开：%s" % e)
        cancellation.checkpoint()
        try:
            result = lines(eng(arr))
        except Exception as e:
            raise OcrError("文字识别出错：%s: %s" % (type(e).__name__, e))
        cancellation.checkpoint()
        return result


def image_text(path):
    """一个图片文件 → 文字（认过的直接给）。"""
    return _once(path, "img", lambda: recognize(path))


def frame_text(path, page, frame):
    """多页扫描图各页独立缓存。传入的是选中帧的副本，识别时不能跳回首帧。"""
    return _once(path, "frame:" + str(page), lambda: recognize(frame))


def embedded_text(path, blob):
    """同一份文件的同一张嵌图，无论用正文还是 #图N 读取，只认一次。"""
    key = hashlib.sha1(blob).hexdigest()[:20]
    return _once(path, "blob:" + key, lambda: recognize(blob))


def image_size(data):
    """图片的宽高；打不开返回 (0, 0)。用来跳过图标、小装饰。"""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return (0, 0)


def render_pdf_page(path, index, scale=RENDER_SCALE):
    """把 PDF 的一页画成图（PIL）。没有 pypdfium2 或画不出来返回 None。"""
    try:
        import pypdfium2
    except ImportError:
        return None
    try:
        with cancellation.interruptible_lock(_render_lock), pypdfium2.PdfDocument(path) as pdf:
            page = pdf[index]
            try:
                # 异常大的工程图不能先按原尺寸放大再缩小。
                scale = min(scale, MAX_SIDE / max(page.get_size()))
                bitmap = page.render(scale=scale)
                try:
                    return bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                page.close()
    except cancellation.Cancelled:
        raise
    except Exception:
        return None


def _largest_image(page):
    """这一页里最大的那张图的字节（扫描件一般一页就是一张图）。没有返回 None。"""
    best = None
    try:
        for im in page.images:
            data = im.data
            if best is None or len(data) > len(best):
                best = data
    except Exception:
        return None
    return best


def pdf_image(path, index, page=None):
    img = render_pdf_page(path, index)
    return _largest_image(page) if img is None and page is not None else img


def pdf_page_text(path, index, page=None, image=None):
    """PDF 的一页 → 认出来的文字。page：pypdf 的页对象（画不成图时从里面取图）。认不了抛 OcrError。"""
    def load():
        if not available():
            raise OcrError(_failed or "没有装文字识别组件")
        img = image if image is not None else pdf_image(path, index, page)
        if img is None:
            raise OcrError("这一页画不成图（没有装 pypdfium2，页里也没有图片）")
        return recognize(img)
    return _once(path, "p%d" % index, load)
