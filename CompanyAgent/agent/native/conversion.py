"""文档工具的私有工作目录、无界面 Office 引擎与工作簿核验。只使用本机已安装的程序。"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import zipfile

from .. import cancellation, doctext, policy, versions
from ..tools import ToolError
from . import packages

APPLICATION = {".docx":"word", ".xlsx":"excel", ".pptx":"powerpoint"}
FORMATS = {".docx": {".pdf", ".txt", ".odt"}, ".xlsx": {".pdf", ".csv", ".ods"}, ".pptx": {".pdf", ".odp"}}
_ENGINE_LIMIT = threading.BoundedSemaphore(2)
_MAX_CELLS = 500000
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
</item>
<item oor:path="/org.openoffice.Office.Calc/Formula/Load">
<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>
</item>
</oor:items>"""


def engine(ctx):
    path = doctext.find_soffice()
    if not path or not os.path.isabs(path) or not os.path.isfile(path):
        return None
    # 不执行来自当前工作区的同名文件。Windows 搜索 PATH 时也可能优先找当前目录。
    if policy.workspace_relpath(ctx.root, path) is not None:
        return None
    return path


def require_engine(ctx):
    path = engine(ctx)
    if not path:
        raise ToolError("未找到可用的本机 LibreOffice，无法转换。没有安装或连接任何外部服务。",
                        code="office_unavailable")
    return path


def changed():
    raise ToolError("输入文件已更改。转换结果未交付，请确认版本。", code="office_source_changed")


@contextmanager
def private_input(ctx, raw, *, pdf=False):
    """只把副本交给第三方解析器，输入前后检查被替换、移动或修改。"""
    path = Path(policy.resolve(ctx.root, raw))
    suffix = path.suffix.lower()
    if suffix not in APPLICATION and not (pdf and suffix == ".pdf"):
        raise ToolError("只支持 DOCX、PPTX、XLSX 和 PDF 预览。", code="office_unsupported_format")
    try:
        before = path.stat()
    except OSError:
        raise ToolError("找不到指定文档。", code="office_invalid_document") from None
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= packages.MAX_FILE:
        raise ToolError("文档必须是非空的普通文件，最大 100 MB。", code="office_invalid_document")

    def verify():
        try:
            if (policy.resolve(ctx.root, raw) != str(path)
                    or versions.stamp(before) != versions.stamp(path.stat(follow_symlinks=False))):
                changed()
        except (OSError, policy.PathError):
            changed()

    with tempfile.TemporaryDirectory(prefix="ca-office-") as temp:
        work = Path(temp)
        src = work/("source" + suffix)
        verify()
        versions.copy_to_stage(path, src)
        verify()
        if suffix != ".pdf":
            packages.check(src, APPLICATION[suffix])
        yield src, verify


def convert(executable, src, target):
    """配置目录随任务销毁。子进程不继承凭据、代理、员工设置和个人扩展。"""
    work = src.parent
    profile, out = work/"profile", work/"output"
    (profile/"user").mkdir(parents=True)
    (profile/"user"/"registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
    out.mkdir()
    env = {k:os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "ProgramFiles",
                                    "ProgramFiles(x86)", "CommonProgramFiles", "LANG", "LC_ALL") if k in os.environ}
    env.update({k:str(work) for k in ("HOME","USERPROFILE","APPDATA","LOCALAPPDATA","XDG_CACHE_HOME",
                                     "XDG_CONFIG_HOME","TMP","TMPDIR","TEMP")})
    env["PATH"] = os.defpath if os.name != "nt" else os.path.join(env.get("SystemRoot",r"C:\Windows"),"System32")
    fmt = "txt:Text (encoded):UTF8,LF" if target == ".txt" else target.lstrip(".")
    cmd = [executable, "-env:UserInstallation="+profile.as_uri(), "--headless", "--nologo", "--nodefault",
           "--norestore", "--convert-to", fmt, "--outdir", str(out), str(src)]
    try:
        with cancellation.interruptible_lock(_ENGINE_LIMIT):
            proc = cancellation.run_local(cmd, cwd=str(work), env=env, timeout=120,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ToolError("Office 转换超时，未交付输出。", code="office_timeout") from None
    except OSError:
        raise ToolError("无法启动本机 LibreOffice。", code="office_unavailable") from None
    result = out/(src.stem + target)
    if proc.returncode or result.is_symlink() or not result.is_file() or not result.stat().st_size:
        raise ToolError("本机引擎未生成可用文档，请确认格式及文档是否受保护。", code="office_conversion_failed")
    if result.stat().st_size > packages.MAX_FILE:
        raise ToolError("输出文件超过 100 MB，未交付。", code="office_output_too_large")
    return result


def invalid_output():
    raise ToolError("未通过输出核验，未交付文件。请检查公式、错误值、工作表或兼容性。", code="office_invalid_output")


def valid_open_document(path):
    """转换和交付复核使用同一份结构检查。只读小型类型声明，不展开正文。"""
    kind = {".odt": "text", ".ods": "spreadsheet", ".odp": "presentation"}.get(Path(path).suffix.lower())
    if not kind:
        return False
    expected = ("application/vnd.oasis.opendocument." + kind).encode()
    try:
        with zipfile.ZipFile(path) as doc:
            return (doc.getinfo("mimetype").file_size == len(expected) and doc.getinfo("content.xml").file_size > 0
                    and doc.read("mimetype") == expected)
    except (OSError, KeyError, ValueError, RuntimeError, zipfile.BadZipFile):
        return False


def validate_export(path):
    try:
        if path.suffix == ".pdf":
            from pypdf import PdfReader
            pdf = PdfReader(path)
            if pdf.is_encrypted or not len(pdf.pages):
                invalid_output()
            return {"pages":len(pdf.pages)}
        if path.suffix in (".txt", ".csv"):
            path.read_text(encoding="utf-8-sig")
        elif not valid_open_document(path):
            invalid_output()
    except (ToolError, cancellation.Cancelled):
        raise
    except Exception:
        invalid_output()
    return {}


def _workbook(path):
    """Excel 重新保存可能改变类型、公式或精度。核对所有实际单元格，包括隐藏表。"""
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        values, formulas, scanned = {}, {}, 0
        for ws in book.worksheets:
            ws.reset_dimensions()  # 不信任输入文件报告的维度
            for row in ws.iter_rows():
                cancellation.checkpoint()
                scanned += max(1,len(row))
                if scanned > _MAX_CELLS:
                    raise ToolError("核验范围超过 50 万格。请先拆分表格。", code="office_input_too_large")
                for cell in row:
                    if cell.value is None:
                        continue
                    key = (ws.title, cell.coordinate)
                    if cell.data_type == "f":
                        if not isinstance(cell.value, str):
                            invalid_output()
                        formulas[key] = cell.value
                    elif cell.data_type == "e":
                        invalid_output()
                    else:
                        values[key] = (cell.data_type, cell.value)
        return [(ws.title, ws.sheet_state) for ws in book.worksheets], values, formulas
    finally:
        book.close()


def recalculate(executable, src, *, allow_plain=False):
    from openpyxl import load_workbook
    original = _workbook(src)
    formulas = original[-1]
    if not formulas:
        if allow_plain:
            return src, 0
        raise ToolError("未发现可重算的公式，未生成副本。", code="office_no_formulas")
    result = convert(executable, src, ".xlsx")
    packages.check(result, "excel")
    if _workbook(result) != original:
        invalid_output()
    cached = load_workbook(result, read_only=True, data_only=True, keep_links=False)
    missing = set(formulas)
    try:
        for sheet in cached.worksheets:
            sheet.reset_dimensions()
            for row in sheet.iter_rows():
                cancellation.checkpoint()
                for cell in row:
                    key = sheet.title, getattr(cell, "coordinate", None)
                    if key in missing:
                        if cell.value is None or cell.data_type == "e":
                            invalid_output()
                        missing.remove(key)
    finally:
        cached.close()
    if missing:
        invalid_output()
    return result, len(formulas)


def worksheet(src, name, area):
    """只改临时副本的打印范围，用于版式预览。不写回、不作为工作簿交付。"""
    from openpyxl import load_workbook
    from openpyxl.utils import range_boundaries
    if not name or (area and not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}:[A-Z]{1,3}[1-9]\d{0,6}", area)):
        raise ToolError("请指定工作表名，矩形范围示例为 A1:D20。", code="invalid_input")
    if area:
        left, top, right, bottom = range_boundaries(area)
        if not (left <= right <= 16384 and top <= bottom <= 1048576 and
                (right-left+1)*(bottom-top+1) <= _MAX_CELLS):
            raise ToolError("工作表打印范围无效或超过 50 万格。", code="invalid_input")
    book = load_workbook(src, keep_links=False)
    try:
        if name not in book.sheetnames or book[name].sheet_state != "visible":
            raise ToolError("该工作表不存在或不可见。", code="invalid_input")
        book.active = book[name]
        for ws in book.worksheets:
            if ws.title != name:
                ws.sheet_state = "hidden"
        if area:
            book[name].print_area = area
        book.save(src)
    finally:
        book.close()


def export_csv(src, name):
    import csv
    from openpyxl import load_workbook
    book = load_workbook(src, read_only=True, data_only=True, keep_links=False)
    target = src.parent/"sheet.csv"
    try:
        if not name and len(book.worksheets) == 1:
            name = book.worksheets[0].title
        if name not in book.sheetnames:
            raise ToolError("多工作表导出 CSV 时请指定一个有效的 sheet。", code="invalid_input")
        ws = book[name]
        ws.reset_dimensions()
        count = 0
        with target.open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            for row in ws.iter_rows(values_only=True):
                cancellation.checkpoint()
                if any(isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) for v in row):
                    raise ToolError("存在可能被表格软件解释为公式的文本，未生成 CSV。", code="office_invalid_output")
                writer.writerow(row)
                count += 1
                if f.tell() > packages.MAX_FILE:
                    raise ToolError("导出的 CSV 超过 100 MB。", code="office_output_too_large")
        return target, {"sheet":name, "rows":count}
    finally:
        book.close()
