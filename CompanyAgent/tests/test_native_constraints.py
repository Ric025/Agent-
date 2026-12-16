"""验证模型指定的 Office 内容与副本进入桌面应用之前的约束。"""
import tempfile
import random
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace as NS

from agent.native import office, packages
from agent.tools import ToolError
from native_fixtures import Application


class OfficeConstraints(unittest.TestCase):
    def test_excel_keeps_exact_values_and_separates_errors_from_real_numbers(self):
        div = -2146826281
        cells = {
            "A1": NS(HasFormula=True, Value2=div, Formula="=1/0", Text="#DIV/0!"),
            "B1": NS(HasFormula=False, Value2=div, Text=str(div)),
            "C1": NS(HasFormula=False, Value2=float(div), Text=str(div)),
            "D1": NS(HasFormula=False, Value2=-2146826246, Text="#N/A"),
            "E1": NS(HasFormula=False, Value2=0.215, Text="21.5%"),
            "F1": NS(HasFormula=False, Value2=45292.0, Text="2024-01-01"),
            "G1": NS(HasFormula=False, Value2=123456.12, Text="#######"),
        }
        wf = NS(IsError=lambda cell: cell is cells["A1"] or cell is cells["D1"])
        sheet = NS(Name="核对", Range=cells.__getitem__, Application=NS(WorksheetFunction=wf))
        result = office._check_excel(sheet, office.excel_plan("read", "核对", "A1:G1", None))
        self.assertEqual(result["values"], [["#DIV/0!", div, float(div), "#N/A", .215, 45292., 123456.12]])
        self.assertEqual(result["formulas"], {"A1": "=1/0"})
        self.assertEqual(result["errors"], {"A1": "#DIV/0!", "D1": "#N/A"})
        self.assertEqual(result["display"], {"E1": "21.5%", "F1": "2024-01-01"})

    def test_narrow_column_does_not_turn_a_formula_error_into_a_negative_amount(self):
        cell = NS(Value2=-2146826281, HasFormula=True, Formula="=1/0", Text="#####")
        sheet = NS(Name="单格", Range=lambda address: cell, Application=NS(WorksheetFunction=NS(IsError=lambda c: True)))
        plan = office.excel_plan("read", None, "A1", None)
        self.assertEqual(office._check_excel(sheet, plan)["values"], [["#DIV/0!"]])
        with self.assertRaises(ToolError):
            office._check_excel(sheet, plan, [["=1/0"]])

    def test_recovery_cleanup_respects_other_directories_and_unrecognized_files(self):
        from agent.tools import office_checkpoint as receipts
        with tempfile.TemporaryDirectory() as home:
            with receipts.scratch(home) as (tmp, info):
                unrelated = Path(tmp) / "员工原件.docx"
                unrelated.write_text("保留", encoding="utf-8")
                sample = Path(tmp) / "input.docx"
                sample.write_text("输入", encoding="utf-8")
                receipts._remove_private(home, ["../../other", *info[1:]])
                receipts._remove_private(home, [info[0], info[1], info[2]+1])
                self.assertTrue(sample.exists())
            self.assertEqual(unrelated.read_text(encoding="utf-8"), "保留")
            self.assertFalse(sample.exists())

    def test_region_coverage_agrees_with_independent_cell_union(self):
        from agent.native.coverage import _missing
        rng = random.Random(261214)
        for _ in range(1000):
            areas, cells = [], set()
            for _ in range(rng.randint(0, 12)):
                y0, y1 = sorted(rng.choices(range(1, 13), k=2))
                x0, x1 = sorted(rng.choices(range(1, 13), k=2))
                areas.append((y0, x0, y1, x1))
                cells.update((y, x) for y in range(y0, y1+1) for x in range(x0, x1+1))
            expected = next((office._name(y, x) for y in range(2, 9) for x in range(3, 10)
                             if (y, x) not in cells), None)
            self.assertEqual(_missing((2, 3, 8, 9), areas), expected)
        self.assertEqual(_missing((1, 1, 1048576, 16384), [(1, 1, 1048575, 16384)]), "A1048576")

    def test_basic_formula_grammar(self):
        for good in ("=SUM($A$2:B9)", "=MAX(1,2,3)-3", "=ROUND(AVERAGE(B3:B5), 2)",
                     "=($XFD$1048576 + 8.5) / -5", "=A1*10%", "=SUM(A1,COUNT(A1:B5))"):
            with self.subTest(good=good):
                self.assertTrue(office._formula(good))
        for bad in ("=XFE1", "=A1048577", "=Z2(1)", "=A1 B2", "=A1B1", "=SUM(A1", "=1+",
                    "=SUM( )", "=1,2", "=SUM(C1:)", "=SUM(B1[1])", "=AVG(A1)", "=B1!", "=1&2",
                    "=COUNT((A1,B1))", "=SUM(,B1)", "=SUM(1,,2)", "=1%(", "=1A12"):
            with self.subTest(bad=bad):
                self.assertFalse(office._formula(bad))

    def test_input_with_dynamic_fields_is_blocked_even_in_alternative_xml_encodings(self):
        tests = [
            ("xl/workbook.xml", "<workbook><definedName>_xlfn.WEBSERVICE(A1)</definedName></workbook>", "excel"),
            ("xl/worksheets/sheet1.xml", "<worksheet><f>_xlfn.IMAGE(A1)</f></worksheet>", "excel"),
            ("word/document.xml", "<body><instrText>INCLUDE</instrText><instrText>TEXT</instrText></body>", "word"),
            ("[Content_Types].xml", '<Types><Override ContentType="macroEnabled"/></Types>', "word"),
            ("word/_rels/document.xml.rels", '<Rels><R TargetMode="External" Target="file:///sample"/></Rels>', "word")
        ]
        with tempfile.TemporaryDirectory() as temp:
            for name, content, app in tests:
                for enc in ("utf-8", "utf-16"):
                    with self.subTest(name=name, enc=enc), self.assertRaises(ToolError):
                        path = Path(temp) / "sample.zip"
                        files = {"[Content_Types].xml": b"<Types/>",
                                 ("word/document.xml" if app == "word" else "xl/workbook.xml"): b"<body/>"}
                        files[name] = content.encode(enc)
                        with zipfile.ZipFile(path, "w") as z:
                            for file, raw in files.items():
                                z.writestr(file, raw)
                        packages.check(path, app)

    def test_word_add_and_every_reopen_are_hidden_by_construction(self):
        instance = Application("word", lambda: False)
        docs = instance.Model
        original, seen = docs.Open, []
        def add(*args):
            seen.append(("add", len(args), args[-1:] == (False,)))
            return docs._new()
        def read(*args):
            seen.append(("open", len(args), args[11:12] == (False,)))
            return original(*args)
        docs.Add, docs.Open = add, read
        with tempfile.TemporaryDirectory() as temp:
            office.automate({"app": "word", "action": "create", "text": "资料", "output": str(Path(temp)/"副本.docx")},
                            create=lambda _: instance)
        self.assertEqual(seen, [("add", 4, True), ("open", 12, True)])
