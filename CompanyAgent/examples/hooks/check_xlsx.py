#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""钩子例子：Agent 每生成一个 Excel，自动打开检查一遍，把发现的问题告诉它，让它当场改。

时机：工具执行之后（post_tool）。只管哪些：write_xlsx
命令（要用程序自带的 Python，里面装着 openpyxl）：
    macOS / Linux：  "$CA_PYTHON" "$CA_APP_DIR/examples/hooks/check_xlsx.py"
    Windows：        "%CA_PYTHON%" "%CA_APP_DIR%\\examples\\hooks\\check_xlsx.py"

检查三样：空的工作表、公式里引用了不存在的工作表、单元格里直接写着 #REF! 这类错误值。
没问题就什么都不说。
"""
import json
import os
import re
import sys

ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!")
MAX_NOTES = 12


def check(path):
    import openpyxl
    wb = openpyxl.load_workbook(path)        # 不带 data_only：看到的是公式本身
    names = set(wb.sheetnames)
    notes = []
    for ws in wb.worksheets:
        if ws.max_row <= 1 and ws.max_column <= 1 and ws.cell(1, 1).value is None:
            notes.append("工作表「%s」是空的。" % ws.title)
            continue
        for row in ws.iter_rows():
            for c in row:
                v = c.value
                if not isinstance(v, str):
                    continue
                if v in ERRORS or (v.startswith("=") and any(e in v for e in ERRORS)):
                    notes.append("%s!%s 是错误值：%s" % (ws.title, c.coordinate, v[:60]))
                elif v.startswith("="):
                    bare = re.sub(r'"[^"]*"', '""', v)          # 引号里的字不算（="完成!" 不是在引用工作表）
                    for ref in re.findall(r"'([^']+)'!|\b([A-Za-z_一-鿿][\w一-鿿.]*)!", bare):
                        name = ref[0] or ref[1]
                        if name and name not in names:
                            notes.append("%s!%s 的公式引用了不存在的工作表「%s」：%s" % (ws.title, c.coordinate, name, v[:60]))
                if len(notes) >= MAX_NOTES:
                    return notes
    return notes


def main():
    try:
        d = json.load(sys.stdin)
    except Exception:
        return 0
    rel = (d.get("args") or {}).get("path")
    root = d.get("workspace")
    if not (isinstance(rel, str) and rel and root):
        return 0
    path = os.path.normpath(os.path.join(root, rel))
    if not os.path.isfile(path):
        return 0
    try:
        notes = check(path)
    except Exception as e:
        print(json.dumps({"context": "自动检查没有跑成（%s），请自己用 excel_inspect 看一眼 %s。" % (e, rel)}, ensure_ascii=False))
        return 0
    if notes:
        text = "自动检查 %s 发现 %d 处问题，请改好再交给用户：\n- " % (rel, len(notes)) + "\n- ".join(notes)
        print(json.dumps({"context": text}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
