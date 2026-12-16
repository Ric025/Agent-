"""Office 私有副本检查。限制包大小，拒绝宏、嵌入对象、外部取数和链接字段。"""
from __future__ import annotations

from collections import Counter
import hashlib
import os
import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

from ..cancellation import checkpoint
from ..tools import ToolError

MAX_FILE = 100 * 1024 * 1024
_DENY = re.compile(
    r"(?:^|/)(?:embeddings/|activex/|vbaproject|macrosheets/|dialogsheets/|externallinks/|customui/|"
    r"connections\.xml|querytables/|altchunk|afchunk|attachedtoolbars)")
_FIELD = re.compile(r"\b(?:DDE(?:AUTO)?|INCLUDETEXT|INCLUDEPICTURE|LINK|DATABASE|MACROBUTTON|IMPORT)\b", re.I)
_ACTIVE_XL = re.compile(r"\b(?:WEBSERVICE|RTD|HYPERLINK|CUBE[A-Z]+|DDE|CALL|EXEC|REGISTER(?:\.ID)?|IMAGE|"
                        r"EVALUATE|GET\.WORKSPACE|STOCKHISTORY|PY)\s*\(|\||_xll\.", re.I)


def _refuse():
    raise ToolError("文件含宏、外部连接、动态字段或嵌入对象。未交给 Office 执行，请使用普通只读文件工具。")


def _safe_xml(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raw = raw.decode("utf-16").encode()
        raw = re.sub(br'^\s*<\?xml\b[^>]*\?>', b"", raw)
    if b"\0" in raw or re.search(br"<!DOCTYPE|<!ENTITY", raw, re.I):
        _refuse()
    return raw


def _links(raw):
    for rel in ET.fromstring(_safe_xml(raw)):
        target = rel.get("Target", "")
        if rel.get("TargetMode", "").lower() == "external" or re.match(r"(?i)(?:[a-z]+:|[\\/]{2})", target):
            # 普通静态网页超链接不主动访问。
            if not (rel.get("Type", "").endswith("/hyperlink") and re.match("(?i)https?://", target)):
                _refuse()


def _instructions(app, raw):
    raw = _safe_xml(raw)
    if app == "excel":
        if b"<f" in raw or b":f" in raw or b"definedName" in raw or b"Formula" in raw:
            for node in ET.fromstring(raw).iter():
                if node.tag.rsplit("}", 1)[-1] in ("f", "formula", "formula1", "formula2", "definedName",
                                                  "calculatedColumnFormula", "totalsRowFormula"):
                    if _ACTIVE_XL.search(node.text or ""):
                        _refuse()
    elif b"instr" in raw.lower():
        fields = []
        for node in ET.fromstring(raw).iter():
            if node.tag.rsplit("}", 1)[-1] in ("instrText", "delInstrText"):
                fields.append(node.text or "")
            fields.extend(v for k, v in node.attrib.items() if k.rsplit("}", 1)[-1] == "instr")
        if _FIELD.search("".join(fields)) or any(_FIELD.search(f) for f in fields):
            _refuse()


def _structure(z, app, plan):
    """在已检查的包里核对编辑范围外的结构。只保存计数和位置摘要，不包含业务数据。"""
    parts = Counter()
    if app == "word":
        for name in z.namelist():
            match = re.fullmatch(r"word/(document|header|footer)\d*\.xml", name)
            if not match:
                continue
            checkpoint()
            tree = ET.fromstring(_safe_xml(z.read(name)))
            parts["表格"] += sum(1 for _ in tree.iterfind(".//{*}tbl"))
            if match[1] != "document" and any((e.text or "").strip() for e in tree.iterfind(".//{*}t")):
                parts["页眉" if match[1] == "header" else "页脚"] += 1
        parts["图片"] = int(any(n.startswith("word/media/") for n in z.namelist()))
        return parts

    from .office import _name
    wb = ET.fromstring(_safe_xml(z.read("xl/workbook.xml")))
    links = ET.fromstring(_safe_xml(z.read("xl/_rels/workbook.xml.rels")))
    targets = {rel.get("Id"): posixpath.normpath(posixpath.join("xl", rel.get("Target", ""))).lstrip("/")
               for rel in links if rel.get("Type", "").endswith("/worksheet")}
    y, x, last_y, last_x = plan["bounds"]
    edited = {_name(i, j) for i in range(y, last_y + 1) for j in range(x, last_x + 1)}
    selected = plan["sheet"]
    for i, sheet in enumerate(wb.findall("./{*}sheets/{*}sheet")):
        checkpoint()
        title = sheet.get("name")
        parts["工作表", i, title] = 1
        rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
        if rid not in targets:
            continue  # 图表工作表等不参与单元格核对
        selected = selected or title
        path = targets[rid]
        if not path.startswith("xl/"):
            _refuse()
        raw = _safe_xml(z.read(path))
        addresses = hashlib.sha256()
        if b"<f" in raw or b":f" in raw:
            for row in ET.fromstring(raw).iterfind("./{*}sheetData/{*}row"):
                checkpoint()
                for cell in row:
                    pos = cell.get("r")
                    if pos and cell.find("{*}f") is not None and not (title == selected and pos in edited):
                        addresses.update(pos.encode() + b"\0")
        parts["编辑范围外的公式位置", title, addresses.digest()] = 1
    return parts


def check(path, app, *, edit=None):
    try:
        checkpoint()
        if os.path.getsize(path) > MAX_FILE:
            raise ToolError("Office 私有副本不能超过 100 MB。")
        with zipfile.ZipFile(path) as z:
            items = z.infolist()
            if len(items) > 10000 or sum(i.file_size for i in items) > 256 * 1024 * 1024:
                raise ToolError("Office 压缩包过大，未打开。")
            required = {"word": "word/document.xml", "excel": "xl/workbook.xml",
                        "powerpoint": "ppt/presentation.xml"}[app]
            if required not in z.namelist() or "[Content_Types].xml" not in z.namelist():
                raise ToolError("文件内容与扩展名不匹配。")
            names = set()
            for entry in items:
                checkpoint()
                name = entry.filename.lower().replace("\\", "/")
                if (name in names or name.startswith("/") or ".." in name.split("/") or
                        entry.flag_bits & 1 or _DENY.search(name)):
                    _refuse()
                names.add(name)
                if name.endswith(".rels"):
                    _links(z.read(entry))
                elif name == "[content_types].xml":
                    types = ET.fromstring(_safe_xml(z.read(entry)))
                    lower = " ".join(n.get("ContentType", "") for n in types).lower()
                    if any(key in lower for key in ("macroenabled", "vbaproject", "activex", "oleobject",
                                                    "macrosheet", "externallink", "connections+xml")):
                        _refuse()
                elif name.endswith(".xml") and name.startswith(("word/", "xl/", "ppt/")):
                    _instructions(app, z.read(entry))
            if edit is not None:
                return _structure(z, app, edit)
    except (OSError, UnicodeError, ValueError, LookupError, RuntimeError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise ToolError("无法验证 Office 文件，可能已损坏或加密。") from exc
