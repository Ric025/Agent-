"""文件工具：写只在工作区里；读也可以读工作区以外（批准级别 read_outside，见 agent/kb.resolve_read）。"""
from __future__ import annotations
import os, hashlib, fnmatch, json, stat, time
from contextlib import contextmanager
from . import tool, S, I, A, O, ToolError
from .. import context, policy, versions
from ..store import new_id, now

TEXT_EXT = {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".xml", ".yaml", ".yml", ".ini", ".html", ".htm", ".py", ".js", ".sql", ".sh", ".bat"}


def _decode(raw):
    """文件预览和搜索共用与 read_file 相同的中文及 BOM 识别。"""
    from .. import doctext
    return doctext._decode(raw)


def _editable_text(raw):
    """修改需能原样编码回去。不能把解码占位符或二进制内容写进文档。"""
    import codecs
    for bom, enc in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                     (codecs.BOM_UTF16_BE, "utf-16-be"), (b"", "utf-8"), (b"", "gb18030")):
        if not raw.startswith(bom):
            continue
        try:
            text = raw[len(bom):].decode(enc)
            if "\x00" not in text and bom + text.encode(enc) == raw:
                return text, enc, bom
        except UnicodeError:
            pass
        if bom:
            break
    raise ToolError("无法无损辨认原文件的文字编码，未改动文件。请另存为纯文本。")


READ_DESC = "读 Word/Excel/PPT/PDF/网页/图片/扫描件/邮件/压缩包，直接看原图，别写代码。按 next_offset、next_path、visual_pending 续读"


def read_doc(path, need=None, raw=False, *, offset=0, views=0, recognize=True, layout_cache=None):
    """把文件变成文字（agent/doctext.py）：Word、Excel、PPT、PDF、网页、图片、旧格式都认，扫描件自动做文字识别。
    返回 doctext.Doc；读不了抛 ToolError，原因直接给用户看。"""
    from .. import doctext
    try:
        return doctext.read(path, need=need, raw=raw, offset=offset, views=views, recognize=recognize,
                            layout_cache=layout_cache)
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
    return h.hexdigest()


def _snapshot(path):
    """核验期间文件被改过、换过，或另有硬链接，都不能凭这次读取认定成品归属。"""
    before = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("不是独立的普通文件")
    digest = file_hash(path)
    if versions.stamp(before) != versions.stamp(os.stat(path, follow_symlinks=False)):
        raise OSError("文件在核验过程中有变化")
    return digest, before.st_size


def _latest(ctx, rel):
    return ctx.store.one("SELECT version,hash,size FROM artifacts WHERE workspace_id=? AND path=? "
                         "ORDER BY version DESC, created DESC, rowid DESC LIMIT 1", (ctx.ws["id"], rel))


def verified_hash(path, row):
    """核对一条成品记录，兼容旧账本里的 16 位 SHA-256 前缀。授权时只传入这个路径的最新版本。"""
    if not row or not isinstance(row["version"], int) or row["version"] < 1:
        return None
    saved = row["hash"]
    if not isinstance(saved, str) or len(saved) not in (16, 64) or row["size"] != os.stat(path).st_size:
        return None
    digest, size = _snapshot(path)
    return digest if size == row["size"] and digest[:len(saved)] == saved else None


def _own_hash(ctx, path):
    try:
        return verified_hash(path, _latest(ctx, policy.relpath(ctx.root, path)))
    except Exception:
        return None


def original_snapshot(ctx, tool, args):
    """批准只适用于这份原件。快照随批准请求落账，重启后仍可核对，读取失败时不签发凭据。"""
    try:
        key = {"excel_diff": "output_path", "move_file": "src"}.get(tool, "path")
        path = policy.resolve(ctx.root, args.get(key), write=True)
        before = os.stat(path, follow_symlinks=False)
        if stat.S_ISDIR(before.st_mode) and tool == "move_file":
            digest = None
        else:
            digest, _ = _snapshot(path)
        if versions.stamp(before) != versions.stamp(os.stat(path, follow_symlinks=False)):
            return None
        return {"path": policy.relpath(ctx.root, path), "stamp": list(versions.stamp(before)), "hash": digest}
    except Exception:
        return None


def _check_change(ctx, path):
    """生成文档、读模板等可能很耗时。动手前再核一次，防止期间有人修改或新放入文件。"""
    aid = getattr(ctx, "action_id", None)
    a = ctx.store.action(aid) if aid else None
    if a and a["risk"] == "original":
        if a["state"] in ("approved", "running") and a["session_id"] == ctx.sid:
            # auto_grant：全放行下用户明说要直接改，没有弹卡，指纹记在这条事件里（版本 39）
            for event in reversed(ctx.store.events(ctx.sid, types=("approval_requested", "auto_grant"))):
                request = event["payload"]
                if request.get("action_id") != aid:
                    continue
                saved = request.get("original_snapshot")
                if (saved and saved["path"] == policy.relpath(ctx.root, path)
                        and saved == original_snapshot(ctx, a["tool"], a["args"])):
                    return None
                break
    else:
        digest = _own_hash(ctx, path)
        if digest:
            return digest
    raise ToolError("文件已有变化或无法核验，未改动原件。请另存一份，直接改原件需要用户重新批准。")


def publish(ctx, path, note="", *, expected_hash=None, protected=False, artifact_id=None):
    """登记一个成品版本。原件只获准改这一次，仍列在成品里，留空 hash 以免变成以后自动覆盖的凭据。"""
    digest, size = _snapshot(path)
    if expected_hash is not None and expected_hash != digest:
        raise ToolError("文件在写出后又有变化，已保留当前内容，未登记为助手成品。")
    rel = policy.relpath(ctx.root, path)
    aid = artifact_id or new_id("f_")
    with ctx.store.tx():
        prev = ctx.store.one("SELECT MAX(version) AS v FROM artifacts WHERE workspace_id=? AND path=?", (ctx.ws["id"], rel))
        ver = (prev["v"] or 0) + 1
        ctx.store.x("INSERT INTO artifacts(id,session_id,workspace_id,path,version,hash,size,note,created) VALUES(?,?,?,?,?,?,?,?,?)",
                    (aid, ctx.sid, ctx.ws["id"], rel, ver, None if protected else digest, size, note, now()))
    ctx.emit("artifact", {"id": aid, "path": rel, "version": ver, "note": note, "delivered_hash": digest})
    return ver


def _backup_key(ctx, rel):
    return "artifact-backup:%s:%s" % (ctx.ws["id"], rel)


def _record_backup(ctx, dst, digest):
    """恢复时只能凭这一次备份的来源认领，不能因为内容碰巧和某个历史版本相同就认领。"""
    rel = policy.relpath(ctx.root, dst)
    ctx.store.meta_set(_backup_key(ctx, rel), digest or "")
    return rel


def _requires_original(ctx):
    aid = getattr(ctx, "action_id", None)
    return bool(aid and (ctx.store.action(aid) or {}).get("risk") == "original")


def backup(ctx, path):
    """替换前留旧版本。调用者负责确认文件在备份期间没有再被改动。"""
    try:
        os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    digest = _check_change(ctx, path)
    rel = policy.relpath(ctx.root, path)
    dst = versions.slot(ctx.root, "versions", rel)
    copied = versions.copy_new(path, dst)
    if digest and copied != digest:
        raise ToolError("文件在备份时有变化，未覆盖原件。请核对后另存一份。")
    return _record_backup(ctx, dst, digest)


def _stage_key(path):
    name = os.path.normcase(os.path.abspath(path))
    return "document_stage:" + hashlib.sha256(os.fsencode(name)).hexdigest()


def _stage_identity(path, writing):
    st = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        return None
    # 完成保存后还比对长度、修改时间。用户换了同名文件，必须重新显示。
    fields = [st.st_dev, st.st_ino, getattr(st, "st_birthtime", None)]
    if not writing or not st.st_ino:
        fields.extend((st.st_size, st.st_mtime_ns))
    return json.dumps(fields)


def is_document_stage(store, directory, name):
    """进程被强制结束时，已备份但未交付的文档仍可能在同一目录。只排除本机登记的那一份。"""
    if not name.startswith(".agent-"):
        return False
    path = os.path.join(directory, name)
    saved = store.meta_get(_stage_key(path))
    if not saved:
        return False
    try:
        return saved == _stage_identity(path, False) or saved == _stage_identity(path, True)
    except OSError:
        return False


@contextmanager
def _document_stage(ctx, path, save):
    key = None
    try:
        with versions.staged(path) as tmp:
            key = _stage_key(tmp)
            ctx.store.meta_set(key, _stage_identity(tmp, True))
            save(tmp)
            ctx.store.meta_set(key, _stage_identity(tmp, False))
            yield tmp
    finally:
        if key and not os.path.lexists(tmp):
            ctx.store.x("DELETE FROM meta WHERE key=?", (key,))


def save_document(ctx, path, save, note, *, artifact_id=None, expected_hash=None, create_only=False, verify_source=None):
    """文本和 Office 工具共用。先生成新文件，最后核验旧文件并留备份，登记时再核对实际写出的内容。"""
    checks = [f for f in (getattr(ctx, "verify_inputs", None), verify_source) if f]
    for check in checks:
        check()

    def verify_staged(temp):
        if expected_hash and _snapshot(temp)[0] != expected_hash:
            raise ToolError("暂存文档与应用核实的内容不一致，未交付。")
        for check in checks:
            check()

    def preserve(p):
        if create_only:
            raise versions.NoVersion("目标文件已存在，未覆盖。请换一个新文件名。")
        return backup(ctx, p)

    with _document_stage(ctx, path, save) as tmp:
        digest = expected_hash or file_hash(tmp)
        try:
            old = versions.install(tmp, path, preserve, require_existing=_requires_original(ctx),
                                   verify_staged=verify_staged if expected_hash or checks else None)
        except versions.NoVersion as e:
            raise ToolError(str(e))
    protected = bool(old and not ctx.store.meta_get(_backup_key(ctx, old)))
    ver = publish(ctx, path, note or ("覆盖" if old else "新建"), expected_hash=digest, protected=protected,
                  artifact_id=artifact_id)
    return ver, old


def _file_risk(ctx, path):
    try:
        os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return "create"
    except (OSError, ValueError):
        return "original"
    return "overwrite" if _own_hash(ctx, path) else "original"


def is_original(ctx, path):
    """只允许接着改内容仍与最新成品相符的文件。目录可能包含原件，也受保护。"""
    return _file_risk(ctx, path) == "original"


def path_risk(ctx, raw):
    """写一个路径的级别：新建 create；改助手自己做的 overwrite；改用户原有的 original（任何批准方式下都先问）。"""
    try:
        p = policy.resolve(ctx.root, raw or "", write=True)
    except policy.PathError:
        return "create"
    except (OSError, ValueError):
        return "original"
    return _file_risk(ctx, p)


def write_risk(ctx, args):
    return path_risk(ctx, args.get("path", ""))


def move_risk(ctx, args):
    """挪动、改名：挪的是用户原有的文件 → original；否则和原来一样按 overwrite。"""
    return "original" if path_risk(ctx, args.get("src", "")) == "original" else "overwrite"


def read_risk(*keys, base="read"):
    """读文件工具的批准级别（agent.kb.read_risk）：路径在当前文件夹以外时是 read_outside。这里包一层，免得导入时互相引用。"""
    def risk(ctx, args):
        level = base(ctx, args) if callable(base) else base
        if level == "original":
            return level    # 外部模板、外部数据不能把原件降为全放行下自动批准的 read_outside
        try:
            from ..kb import read_risk as rr
        except ImportError:           # 没有资料库模块时（老测试会这样模拟）：只认当前文件夹
            return level
        return rr(*keys, base=level)(ctx, args)
    risk.shown = base if isinstance(base, str) else "overwrite"     # 设置页的工具表里显示哪一级
    return risk


def _read_path(ctx, path):
    """读文件的路径：当前文件夹里的，或资料库里的（资料库名/相对路径，docs/两种模式.md 第 8 节）。"""
    from ..kb import resolve_read
    return resolve_read(ctx, path)


def local_read_key(ctx, args):
    """只合并不同工作区普通文件。旧格式需要外部转换，超大文件单独读，限制同批内存。"""
    from .. import doctext
    raw = args.get("path")
    if not isinstance(raw, str):
        return None
    path = doctext.split_view(doctext.split_raw(raw)[0])[0]
    p = policy.resolve(ctx.root, path, long_ok=True)
    if os.path.splitext(p)[1].lower() in doctext.OLD_EXT:
        return None
    st = os.stat(p)
    if not stat.S_ISREG(st.st_mode) or st.st_size > 8 * 1024 * 1024 or not st.st_ino:
        return None
    return st.st_dev, st.st_ino


class _ReadResult(dict):
    """版本跟随工具回执进账本，不占用模型上下文。"""


def checked_read(ctx, p, read, *args):
    from .. import readledger
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % _shown(ctx, p))
    before = readledger.version(p)
    result = read(p, *args)
    try:
        valid = before == readledger.version(p)
    except OSError:
        valid = False
    if not valid:
        raise ToolError("读取期间文件发生变化，本次结果已丢弃。请确认所需版本后再读。")
    if isinstance(result, dict):
        result = _ReadResult(result)
    result.extra = dict(getattr(result, "extra", {}) or {}, source_version=before,
                        source_local=policy.workspace_relpath(ctx.root, p) is not None)
    return result


def _shown(ctx, p):
    """结果里显示的路径：当前文件夹里的写相对路径，资料库里的写"资料库名/相对路径"。"""
    rel = policy.workspace_relpath(ctx.root, p)
    if rel is None:
        from ..kb import display_path
        return display_path(ctx.store, p)
    return rel


@tool("list_dir", "列目录，按 next_offset 翻页",
      {"path": S('目录，默认 "."'), "offset": I("起始项，默认0")},
      required=[], risk=read_risk("path"), sub_ok=True, timeout=180,
      output=O({"path":S(""), "items":{"type":"array","items":{"type":"object"}}, "count":I(""), "offset":I("")}))
def list_dir(ctx, path=".", offset=0):
    p = _read_path(ctx, path)
    if not os.path.isdir(p):
        raise ToolError("不是目录：%s" % path)
    offset = max(0, int(offset))
    names = sorted(n for n in os.listdir(p) if n != policy.INTERNAL_DIR and not n.startswith("~$")
                   and not is_document_stage(ctx.store, p, n))
    items, shown = [], _shown(ctx, p)
    room = context.result_chars(ctx.cfg, ctx.rt) - len(json.dumps(shown, ensure_ascii=False)) - 150
    from .. import cancellation
    for name in names[offset:offset + 300]:
        cancellation.checkpoint()
        fp = os.path.join(p, name)
        try:
            st = os.stat(fp)
            item = {"name": name + ("/" if os.path.isdir(fp) else ""), "size": st.st_size if os.path.isfile(fp) else None,
                    "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))}
        except OSError:
            item = {"name": name, "error": "无法读取属性"}
        room -= len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) + 1
        if items and room < 0:
            break
        items.append(item)
    end = offset + len(items)
    out = {"path": shown, "count": len(names), "items": items, "offset": offset, "more": max(0, len(names) - end)}
    if out["more"]:
        out["next_offset"] = end
    return out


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
        caps = capability.get(ctx.rt)
        ep = caps.visual_endpoint()
        per = caps.view_count(ep)
        if ctx.call_id:
            # 两个内核都已把数组展开成普通调用。预算按同一轮候选图片文件均分。
            from .. import doctext
            row = ctx.store.one("SELECT payload FROM events WHERE session_id=? AND type='assistant_message' "
                                "ORDER BY seq DESC LIMIT 1", (ctx.sid,))
            calls = (json.loads(row["payload"]).get("tool_calls") or []) if row else []
            formats = doctext.IMAGE_EXT | {".pdf", ".docx", ".pptx"}
            candidates = []
            for call in calls:
                args = call.get("arguments")
                if (call.get("name") == "run_code" and isinstance(args, dict)
                        and "document_render" in str(args.get("code", ""))):
                    candidates.append(call.get("id"))
                    continue
                if call.get("name") not in ("read_file", "document_render") or not isinstance(args, dict):
                    continue
                path = str(args.get("path") or "")
                if call["name"] == "document_render" or os.path.splitext(doctext.split_view(path)[0])[1].lower() in formats:
                    candidates.append(call.get("id"))
            displayed_call = getattr(ctx, "program_call_id", ctx.call_id)
            if displayed_call in candidates:
                budget = caps.batch_images(ep)
                if candidates.index(displayed_call) >= budget:
                    return 0
                # 每批页数既能放大也会缩小。网关限图等于普通视图大小时，仍要考虑输出额度。
                if len(candidates) == len(calls) == 1 and budget > 1 and calls[0]["name"] == "read_file":
                    from .. import scanread
                    path = doctext.split_view(str(calls[0]["arguments"].get("path") or ""))[0]
                    if scanread.scope(ctx, path):
                        per = caps.scan_pages(ep)
                per = min(per, max(1, budget // len(candidates)))
        return per
    except Exception:
        return 1


def _next_span(shown_path, rest, pic=False):
    """"接着看"怎么写：合同.pdf#7-12、方案.docx#图5-8。"""
    a, b = rest[0], rest[-1]
    return "%s#%s%d%s" % (shown_path, "图" if pic else "", a, "-%d" % b if b != a else "")


def _deferred(out, requested):
    """工具结果直接记录哪份没带图，避免下游模型服务静默丢掉一批图片。"""
    note = out.get("note", "").replace("现在用的模型不能看图", "本次未带图")
    out["visual_pending"] = requested
    out["note"] = (note + "；" if note else "") + "本批未带原图，请按 visual_pending 路径分批补读"
    return out


def _chunk(text, offset, limit, complete=True):
    from ..doctext import number_boundary
    body = text[offset:number_boundary(text, offset, offset + limit)]
    end = offset + len(body)
    more = end < len(text) or not complete
    out = {"offset": offset, "total_chars": len(text) if complete else None, "truncated": more, "text": body}
    if more and body:
        out["next_offset"] = end
    return out


def _image_pages(ctx, p, nums, sees, per, max_chars, offset, recognize):
    from .. import doctext
    name = _shown(ctx, p)
    if sees and not per:
        return _deferred({"path": name}, _next_span(name, nums) if nums else name)
    if not sees and not recognize:
        raise ToolError("本次不使用本机文字识别，需用能看图的模型读取图片。")
    pages, total, rest = doctext.image_pages_view(p, nums, per, images=sees, recognize=recognize)
    shown = [n for n, _, _ in pages]
    span = shown[0] if len(shown) == 1 else doctext.ranges(shown)
    out = {"path": name, "page": span, "pages": total}
    note = "这张图片只有 1 页，无需翻页" if total == 1 else "共 %d 页，按顺序返回第 %s 页" % (total, span)
    if sees:
        out["view_pages"] = shown
        note += "，" + VIEW_NOTE
    text = pages[0][1] if len(pages) == 1 else "\n\n".join(
        "【第%d页】\n%s" % (n, body) for n, body, _ in pages if body.strip())
    if text.strip() or not sees:
        out.update(_chunk(text, offset, max_chars))
        note += "；" + ("text 是本机识别出来的字，以图为准" if sees else
                       doctext.OCR_NOTE if text.strip() else "这一页没有认出文字")
    if rest:
        out["next_path"] = _next_span(name, rest)
        note += "；接着看 " + out["next_path"]
    out["note"] = note
    return _with_image(out, [url for _, _, url in pages]) if sees else out


def _pdf_pages(ctx, p, nums, sees, per, max_chars, offset, recognize):
    """看 PDF 的几页（合同.pdf#3、合同.pdf#3-6）。能看图：每页一张图加这一页的文字；不能：只给文字。"""
    from .. import doctext
    limit = per if sees else 20
    notes = []
    pages, total = doctext.pdf_pages_view(p, nums[:limit], images=sees, notes=notes, recognize=recognize)
    shown = [n for n, _, _ in pages]
    urls = [u for _, _, u in pages if u]
    one = len(shown) == 1
    text = pages[0][1] if one else "\n\n".join("【第%d页】\n%s" % (n, t) for n, t, _ in pages)
    name = _shown(ctx, p)
    out = {"path": name, "page": shown[0] if one else doctext.ranges(shown), "pages": total,
           **_chunk(text, offset, max_chars)}
    rest = range(shown[-1] + 1, min(nums[-1], total) + 1)
    if sees and urls:
        out["view_pages"] = [n for n, _, u in pages if u]
        which = doctext.ranges([n for n, _, u in pages if u])
        out["note"] = "第 %s 页的样子%s，%s" % (which, "" if len(urls) == 1 else "（按页码顺序）", VIEW_NOTE)
        if len(urls) < len(shown):
            notes.append("第 %s 页画不成图" % doctext.ranges([n for n, _, u in pages if not u]))
    elif sees:
        out["note"] = "这一页画不成图" if one else "这几页画不成图"
    else:
        out["note"] = "现在用的模型不能看图，只能给%s的文字" % ("这一页" if one else "这几页")
    if notes:
        out["note"] += "；" + "；".join(notes)
    if rest:
        out["next_path"] = _next_span(name, rest)
        out["note"] += "；一次最多看 %d 页，接着看：%s" % (limit, out["next_path"])
    return _with_image(out, urls) if sees and urls else out


def _render_pictures(pics, numbers):
    from .. import doctext
    got, missing = [], []
    for n in numbers:
        try:
            got.append((n, doctext.view_url(pics[n - 1])))
        except doctext.DocError:
            missing.append(n)
    return got, missing


def _doc_pictures(ctx, p, nums, sees, per, max_chars, offset):
    """只对请求的嵌图做识别或渲染。编号与原文一致，包括 Word 表格。"""
    from .. import doctext, ocr
    doc = read_doc(p, views=1)
    pics = doc.pictures
    name = _shown(ctx, p)
    if not pics:
        raise ToolError("这份文件里没有图片。")
    want = range(max(1, nums[0]), min(len(pics), nums[-1]) + 1)
    if not want:
        raise ToolError("这份文件里只有 %d 张图，请核对图片编号。" % len(pics))
    limit = per if sees else 12
    chosen, rest = want[:limit], want[limit:]
    out = {"path": name, "pictures": len(pics)}
    urls = []
    if sees:
        got, missing = _render_pictures(pics, chosen)
        if not got:
            raise ToolError("这几张图打不开。")
        out["shown"] = doctext.ranges([n for n, _ in got])
        out["view_pictures"] = [n for n, _ in got]
        urls = [url for _, url in got]
        out["note"] = "图 %s%s，%s" % (out["shown"], "" if len(urls) == 1 else "（按编号顺序）", VIEW_NOTE)
        if missing:
            out["note"] += "；图 %s 画不成图" % doctext.ranges(missing)
    else:
        lines, missing, why = [], [], ""
        for n in chosen:
            try:
                text = ocr.embedded_text(p, pics[n - 1])
            except ocr.OcrError as exc:
                text, why = "", str(exc)
            if text:
                lines.append("〔图%d〕\n%s" % (n, text))
            else:
                missing.append(n)
        out.update(_chunk("\n\n".join(lines), offset, max_chars))
        out["note"] = "现在用的模型不能看图。只提供指定图片的本机识别文字，可能有错字"
        if missing:
            out["note"] += "；图 %s 没有认出文字%s" % (doctext.ranges(missing), "（%s）" % why if why else "")
    if rest:
        out["next_path"] = _next_span(name, rest, pic=True)
        out["note"] += "；一次最多看 %d 张，接着看：%s" % (limit, out["next_path"])
    return _with_image(out, urls) if urls else out


def _chunk_views(doc, out, per, notes):
    """只带上本段 PDF 的扫描页或 Office 的嵌图，其余图片给出续读路径。"""
    from .. import doctext
    if doc.kind == "pdf" and doc.views:
        got = doc.views
        out["view_pages"] = [n for n, _ in got]
        notes.append("第 %s 页是扫描件，原样的图在后面%s，以图为准" % (
            doctext.ranges([n for n, _ in got]), "" if len(got) == 1 else "（按页码顺序）"))
        return [u for _, u in got]
    if doc.kind not in ("docx", "pptx") or not doc.pictures:
        return []
    # 标记可能正好跨越两段，按左括号所在的段归属，只给一次。
    start, end = out["offset"], out["offset"] + len(out["text"])
    matches = doctext.PIC_MARK.finditer(doc.text, start, end + 16)
    want = [n for n in dict.fromkeys(int(m.group(1)) for m in matches if m.start() < end)
            if 1 <= n <= len(doc.pictures)]
    got, missing = _render_pictures(doc.pictures, want[:per])
    if got:
        out["view_pictures"] = [n for n, _ in got]
        notes.append("正文里的图 %s 在后面%s" % (doctext.ranges([n for n, _ in got]),
                                               "" if len(got) == 1 else "（按编号顺序）"))
    if missing:
        notes.append("图 %s 画不成图" % doctext.ranges(missing))
    rest = want[per:]
    if rest:
        out["next_path"] = _next_span(out["path"], rest, pic=True)
        notes.append("图 %s 接着看：%s" % (doctext.ranges(rest), out["next_path"]))
    return [u for _, u in got]


@tool("read_file", READ_DESC,
      {"path": {"type": ["string", "array"], "items": {"type": "string"}, "maxItems": 20, "minItems": 1,
                "description": "单个或一组路径，PDF、多页图片加 #2-5，Word/PPT 加 #图2-5"},
       "offset": I("字符偏移，默认0"), "max_chars": I("最多字符数，通读请省略，每批重算")},
      required=["path"], risk=read_risk("path"), sub_ok=True, parallel_key=local_read_key, timeout=180,
      output=O({"path": S(""), "text": S(""), "next_path": S(""), "pages": I("")}, required=["path"]))
def read_file(ctx, path, offset=0, max_chars=None):
    """能看图就看原图，超额分批。只有用户明确请求或模型不能看图时，才按设置在本机识别。
    版本 34：一次给多少字跟着模型的上下文大小走；一次可以带几张图——路径后面加 #3-6 看 PDF 的第 3 到 6 页，
    加 #图2-5 看 Word、PPT 里嵌的第 2 到 5 张图；读正文时碰到扫描页、嵌的图，直接把图带上，不用模型再要一次。"""
    from .. import doctext
    if not isinstance(path, str) or not path.strip():
        raise ToolError("请用一个文件路径，或每批 1 到 20 个非空路径。更多文件分批读。")
    path, raw = doctext.split_raw(str(path or ""))        # 路径后面带 #源码：网页文件给源码
    path, kind, nums = doctext.split_view(path, full_span=True)
    p = _read_path(ctx, path)
    return checked_read(ctx, p, _read_content, ctx, raw, kind, nums, offset, max_chars)


def _read_content(p, ctx, raw, kind, nums, offset, max_chars):
    from .. import doctext, reading
    ext = doctext.read_extension(p)
    visual = ext in doctext.IMAGE_EXT or ext in (".pdf", ".docx", ".pptx")
    sees = visual and _sees(ctx)
    per = _view_count(ctx) if sees else 1
    deferred = sees and not per
    mode = reading.ocr_mode(ctx) if visual or ext in doctext.OLD_EXT else "auto"
    recognize = mode != "off" and (mode == "assist" or not sees)
    offset = max(0, int(offset or 0))
    # 一次给多少字跟着模型的上下文大小走（版本 34）：32K 的模型 5,000 字，26 万的 47,000 字。以前固定 5,000
    room = context.read_chars(ctx.cfg, ctx.rt)
    max_chars = max(200, min(int(max_chars or room), max(room, 20000)))     # 不填：按模型的上下文大小给；填了照填的来
    try:
        if kind == "page" and ext == ".pdf":              # 看 PDF 的某几页
            result = _pdf_pages(ctx, p, nums, sees and not deferred, per, max_chars, offset, recognize)
            return _deferred(result, _next_span(_shown(ctx, p), nums)) if deferred else result
        if kind == "pic" and ext in (".docx", ".pptx"):   # 看 Word、PPT 里嵌的某几张图
            if not recognize and not (sees and not deferred):
                if deferred:
                    return _deferred({"path": _shown(ctx, p)}, _next_span(_shown(ctx, p), nums, pic=True))
                raise ToolError("本次不使用本机文字识别，需用能看图的模型读取嵌图。")
            result = _doc_pictures(ctx, p, nums, sees and not deferred, per, max_chars, offset)
            return _deferred(result, _next_span(_shown(ctx, p), nums, pic=True)) if deferred else result
        if (ext in doctext.TEXT_EXT or not ext) and os.path.getsize(p) >= 1024 * 1024 and not doctext.mislabelled(p, ext):
            body, total = doctext.text_slice(p, offset, max_chars)
            out = {"path": _shown(ctx, p), "offset": offset, "text": body,
                   "total_chars": total, "truncated": total is None}
            if total is None:
                out["next_offset"] = offset + len(body)
            return out
        if ext in doctext.IMAGE_EXT:
            return _image_pages(ctx, p, nums, sees, per, max_chars, offset, recognize)
    except doctext.DocError as e:
        raise ToolError(str(e))
    doc = read_doc(p, need=offset + max_chars, raw=raw, offset=offset, views=per if sees else 0, recognize=recognize,
                   layout_cache=getattr(ctx, "pdf_layout_cache", None))
    out = {"path": _shown(ctx, p), **_chunk(doc.text, offset, max_chars, doc.complete)}
    if doc.kind == "pdf":
        out["pages"] = doc.pages
        if getattr(doc, "unread", None):
            out["unread_pages"] = doc.unread
        if getattr(doc, "scanned", None):
            out["ocr_pages"] = doc.scanned
    if getattr(doc, "limited_sheets", None):
        out["limited_sheets"] = doc.limited_sheets
        # 版本 38：先说 excel_query。以前只说"用 excel_read 分批核对全表"——两万行的表按一次最多 200 行读要一百轮，
        # 而"按大区汇总"这类问题 excel_query 在整张表上一次就算出来。
        doc.notes.append("这些工作表只返回了前 %d 行。要汇总、筛选、排序、计数，用 excel_query 在整张表上算，不用把行读进来；"
                         "要逐行核对再用 excel_read 分批。如果格式不支持请明确说明缺失。" % doctext.SHEET_MAX_ROWS)
    if doc.kind in ("docx", "pptx") and doc.pictures and sees:
        out["pictures"] = len(doc.pictures)
    notes = list(doc.notes)
    if doc.kind == "pdf" and (offset or out.get("truncated")):
        paths = reading.pdf_followup_paths(ctx, out["path"], doc.pages)
        if paths:
            out["page_lookup"] = paths
            notes.append("追问指定页可直接调用 read_file，path 传 page_lookup 中还需核对的路径，"
                         "每页从 offset=0 起。无需试探全文字符偏移。路径仅供定位，尚未据此读取或核实。")
    urls = []
    if sees and not deferred:
        urls = _chunk_views(doc, out, per, notes)
        if getattr(doc, "kind", "") == "pdf" and offset == 0 and not urls:
            notes.append("要看某一页的原样（图表、盖章、签字）：%s#页码，一次可以几页（#3-6）" % out["path"])
    if notes:
        out["note"] = "；".join(notes)
    if deferred and (getattr(doc, "pictures", None) or getattr(doc, "scanned", None) or getattr(doc, "unread", None)):
        return _deferred(out, out["path"])
    return _with_image(out, urls) if urls else out


@tool("create_folder", "在当前工作区已有目录下新建一级空文件夹，不创建占位文件，不覆盖同名项",
      {"path": S("工作区相对路径，如 招聘/一月")}, risk="create",
      output=O({"path":S(""), "created":{"type":"boolean"}}))
def create_folder(ctx, path):
    if not isinstance(path, str) or not path.strip():
        raise ToolError("请指定新文件夹的相对路径。")
    path = path.replace("\\", "/").rstrip("/")
    if os.path.isabs(path) or ".." in path.split("/") or ":" in path:
        raise ToolError("只能在当前工作区里创建文件夹，请使用相对路径。")
    parent, name = os.path.split(path)
    parent = policy.resolve(ctx.root, parent or ".", write=True)
    dest = policy.new_folder_path(parent, name, ctx.cfg.home)
    try:
        os.mkdir(dest)
    except FileExistsError:
        raise ToolError("同名文件或文件夹已存在，未改动。")
    except OSError as exc:
        raise ToolError("无法创建文件夹，请检查上级目录、名称和写入权限。") from exc
    return {"path": policy.relpath(ctx.root, dest), "created": True}


@tool("write_file", "新建或覆盖一个文本文件（txt/md/csv/json 等）。覆盖已有文件前系统会留旧版本",
      {"path": S("文件路径"), "content": S("完整内容")}, risk=write_risk,
      output=O({"path":S(""), "version":I(""), "chars":I("")}))
def write_file(ctx, path, content):
    p = policy.resolve(ctx.root, path, write=True)
    ext = os.path.splitext(p)[1].lower()
    if ext in {".xlsx", ".xlsm", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".pdf"}:
        generate = {".xlsx": "write_xlsx", ".docx": "write_docx", ".pptx": "write_pptx"}.get(ext)
        raise ToolError("write_file 只能写纯文本。" + ("请用 " + generate + " 生成该格式。" if generate
                         else "请使用能生成该格式的工具，不要给纯文本改后缀。"))
    verify = None
    if ext == ".json":
        from ..sheet_totals import check_delivery
        verify = check_delivery(ctx, p, content)
    ver, old = save_document(ctx, p, lambda tmp: _write_text(tmp, content), "", verify_source=verify)
    return {"path": policy.relpath(ctx.root, p), "chars": len(content), "version": ver, "previous_saved_as": old}


def _write_text(path, content):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(content)


@tool("edit_file", "把文本文件中的一段文字精确替换成另一段。old 必须和原文完全一致且只出现一次",
      {"path": S("文件路径"), "old": S("原文"), "new": S("替换后的文字")},
      risk=lambda ctx, args: "original" if write_risk(ctx, args) == "original" else "overwrite",
      output=O({"path": S(""), "version": I("")}))
def edit_file(ctx, path, old, new):
    p = policy.resolve(ctx.root, path, write=True)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    if os.path.splitext(p)[1].lower() not in TEXT_EXT:
        raise ToolError("edit_file 只能改文本文件；Office 文件请重新生成")
    with open(p, "rb") as f:
        src, encoding, bom = _editable_text(f.read())
    if not old or "\x00" in new:
        raise ToolError("原文不能为空，替换文字不能包含空字符。")
    # 单一换行风格时接受聊天框里的换行；混合换行只允许精确匹配，不重排其他行。
    if "\r\n" in src and "\n" not in src.replace("\r\n", ""):
        old, new = (s.replace("\r\n", "\n").replace("\n", "\r\n") for s in (old, new))
    elif "\n" in src and "\r" not in src:
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    start = src.find(old)
    if start < 0 or src.find(old, start + 1) >= 0:
        raise ToolError("原文不存在或出现多次，需要恰好 1 次。请先 read_file 确认原文")
    try:
        data = bom + src.replace(old, new, 1).encode(encoding)
    except UnicodeError as exc:
        raise ToolError("原编码无法保存新文字，未改动文件。") from exc

    def save(tmp):
        with open(tmp, "wb") as f:
            f.write(data)

    ver, saved = save_document(ctx, p, save, "修改")
    return {"path": policy.relpath(ctx.root, p), "version": ver, "previous_saved_as": saved}


SEARCH_MAX_FILES = 50000     # 在工作区以外找时（可能是整个主目录），最多看这么多个文件名
SEARCH_MAX_SECONDS = 20


def _search_entry(path, directory=False):
    """只枚举普通文件。不跟随符号链接、Windows 目录联接，也不读管道和设备。"""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if getattr(st, "st_reparse_tag", 0) & 0x20000000:  # Windows 名称替代重解析点
        return None
    return st if (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode) else None


@tool("search_files", "按文件名或文本内容搜索文件", {"query": S("关键词"), "glob": S("可选的文件名通配，如 *.xlsx"),
                                                   "path": S("可选：在哪个目录里找，也可以是 资料库名/目录")},
      required=["query"], risk=read_risk("path"), sub_ok=True,
      output=O({"name_matches": A("", S("")),
                "content_matches": A("", O({"file": S(""), "line": I(""), "text": S("")}))}))
def search_files(ctx, query, glob=None, path=None):
    from .. import cancellation
    root = os.path.realpath(_read_path(ctx, path) if path else ctx.root)
    if not os.path.isdir(root):
        raise ToolError("不是目录：%s" % path)
    shown = (lambda fp: _shown(ctx, fp)) if path else (lambda fp: policy.relpath(root, fp))
    names, hits, scanned = [], [], 0
    q = query.lower()
    outside = policy.workspace_relpath(ctx.root, root) is None
    from ..kb import _own_dirs
    own = _own_dirs(ctx)
    seen, t0, stopped, limited = 0, time.monotonic(), False, set()

    def check():
        if cancellation.stopped(ctx):
            raise ToolError("文件搜索已中断，不能据此认定文件不存在。")

    check()
    for d, dirs, files in os.walk(root):
        check()
        if any(policy.too_long(os.path.join(d, x)) for x in dirs + files):
            # 版本 38：Windows 上路径超过 260 个字符的进不去、打不开，以前是悄悄跳过，搜不到也不说
            limited.add("有的文件、文件夹的完整路径超过 Windows 的 260 个字符上限，没有搜到里面（可以用 list_dir 一层层进去看）")
        dirs[:] = [x for x in dirs if x != policy.INTERNAL_DIR and not x.startswith(".")
                   and _search_entry(os.path.join(d, x), directory=True)
                   and not (outside and policy.is_secret(os.path.join(d, x), own))]
        for fn in files:
            check()
            seen += 1
            if outside and (seen > SEARCH_MAX_FILES or time.monotonic() - t0 > SEARCH_MAX_SECONDS):
                stopped = True
                break
            if outside and fn.lower() in policy.SECRET_NAMES:
                continue
            if glob and not fnmatch.fnmatch(fn, glob):
                continue
            if is_document_stage(ctx.store, d, fn):
                continue
            fp = os.path.join(d, fn)
            by_name = q in fn.lower()
            by_text = os.path.splitext(fn)[1].lower() in TEXT_EXT
            if not by_name and not by_text:
                continue
            st = _search_entry(fp)
            if not st:
                continue
            if by_name and len(names) <= 40:
                names.append(shown(fp))
            if not by_text or len(hits) > 40:
                continue
            if st.st_size >= 2_000_000 or scanned >= 2000:
                limited.add("只检查前 2000 份小于 2 MB 的文本内容")
                continue
            scanned += 1
            try:
                with open(fp, "rb") as f:
                    txt = _decode(f.read(2_000_000))
            except OSError:
                limited.add("有文件无法读取")
                continue
            for ln, line in enumerate(txt.splitlines(), 1):
                if q in line.lower():
                    hits.append({"file": shown(fp), "line": ln, "text": line.strip()[:160]})
                    if len(hits) > 40:
                        break
        if stopped or (len(names) > 40 and len(hits) > 40):
            break
    check()
    out = {"name_matches": names[:40], "content_matches": hits[:40]}
    if stopped:
        limited.add("目录太大，只找了一部分（%d 秒、约 %d 个文件）" % (SEARCH_MAX_SECONDS, SEARCH_MAX_FILES))
    if len(names) > 40 or len(hits) > 40:
        limited.add("每类最多显示 40 条")
    if limited:
        out.update(truncated=True, note="，".join(sorted(limited)) + "。请缩小范围后再查。")
    return out


@tool("move_file", "移动或重命名工作区内的文件。目标已存在时会失败",
      {"src": S("原路径"), "dst": S("新路径")}, risk=move_risk,
      output=O({"moved": S(""), "to": S("")}))
def move_file(ctx, src, dst):
    a = policy.resolve(ctx.root, src, write=True)
    b = policy.resolve(ctx.root, dst, write=True)
    if not os.path.exists(a):
        raise ToolError("找不到：%s" % src)
    if os.path.lexists(b):
        raise ToolError("目标已存在：%s" % dst)
    before = versions.stamp(os.stat(a, follow_symlinks=False))
    digest = _check_change(ctx, a)
    os.makedirs(os.path.dirname(b), exist_ok=True)
    if before != versions.stamp(os.stat(a, follow_symlinks=False)):
        raise ToolError("文件在移动前有变化，未挪走原件。请核对后重新操作。")
    try:
        versions.move_new(a, b)
    except FileExistsError:
        raise ToolError("目标已存在：%s" % dst)
    if digest:
        publish(ctx, b, "移动", expected_hash=digest)
    elif os.path.isfile(b) and _latest(ctx, policy.relpath(ctx.root, b)):
        # 即使原件和这个空出来的路径过去登记的成品一模一样，也不继承其覆盖权限。
        publish(ctx, b, "移动原件", protected=True)
    return {"moved": policy.relpath(ctx.root, a), "to": policy.relpath(ctx.root, b)}


def _copy_where(ctx, to):
    """save_copy 的目标 → (路径, 在不在工作区里)。开头写 桌面、文档、下载 的是电脑上那个文件夹
    （工作区里正好有个同名文件夹时，算工作区里的）；~ 开头的、完整路径的照着来；其余是工作区里的相对路径。"""
    if policy.WINDOWS:
        try:
            policy.check_windows_path(str(to or ""))
        except policy.PathError as exc:
            raise ToolError(str(exc)) from exc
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


class _CopyReceipt(dict):
    """把摘要留在本地动作记录内，不把它作为模型要抄写的正文。"""

    def __init__(self, digest, payload):
        super().__init__(payload)
        self.extra = {"delivered_hash": digest}


@tool("save_copy", "把工作区里的文件另存一份到别处（桌面、文档、下载、别的盘），原件不动。目标已存在时会失败",
      {"path": S("工作区里的文件"), "to": S("存到哪：桌面、文档、下载，或完整路径")}, risk=copy_risk,
      output=O({"saved": S(""), "from": S("")}))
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
        digest = versions.copy_new(src, dst)
    except OSError as e:
        raise ToolError("没存成：%s" % (e.strerror or type(e).__name__))
    if inside:
        publish(ctx, dst, "另存", expected_hash=digest)
        return {"saved": policy.relpath(ctx.root, dst), "from": policy.relpath(ctx.root, src)}
    return _CopyReceipt(digest, {"saved": dst.replace("\\", "/"), "from": policy.relpath(ctx.root, src),
                                 "note": "存在工作区外面了，把这个完整路径告诉用户"})


def _restore_risk(ctx, args):
    return write_risk(ctx, args)


@tool("restore_file", "把文件恢复成被覆盖或删除之前的样子（每次覆盖、删除前都留了旧的一份）",
      {"path": S("文件路径"), "version": S("哪一份，如 20261201-153000；不填是最近一份")},
      required=["path"], risk=_restore_risk,
      output=O({"restored": S(""), "from": S(""), "versions": A("", S(""))}))
def restore_file(ctx, path, version=None):
    try:
        r = versions.restore(ctx.root, path, version or None, backup=lambda p: backup(ctx, p), require_existing=_requires_original(ctx))
    except versions.NoVersion as e:
        raise ToolError(str(e))
    p = policy.resolve(ctx.root, r["path"], write=True)
    digest = ctx.store.meta_get(_backup_key(ctx, policy.INTERNAL_DIR + "/" + r["from"])) or None
    protected = not digest or bool(r["saved"] and not ctx.store.meta_get(_backup_key(ctx, r["saved"])))
    publish(ctx, p, note="恢复成 %s 的那一份" % time.strftime("%m-%d %H:%M", time.localtime(r["at"])),
            expected_hash=digest, protected=protected)
    rest = [x["id"].rsplit(".", 1)[-1] for x in versions.list_versions(ctx.root, r["path"])]
    return {"restored": r["path"], "from": r["from"].rsplit(".", 1)[-1], "was": "被删掉的那份" if r["kind"] == "deleted" else "被覆盖前的那份",
            "current_saved_as": r["saved"], "versions": rest[:8],
            "note": "恢复之前的那份也留着，想撤回这次恢复，再恢复一次就行。"}


@tool("delete_file", "删除工作区内的一个文件（移入回收目录，可恢复）。用户原有的文件，用户让删才删", {"path": S("文件路径")}, risk="delete",
      output=O({"deleted": S(""), "recoverable_from": S("")}))
def delete_file(ctx, path):
    p = policy.resolve(ctx.root, path, write=True)
    if not os.path.isfile(p):
        raise ToolError("找不到文件：%s" % path)
    rel = policy.relpath(ctx.root, p)
    dst = versions.slot(ctx.root, "trash", rel)
    digest = _own_hash(ctx, p)
    versions.move_new(p, dst)
    return {"deleted": rel, "recoverable_from": _record_backup(ctx, dst, digest)}
