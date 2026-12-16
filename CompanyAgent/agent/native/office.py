"""仅通过 Word 和 Excel 的 Office 对象模型操作本次任务的私有工作副本。

模型无法指定 COM 类、方法、宏或保存位置。写入后关闭文档，用同一应用重新打开并逐项核实。
"""
from __future__ import annotations

import hashlib
import math
import ntpath
import re
import secrets
from contextlib import contextmanager

from ..tools import ToolError

APPS = {"word": "Word.Application", "excel": "Excel.Application"}
IMAGES = {"word": "WINWORD.EXE", "excel": "EXCEL.EXE"}
WORD_FRAME = "OpusApp"  # Word 主窗口的窗口类
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
FORMULA = re.compile(r"(?:SUM|AVERAGE|COUNT|MIN|MAX|ROUND)(?=\()|\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}|"
                     r"[0-9]+(?:\.[0-9]+)?|[(),:+*/^%-]")
MAX_CELLS = 1000
XL_ERROR_BASE = -2146828288  # Excel 错误 VARIANT 转换为有符号的 0x800A0000 + XlCVError
XL_ERRORS = {2000: "#NULL!", 2007: "#DIV/0!", 2015: "#VALUE!", 2023: "#REF!", 2029: "#NAME?",
             2036: "#NUM!", 2042: "#N/A", 2045: "#SPILL!"}
BAD_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _coord(cell):
    match = CELL.fullmatch(cell)
    if not match:
        raise ToolError("Excel 区域请用本表的 A1 或 A1:C3 格式。")
    col = 0
    for c in match[1]:
        col = col * 26 + ord(c) - 64
    if not 1 <= col <= 16384 or int(match[2]) > 1048576:
        raise ToolError("单元格超出 Excel 可用区域。")
    return int(match[2]), col


def _name(row, col):
    code = ""
    while col:
        col, rem = divmod(col - 1, 26)
        code = chr(65 + rem) + code
    return code + str(row)


def _formula(value):
    """仅本表 A1 引用、数字、基本算术和少量聚合，不接受宏、名称或外部引用。"""
    if not value.startswith("=") or len(value) > 513 or not value.isascii():
        return False
    clean = value[1:].upper()
    parts = FORMULA.findall(clean)
    if "".join(parts) != clean.replace(" ", ""):
        return False
    expect_value, last, stack = True, "", []
    for token in parts:
        if expect_value:
            if token in ("+", "-"):
                if last in ("colon", "function"):
                    return False
                last = "sign"
            elif token == "(" and last != "colon":
                if len(stack) >= 48:
                    return False
                stack.append(last == "function")
                last = "open"
            elif CELL.fullmatch(token.replace("$", "")):
                try:
                    _coord(token.replace("$", ""))
                except ToolError:
                    return False
                last, expect_value = "range" if last == "colon" else "cell", False
            elif last != "colon" and token[0].isdigit():
                last, expect_value = "number", False
            elif last != "colon" and token.isalpha():
                last = "function"
            else:
                return False
        elif token in ("+", "-", "*", "/", "^"):
            expect_value, last = True, "operator"
        elif token == ":" and last == "cell" and stack and stack[-1]:
            expect_value, last = True, "colon"
        elif token == "," and stack and stack[-1]:
            expect_value, last = True, "comma"
        elif token == ")" and stack:
            stack.pop()
            last = "close"
        elif token == "%" and last != "percent":
            last = "percent"
        else:
            return False
    return not expect_value and not stack


def _check_cell(val):
    if isinstance(val, str):
        if BAD_CONTROL.search(val) or len(val) > 8192:
            raise ToolError("单元格文本过长或含控制字符。")
        if val.startswith("=") and not _formula(val):
            raise ToolError("只支持本表基础算术和 SUM、COUNT、MIN、MAX、AVERAGE、ROUND 公式。")
    elif type(val) in (int, float):
        if not -1e15 < val < 1e15 or not math.isfinite(val):
            raise ToolError("请将长编号按字符串传入，数值必须在 Excel 可精确校验的范围内。")
    elif val is not None and not isinstance(val, bool):
        raise ToolError("单元格只能是数字、文字、布尔值或空值。")


def excel_plan(action, sheet, address, rows):
    if action not in ("create", "write", "read"):
        raise ToolError("Excel 动作不支持。")
    if sheet is not None and (not 1 <= len(sheet) <= 31 or re.search(r"[\[\]:*?/\\\x00-\x1f]", sheet)):
        raise ToolError("工作表名称无效。")
    if action == "read" and rows is not None:
        raise ToolError("只读操作不能指定写入内容。")
    if action != "read":
        if (not isinstance(rows, list) or not rows or not isinstance(rows[0], list) or not rows[0] or
                any(not isinstance(r, list) or len(r) != len(rows[0]) for r in rows)):
            raise ToolError("rows 需要非空的二维数组，各行列数一致。")
        if len(rows) * len(rows[0]) > MAX_CELLS:
            raise ToolError("一次最多写 1000 个单元格，请分块。")
        for row in rows:
            for cell in row:
                _check_cell(cell)
    address = (address or ("A1:J20" if action == "read" else "A1")).upper()
    first, sep, last = address.partition(":")
    y, x = _coord(first)
    end_y, end_x = _coord(last) if sep else (y, x)
    if rows:
        shape = (y + len(rows) - 1, x + len(rows[0]) - 1)
        if sep and shape != (end_y, end_x):
            raise ToolError("指定区域与数据行列数不匹配。")
        end_y, end_x = shape
    if (end_y < y or end_x < x or end_y > 1048576 or end_x > 16384 or
            (end_y - y + 1) * (end_x - x + 1) > MAX_CELLS):
        raise ToolError("请使用有效区域，每次不超过 1000 个单元格。")
    return {"sheet": sheet, "rows": rows, "bounds": (y, x, end_y, end_x),
            "address": first + ":" + _name(end_y, end_x)}


def word_plan(action, text, find, offset):
    if action not in ("create", "append", "replace", "read"):
        raise ToolError("Word 动作不支持。")
    if action == "read" and (text is not None or find is not None):
        raise ToolError("只读操作不能指定写入内容。")
    if action != "read" and (not isinstance(text, str) or not text or len(text) > 200000 or BAD_CONTROL.search(text)):
        raise ToolError("请提供有效的 Word 正文，每次不超过 20 万字。")
    if action == "replace":
        if not find or len(find) > 8192 or BAD_CONTROL.search(find):
            raise ToolError("替换需要指定唯一的 find 原文。")
    elif find is not None:
        raise ToolError("只有 replace 可以填写 find。")
    if type(offset) is not int or offset < 0 or (offset and action != "read"):
        raise ToolError("只读偏移量必须是非负整数。")
    return {"text": text, "find": find, "offset": offset}


def _new_application(name):
    import pythoncom
    from win32com.client import DispatchEx
    return DispatchEx(name, clsctx=pythoncom.CLSCTX_LOCAL_SERVER)


class _System:
    """认出并绑住"这次启动的那个 Office 进程"要用的几个 Windows 调用。只在 Windows 的工作进程里建，测试里换成假的。"""

    def __init__(self):
        import win32api
        import win32gui
        import win32job
        import win32process
        self.api, self.gui, self.jobs, self.process = win32api, win32gui, win32job, win32process

    def pids(self):
        return set(self.process.EnumProcesses())

    def window_pid(self, hwnd):
        return self.process.GetWindowThreadProcessId(hwnd)[1]

    def windows(self):
        found = []

        def each(hwnd, _):
            try:
                found.append((hwnd, self.gui.GetClassName(hwnd), self.gui.GetWindowText(hwnd)))
            except Exception:
                pass
            return True

        self.gui.EnumWindows(each, None)
        return found

    def image(self, pid):
        from .win32 import _process
        return _process(pid)[0]

    def _kill_on_close(self, job, on):
        kind = self.jobs.JobObjectExtendedLimitInformation
        info = self.jobs.QueryInformationJobObject(job, kind)
        flag = self.jobs.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        flags = info["BasicLimitInformation"]["LimitFlags"]
        info["BasicLimitInformation"]["LimitFlags"] = (flags | flag) if on else (flags & ~flag)
        self.jobs.SetInformationJobObject(job, kind, info)

    def bind(self, pid):
        """把这个进程放进一个"句柄一关就结束里面的进程"的作业对象。句柄只有这个工作进程拿着：
        工作进程不管怎么没的（做完、被停、超时被结束、崩了），系统都会替它关句柄。"""
        job = self.jobs.CreateJobObject(None, "")
        try:
            self._kill_on_close(job, True)
            handle = self.api.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            try:
                self.jobs.AssignProcessToJobObject(job, handle)
            finally:
                handle.Close()
        except Exception:
            job.Close()  # 里面还没有进程，关掉不会结束任何东西
            raise
        return job

    def unbind(self, job):
        try:
            self._kill_on_close(job, False)
        finally:
            job.Close()


class _Owned:
    """这次启动的那个 Office 进程，和工作进程绑在一起（版本 37）。

    工作进程被停止、超时被结束或者崩了，它跟着结束，不在后台留一个隐藏的 Word / Excel——
    留下的那个会占着模板和副本，员工再开文档就可能弹"文件正在使用"。正常做完时照旧先让它自己退出，再解除绑定。
    认得准才绑：窗口确实属于手里这个 COM 对象、进程是启动之后才出现的、映像名对得上。
    认不准就不绑，和原来一样；绝不按进程名去结束员工自己开着的 Office。"""

    def __init__(self, system):
        self.system, self.job, self.pid = system, None, None
        self.before = system.pids()  # 启动之前就在的进程，一个都不碰

    def attach(self, client, app):
        try:
            pid = self._pid(client, app)
            if (type(pid) is not int or pid <= 0 or pid in self.before
                    or ntpath.basename(self.system.image(pid) or "").upper() != IMAGES[app]):
                return False
            self.job, self.pid = self.system.bind(pid), pid
            return True
        except Exception:
            return False  # 认不出来、绑不上只是少一层保险，不耽误这次操作

    def _pid(self, client, app):
        if app == "excel":
            return self.system.window_pid(int(client.Hwnd))
        pid = self._by_title(client)
        if pid:
            return pid
        # 有的 Word 在一个文档都没有时没有主窗口：开一个隐藏的空白文档再找，找完不保存关掉。
        with _document(client.Documents, "word") as blank:
            try:
                return self.system.window_pid(int(blank.ActiveWindow.Hwnd))
            except Exception:
                return self._by_title(client)

    def _by_title(self, client):
        # Word 的 Application 没有窗口句柄：临时把标题换成一串随机字，按标题找到它的窗口，再换回去。
        token = "CompanyAgent-" + secrets.token_hex(12)
        client.Caption = token
        try:
            pids = {self.system.window_pid(hwnd) for hwnd, kind, title in self.system.windows()
                    if kind == WORD_FRAME and token in (title or "")}
        finally:
            client.Caption = ""  # 空串恢复成默认标题
        return pids.pop() if len(pids) == 1 else None

    def release(self):
        """正常收尾（已经让它退出，或者它成了员工在用的窗口）：不再跟着工作进程一起结束。"""
        job, self.job = self.job, None
        if job is not None:
            try:
                self.system.unbind(job)
            except Exception:
                pass


def _guard():
    return _Owned(_System())


@contextmanager
def _instance(app, create, guard=None):
    owned = None
    if guard is not None:
        try:
            owned = guard()  # 要在启动之前建：它记下"启动前已经有哪些进程"
        except Exception:
            owned = None
    try:
        client = create(APPS[app])
    except Exception as exc:
        raise ToolError("无法启动本机 %s。请确认已经安装并激活 Microsoft Office 桌面版。" % APPS[app].split(".")[0]) from exc
    collection = client.Documents if app == "word" else client.Workbooks
    if client.Visible or collection.Count:
        raise ToolError("没有获得独立的 Office 实例。已保留现有窗口，不修改任何现有文档。")
    try:
        client.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
        client.DisplayAlerts = 0
        if app == "excel":
            client.EnableEvents = False
        if owned is not None:
            # 上面那一关过了才绑：已经可见、已有文档的实例绝不绑。放在禁宏之后：认 Word 时可能要开一个空白文档。
            owned.attach(client, app)
        yield client, collection
    finally:
        # 仅退出没有其它文档、仍然隐藏的专用实例。绝不按进程名批量结束应用。
        if not collection.Count and not client.Visible:
            if app == "word":
                client.Quit(0)
            else:
                client.Quit()
        # 走到这里说明它已经在自己退出，或者成了员工在用的窗口：解除绑定。
        # 上面抛了错（实例卡死、连不上）就不解除，工作进程一结束它跟着结束。
        if owned is not None:
            owned.release()


@contextmanager
def _document(docs, app, path=None):
    if app == "word":
        # 位置参数兼容没有 makepy 包装器的动态 Dispatch。默认 Visible=True，必须显式隐藏。
        try:
            from pythoncom import Missing
        except ImportError:  # 非 Windows 对象模型测试
            Missing = None
        if path is None:
            obj = docs.Add(Missing, False, 0, False)
        else:
            # ConfirmConversions=False, ReadOnly=True, AddToRecentFiles=False, Visible=False
            obj = docs.Open(path, False, True, False, *([Missing] * 7), False)
    elif path is None:
        obj = docs.Add()
    else:
        obj = docs.Open(path, 0, True)  # UpdateLinks=0, ReadOnly=True
    try:
        yield obj
    finally:
        obj.Close(0 if app == "word" else False)


def _body(document):
    text = document.Content.Text or ""
    return text[:-1] if text.endswith("\r") else text


def _word(data, docs):
    action = data["action"]
    with _document(docs, "word", data.get("input")) as doc:
        old = _body(doc)
        if action == "read":
            content = old.replace("\r", "\n")
            start = data["offset"]
            out = {"text": content[start:start + 6000], "total_chars": len(content), "offset": start}
            if start + 6000 < len(content):
                out["next_offset"] = start + 6000
            return out
        new = data["text"].replace("\r\n", "\r").replace("\n", "\r")
        if action == "create":
            doc.Range(0, doc.Content.End - 1).Text = new
            expected = new
        elif action == "append":
            addition = ("\r" if old else "") + new
            pos = doc.Content.End - 1
            doc.Range(pos, pos).Text = addition
            expected = old + addition
        elif action == "replace":
            find = data["find"].replace("\r\n", "\r").replace("\n", "\r")
            pos = old.find(find)
            if pos < 0 or old.find(find, pos + 1) >= 0:
                raise ToolError("需要恰好匹配一处正文，未改动文件。请提供更多相邻文字。")
            # Word Range 以 UTF-16 单元计数。表格、域等导致位置不一致时拒绝替换。
            start = len(old[:pos].encode("utf-16-le")) // 2
            selected = doc.Range(start, start + len(find.encode("utf-16-le")) // 2)
            if selected.Text != find:
                raise ToolError("Word 的文字位置有变化，未执行替换。")
            selected.Text = new
            expected = old[:pos] + new + old[pos + len(find):]
        else:
            raise ToolError("不支持的 Word 操作。")
        doc.SaveAs2(data["output"], 12, False, "", False)  # wdFormatXMLDocument，不加入最近文件
    with _document(docs, "word", data["output"]) as saved:
        if _body(saved) != expected:
            raise ToolError("Word 重新打开后正文不一致，未发布成品。")
    return {"characters": len(expected), "reopened": True}


def _sheet(book, job, creating):
    sheets = book.Worksheets
    name = job["sheet"]
    if creating and name:
        sheets.Item(1).Name = name
    if not name:
        return sheets.Item(1)
    names = [sheets.Item(i).Name for i in range(1, sheets.Count + 1)]
    if name not in names:
        raise ToolError("不存在指定的工作表，未改动文件。")
    return sheets.Item(name)


def _same(expected, actual):
    if expected is None or expected == "":
        return actual in (None, "")
    if type(expected) in (float, int):
        return type(actual) in (float, int) and math.isclose(expected, actual, rel_tol=1e-15, abs_tol=0)
    return type(expected) is type(actual) and expected == actual


def _check_excel(sheet, plan, verify=None):
    y, x, y1, x1 = plan["bounds"]
    rows, formulas, errors, display = [], {}, {}, {}
    for i in range(y, y1 + 1):
        row = []
        for j in range(x, x1 + 1):
            address = _name(i, j)
            cell = sheet.Range(address)
            value = cell.Value2
            if cell.HasFormula:
                formulas[address] = cell.Formula
            # pywin32 会把 VT_ERROR 转成整数。请 Excel 检查原单元格，避免把正常负数当错误，反之亦然。
            if (type(value) is int and 2000 <= value - XL_ERROR_BASE < 2100
                    and sheet.Application.WorksheetFunction.IsError(cell)):
                label = XL_ERRORS.get(value - XL_ERROR_BASE)
                if not label:
                    shown = str(cell.Text or "").strip()
                    label = shown if shown.startswith("#") and shown.strip("#") else "#ERROR!"
                if verify:
                    raise ToolError("Excel 单元格 %s 返回 %s，未发布成品。" % (address, label))
                value = errors[address] = label
            elif not verify and type(value) in (int, float):
                # Value2 中日期、百分比和货币都是数字。保留原值，另附 Excel 的显示文本。
                shown = str(getattr(cell, "Text", "") or "").strip()
                plain_int = isinstance(value, float) and value.is_integer() and shown == str(int(value))
                if shown and shown.strip("#") and shown != str(value) and not plain_int:
                    display[address] = shown
            if verify:
                original = verify[i - y][j - x]
                if isinstance(original, str) and original.startswith("="):
                    same = (formulas.get(address, "").upper().replace(" ", "") == original.upper().replace(" ", "")
                            and type(value) in (int, float) and math.isfinite(value))
                else:
                    same = address not in formulas and _same(original, value)
                if not same:
                    raise ToolError("Excel 单元格 %s 的值或公式未通过核对，未发布成品。" % address)
            row.append(value)
        rows.append(row)
    result = {"sheet": sheet.Name, "address": plan["address"], "values": rows, "formulas": formulas}
    if errors:
        result["errors"] = errors
    if display:
        result["display"] = display
    return result


def _excel(data, app, books):
    action = data["action"]
    with _document(books, "excel", data.get("input")) as book:
        sheet = _sheet(book, data, action == "create")
        if action == "read":
            # 在逐格读取前取 UsedRange，不能用本次选择框代替实际数据范围。
            used = sheet.UsedRange
            y, x = used.Row, used.Column
            last = _name(y + used.Rows.Count - 1, x + used.Columns.Count - 1)
            total = book.Worksheets.Count
            names = [book.Worksheets.Item(i).Name for i in range(1, min(total, 128) + 1)]
            return dict(_check_excel(sheet, data), used_range=_name(y, x) + ":" + last,
                        sheet_names=names, sheet_count=total)
        if action not in ("create", "write"):
            raise ToolError("不支持的 Excel 操作。")
        y, x, _, _ = data["bounds"]
        for i, row in enumerate(data["rows"], y):
            for j, value in enumerate(row, x):
                cell = sheet.Range(_name(i, j))
                if isinstance(value, str) and value.startswith("="):
                    cell.Formula = value
                else:
                    if isinstance(value, str):
                        cell.NumberFormat = "@"
                    cell.Value2 = value
        app.CalculateFull()
        before = _check_excel(sheet, data, data["rows"])
        book.SaveAs(data["output"], 51)
    with _document(books, "excel", data["output"]) as saved:
        after = _check_excel(_sheet(saved, data, False), data, data["rows"])
        if after != before:
            raise ToolError("Excel 重新打开后内容或计算结果有变化，未发布成品。")
        first_sheet = saved.Worksheets.Item(1).Name == after["sheet"]
    return dict(after, reopened=True, first_sheet=first_sheet)


def automate(job, *, create=_new_application, guard=None):
    app = job["app"]
    if guard is None and create is _new_application:
        guard = _guard  # 真的启动 Office 时才绑；测试里传进来的替身不绑
    with _instance(app, create, guard) as (client, docs):
        result = _word(job, docs) if app == "word" else _excel(job, client, docs)
    if job["action"] != "read":
        with open(job["output"], "rb") as f:
            h = hashlib.sha256()
            for block in iter(lambda: f.read(1 << 18), b""):
                h.update(block)
            result["sha256"] = h.hexdigest()
    return dict(result, backend=APPS[app], verified=True)
