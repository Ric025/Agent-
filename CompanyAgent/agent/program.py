"""run_code 的受限工具程序。只解析数据表达式和已绑定的操作，不执行 JavaScript 或主机代码。"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .tools import ToolError

MAX_CALLS = 20
MAX_LOCALS = 20
MAX_VALUE = 65536
_TOKEN = re.compile(r'\s+|"(?:[^"\\\x00-\x1f]|\\.)*"|-?(?:0|[1-9]\d*)(?:\.\d+)?|[A-Za-z_]\w*|[][{}:.,();=+]')
_ID = re.compile(r"[A-Za-z_]\w{0,63}")
_CONSTANTS = {"true": True, "false": False, "null": None}
_FUNCTIONS = {"pluck", "sum", "join", "stringify", "sheetSummary"}
_RESERVED = set(_CONSTANTS) | _FUNCTIONS | {"const", "await", "return", "tools", "Promise"}


def invalid(text):
    raise ToolError("工具程序无效：" + text, code="invalid_program")


def limited(value):
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(text.encode("utf-8")) > MAX_VALUE:
            invalid("中间值超过 64 KiB，请缩小读取范围或分批。")
    except (ValueError, TypeError, OverflowError, RecursionError):
        invalid("只能使用有限的 JSON 值。")
    return value


@dataclass(frozen=True)
class Reference:
    name: str
    path: tuple


@dataclass(frozen=True)
class Operation:
    name: str
    arguments: tuple


@dataclass(frozen=True)
class Step:
    variable: str
    tool: str
    arguments: dict


def safe_key(name):
    if not isinstance(name, str) or name.startswith("__") or name in ("constructor", "prototype"):
        invalid("不支持该字段名。")
    return name


class Program:
    """先验证完整语法和所有绑定，再允许任何子调用。没有动态工具、循环、函数定义和可变变量。"""
    def __init__(self, code):
        if not isinstance(code, str) or len(code) > 12000:
            invalid("code 必须为 12000 字符以内的文本。")
        self.tokens = []
        pos = 0
        while pos < len(code):
            m = _TOKEN.match(code, pos)
            if not m or len(self.tokens) >= 2400:
                invalid("只接受受限表达式，不支持循环、箭头函数或 .map。可用 sum(t.records,\"金额\")、sheetSummary(t,\"金额\",\"编号\")，或改用普通工具。")
            pos = m.end()
            if not m[0].isspace():
                self.tokens.append(m[0])
        self.index = 0
        self.names = set()
        self.groups = []
        # 以已经完成的工具组数为键。局部量不新增动作，也不改变重启使用的工具序号。
        self.locals = {}
        local_count = 0
        while self.accept("const"):
            multiple = self.accept("[")
            names = self.sequence("]", self.identifier) if multiple else [self.identifier()]
            if not names or len(set(names)) != len(names) or (self.names | _RESERVED).intersection(names):
                invalid("变量必须是新的、不重复的名称。")
            self.expect("=")
            if not multiple and self.peek() != "await":
                local_count += 1
                if local_count > MAX_LOCALS:
                    invalid("最多暂存 20 个局部计算结果。")
                value = self.expression()
                self.expect(";")
                self.locals.setdefault(len(self.groups), []).append((names[0], value))
                self.names.add(names[0])
                continue
            self.expect("await")
            if multiple:
                for token in ("Promise", ".", "all", "(", "["):
                    self.expect(token)
                calls = self.sequence("]", self.call)
                self.expect(")")
            else:
                calls = [self.call()]
            if len(calls) != len(names):
                invalid("并行调用数与变量数不一致。")
            self.groups.append([Step(var, *call) for var, call in zip(names, calls)])
            self.names.update(names)
            self.expect(";")
        self.expect("return")
        if self.accept("await"):
            self.groups.append([Step("$result", *self.call())])
            self.result = Reference("$result", ())
        else:
            self.result = self.expression()
        self.accept(";")
        if not self.groups and not (isinstance(self.result, Operation)
                                    and self.result.name in ("JSON.stringify", "stringify")):
            invalid("请至少调用一个工具，或仅用 stringify 格式化数据。保存文件需要明确调用写入工具。")
        if self.peek() is not None or sum(map(len, self.groups)) > MAX_CALLS:
            invalid("必须以 return 结束，每次最多调用 20 个工具。")

    def bind_local(self, index, values, computed):
        """按声明顺序求值。每个表达式和所有局部值合计都受限，引用仍只能访问已有字段。"""
        for name, expression in self.locals.get(index, ()):
            value = resolve(expression, values)
            computed[name] = value
            limited(computed)
            values[name] = value

    def peek(self):
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def accept(self, value):
        if self.peek() != value:
            return False
        self.index += 1
        return True

    def expect(self, token):
        if not self.accept(token):
            invalid("第 %d 个符号应为 %s。" % (self.index + 1, token))

    def identifier(self):
        name = self.peek()
        if not name or not _ID.fullmatch(name):
            invalid("请使用标识符。")
        self.index += 1
        return safe_key(name)

    def sequence(self, end, read):
        values = []
        if not self.accept(end):
            while True:
                values.append(read())
                if self.accept(end):
                    break
                self.expect(",")
        return values

    def call(self):
        self.expect("tools")
        self.expect(".")
        name = self.identifier()
        self.expect("(")
        self.expect("{")
        args = self.object(0)
        self.expect(")")
        return name, args

    def literal(self):
        token = self.peek()
        self.index += 1
        try:
            return limited(json.loads(token))
        except (TypeError, ValueError, OverflowError):
            invalid("请使用有效 JSON 字符串或数字。")

    def object(self, depth):
        fields = {}
        if not self.accept("}"):
            while True:
                key = safe_key(self.literal()) if (self.peek() or "").startswith('"') else self.identifier()
                if key in fields:
                    invalid("对象字段重复。")
                self.expect(":")
                fields[key] = self.expression(depth+1)
                if self.accept("}"):
                    break
                self.expect(",")
        return fields

    def expression(self, depth=0):
        if depth > 16:
            invalid("表达式嵌套超过 16 层。")
        terms = [self.term(depth)]
        while self.accept("+"):
            terms.append(self.term(depth))
        return Operation("+", tuple(terms)) if len(terms) > 1 else terms[0]

    def term(self, depth):
        if self.accept("{"):
            return self.object(depth)
        if self.accept("["):
            return self.sequence("]", lambda: self.expression(depth+1))
        token = self.peek()
        if token and (token[0] in '"-' or token[0].isdigit()):
            return self.literal()
        name = self.identifier()
        if name in _CONSTANTS:
            return _CONSTANTS[name]
        if name == "JSON" and name not in self.names:
            # 只认这一种固定拼写，不解析对象方法，不允许替换函数或自定义缩进文本。
            for token in (".", "stringify", "("):
                self.expect(token)
            data = self.expression(depth+1)
            indent = 0
            if self.accept(","):
                self.expect("null")
                if self.accept(","):
                    indent = self.literal()
                    if type(indent) is not int or not 0 <= indent <= 4:
                        invalid("JSON.stringify 仅允许 0 到 4 个空格缩进。")
            self.expect(")")
            return Operation("JSON.stringify", (data, indent))
        if name in _FUNCTIONS:
            self.expect("(")
            return Operation(name, tuple(self.sequence(")", lambda: self.expression(depth+1))))
        if name not in self.names:
            invalid("只能引用已绑定的工具结果。")
        parts = []
        while self.peek() in (".", "["):
            if self.accept("."):
                parts.append(self.identifier())
            else:
                self.expect("[")
                key = self.literal()
                if type(key) is int and key >= 0:
                    parts.append(key)
                else:
                    parts.append(safe_key(key))
                self.expect("]")
        return Reference(name, tuple(parts))


def _field(value, key):
    if isinstance(value, dict) and key in value:
        return value[key]
    if isinstance(value, list):
        if key == "length":
            return len(value)
        if type(key) is int and key < len(value):
            return value[key]
    invalid("引用了不存在的字段或数组项，请核实上一步结果。")


def _operation(name, args):
    if name == "sheetSummary" and len(args) in (2, 3):
        from .sheet_totals import summarize
        return summarize(*args)
    if name == "+":
        if all(isinstance(a, str) for a in args):
            return "".join(args)
        if all(type(a) in (int, float) for a in args):
            return sum(args)
    if name == "JSON.stringify":
        if args[1]:
            # 在生成长缩进结果的过程中限额，避免先拼接整份放大的文本。
            encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=args[1])
            chunks, size = [], 0
            for chunk in encoder.iterencode(args[0]):
                size += len(chunk.encode("utf-8"))
                if size > MAX_VALUE:
                    invalid("JSON 文本超过 64 KiB，请缩小范围或分批。")
                chunks.append(chunk)
            return "".join(chunks)
        return json.dumps(args[0], ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if name == "stringify" and len(args) == 1:
        return json.dumps(args[0], ensure_ascii=False, separators=(",", ":"))
    if len(args) == 2 and isinstance(args[0], list) and isinstance(args[1], str):
        rows, field = args
        if name == "join" and all(isinstance(v, str) for v in rows):
            if len(rows) * len(field) > MAX_VALUE:
                invalid("拼接结果过长。")
            return field.join(rows)
        if name in ("pluck", "sum"):
            column = [_field(row, safe_key(field)) for row in rows]
            if name == "pluck":
                return column
            try:
                values = [Decimal(str(v)) for v in column]
                if any(not v.is_finite() or abs(v.adjusted()) > 18 for v in values):
                    invalid("不支持超出精度范围的数值。")
                total = sum(values, Decimal(0))
                if total == total.to_integral_value():
                    return int(total)
                if math.isfinite(float(total)):
                    return float(total)
            except (InvalidOperation, ValueError, TypeError, OverflowError):
                pass
    invalid("函数或加法参数不匹配，统计列需为数值。")


def resolve(expression, bindings):
    """对展开后的引用也计费，避免重复引用把小程序放大成巨量数据。"""
    remaining = MAX_VALUE

    def expand(expr):
        nonlocal remaining
        if isinstance(expr, dict):
            return {k: expand(v) for k, v in expr.items()}
        if isinstance(expr, list):
            return [expand(v) for v in expr]
        if isinstance(expr, Operation):
            value = limited(_operation(expr.name, [expand(v) for v in expr.arguments]))
        elif isinstance(expr, Reference):
            value = bindings[expr.name]
            for part in expr.path:
                value = _field(value, part)
        else:
            value = expr
        remaining -= len(json.dumps(value, ensure_ascii=False))
        if remaining < 0:
            invalid("引用展开超过单步预算，请分批。")
        return value

    return limited(expand(expression))
