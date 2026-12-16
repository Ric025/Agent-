"""Word 正文和 Excel 原生区域的读件进度。只存范围，不在内存里保留整本内容。"""
from __future__ import annotations

import re

from ..tools import ToolError
from .office import _coord, _name


def _bounds(address):
    first, last = address.split(":")
    top, left = _coord(first)
    bottom, right = _coord(last)
    if bottom < top or right < left:
        raise ValueError
    return top, left, bottom, right


def _missing(used, ranges):
    """在行边界合并列区间。即使整列设置了格式，也不按工作表的行数或单元格总数分配内存。"""
    top, left, bottom, right = used
    changes = {}
    for y0, x0, y1, x1 in ranges:
        start, end = max(top, y0), min(bottom, y1)
        lo, hi = max(left, x0), min(right, x1)
        if start <= end and lo <= hi:
            changes.setdefault(start, []).append((lo, hi, 1))
            changes.setdefault(end + 1, []).append((lo, hi, -1))
    changes.setdefault(top, [])
    active = {}
    for row in sorted(changes):
        if row > bottom:
            break
        for lo, hi, delta in changes[row]:
            count = active.get((lo, hi), 0) + delta
            if count:
                active[lo, hi] = count
            else:
                active.pop((lo, hi), None)
        pos = left
        for lo, hi in sorted(active):
            if lo > pos:
                break
            pos = max(pos, hi + 1)
        if pos <= right:
            return _name(row, pos)
    return None


class Coverage:
    def __init__(self, tool):
        self.word = tool == "desktop_word"
        self.spans = []
        self.sheets = {}
        self.used = {}
        self.count = 0
        self.invalid = False

    def add(self, data):
        try:
            if (data.get("action") != "read" or data.get("verified") is not True or
                    data.get("backend") != ("Word.Application" if self.word else "Excel.Application")):
                raise ValueError
            if self.word:
                start, body, total = data["offset"], data["text"], data["total_chars"]
                if (type(start) is not int or type(total) is not int or not isinstance(body, str) or
                        not 0 <= start <= start + len(body) <= total or (self.spans and total != self.spans[0][2])):
                    raise ValueError
                self.spans.append((start, start + len(body), total))
                return
            for name in data["sheet_names"]:
                self.sheets.setdefault(name, set())
            self.count = max(self.count, data["sheet_count"])
            name = data["sheet"]
            box = _bounds(data["address"])
            top, left, bottom, right = box
            values = data["values"]
            if (not isinstance(values, list) or len(values) != bottom - top + 1 or
                    any(not isinstance(r, list) or len(r) != right - left + 1 for r in values)):
                raise ValueError
            area = _bounds(data["used_range"])
            if self.used.setdefault(name, area) != area:
                raise ValueError
            self.sheets.setdefault(name, set()).add(box)
        except (AttributeError, KeyError, TypeError, ValueError, ToolError):
            self.invalid = True

    def summary(self, full, gap):
        issue = ""
        if self.invalid:
            issue = "原生读取范围未能核实，请重新读取"
        elif self.word:
            pos = gap(self.spans)
            if pos is not None and full:
                issue = "Word 正文有缺口，用 desktop_word read 续读 offset=%d" % pos
            status = "Word 已返回全部正文" if pos is None else "Word 已返回所选正文"
        else:
            missing = []
            for name, ranges in self.sheets.items():
                first = _missing(self.used[name], ranges) if ranges else "尚未读取"
                if first:
                    label = re.sub(r"[\r\n\t]", " ", name)[:36]
                    missing.append("%s（%s）" % (label, first))
            if self.count > len(self.sheets):
                missing.append("其余 %d 张表未核实" % (self.count - len(self.sheets)))
            if missing and full:
                issue = "用 desktop_excel read 补齐工作表与区域，首个缺口 " + "、".join(missing[:5])
            status = "Excel 已返回所选区域" if missing else "Excel 已返回所有工作表的已用区域"
        return issue or status, issue, False
