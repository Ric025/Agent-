"""跨平台 Office 对象模型替身，只供测试。真实 Windows 验收不导入此模块。"""
from __future__ import annotations

import os
import re
from types import SimpleNamespace as NS

from docx import Document
from openpyxl import Workbook, load_workbook
from agent.native import WindowsDriver


class OfficeStub:
    def __init__(self):
        self.calls = []
        self.applications = []
        self.break_reopen = False
        self.before = self.after = None
        self.driver = WindowsDriver(self)
        self.driver.platforms = ()

    def __call__(self, request, stop):
        from agent.native import office
        assert request["op"] == "office"
        job = request["job"]
        self.calls.append(job)
        if self.before:
            self.before(job)
        app = Application(job["app"], lambda: self.break_reopen)
        self.applications.append(app)
        out = office.automate(job, create=lambda name: app)
        if self.after:
            self.after(job, out)
        return out


class Application:
    def __init__(self, name, bad):
        self.Visible = False
        self.closed = False
        self.DisplayAlerts = True
        self.AutomationSecurity = 1
        self.EnableEvents = True
        self.app = name
        self.Model = Docs(self, bad)
        if name == "word":
            self.Documents = self.Model
        else:
            self.Workbooks = self.Model

    def Quit(self, *args):
        assert not self.Model.Count
        self.closed = True

    def CalculateFull(self):
        self.calculated = True


class Docs:
    def __init__(self, app, bad):
        self.app, self.bad = app, bad
        self.Count = 0
        self.opened = []

    def _new(self, path=""):
        self.Count += 1
        assert self.app.AutomationSecurity == 3
        assert not self.app.DisplayAlerts
        if self.app.app == "word":
            return Word(self, path)
        assert not self.app.EnableEvents
        return Book(self, path)

    def Add(self, *args):
        if self.app.app == "word":
            assert len(args) == 4 and args[3] is False
        return self._new()

    def Open(self, path, *args, **kwargs):
        assert os.path.isfile(path) and args[0] == 0 and args[1] is True
        if self.app.app == "word":
            assert args[2] is False and args[10] is False
        self.opened.append(path)
        return self._new(path)


class Word:
    def __init__(self, parent, path):
        self.parent = parent
        self.doc = Document(path) if path else Document()
        self._body = "\r".join(p.text for p in self.doc.paragraphs)
        if path and parent.bad():
            self._body = "已被篡改"

    @property
    def Content(self):
        return self.Range(0, len((self._body + "\r").encode("utf-16-le")) // 2)

    def Range(self, start, end):
        doc = self

        class Text:
            Start, End = start, end

            @property
            def Text(self):
                return (doc._body + "\r").encode("utf-16-le")[2 * start:2 * end].decode("utf-16-le")

            @Text.setter
            def Text(self, value):
                old = (doc._body + "\r").encode("utf-16-le")
                result = old[:2 * start] + value.encode("utf-16-le") + old[2 * end:]
                doc._body = result.decode("utf-16-le")
                if doc._body.endswith("\r"):
                    doc._body = doc._body[:-1]

        return Text()

    def SaveAs2(self, path, fmt, *args):
        assert fmt == 12 and not os.path.exists(path)
        document = Document()
        for p in self._body.split("\r"):
            document.add_paragraph(p)
        document.save(path)

    def Close(self, saving):
        assert not saving
        self.parent.Count -= 1


class Cell:
    def __init__(self, cell, book):
        self.cell, self.book = cell, book

    @property
    def Value2(self):
        value = self.cell.value
        if self.book.damaged:
            return "错误值"
        if self.cell.data_type == "e":
            return {"#DIV/0!": -2146826281, "#N/A": -2146826246}.get(value, -2146826273)
        if self.cell.data_type == "d":
            from openpyxl.utils.datetime import to_excel
            return to_excel(value)
        if self.cell.data_type == "f":
            m = re.fullmatch(r"=SUM\(([A-Z]+[0-9]+):([A-Z]+[0-9]+)\)", value, re.I)
            if m:
                return sum(c.value for row in self.cell.parent[m[1]:m[2]] for c in row if isinstance(c.value, (int, float)))
            return -2146826281  # 模拟 Excel 单元格错误
        return value

    @Value2.setter
    def Value2(self, value):
        self.cell.value = value

    @property
    def Text(self):
        if self.cell.data_type == "d":
            return self.cell.value.strftime("%Y-%m-%d")
        if self.cell.number_format == "0%":
            return format(self.cell.value, ".0%")
        return ""

    @property
    def Formula(self):
        return self.cell.value

    @Formula.setter
    def Formula(self, value):
        self.cell.value = value

    @property
    def HasFormula(self):
        return self.cell.data_type == "f"

    @property
    def NumberFormat(self):
        return self.cell.number_format

    @NumberFormat.setter
    def NumberFormat(self, value):
        self.cell.number_format = value


class Sheets:
    def __init__(self, book):
        self.book = book

    @property
    def Count(self):
        return len(self.book.wb.sheetnames)

    def Item(self, selector):
        wb, book = self.book.wb, self.book
        ws = wb.worksheets[selector - 1] if type(selector) is int else wb[selector]

        class Sheet:
            Application = NS(WorksheetFunction=NS(IsError=lambda cell: cell.cell.data_type == "e"
                                                   or (cell.HasFormula and cell.Value2 == -2146826281)))

            @property
            def UsedRange(self):
                return NS(Row=ws.min_row, Column=ws.min_column, Rows=NS(Count=ws.max_row - ws.min_row + 1),
                          Columns=NS(Count=ws.max_column - ws.min_column + 1))

            @property
            def Name(self):
                return ws.title

            @Name.setter
            def Name(self, value):
                ws.title = value

            def Range(self, address):
                return Cell(ws[address], book)

        return Sheet()


class Book:
    def __init__(self, parent, path):
        self.parent = parent
        self.wb = load_workbook(path) if path else Workbook()
        self.Worksheets = Sheets(self)
        self.damaged = bool(path and parent.bad())

    def SaveAs(self, path, fmt):
        assert fmt == 51 and not os.path.exists(path)
        self.wb.save(path)

    def Close(self, saving):
        assert not saving
        self.wb.close()
        self.parent.Count -= 1
