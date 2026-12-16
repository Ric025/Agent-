"""读网页正文（版本 29，web_fetch 用）：只取文字，不开浏览器，所以右边的网页面板不会打开。

别家的做法（2026-12-03 读的源码和文档）：
- Hermes：web_search 给标题和摘要，web_extract 把网页变成干净的文字（PDF 也行，长网页分段），浏览器只用来
  "JS 网页、登录、表单和点按钮"；文档里明写"查资料优先用 web_search / web_extract，又快又省"。
- pi：核心里没有联网工具；配套技能里搜索和读正文（Readability 取正文）"不需要浏览器"，浏览器技能只在
  要交互、要跑脚本、要让用户看到网页时用。
- Codex：一个只出文字的联网工具，三个动作：搜、打开网页、在网页里找；浏览器是另外的东西，用来测网页和动手。

这里的做法：
- 只用标准库。编码按响应头 → 网页里写的 → utf-8 → gb18030 依次试（中文网站很多是 GBK）。
- 取正文：去掉脚本、样式、导航、页头页脚、侧栏、表单；有 <main> / <article> 且够长就只取它。
- PDF 用 pypdf 取文字。
- 长网页分段（每段 PART_CHARS 字），find 在全文里找一句话并给前后文。同一个网址 10 分钟内不重复下载。
- 安全：网址先过浏览器那一套检查（本机地址、这个程序自己的端口、禁止名单）；域名解析到本机或
  链路本地地址（例如云服务器的元数据地址 169.254.169.254）的不去；每一次跳转都重新检查。
- 读不到正文（网页靠脚本显示）、网站拒绝程序读取（403 等）时，明说并建议改用 browser_open。
- 不伪装成浏览器：User-Agent 写明是这个程序。"""
from __future__ import annotations
import gzip, html, io, ipaddress, re, socket, threading, time, urllib.error, urllib.request, zlib
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from . import browser as bmod
from . import netcancel
from .pageview import WEB_BEGIN as BEGIN, web_omitted as omitted_line     # noqa: F401

UA = "CompanyAgent/1.0 (web_fetch; reads page text for an office assistant)"
MAX_BYTES = 3 * 1024 * 1024
TIMEOUT = 20
PART_CHARS = 4000            # 一段的字数：工具结果的上限是 6000（budgets.tool_result_chars），留出开头几行
FIND_CONTEXT = 300           # find 命中的前后各给多少字
FIND_MAX = 5
CACHE_TTL = 600
CACHE_MAX = 30
MIN_TEXT = 200               # 正文少于这么多字、网页里又有脚本：多半是靠脚本显示的
END = "（正文结束）"
BROWSER_HINT = "要看就用 browser_open 打开（会在对话右边打开网页）。"

SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "object", "canvas", "head", "select", "button"}
# 表单不算：老式网站（ASP.NET 等）常把整页包在一个 <form> 里。页头页脚在 <main>/<article> 里面时是正文的一部分（文章标题常在里面）
NOISE_TAGS = {"nav", "header", "footer", "aside", "dialog"}
BLOCK_TAGS = {"p", "div", "section", "article", "main", "br", "hr", "li", "ul", "ol", "dl", "dt", "dd", "tr", "table",
              "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "figure", "figcaption", "caption", "address", "summary",
              "details", "body", "center"}
VOID_TAGS = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr", "param"}
JS_WORDS = ("enable javascript", "javascript is disabled", "javascript to run", "requires javascript", "启用 javascript",
            "启用javascript", "开启 javascript", "开启javascript", "需要 javascript", "需要javascript")


class ReadError(Exception):
    """预期内的失败：原话给模型。"""


# ---------------- 网址检查 ----------------

def _bad_ip(ip, allow_local):
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return True
    return ip.is_loopback and not allow_local


def check(url, cfg, own_port=None, resolve=True):
    """返回 (规范化的网址, 拒绝的原因或 None)。浏览器那一套检查之外，再看域名解析到的地址。"""
    url, why = bmod.check_url(url, cfg, own_port)
    if why:
        return url, why
    u = urlsplit(url)
    host = bmod.norm_host(u.hostname or "").strip("[]")
    allow_local = bool(cfg.get("browser", "allow_local", default=False))
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _bad_ip(ip, allow_local):
            return url, "不能读这个地址（%s）。" % host
        return url, None
    if not resolve:
        return url, None
    try:
        infos = netcancel.connecting(socket.getaddrinfo, host, None)
    except (OSError, UnicodeError):
        return url, None            # 解析不了（例如只有代理能解析）：交给请求本身去报错
    for info in infos:
        try:
            a = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            continue
        if _bad_ip(a, allow_local):
            return url, "不能读这个地址：%s 指向本机或内部保留地址。" % host
        if a.is_loopback and own_port and bmod.url_port(u) == int(own_port):
            return url, "不能读这个程序自己的界面。"
    return url, None


# ---------------- 下载 ----------------

class _Redirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, cfg, own_port):
        super().__init__()
        self.cfg, self.own_port = cfg, own_port

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urljoin(req.full_url, newurl)
        _, why = check(newurl, self.cfg, self.own_port)
        if why:
            raise ReadError("网页跳转到了不能去的地方（%s）：%s" % (bmod.host_of(newurl) or newurl, why))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(cfg, own_port):
    return netcancel.build_opener(_Redirect(cfg, own_port))


def _decompress(raw, enc):
    enc = (enc or "").lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(raw)
        if "deflate" in enc:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, zlib.error, EOFError):
        raise ReadError("网站发来的内容解不开（压缩格式不对）。" + BROWSER_HINT)
    return raw


def download(url, cfg, own_port=None):
    """下载网页。返回 {"url"(跳转后的), "ctype", "charset", "raw"}。失败抛 ReadError。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/pdf,"
                                                "text/plain;q=0.9,*/*;q=0.5",
                                                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8", "Accept-Encoding": "gzip"})
    try:
        with _opener(cfg, own_port).open(req, timeout=TIMEOUT) as r:
            raw = r.read(MAX_BYTES + 1)
            final = r.geturl() or url
            ctype = (r.headers.get("Content-Type") or "").lower()
            charset = r.headers.get_content_charset() or ""
            enc = r.headers.get("Content-Encoding") or ""
    except ReadError:
        raise
    except urllib.error.HTTPError as e:
        raise ReadError(http_reason(e.code))
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, ReadError):
            raise reason
        raise ReadError("连不上这个网站（%s）。" % str(reason)[:120])
    except (TimeoutError, socket.timeout):
        raise ReadError("网站 %d 秒没有回应。" % TIMEOUT)
    except Exception as e:
        raise ReadError("读取失败：%s" % str(e)[:160])
    netcancel.check()
    raw = _decompress(raw, enc)
    if len(raw) > MAX_BYTES:
        raw = raw[:MAX_BYTES]
    return {"url": final, "ctype": ctype.split(";")[0].strip(), "charset": charset, "raw": raw}


def http_reason(code):
    if code in (401, 407):
        return "这个网页要登录才能看（http %d）。要登录的网页用 browser_open 打开，请员工在右边的网页里自己登录。" % code
    if code in (403, 429, 451, 503):
        return "网站拒绝了程序直接读取（http %d）。%s" % (code, BROWSER_HINT)
    if code in (404, 410):
        return "网页不存在（http %d）。检查网址，或者先用 web_search 搜。" % code
    return "网站回了一个错误（http %d）。" % code


# ---------------- 编码 ----------------

META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.I)


def decode(raw, charset=""):
    tried = []
    for cs in (charset, _meta_charset(raw)):
        cs = (cs or "").strip().lower()
        if cs in ("gb2312", "gbk", "x-gbk"):
            cs = "gb18030"                  # gb18030 是它们的超集，GBK 网页里偶尔有 gb2312 认不得的字
        if cs and cs not in tried:
            tried.append(cs)
            try:
                return raw.decode(cs)
            except (LookupError, UnicodeDecodeError):
                pass
    for cs in ("utf-8", "gb18030"):
        if cs not in tried:
            try:
                return raw.decode(cs)
            except UnicodeDecodeError:
                pass
    return raw.decode("utf-8", "replace")


def _meta_charset(raw):
    m = META_CHARSET.search(raw[:8192])
    return m.group(1).decode("ascii", "ignore") if m else ""


# ---------------- 取正文 ----------------

class _Text(HTMLParser):
    """把 HTML 变成按段落分行的文字。记下 <main>、<article> 各自的文字，正文多半在里面。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0                    # 在 script、style 等里面
        self.noise = 0                   # 在 nav、footer 等里面
        self.title, self.in_title = "", False
        self.out = []                    # 全部正文（不含 noise）
        self.blocks = []                 # [(标签, 开始位置)]：main / article
        self.found = []                  # [(标签, 文字)]
        self.stack = []
        self.scripts = 0
        self.pre = 0

    def _nl(self, prefix=""):
        self.out.append("\n" + prefix)

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.scripts += 1
        if tag == "title":
            self.in_title = True
        if tag in SKIP_TAGS:
            if tag not in VOID_TAGS:
                self.skip += 1
            return
        if self.skip:
            return
        a = dict(attrs)
        hidden = "hidden" in a or (a.get("aria-hidden") == "true") or "display:none" in (a.get("style") or "").replace(" ", "")
        role = (a.get("role") or "").lower()
        in_block = bool(self.blocks) and tag in ("header", "footer")
        if (tag in NOISE_TAGS and not in_block) or role in ("navigation", "banner", "contentinfo", "search", "dialog") or hidden:
            if tag not in VOID_TAGS:
                self.noise += 1
                self.stack.append(("noise", tag))
            return
        if tag not in VOID_TAGS:
            self.stack.append(("tag", tag))
        if self.noise:
            return
        if tag in ("main", "article"):
            self.blocks.append((tag, len(self.out)))
        if tag == "pre":
            self.pre += 1
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._nl("#" * int(tag[1]) + " ")
        elif tag == "li":
            self._nl("- ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag == "img":
            alt = (a.get("alt") or "").strip()
            if alt and len(alt) <= 80:
                self.out.append("[图：%s]" % alt)
        elif tag in BLOCK_TAGS:
            self._nl()

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in SKIP_TAGS:
            if tag not in VOID_TAGS and self.skip:
                self.skip -= 1
            return
        if self.skip or tag in VOID_TAGS:
            return
        # 找到对应的开始标签（网页里经常有没关好的标签）
        for i in range(len(self.stack) - 1, -1, -1):
            kind, t = self.stack[i]
            if t == tag:
                for k, _ in self.stack[i:]:
                    if k == "noise" and self.noise:
                        self.noise -= 1
                del self.stack[i:]
                break
        else:
            return
        if self.noise:
            return
        if tag == "pre" and self.pre:
            self.pre -= 1
        if tag in ("main", "article"):
            for j in range(len(self.blocks) - 1, -1, -1):
                if self.blocks[j][0] == tag:
                    _, start = self.blocks.pop(j)
                    self.found.append((tag, "".join(self.out[start:])))
                    break
        if tag in BLOCK_TAGS:
            self._nl()

    def handle_data(self, data):
        if self.in_title and not self.title:
            self.title = re.sub(r"\s+", " ", data).strip()[:200]
        if self.skip or self.noise:
            return
        if self.pre:
            self.out.append(data)
        else:
            self.out.append(re.sub(r"\s+", " ", data))


def tidy(text):
    """每行去掉多余空白；连着的空行合成一个；纯标点、只有表格竖线的行去掉。"""
    lines, blank = [], False
    for ln in text.split("\n"):
        ln = re.sub(r"[ \t 　]+", " ", ln).strip()
        ln = re.sub(r"^(\|\s*)+|(\s*\|)+$", "", ln).strip()
        if not ln or re.fullmatch(r"[\W_]{1,3}", ln):
            if lines and not blank:
                lines.append("")
            blank = True
            continue
        lines.append(ln)
        blank = False
    return "\n".join(lines).strip()


def extract_html(page):
    """HTML → (标题, 正文, 网页里有没有脚本)。"""
    p = _Text()
    try:
        p.feed(page)
        p.close()
    except Exception:
        pass
    full = tidy("".join(p.out))
    best = ""
    for _, t in p.found:
        t = tidy(t)
        if len(t) > len(best):
            best = t
    # <main> / <article> 够长（正文多半就在里面）就只用它；太短说明网页没用这两个标签装正文
    text = best if len(best) >= max(MIN_TEXT, len(full) * 0.3) else full
    js = p.scripts > 0 or any(w in page[:200000].lower() for w in JS_WORDS)
    return p.title, text, js


def extract_pdf(raw):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ReadError("这是一个 PDF 文件，这台电脑没装读 PDF 的组件（pypdf），读不了。")
    try:
        r = PdfReader(io.BytesIO(raw))
        pages, chars = [], 0
        for i, pg in enumerate(r.pages):
            if i >= 200:
                pages.append("（后面还有 %d 页没读）" % (len(r.pages) - 200))
                break
            t = tidy(pg.extract_text() or "")
            chars += len(t)
            pages.append(("— 第 %d 页 —\n" % (i + 1)) + t)
        title = ""
        try:
            title = str((r.metadata or {}).get("/Title") or "")
        except Exception:
            pass
        if not chars:
            raise ReadError("这个 PDF 里没有能取出的文字（可能是扫描件）。")
        return title, "\n\n".join(pages).strip()
    except ReadError:
        raise
    except Exception as e:
        raise ReadError("PDF 读不出来：%s" % str(e)[:120])


TEXT_TYPES = ("text/plain", "text/markdown", "text/csv", "application/json", "text/xml", "application/xml",
              "application/rss+xml", "application/atom+xml")


def to_text(got):
    """下载结果 → {"title", "text"}。读不出正文时抛 ReadError。"""
    raw, ctype = got["raw"], got["ctype"]
    if ctype == "application/pdf" or raw[:5] == b"%PDF-":
        title, text = extract_pdf(raw)
        return {"title": title, "text": text, "kind": "pdf"}
    if ctype.startswith(("image/", "audio/", "video/", "font/")) or ctype in ("application/zip", "application/octet-stream"):
        raise ReadError("这个网址是一个文件（%s），不是网页。" % (ctype or "未知类型"))
    page = decode(raw, got["charset"])
    if ctype in TEXT_TYPES or (ctype.startswith("text/") and ctype != "text/html"):
        return {"title": "", "text": tidy(page), "kind": "text"}
    title, text, js = extract_html(page)
    if len(text) < MIN_TEXT and js:
        raise ReadError("这个网页的内容要靠脚本显示，只取文字读不到正文。" + BROWSER_HINT)
    if not text:
        raise ReadError("这个网页里没有能读的文字。" + BROWSER_HINT)
    return {"title": title, "text": text, "kind": "html"}


# ---------------- 缓存 ----------------

_cache, _lock = {}, threading.Lock()


def _cached(url):
    with _lock:
        hit = _cache.get(url)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
        _cache.pop(url, None)
    return None


def _store(url, doc):
    with _lock:
        if len(_cache) >= CACHE_MAX:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:len(_cache) - CACHE_MAX + 1]:
                _cache.pop(k, None)
        _cache[url] = (time.time(), doc)


def clear_cache():
    with _lock:
        _cache.clear()


def read(url, cfg, own_port=None):
    """读一个网址：{"url"(跳转后的), "host", "title", "text", "kind"}。10 分钟内同一个网址用上次的。"""
    url, why = check(url, cfg, own_port)
    if why:
        raise ReadError(why)
    doc = _cached(url)
    if doc is None:
        netcancel.check()
        got = download(url, cfg, own_port)
        netcancel.check()
        doc = dict(to_text(got), url=got["url"], host=bmod.host_of(got["url"]))
        netcancel.check()
        _store(url, doc)
    return doc


# ---------------- 分段、查找、给模型看的文字 ----------------

def parts(text, size=PART_CHARS):
    """按段落切成每段不超过 size 字（单个段落太长就硬切）。"""
    out, cur = [], ""
    for para in text.split("\n"):
        while len(para) > size:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:size])
            para = para[size:]
        if len(cur) + len(para) + 1 > size and cur:
            out.append(cur)
            cur = ""
        cur = (cur + "\n" + para) if cur else para
    if cur.strip():
        out.append(cur)
    return out or [""]


def find(text, needle, ctx=FIND_CONTEXT, limit=FIND_MAX):
    """在全文里找（不分大小写，空白随意）。返回 (命中几处, [片段])；挨得近的片段合在一起。"""
    words = [w for w in re.split(r"\s+", needle.strip()) if w]
    if not words:
        return 0, []
    rx = re.compile(r"\s*".join(re.escape(w) for w in words), re.I)
    spans = [(m.start(), m.end()) for m in rx.finditer(text)]
    merged = []
    for s, e in spans:
        a, b = max(0, s - ctx), min(len(text), e + ctx)
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    snippets = []
    for a, b in merged[:limit]:
        snippets.append(("…" if a > 0 else "") + text[a:b].strip() + ("…" if b < len(text) else ""))
    return len(spans), snippets


def render(doc, part=1, needle=None, size=None):
    """给模型看的文字。size：一段多少字（版本 34：跟着模型的上下文大小走，不给就是 PART_CHARS）。"""
    ps = parts(doc["text"], max(PART_CHARS, int(size or 0)))
    head = ["已读 %s%s" % (doc["host"] or doc["url"], ("：" + doc["title"]) if doc.get("title") else ""),
            "网址：%s" % doc["url"]]
    if needle:
        n, snippets = find(doc["text"], needle)
        if not n:
            head.append("没在正文里找到「%s」。正文共 %d 段，可以用 part 一段一段看，或者换个说法再找。" % (needle, len(ps)))
            return "\n".join(head)
        head.append("「%s」找到 %d 处%s：" % (needle, n, "（只给前 %d 处）" % FIND_MAX if n > FIND_MAX else ""))
        body = "\n\n——\n\n".join(snippets)
    else:
        part = min(max(1, int(part or 1)), len(ps))
        if len(ps) > 1:
            more = "要看下一段用 part=%d；" % (part + 1) if part < len(ps) else "这是最后一段；"
            head.append("第 %d 段，共 %d 段（%s要找某句话用 find）" % (part, len(ps), more))
        body = ps[part - 1]
    return "\n".join(head + [BEGIN, body, END])
