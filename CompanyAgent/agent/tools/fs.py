"""文件工具：写只在工作区里；读也可以读工作区以外（批准级别 read_outside，见 agent/kb.resolve_read）。"""
from __future__ import annotations
import os, shutil, hashlib, fnmatch, time
from . import tool, S, I, ToolError
from .. import context, policy
from ..store import new_id, now

TEXT_EXT = {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".xml", ".yaml", ".yml", ".ini", ".html", ".htm", ".py", ".js", ".sql", ".sh", ".bat"}


def _decode(raw):
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


READ_DESC = "直接读出文字：Word/Excel/PPT/PDF/网页/图片/扫描件都行，别写代码解析。长的用 offset 接着读"


def read_doc(path, need=None, raw=False):
    """把文件变成文字（agent/doctext.py）：Word、Excel、PPT、PDF、网页、图片、旧格式都认，扫描件自动做文字识别。
    返回 doctext.Doc；读不了抛 ToolError，原因直接给用户看。"""
    from .. import doctext
    try:
        return doctext.read(path, need=need, raw=raw)
    except doctext.DocError as e:
        raise ToolError(str(e))


def extract(path):
    """把文件拆成 [(出处, 文字)]。出处是页码、工作表名等，引用时用。"""
    return read_doc(path).segs


def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()[:16]


def publish(ctx, path, note=""):
    """登记一个成品版本，并通知界面。"""
    rel = policy.relpath(ctx.root, path)
    prev = ctx.store.one("SELECT MAX(version) AS v FROM artifacts WHERE workspace_id=? AND path=?", (ctx.ws["id"], rel))
    ver = (prev["v"] or 0) + 1
    aid = new_id("f_")
    ctx.store.x("INSERT INTO artifacts(id,session_id,workspace_id,path,version,hash,size,note,created) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, ctx.sid, ctx.ws["id"], rel, ver, file_hash(path), os.path.getsize(path), note, now()))
    ctx.emit("artifact", {"id": aid, "path": rel, "version": ver, "note": note})
    return ver


def backup(ctx, path):
    """覆盖或删除之前，把旧文件留一份在 .agent/versions/ 里。"""
    if not os.path.isfile(path):
        return None
    from .. import versions
    rel = policy.relpath(ctx.root, path)
    dst = versions.slot(ctx.root, "versions", rel)
    shutil.copy2(path, dst)
    return policy.relpath(ctx.root, dst)


def is_original(ctx, path):
    """是不是用户原有的文件：这个文件在，而且成品登记里没有它（不是助手写出来、也不是脚本生成的）。
    助手做出来的文件，用户后来自己改过，还算助手的——接着改不用每次都问，改之前照样留旧版本。"""
    if not os.path.isfile(path):
        return False
    try:
        rel = policy.relpath(ctx.root, path)
        return ctx.store.one("SELECT 1 AS x FROM artifacts WHERE workspace_id=? AND path=? LIMIT 1", (ctx.ws["id"], rel)) is None
    except Exception:
        return True


def path_risk(ctx, raw):
    """写一个路径的级别：新建 create；改助手自己做的 overwrite；改用户原有的 original（任何批准方式下都先问）。"""
    try:
        p = policy.resolve(ctx.root, raw or "", write=True)
    except policy.PathError:
        return "create"
    if not os.path.exists(p):
        return "create"
    return "original" if is_original(ctx, p) else "overwrite"


def write_risk(ctx, args):
    return path_risk(ctx, args.get("path", ""))


def move_risk(ctx, args):
    """挪动、改名：挪的是用户原有的文件 → original；否则和原来一样按 overwrite。"""
    return "original" if path_risk(ctx, args.get("src", "")) == "original" else "overwrite"


def read_risk(*keys, base="read"):
    """读文件工具的批准级别（agent.kb.read_risk）：路径在当前文件夹以外时是 read_outside。这里包一层，免得导入时互相引用。"""
    def risk(ctx, args):
        try:
            from ..kb import read_risk as rr
        except ImportError:           # 没有资料库模块时（老测试会这样模拟）：只认当前文件夹
            return base(ctx, args) if callable(base) else base
        return rr(*keys, base=base)(ctx, args)
    risk.shown = base if isinstance(base, str) else "overwrite"     # 设置页的工具表里显示哪一级
    return risk


def _read_path(ctx, path):
    """读文件的路径：当前文件夹里的，或资料库里的（资料库名/相对路径，docs/两种模式.md 第 8 节）。"""
    from ..kb import resolve_read
    return resolve_read(ctx, path)


def _shown(ctx, p):
    """结果里显示的路径：当前文件夹里的写相对路径，资料库里的写"资料库名/相对路径"。"""
    rel = policy.relpath(ctx.root, p)
    if rel == ".." or rel.startswith("../"):
        from ..kb import display_path
        return display_path(ctx.store, p, ctx.root)
    return rel


@tool("list_dir", "列出某个目录下的文件和子目录", {"path": S('目录路径，工作区根目录用 "."')},
      risk=read_risk("path"), sub_ok=True)
def list_dir(ctx, path="."):
    p = _read_path(ctx, path)
    if not os.path.isdir(p):
        raise ToolError("不是目录：%s" % path)
    items = []
    for name in sorted(os.listdir(p)):
        if name == policy.INTERNAL_DIR or name.startswith("~$"):
            continue
        fp = os.path.join(p, name)
        st = os.stat(fp)
        items.append({"name": name + ("/" if os.path.isdir(fp) else ""), "size": st.st_size if os.path.isfile(fp) else None,
                      "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
    return {"path": _shown(ctx, p), "count": len(items), "items": items[:300], "more": max(0, len(items) - 300)}


def _sees(ctx):
    """现在用的模型能不能看图（多模态）。查不出来当不能。"""
    try:
        from .. import capability
        return capability.get(ctx.rt).sees()
    except Exception:
        return False


def _with_image(out, url):
    import json
    from . import WithImage
    return WithImage(json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str), url)


VIEW_NOTE = "图在后面，直接看图"


def _view_count(ctx):
    """读文件一次带几张图给模型看（看模型的上下文大小和它一次收几张）。查不出来按 1 张。"""
    try:
        from .. import capability
        return int(capability.get(ctx.rt).view_count())
    except Exception:
        return 1


def _next_span(shown_path, rest, per, pic=False):
    """"接着看"怎么写：合同.pdf#7-12、方案.docx#图5-8。"""
    a, b = rest[0], rest[min(len(rest), per) - 1]
    return "%s#%s%d%s" % (shown_path, "图" if pic else "", a, "-%d" % b if b != a else "")


def _pdf_pages(ctx, p, nums, sees, per, max_chars):
    """看 PDF 的几页（合同.pdf#3、合同.pdf#3-6）。能看图：每页一张图加这一页的文字；不能：只给文字。"""
    from .. import doctext
    limit = per if sees else 20
    pages, total = doctext.pdf_pages_view(p, nums[:limit], images=sees)
    shown = [n for n, _, _ in pages]
    urls = [u for _, _, u in pages if u]
    one = len(shown) == 1
    text = pages[0][1] if one else "\n\n".join("【第%d页】\n%s" % (n, t) for n, t, _ in pages)
    name = _shown(ctx, p)
    out = {"path": name, "page": shown[0] if one else doctext.ranges(shown), "pages": total, "text": text[:max_chars]}
    rest = [n for n in nums if shown[-1] < n <= total]
    which = "第 %s 页" % doctext.ranges(shown)
    if sees and urls:
        out["note"] = "%s的样子%s，%s" % (which, "" if one else "（按页码顺序）", VIEW_NOTE)
    elif sees:
        out["note"] = "这一页画不成图" if one else "这几页画不成图"
    else:
        out["note"] = "现在用的模型不能看图，只能给%s的文字" % ("这一页" if one else "这几页")
    if rest:
        out["note"] += "；一次最多看 %d 页，接着看：%s" % (limit, _next_span(name, rest, limit))
    return _with_image(out, urls) if sees and urls else out


def _doc_pictures(ctx, p, nums, sees, per):
    """看 Word、PPT 里嵌的图（方案.docx#图2、汇报.pptx#图2-5）。编号就是正文里〔图N〕的 N。"""
    from .. import doctext
    doc = read_doc(p)
    pics = getattr(doc, "pictures", None) or []
    name = _shown(ctx, p)
    if not pics:
        raise ToolError("这份文件里没有图片。")
    want = [n for n in nums if 1 <= n <= len(pics)]
    if not want:
        raise ToolError("这份文件里只有 %d 张图，没有图 %s。" % (len(pics), doctext.ranges(nums)))
    if not sees:
        return {"path": name, "pictures": len(pics),
                "note": "现在用的模型不能看图。图片里认出来的字在正文里，跟在〔图N〕后面"}
    urls, shown = [], []
    for n in want[:per]:
        try:
            urls.append(doctext.view_url(pics[n - 1]))
            shown.append(n)
        except doctext.DocError:
            pass
    if not urls:
        raise ToolError("这几张图打不开。")
    out = {"path": name, "pictures": len(pics), "shown": doctext.ranges(shown),
           "note": "图 %s%s，%s" % (doctext.ranges(shown), "" if len(shown) == 1 else "（按编号顺序）", VIEW_NOTE)}
    rest = [n for n in want if n > shown[-1]]
    if rest:
        out["note"] += "；一次最多看 %d 张，接着看：%s" % (per, _next_span(name, rest, per, pic=True))
    return _with_image(out, urls)


def _chunk_views(p, doc, chunk, per, name):
    """这一段文字里碰到的、光看文字不够的东西（版本 34，模型能看图时）：PDF 里的扫描页、Word 和 PPT 里嵌的图。
    → (图的列表, 一句说明)。没有返回 ([], "")。"""
    from .. import doctext
    kind = getattr(doc, "kind", "")
    try:
        if kind == "pdf":
            hard = set(getattr(doc, "unread", None) or []) | set(getattr(doc, "scanned", None) or [])
            want = [n for n in dict.fromkeys(int(x) for x in doctext.PAGE_MARK.findall(chunk)) if n in hard]
            if not want:
                return [], ""
            pages, _ = doctext.pdf_pages_view(p, want[:per])
            got = [(n, u) for n, _, u in pages if u]
            if not got:
                return [], ""
            note = "第 %s 页是扫描件，原样的图在后面%s，以图为准" % (doctext.ranges([n for n, _ in got]),
                                                    "" if len(got) == 1 else "（按页码顺序）")
            rest = [n for n in want if n > got[-1][0]]
            if rest:
                note += "；第 %s 页也是，接着看：%s" % (doctext.ranges(rest), _next_span(name, rest, per))
            return [u for _, u in got], note
        if kind in ("docx", "pptx"):
            pics = getattr(doc, "pictures", None) or []
            want = [n for n in dict.fromkeys(int(x) for x in doctext.PIC_MARK.findall(chunk)) if 1 <= n <= len(pics)]
            got = []
            for n in want[:per]:
                try:
                    got.append((n, doctext.view_url(pics[n - 1])))
                except doctext.DocError:
                    pass
            if not got:
                return [], ""
            note = "正文里的图 %s 在后面%s" % (doctext.ranges([n for n, _ in got]), "" if len(got) == 1 else "（按编号顺序）")
            rest = [n for n in want if n > got[-1][0]]
            if rest:
                note += "；图 %s 接着看：%s" % (doctext.ranges(rest), _next_span(name, rest, per, pic=True))
            return [u for _, u in got], note
    except doctext.DocError:
        pass
    return [], ""


@tool("read_file", READ_DESC,
      {"path": S("文件路径"), "offset": I("从第几个字符开始，默认 0"), "max_chars": I("最多返回多少字符，一般不用填")},
      required=["path"], risk=read_risk("path"), sub_ok=True)
def read_file(ctx, path, offset=0, max_chars=None):
    """图片和扫描件（版本 33）：模型能看图就把图直接给它看；本机的文字识别（agent/ocr.py）给出的文字一起附上，
    模型不能看图时只靠它。都没有才说读不出来。
    版本 34：一次给多少字跟着模型的上下文大小走；一次可以带几张图——路径后面加 #3-6 看 PDF 的第 3 到 6 页，
    加 #图2-5 看 Word、PPT 里嵌的第 2 到 5 张图；读正文时碰到扫描页、嵌的图，直接把图带上，不用模型再要一次。"""
    from .. import doctext
    path, raw = doctext.split_raw(str(path or ""))        # 路径后面带 #源码：网页文件给源码
    path, kind, nums = doctext.split_view(path)           # 路径后面带 #页码、#图N：看那几页、那几张图
    p = _read_path(ctx, path)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    ext = os.path.splitext(p)[1].lower()
    sees = _sees(ctx)
    per = _view_count(ctx) if sees else 1
    offset = max(0, int(offset or 0))
    # 一次给多少字跟着模型的上下文大小走（版本 34）：32K 的模型 5,000 字，26 万的 47,000 字。以前固定 5,000
    room = context.read_chars(ctx.cfg, ctx.rt)
    max_chars = max(200, min(int(max_chars or room), max(room, 20000)))     # 不填：按模型的上下文大小给；填了照填的来
    try:
        if kind == "page" and ext == ".pdf":              # 看 PDF 的某几页
            return _pdf_pages(ctx, p, nums, sees, per, max_chars)
        if kind == "pic" and ext in (".docx", ".pptx"):   # 看 Word、PPT 里嵌的某几张图
            return _doc_pictures(ctx, p, nums, sees, per)
        if ext in doctext.IMAGE_EXT and sees:             # 图片文件：直接看
            out = {"path": _shown(ctx, p), "note": "这是一张图片，" + VIEW_NOTE}
            try:
                seen = doctext.read_image(p).text         # 有本机文字识别就把认出来的字也附上，方便引用
                if seen.strip():
                    out["text"] = seen[:max_chars]
                    out["note"] += "；text 是本机识别出来的字，以图为准"
            except doctext.DocError:
                pass
            return _with_image(out, doctext.view_url(p))
    except doctext.DocError as e:
        raise ToolError(str(e))
    doc = read_doc(p, need=offset + max_chars, raw=raw)
    text = doc.text
    chunk = text[offset: offset + max_chars]
    out = {"path": _shown(ctx, p), "total_chars": len(text) if doc.complete else None, "offset": offset,
           "truncated": offset + max_chars < len(text) or not doc.complete, "text": chunk}
    notes = list(doc.notes)
    urls = []
    if sees:
        urls, said = _chunk_views(p, doc, chunk, per, out["path"])
        if said:
            if getattr(doc, "kind", "") == "pdf":
                notes = [n for n in notes if "读不出来" not in n]       # 图已经带上了，"本机没认出字来"这句对能看图的模型没用
            notes.append(said)
        if getattr(doc, "kind", "") == "pdf" and offset == 0 and not urls:
            notes.append("要看某一页的原样（图表、盖章、签字）：%s#页码，一次可以几页（#3-6）" % out["path"])
    if notes:
        out["note"] = "；".join(notes)
    return _with_image(out, urls) if urls else out


@tool("write_file", "新建或覆盖一个文本文件（txt/md/csv/json 等）。覆盖已有文件前系统会留旧版本",
      {"path": S("文件路径"), "content": S("完整内容")}, risk=write_risk)
def write_file(ctx, path, content):
    p = policy.resolve(ctx.root, path, write=True)
    old = backup(ctx, p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    ver = publish(ctx, p, "覆盖" if old else "新建")
    return {"path": policy.relpath(ctx.root, p), "chars": len(content), "version": ver, "previous_saved_as": old}


@tool("edit_file", "把文本文件中的一段文字精确替换成另一段。old 必须和原文完全一致且只出现一次",
      {"path": S("文件路径"), "old": S("原文"), "new": S("替换后的文字")},
      risk=lambda ctx, args: "original" if write_risk(ctx, args) == "original" else "overwrite")
def edit_file(ctx, path, old, new):
    p = policy.resolve(ctx.root, path, write=True)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    if os.path.splitext(p)[1].lower() not in TEXT_EXT:
        raise ToolError("edit_file 只能改文本文件；Office 文件请重新生成")
    with open(p, "rb") as f:
        src = _decode(f.read())
    n = src.count(old)
    if n != 1:
        raise ToolError("原文在文件中出现了 %d 次，需要恰好 1 次。请先 read_file 确认原文" % n)
    saved = backup(ctx, p)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(src.replace(old, new))
    ver = publish(ctx, p, "修改")
    return {"path": policy.relpath(ctx.root, p), "version": ver, "previous_saved_as": saved}


SEARCH_MAX_FILES = 50000     # 在工作区以外找时（可能是整个主目录），最多看这么多个文件名
SEARCH_MAX_SECONDS = 20


@tool("search_files", "按文件名或文本内容搜索文件", {"query": S("关键词"), "glob": S("可选的文件名通配，如 *.xlsx"),
                                                   "path": S("可选：在哪个目录里找，也可以是 资料库名/目录")},
      required=["query"], risk=read_risk("path"), sub_ok=True)
def search_files(ctx, query, glob=None, path=None):
    root = os.path.realpath(_read_path(ctx, path) if path else ctx.root)
    if not os.path.isdir(root):
        raise ToolError("不是目录：%s" % path)
    shown = (lambda fp: _shown(ctx, fp)) if path else (lambda fp: policy.relpath(root, fp))
    names, hits, scanned = [], [], 0
    q = query.lower()
    outside = policy.relpath(ctx.root, root).startswith("..")
    from ..kb import _own_dirs
    own = _own_dirs(ctx)
    seen, t0, stopped = 0, time.time(), False
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != policy.INTERNAL_DIR and not x.startswith(".")
                   and not (outside and policy.is_secret(os.path.join(d, x), own))]
        if outside:
            seen += len(files)
            if seen > SEARCH_MAX_FILES or time.time() - t0 > SEARCH_MAX_SECONDS:
                stopped = True
                break
        for fn in files:
            if outside and fn.lower() in policy.SECRET_NAMES:
                continue
            if glob and not fnmatch.fnmatch(fn, glob):
                continue
            fp = os.path.join(d, fn)
            rel = shown(fp)
            if q in fn.lower():
                names.append(rel)
            if os.path.splitext(fn)[1].lower() in TEXT_EXT and os.path.getsize(fp) < 2_000_000 and scanned < 2000:
                scanned += 1
                try:
                    with open(fp, "rb") as f:
                        txt = _decode(f.read())
                except OSError:
                    continue
                for ln, line in enumerate(txt.splitlines(), 1):
                    if q in line.lower():
                        hits.append({"file": rel, "line": ln, "text": line.strip()[:160]})
                        if len(hits) >= 40:
                            break
    out = {"name_matches": names[:40], "content_matches": hits[:40]}
    if stopped:
        out["note"] = "目录太大，只找了一部分（%d 秒、约 %d 个文件）。可以换一个更小的目录再找。" % (SEARCH_MAX_SECONDS, SEARCH_MAX_FILES)
    return out


@tool("move_file", "移动或重命名工作区内的文件。目标已存在时会失败",
      {"src": S("原路径"), "dst": S("新路径")}, risk=move_risk)
def move_file(ctx, src, dst):
    a = policy.resolve(ctx.root, src, write=True)
    b = policy.resolve(ctx.root, dst, write=True)
    if not os.path.exists(a):
        raise ToolError("找不到：%s" % src)
    if os.path.exists(b):
        raise ToolError("目标已存在：%s" % dst)
    os.makedirs(os.path.dirname(b), exist_ok=True)
    shutil.move(a, b)
    return {"moved": policy.relpath(ctx.root, a), "to": policy.relpath(ctx.root, b)}


def _copy_where(ctx, to):
    """save_copy 的目标 → (路径, 在不在工作区里)。开头写 桌面、文档、下载 的是电脑上那个文件夹
    （工作区里正好有个同名文件夹时，算工作区里的）；~ 开头的、完整路径的照着来；其余是工作区里的相对路径。"""
    raw = str(to or "").strip().replace("\\", "/")
    if not raw:
        raise ToolError("要存到哪里没有写。")
    head = raw.split("/", 1)[0]
    known = head in policy.KNOWN_FOLDERS and not os.path.isdir(os.path.join(ctx.root, head))
    cand = policy.expand_known(raw) if known or raw.startswith("~") else raw
    try:
        return policy.resolve(ctx.root, cand, write=True), True
    except policy.PathError:
        pass
    cand = policy.expand_known(raw)
    if not os.path.isabs(cand):
        raise ToolError("存到工作区外面要写完整路径，或者写 桌面、文档、下载。")
    return os.path.realpath(cand), False


def _copy_dest(ctx, src, to):
    """→ (真实路径, 在不在工作区里)。to 是文件夹（已经在的，或者以 / 结尾）：文件名用原来的。"""
    p, inside = _copy_where(ctx, to)
    if str(to or "").strip().endswith(("/", "\\")) or os.path.isdir(p):
        p = os.path.join(p, os.path.basename(src))
    return p, inside


def copy_risk(ctx, args):
    """另存一份：存在工作区里 → create；存到外面 → write_outside（全放行直接存，别的批准方式先问）。"""
    try:
        return "create" if _copy_where(ctx, args.get("to"))[1] else "write_outside"
    except ToolError:
        return "create"             # 目标写得不对：让工具自己报错，不用先问


copy_risk.shown = "write_outside"


@tool("save_copy", "把工作区里的文件另存一份到别处（桌面、文档、下载、别的盘），原件不动。目标已存在时会失败",
      {"path": S("工作区里的文件"), "to": S("存到哪：桌面、文档、下载，或完整路径")}, risk=copy_risk)
def save_copy(ctx, path, to):
    """版本 34：全放行也只能在工作区里新建文件，"存到桌面"做不到。现在做好的文件可以另存一份到外面，
    能存到哪些地方见 policy.outside_target。不覆盖已有的文件；原件留在工作区里（旧版本、预览都还在）。"""
    try:
        src = policy.resolve(ctx.root, path)
    except policy.PathError as e:
        raise ToolError(str(e))
    if not os.path.isfile(src):
        raise ToolError("找不到文件：%s" % path)
    dst, inside = _copy_dest(ctx, src, to)
    if not inside:
        from .. import egress
        from ..kb import _own_dirs
        own = tuple(_own_dirs(ctx)) + tuple(d for d in (getattr(ctx.rt, "app_dir", None),) if d)
        why = policy.outside_target(dst, own, egress.keep_inside(ctx.cfg))
        if why:
            raise ToolError(why)
    if os.path.lexists(dst):
        raise ToolError("目标已存在：%s。换一个名字。" % dst)
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as e:
        raise ToolError("没存成：%s" % (e.strerror or type(e).__name__))
    if inside:
        publish(ctx, dst, "另存")
        return {"saved": policy.relpath(ctx.root, dst), "from": policy.relpath(ctx.root, src)}
    return {"saved": dst.replace("\\", "/"), "from": policy.relpath(ctx.root, src), "note": "存在工作区外面了，把这个完整路径告诉用户"}


def _restore_risk(ctx, args):
    return write_risk(ctx, args)


@tool("restore_file", "把文件恢复成被覆盖或删除之前的样子（每次覆盖、删除前都留了旧的一份）",
      {"path": S("文件路径"), "version": S("哪一份，如 20261201-153000；不填是最近一份")},
      required=["path"], risk=_restore_risk)
def restore_file(ctx, path, version=None):
    from .. import versions
    try:
        r = versions.restore(ctx.root, path, version or None, backup=lambda p: backup(ctx, p))
    except versions.NoVersion as e:
        raise ToolError(str(e))
    p = policy.resolve(ctx.root, r["path"], write=True)
    publish(ctx, p, note="恢复成 %s 的那一份" % time.strftime("%m-%d %H:%M", time.localtime(r["at"])))
    rest = [x["id"].rsplit(".", 1)[-1] for x in versions.list_versions(ctx.root, r["path"])]
    return {"restored": r["path"], "from": r["from"].rsplit(".", 1)[-1], "was": "被删掉的那份" if r["kind"] == "deleted" else "被覆盖前的那份",
            "current_saved_as": r["saved"], "versions": rest[:8],
            "note": "恢复之前的那份也留着，想撤回这次恢复，再恢复一次就行。"}


@tool("delete_file", "删除工作区内的一个文件（会先移入回收目录，仍然必须得到用户同意）", {"path": S("文件路径")}, risk="delete")
def delete_file(ctx, path):
    p = policy.resolve(ctx.root, path, write=True)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    from .. import versions
    rel = policy.relpath(ctx.root, p)
    dst = versions.slot(ctx.root, "trash", rel)
    shutil.move(p, dst)
    return {"deleted": rel, "recoverable_from": policy.relpath(ctx.root, dst)}
